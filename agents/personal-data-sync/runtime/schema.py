"""Unified PDSRecord v1 data model, ULID generator, logical-date & currency helpers,
and 5-tier conflict arbitration (SPEC v0.11 §3.2–§3.4, §4.3).
"""

from __future__ import annotations

import hashlib
import os
import re
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any
from zoneinfo import ZoneInfo

import jsonschema

DOMAINS = (
    "identity",
    "telecom",
    "health",
    "asset",
    "banking",
    "consumption",
    "subscription",
    "investment",
    "calendar",
    "email",
    "social",
    "location",
    "device_screen",
    "document",
    "goal_thought",
    "person",
    "work_company",
    "preference",
)

DOMAIN_PREFIX: dict[str, str] = {
    "identity": "idn",
    "telecom": "tel",
    "health": "hlt",
    "asset": "ast",
    "banking": "bnk",
    "consumption": "cns",
    "subscription": "sub",
    "investment": "inv",
    "calendar": "cal",
    "email": "eml",
    "social": "soc",
    "location": "loc",
    "device_screen": "scr",
    "document": "doc",
    "goal_thought": "tht",
    "person": "per",
    "work_company": "wrk",
    "preference": "prf",
}

SENSITIVITY_LEVELS = ("L0", "L1", "L2", "L3", "L4")
SENSITIVITY_RANK = {lvl: idx for idx, lvl in enumerate(SENSITIVITY_LEVELS)}

RECORD_ID_RE = re.compile(r"^[a-z]{3,6}_[0-9A-HJKMNP-TV-Z]{26}$")
DEDUP_KEY_RE = re.compile(r"^sha256:[a-f0-9]{64}$")

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_LAST_ULID_MS = 0
_LAST_ULID_RAND = 0

PDS_RECORD_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://local.pds/schemas/pds-record-v1.json",
    "title": "PDSRecord",
    "type": "object",
    "required": [
        "record_id",
        "schema_version",
        "domain",
        "entity_type",
        "timestamps",
        "source",
        "governance",
        "payload",
        "redacted_summary",
    ],
    "properties": {
        "record_id": {"type": "string", "pattern": RECORD_ID_RE.pattern},
        "schema_version": {"type": "string", "const": "1.0"},
        "domain": {"type": "string", "enum": list(DOMAINS)},
        "entity_type": {"type": "string", "minLength": 1},
        "timestamps": {
            "type": "object",
            "required": ["occurred_at", "logical_date", "timezone", "ingested_at"],
            "properties": {
                "occurred_at": {"type": "string", "minLength": 10},
                "ended_at": {"type": ["string", "null"]},
                "logical_date": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
                "timezone": {"type": "string", "minLength": 1},
                "ingested_at": {"type": "string", "minLength": 10},
                "valid_until": {"type": ["string", "null"]},
            },
        },
        "source": {
            "type": "object",
            "required": ["system", "channel", "raw_ref"],
            "properties": {
                "system": {"type": "string", "minLength": 1},
                "channel": {"type": "string", "minLength": 1},
                "native_id": {"type": ["string", "null"]},
                "raw_ref": {"type": "string", "minLength": 1},
                "ingestor_version": {"type": ["string", "null"]},
            },
        },
        "governance": {
            "type": "object",
            "required": [
                "sensitivity",
                "authority_tier",
                "confidence",
                "dedup_key",
                "status",
            ],
            "properties": {
                "sensitivity": {"type": "string", "enum": list(SENSITIVITY_LEVELS)},
                "authority_tier": {"type": "integer", "minimum": 1, "maximum": 5},
                "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                "dedup_key": {"type": "string", "pattern": DEDUP_KEY_RE.pattern},
                "status": {
                    "type": "string",
                    "enum": ["active", "superseded", "needs_review", "tombstoned"],
                },
                "supersedes_id": {"type": ["string", "null"]},
                "contains_bystander_pii": {"type": "boolean"},
            },
        },
        "tags": {"type": "array", "items": {"type": "string"}},
        "redacted_summary": {"type": "string"},
        "payload": {"type": "object"},
    },
}

_VALIDATOR = jsonschema.Draft202012Validator(PDS_RECORD_SCHEMA)


def generate_ulid(timestamp_ms: int | None = None) -> str:
    """Generate a monotonic 26-char Crockford Base32 ULID."""
    global _LAST_ULID_MS, _LAST_ULID_RAND
    now_ms = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
    if now_ms <= _LAST_ULID_MS:
        now_ms = _LAST_ULID_MS
        _LAST_ULID_RAND = (_LAST_ULID_RAND + 1) & ((1 << 80) - 1)
        rand_int = _LAST_ULID_RAND
    else:
        _LAST_ULID_MS = now_ms
        rand_int = int.from_bytes(os.urandom(10), "big")
        _LAST_ULID_RAND = rand_int

    val = (now_ms << 80) | rand_int
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[val & 0x1F])
        val >>= 5
    return "".join(reversed(chars))


def make_record_id(domain: str, prefix_override: str | None = None) -> str:
    prefix = prefix_override or DOMAIN_PREFIX.get(domain, "rec")
    return f"{prefix}_{generate_ulid()}"


def parse_iso_datetime(value: str, default_tz: str = "Asia/Shanghai") -> datetime:
    """Parse an ISO-8601 datetime string, attaching default_tz if naive."""
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(default_tz))
    return dt


def to_utc_ms(dt: datetime) -> int:
    return int(dt.astimezone(timezone.utc).timestamp() * 1000)


def compute_logical_date(
    occurred_at: str,
    tz_name: str = "Asia/Shanghai",
    *,
    domain: str = "",
    entity_type: str = "",
    ended_at: str | None = None,
    sleep_type: str | None = None,
) -> str:
    """Compute logical_date (YYYY-MM-DD) per SPEC v0.11 §3.4.1.

    - Main sleep sessions belong to the local calendar date of wake-up (ended_at).
    - Daytime naps (sleep_type == 'nap') belong to occurred_at local date.
    - All other events belong to occurred_at local date in tz_name.
    """
    zone = ZoneInfo(tz_name)
    if domain == "health" and entity_type == "sleep_session" and ended_at and sleep_type != "nap":
        dt = parse_iso_datetime(ended_at, tz_name).astimezone(zone)
        return dt.date().isoformat()
    dt = parse_iso_datetime(occurred_at, tz_name).astimezone(zone)
    return dt.date().isoformat()


def compute_screen_cutoff_date(
    occurred_at: str,
    tz_name: str = "Asia/Shanghai",
    cutoff_hour: int = 4,
) -> str:
    """Compute the 04:00 day-cutoff logical date for late-night screen attribution (§3.4.1)."""
    zone = ZoneInfo(tz_name)
    dt = parse_iso_datetime(occurred_at, tz_name).astimezone(zone)
    shifted = dt - timedelta(hours=cutoff_hour)
    return shifted.date().isoformat()


def parse_decimal_to_minor(
    raw_amount: str | int | Decimal,
    minor_digits: int = 2,
) -> tuple[int, str]:
    """Convert exact decimal money representation into (amount_minor, amount_decimal).

    Rejects binary floats to enforce SPEC §3.4.2 (zero float money).
    """
    if isinstance(raw_amount, float):
        raise TypeError("Binary float is forbidden for monetary amounts; pass str, int, or Decimal")
    text = str(raw_amount).strip().replace(",", "").replace("¥", "").replace("$", "").replace("￥", "")
    try:
        dec = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid monetary amount: {raw_amount!r}") from exc
    quant = Decimal(10) ** (-minor_digits)
    rounded = dec.quantize(quant, rounding=ROUND_HALF_UP)
    minor = int((rounded * (10 ** minor_digits)).to_integral_value(rounding=ROUND_HALF_UP))
    return minor, f"{rounded:.{minor_digits}f}"


def normalize_merchant(name: str, aliases: dict[str, str] | None = None) -> str:
    """Normalize merchant/counterparty name for deduplication & entity resolution."""
    text = unicodedata.normalize("NFKC", (name or "").strip()).lower()
    text = re.sub(r"[\s\-_/()（）\[\]【】]+", "", text)
    for prefix in ("财付通", "支付宝", "微信支付", "云闪付"):
        if text.startswith(prefix) and len(text) > len(prefix):
            text = text[len(prefix):]
    if aliases:
        for raw_key, canonical in aliases.items():
            norm_key = unicodedata.normalize("NFKC", raw_key.strip()).lower()
            norm_key = re.sub(r"[\s\-_/()（）\[\]【】]+", "", norm_key)
            if norm_key and (text == norm_key or norm_key in text):
                return canonical
    return text


def compute_dedup_key(
    system: str,
    *,
    native_id: str | None = None,
    occurred_at: str | None = None,
    amount_minor: int | None = None,
    counterparty: str | None = None,
    row_occurrence_index: int = 0,
    extra: str = "",
) -> str:
    """Deterministic SHA-256 deduplication key per SPEC v0.11 §4.4.1."""
    if native_id:
        material = f"{system}:{native_id}"
    else:
        minute_part = ""
        if occurred_at:
            dt = parse_iso_datetime(occurred_at)
            minute_part = dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M")
        norm_cp = normalize_merchant(counterparty or "")
        material = f"{system}:{minute_part}:{amount_minor}:{norm_cp}:{row_occurrence_index}"
        if extra:
            material = f"{material}:{extra}"
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def build_record(
    *,
    domain: str,
    entity_type: str,
    occurred_at: str,
    source_system: str,
    source_channel: str,
    source_raw_ref: str,
    sensitivity: str,
    authority_tier: int,
    redacted_summary: str,
    payload: dict[str, Any],
    tz_name: str = "Asia/Shanghai",
    ended_at: str | None = None,
    valid_until: str | None = None,
    native_id: str | None = None,
    ingestor_version: str = "pds/1.0.0",
    confidence: float = 1.0,
    dedup_key: str | None = None,
    status: str = "active",
    supersedes_id: str | None = None,
    contains_bystander_pii: bool = False,
    tags: list[str] | None = None,
    record_id: str | None = None,
    ingested_at: str | None = None,
) -> dict[str, Any]:
    """Construct and validate a PDSRecord v1 dictionary."""
    if domain not in DOMAINS:
        raise ValueError(f"Unknown PDS domain: {domain!r}")
    now_iso = ingested_at or datetime.now(ZoneInfo(tz_name)).isoformat(timespec="seconds")
    occ_iso = parse_iso_datetime(occurred_at, tz_name).isoformat(timespec="seconds")
    end_iso = parse_iso_datetime(ended_at, tz_name).isoformat(timespec="seconds") if ended_at else None
    logical_date = compute_logical_date(
        occ_iso,
        tz_name,
        domain=domain,
        entity_type=entity_type,
        ended_at=end_iso,
        sleep_type=payload.get("sleep_type") if isinstance(payload, dict) else None,
    )
    computed_dedup = dedup_key or compute_dedup_key(
        source_system,
        native_id=native_id,
        occurred_at=occ_iso,
        amount_minor=payload.get("amount_minor") if isinstance(payload, dict) else None,
        counterparty=payload.get("counterparty") if isinstance(payload, dict) else None,
        extra=f"{domain}:{entity_type}:{source_raw_ref}" if not native_id else "",
    )
    rec = {
        "record_id": record_id or make_record_id(domain),
        "schema_version": "1.0",
        "domain": domain,
        "entity_type": entity_type,
        "timestamps": {
            "occurred_at": occ_iso,
            "ended_at": end_iso,
            "logical_date": logical_date,
            "timezone": tz_name,
            "ingested_at": now_iso,
            "valid_until": valid_until,
        },
        "source": {
            "system": source_system,
            "channel": source_channel,
            "native_id": native_id,
            "raw_ref": source_raw_ref,
            "ingestor_version": ingestor_version,
        },
        "governance": {
            "sensitivity": sensitivity,
            "authority_tier": int(authority_tier),
            "confidence": float(confidence),
            "dedup_key": computed_dedup,
            "status": status,
            "supersedes_id": supersedes_id,
            "contains_bystander_pii": bool(contains_bystander_pii),
        },
        "tags": list(tags or []),
        "redacted_summary": redacted_summary,
        "payload": dict(payload),
    }
    validate_record(rec)
    return rec


def validate_record(record: dict[str, Any]) -> None:
    """Validate a PDSRecord v1 dict against the official JSON Schema."""
    errors = sorted(_VALIDATOR.iter_errors(record), key=lambda e: list(e.path))
    if errors:
        first = errors[0]
        path_str = ".".join(str(p) for p in first.path) or "<root>"
        raise ValueError(f"PDSRecord schema violation at {path_str}: {first.message}")


def arbitrate_conflict(
    existing: dict[str, Any],
    incoming: dict[str, Any],
    *,
    is_state_evolution: bool = False,
    evolution_gap_hours: float = 24.0,
) -> str:
    """5-tier Conflict Arbitration per SPEC v0.11 §3.3.

    Returns one of:
    - ``"supersede_existing"``: incoming wins and supersedes existing
    - ``"keep_existing"``: existing has higher authority; reject/ignore incoming override
    - ``"append_evolution"``: SCD Type 2 state evolution (incoming is significantly newer)
    - ``"needs_review"``: same high-authority tier (Tier 1 or 2) conflict -> isolate both
    """
    old_tier = int(existing["governance"]["authority_tier"])
    new_tier = int(incoming["governance"]["authority_tier"])

    if is_state_evolution:
        old_dt = parse_iso_datetime(existing["timestamps"]["occurred_at"])
        new_dt = parse_iso_datetime(incoming["timestamps"]["occurred_at"])
        if (new_dt - old_dt).total_seconds() >= evolution_gap_hours * 3600:
            return "append_evolution"

    if new_tier < old_tier:
        return "supersede_existing"
    if new_tier > old_tier:
        return "keep_existing"
    # Same authority tier
    if new_tier in (1, 2):
        return "needs_review"
    return "supersede_existing"
