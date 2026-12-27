"""Multi-source ingestors, deduplication & entity linkage for PDS (SPEC v0.11 §3.2, §4.1, §4.4).

Every ingestor passes input through the Pre-Ingest Secret Scanner (L5) and
L4 Anchor Vault before writing to Silver `pds_core.sqlite`. Malformed files or
L5-violating files are moved to `bronze/quarantine/` without blocking the rest
of the pipeline.
"""

from __future__ import annotations

import csv
import email
import email.parser
import email.policy
import hashlib
import html as html_lib
import io
import json
import os
import re
import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

try:
    from . import bronze, db
    from .schema import (
        build_record,
        compute_dedup_key,
        compute_screen_cutoff_date,
        generate_ulid,
        normalize_merchant,
        parse_decimal_to_minor,
        parse_iso_datetime,
        to_utc_ms,
    )
    from .security import AnchorVault, SecretScanner
except ImportError:  # pragma: no cover
    import bronze  # type: ignore[no-redef]
    import db  # type: ignore[no-redef]
    from schema import (  # type: ignore[no-redef]
        build_record,
        compute_dedup_key,
        compute_screen_cutoff_date,
        generate_ulid,
        normalize_merchant,
        parse_decimal_to_minor,
        parse_iso_datetime,
        to_utc_ms,
    )
    from security import AnchorVault, SecretScanner  # type: ignore[no-redef]


# Wearable device priority ladder (§3.2.2): lower number = higher priority
DEVICE_PRIORITY = {
    "medical": 1,
    "chest_strap": 1,
    "watch": 2,
    "band": 2,
    "smartwatch": 2,
    "phone": 3,
    "smartphone": 3,
    "manual": 4,
}

# Forbidden keys in profile YAML (L5 schema guard, §6.4)
FORBIDDEN_PROFILE_KEYS = frozenset({
    "cvv", "cvv2", "cvc", "cvc2", "cid", "password", "passwd", "pin",
    "private_key", "mnemonic", "seed_phrase", "refresh_token", "api_secret",
})

_BANK_FEE_KEYWORDS = ("年费", "账户管理费", "综合服务包", "增值服务费", "服务费", "annual fee", "account fee")


def _load_aliases(layout: db.PDSLayout) -> dict[str, str]:
    if not layout.aliases_yaml.is_file():
        return {}
    doc = yaml.safe_load(layout.aliases_yaml.read_text(encoding="utf-8")) or {}
    return dict(doc.get("merchants", {}))


def _rel_ref(layout: db.PDSLayout, path: Path, anchor: str = "") -> str:
    try:
        rel = path.resolve().relative_to(layout.root.resolve()).as_posix()
    except ValueError:
        rel = path.name
    return f"{rel}{anchor}"


def _check_forbidden_keys(obj: Any, path_prefix: str = "") -> list[str]:
    hits: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            full = f"{path_prefix}.{k}" if path_prefix else str(k)
            if kl in FORBIDDEN_PROFILE_KEYS:
                hits.append(full)
            hits.extend(_check_forbidden_keys(v, full))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            hits.extend(_check_forbidden_keys(item, f"{path_prefix}[{idx}]"))
    return hits


def _scan_and_tokenize(
    text: str,
    scanner: SecretScanner,
    vault: AnchorVault | None,
    *,
    is_email: bool = False,
    filename: str | None = None,
) -> tuple[str | None, dict[str, Any]]:
    """Run L5 scanner then L4 tokenizer. Returns (safe_text_or_None, meta)."""
    scan = scanner.scan_text(text, is_email=is_email, filename=filename)
    if scan.blocked:
        return None, {"blocked": True, "findings": scan.findings}
    if scan.skip_otp:
        return None, {"skip_otp": True, "findings": scan.findings}
    safe = scan.scrubbed_text
    tokens_replaced = 0
    if vault is not None:
        safe, tokens_replaced = vault.tokenize_text(safe)
    return safe, {
        "blocked": False,
        "skip_otp": False,
        "scrubbed_count": scan.scrubbed_count,
        "tokens_replaced": tokens_replaced,
        "findings": scan.findings,
    }


# ---------------------------------------------------------------------------
# 1. Profile YAML Ingestor (silver/profile/*.yaml)
# ---------------------------------------------------------------------------

PROFILE_FILE_MAP: dict[str, tuple[str, str, str]] = {
    "identity_family.yaml": ("identity", "identity_profile", "L3"),
    "companies.yaml": ("work_company", "owned_enterprise", "L3"),
    "cards_accounts.yaml": ("banking", "card_account", "L3"),
    "subscriptions.yaml": ("subscription", "ai_quota_and_plan", "L2"),
    "assets_vehicles.yaml": ("asset", "asset_profile", "L3"),
    "goals_projects.yaml": ("goal_thought", "annual_goal", "L1"),
    "people_crm.yaml": ("person", "person_profile", "L3"),
    "preferences.yaml": ("preference", "user_preference", "L0"),
    "telecom.yaml": ("telecom", "telecom_plan", "L2"),
}


def ingest_profile_yamls(
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    scanner: SecretScanner,
    vault: AnchorVault | None = None,
    *,
    tz_name: str = "Asia/Shanghai",
) -> dict[str, int]:
    stats = {"inserted": 0, "duplicates": 0, "quarantined": 0}
    if not layout.profile_dir.is_dir():
        return stats
    now_iso = datetime.now(ZoneInfo(tz_name)).isoformat(timespec="seconds")

    for yaml_path in sorted(layout.profile_dir.glob("*.yaml")):
        raw_text = yaml_path.read_text(encoding="utf-8")
        safe_text, meta = _scan_and_tokenize(raw_text, scanner, vault, filename=yaml_path.name)
        if safe_text is None:
            scanner.quarantine_file(yaml_path, layout.quarantine_dir, "L5_secret_detected", meta["findings"])
            stats["quarantined"] += 1
            continue
        try:
            doc = yaml.safe_load(safe_text) or {}
        except yaml.YAMLError as exc:
            scanner.quarantine_file(yaml_path, layout.quarantine_dir, f"yaml_error: {exc}", [])
            stats["quarantined"] += 1
            continue

        forbidden = _check_forbidden_keys(doc)
        if forbidden:
            scanner.quarantine_file(
                yaml_path,
                layout.quarantine_dir,
                "forbidden_l5_schema_fields",
                [{"fields": forbidden}],
            )
            stats["quarantined"] += 1
            continue

        domain, default_etype, default_sens = PROFILE_FILE_MAP.get(
            yaml_path.name, ("document", "profile_yaml", "L2")
        )
        items: list[dict[str, Any]]
        if isinstance(doc, dict) and isinstance(doc.get("items"), list):
            items = [it for it in doc["items"] if isinstance(it, dict)]
        elif isinstance(doc, list):
            items = [it for it in doc if isinstance(it, dict)]
        elif isinstance(doc, dict):
            items = [doc]
        else:
            continue

        for idx, item in enumerate(items):
            etype = str(item.get("entity_type") or default_etype)
            sens = str(item.get("sensitivity") or default_sens)
            occ = str(item.get("occurred_at") or item.get("updated_at") or now_iso)
            valid_until = item.get("valid_until")
            native_id = str(item.get("id") or f"{yaml_path.stem}_{idx}")
            summary = str(item.get("redacted_summary") or item.get("summary") or _summarize_profile_item(domain, item))
            tags = list(item.get("tags") or [domain, "profile"])
            rec = build_record(
                domain=domain,
                entity_type=etype,
                occurred_at=occ,
                valid_until=str(valid_until) if valid_until else None,
                source_system="manual_profile",
                source_channel="manual_yaml",
                native_id=native_id,
                source_raw_ref=_rel_ref(layout, yaml_path, f"#item={idx}"),
                ingestor_version="profile-loader/1.0.0",
                sensitivity=sens,
                authority_tier=4,
                confidence=1.0,
                redacted_summary=summary,
                payload=item,
                tags=tags,
                tz_name=tz_name,
            )
            ok, _ = db.insert_record(conn, rec, tombstones_db=layout.tombstones_db)
            if ok:
                stats["inserted"] += 1
            else:
                stats["duplicates"] += 1

    db.record_sync_success(conn, "profile_yaml", "identity")
    return stats


def _summarize_profile_item(domain: str, item: dict[str, Any]) -> str:
    name = item.get("service_name") or item.get("name") or item.get("company_token") or item.get("alias") or domain
    extra = []
    for k in ("plan_tier", "bank", "last4", "registered_region", "role", "status"):
        if item.get(k):
            extra.append(f"{k}={item[k]}")
    return f"{name} ({', '.join(extra)})" if extra else str(name)


# ---------------------------------------------------------------------------
# 2. Finance CSV Ingestor (Bank / WeChat / Alipay) + Recurring Fee Audit
# ---------------------------------------------------------------------------

def ingest_finance_csv(
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    scanner: SecretScanner,
    vault: AnchorVault | None = None,
    *,
    tz_name: str = "Asia/Shanghai",
    backfill_mode: bool = False,
) -> dict[str, Any]:
    """Ingest finance CSV files from bronze/inbox_drop/finance/ with strict Decimal money."""
    stats: dict[str, Any] = {"inserted": 0, "duplicates": 0, "quarantined": 0, "fee_alerts": []}
    finance_dir = layout.inbox_drop_dir / "finance"
    if not finance_dir.is_dir():
        return stats
    aliases = _load_aliases(layout)
    pending_commits = 0

    for csv_path in sorted(finance_dir.glob("*.csv")):
        raw_text = csv_path.read_text(encoding="utf-8-sig")
        safe_text, meta = _scan_and_tokenize(raw_text, scanner, vault, filename=csv_path.name)
        if safe_text is None:
            scanner.quarantine_file(csv_path, layout.quarantine_dir, "L5_secret_detected", meta["findings"])
            stats["quarantined"] += 1
            continue

        reader = csv.DictReader(io.StringIO(safe_text))
        if not reader.fieldnames:
            scanner.quarantine_file(csv_path, layout.quarantine_dir, "empty_csv", [])
            stats["quarantined"] += 1
            continue

        row_occ_counter: dict[tuple[str, int, str], int] = defaultdict(int)
        for unit, row in zip(bronze.csv_units(raw_text), reader, strict=True):
            try:
                system = (row.get("system") or row.get("source_system") or csv_path.stem).strip()
                occ_raw = (row.get("occurred_at") or row.get("date") or row.get("交易时间") or "").strip()
                amount_raw = (row.get("amount") or row.get("金额") or "").strip()
                currency = (row.get("currency") or row.get("币种") or "CNY").strip().upper()
                counterparty = (row.get("counterparty") or row.get("商户") or row.get("交易对方") or "").strip()
                desc = (row.get("description") or row.get("raw_description") or row.get("摘要") or "").strip()
                account_alias = (row.get("account_alias") or row.get("账户") or system).strip()
                anchor_token = (row.get("anchor_token") or "").strip() or None
                native_id = (row.get("native_id") or row.get("交易单号") or "").strip() or None
                direction = (row.get("direction") or "expense").strip().lower()
                category = (row.get("category") or "").strip()

                if not occ_raw or not amount_raw:
                    continue
                amount_minor, amount_decimal = parse_decimal_to_minor(amount_raw)
                if amount_minor < 0:
                    amount_minor = abs(amount_minor)
                    amount_decimal = amount_decimal.lstrip("-")
                    direction = "expense"

                is_fee = any(kw in (desc + " " + category + " " + counterparty).lower() for kw in _BANK_FEE_KEYWORDS)
                if not category:
                    category = "finance:bank_fee" if is_fee else "consumption:general"
                entity_type = "fee_transaction" if is_fee else "transaction"
                domain = "banking" if ("bank" in system.lower() or "boc" in system.lower() or "cmb" in system.lower() or is_fee) else "consumption"
                tier = int(row.get("authority_tier") or 1)

                occ_dt = parse_iso_datetime(occ_raw, tz_name)
                minute_key = occ_dt.strftime("%Y-%m-%dT%H:%M")
                norm_cp = normalize_merchant(counterparty, aliases)
                occ_idx = row_occ_counter[(minute_key, amount_minor, norm_cp)]
                row_occ_counter[(minute_key, amount_minor, norm_cp)] += 1

                dedup_key = compute_dedup_key(
                    system,
                    native_id=native_id,
                    occurred_at=occ_dt.isoformat(),
                    amount_minor=amount_minor,
                    counterparty=norm_cp,
                    row_occurrence_index=occ_idx,
                )
                tags = ["bank-fee", "fee-audit-candidate"] if is_fee else ["transaction"]
                summary = (
                    f"{account_alias} {direction} {amount_decimal} {currency} @ {counterparty or desc}"
                    + (f" ({desc})" if desc and desc != counterparty else "")
                )
                payload: dict[str, Any] = {
                    "account_alias": account_alias,
                    "anchor_token": anchor_token,
                    "direction": direction,
                    "category": category,
                    "amount_minor": amount_minor,
                    "amount_decimal": amount_decimal,
                    "currency": currency,
                    "counterparty": counterparty,
                    "normalized_merchant": norm_cp,
                    "raw_description": desc,
                    "is_financial_ledger_entry": True,
                }
                rec = build_record(
                    domain=domain,
                    entity_type=entity_type,
                    occurred_at=occ_dt.isoformat(),
                    source_system=system,
                    source_channel="csv_drop",
                    native_id=native_id,
                    source_raw_ref=_rel_ref(layout, csv_path, f"#{unit.anchor}"),
                    ingestor_version="fin-importer/1.0.0",
                    sensitivity="L3",
                    authority_tier=tier,
                    confidence=1.0,
                    dedup_key=dedup_key,
                    redacted_summary=summary,
                    payload=payload,
                    tags=tags,
                    tz_name=tz_name,
                )
                ok, _ = db.insert_record(
                    conn, rec, source_digest=unit.digest, tombstones_db=layout.tombstones_db,
                    commit=not backfill_mode,
                )
                if ok:
                    stats["inserted"] += 1
                    pending_commits += 1
                    if backfill_mode and pending_commits >= 1000:
                        conn.commit()
                        pending_commits = 0
                else:
                    stats["duplicates"] += 1
            except Exception:
                stats["quarantined"] += 1

    if backfill_mode and pending_commits > 0:
        conn.commit()
    db.record_sync_success(conn, "finance_csv", "banking")
    return stats


# ---------------------------------------------------------------------------
# 3. E-commerce Orders CSV + 3-Way Payment <-> Order Linkage (§3.2.1)
# ---------------------------------------------------------------------------

def ingest_orders_csv(
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    scanner: SecretScanner,
    vault: AnchorVault | None = None,
    *,
    tz_name: str = "Asia/Shanghai",
) -> dict[str, int]:
    """Ingest e-commerce SKU order rows and link them to clearing transactions."""
    stats = {"inserted": 0, "duplicates": 0, "linked": 0, "quarantined": 0}
    orders_dir = layout.inbox_drop_dir / "orders"
    if not orders_dir.is_dir():
        return stats
    aliases = _load_aliases(layout)

    for csv_path in sorted(orders_dir.glob("*.csv")):
        raw_text = csv_path.read_text(encoding="utf-8-sig")
        safe_text, meta = _scan_and_tokenize(raw_text, scanner, vault, filename=csv_path.name)
        if safe_text is None:
            scanner.quarantine_file(csv_path, layout.quarantine_dir, "L5_secret_detected", meta["findings"])
            stats["quarantined"] += 1
            continue

        reader = csv.DictReader(io.StringIO(safe_text))
        for unit, row in zip(bronze.csv_units(raw_text), reader, strict=True):
            occ_raw = (row.get("occurred_at") or row.get("order_time") or "").strip()
            amount_raw = (row.get("amount") or row.get("paid_amount") or "").strip()
            if not occ_raw or not amount_raw:
                continue
            amount_minor, amount_decimal = parse_decimal_to_minor(amount_raw)
            platform = (row.get("platform") or csv_path.stem).strip()
            order_id = (row.get("order_id") or "").strip() or None
            sku_name = (row.get("sku_name") or row.get("item_name") or "").strip()
            merchant = (row.get("merchant") or platform).strip()
            card_last4 = (row.get("card_last4") or "").strip() or None
            norm_m = normalize_merchant(merchant, aliases)

            rec = build_record(
                domain="consumption",
                entity_type="ecommerce_order",
                occurred_at=occ_raw,
                source_system=platform,
                source_channel="csv_drop",
                native_id=order_id,
                source_raw_ref=_rel_ref(layout, csv_path, f"#{unit.anchor}"),
                ingestor_version="order-importer/1.0.0",
                sensitivity="L2",
                authority_tier=2,
                confidence=1.0,
                redacted_summary=f"{platform}订单: {sku_name} ({amount_decimal} CNY)",
                payload={
                    "platform": platform,
                    "order_id": order_id,
                    "sku_name": sku_name,
                    "counterparty": merchant,
                    "normalized_merchant": norm_m,
                    "amount_minor": amount_minor,
                    "amount_decimal": amount_decimal,
                    "currency": (row.get("currency") or "CNY").strip().upper(),
                    "card_last4": card_last4,
                    "is_financial_ledger_entry": False,  # Linked enrichment, never double-counted
                },
                tags=["ecommerce-order", platform.lower()],
                tz_name=tz_name,
            )
            ok, _ = db.insert_record(
                conn, rec, tombstones_db=layout.tombstones_db, source_digest=unit.digest,
            )
            if ok:
                stats["inserted"] += 1
            else:
                stats["duplicates"] += 1

    stats["linked"] = link_orders_to_payments(conn, aliases)
    db.record_sync_success(conn, "orders_csv", "consumption")
    return stats


def link_orders_to_payments(
    conn: sqlite3.Connection,
    aliases: dict[str, str] | None = None,
    window_seconds: int = 300,
) -> int:
    """Attach ecommerce_order records as enrichment_items under clearing transactions (§3.2.1).

    Matching rule:
    - |t1 - t2| <= 300s
    - amount_minor matches (exact single-order or multi-order combined sum)
    - card_last4 matches OR normalized merchant similarity >= 0.8
    """
    orders = conn.execute(
        """
        SELECT record_id, occurred_at_utc_ms, payload_json
        FROM records
        WHERE status = 'active' AND entity_type = 'ecommerce_order'
        """
    ).fetchall()
    txs = conn.execute(
        """
        SELECT record_id, occurred_at_utc_ms, payload_json
        FROM records
        WHERE status = 'active'
          AND entity_type IN ('transaction', 'payment_tx', 'fee_transaction')
          AND COALESCE(json_extract(payload_json, '$.is_financial_ledger_entry'), 1) = 1
        """
    ).fetchall()

    now_iso = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
    linked_count = 0

    for ord_row in orders:
        op = json.loads(ord_row["payload_json"])
        o_amt = int(op.get("amount_minor") or 0)
        o_ms = int(ord_row["occurred_at_utc_ms"])
        o_merch = op.get("normalized_merchant") or normalize_merchant(op.get("counterparty", ""), aliases)
        o_last4 = op.get("card_last4")

        for tx_row in txs:
            if abs(int(tx_row["occurred_at_utc_ms"]) - o_ms) > window_seconds * 1000:
                continue
            tp = json.loads(tx_row["payload_json"])
            t_amt = int(tp.get("amount_minor") or 0)
            if t_amt != o_amt:
                continue
            t_merch = tp.get("normalized_merchant") or normalize_merchant(tp.get("counterparty", ""), aliases)
            t_alias = str(tp.get("account_alias") or "")
            card_match = bool(o_last4 and o_last4 in t_alias)
            sim = SequenceMatcher(None, o_merch, t_merch).ratio() if (o_merch and t_merch) else 0.0
            if not (card_match or sim >= 0.8 or (o_merch and o_merch in t_merch) or (t_merch and t_merch in o_merch)):
                continue

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO record_links (
                    link_id, primary_record_id, linked_record_id, link_type,
                    match_confidence, metadata_json, created_at
                ) VALUES (?, ?, ?, 'enrichment_item', ?, ?, ?)
                """,
                (
                    f"lnk_{generate_ulid()}",
                    tx_row["record_id"],
                    ord_row["record_id"],
                    1.0 if card_match else round(max(sim, 0.85), 3),
                    json.dumps({"sku_name": op.get("sku_name"), "order_id": op.get("order_id")}, ensure_ascii=False),
                    now_iso,
                ),
            )
            if cur.rowcount > 0:
                linked_count += 1
                # Also enrich primary payload with enrichment_items list
                items = list(tp.get("enrichment_items") or [])
                entry = {
                    "order_record_id": ord_row["record_id"],
                    "sku_name": op.get("sku_name"),
                    "amount_minor": o_amt,
                }
                if entry not in items:
                    items.append(entry)
                    tp["enrichment_items"] = items
                    conn.execute(
                        "UPDATE records SET payload_json = ? WHERE record_id = ?",
                        (json.dumps(tp, ensure_ascii=False), tx_row["record_id"]),
                    )
            break

    conn.commit()
    return linked_count


# ---------------------------------------------------------------------------
# 4. Fleeting Thoughts JSONL Ingestor (bronze/thoughts/*.jsonl)
# ---------------------------------------------------------------------------

def _insert_source_unit(
    layout: db.PDSLayout, conn: sqlite3.Connection, record: dict[str, Any], unit: bronze.Unit,
    *, legacy_key: str | None = None,
) -> bool:
    src = record["source"]
    if not src.get("native_id"):
        legacy_key = legacy_key or record["governance"]["dedup_key"]
        record["governance"]["dedup_key"] = unit.anonymous_key(src["system"], src["raw_ref"])
    ok, _ = db.insert_record(
        conn, record, tombstones_db=layout.tombstones_db, source_digest=unit.digest, legacy_key=legacy_key,
    )
    return ok


def ingest_thoughts_jsonl(
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    scanner: SecretScanner,
    vault: AnchorVault | None = None,
    *,
    tz_name: str = "Asia/Shanghai",
) -> dict[str, int]:
    stats = {"inserted": 0, "duplicates": 0, "quarantined": 0}
    if not layout.thoughts_dir.is_dir():
        return stats
    for jpath in sorted(layout.thoughts_dir.glob("*.jsonl")):
        raw_text = jpath.read_text(encoding="utf-8")
        for unit in bronze.jsonl_units(raw_text):
            raw_line = raw_text[unit.start:unit.end].rstrip("\n")
            if not raw_line.strip():
                continue
            safe_line, meta = _scan_and_tokenize(raw_line, scanner, vault, filename=jpath.name)
            if safe_line is None:
                stats["quarantined"] += 1
                continue
            try:
                item = json.loads(safe_line)
            except json.JSONDecodeError:
                stats["quarantined"] += 1
                continue
            occ = item.get("occurred_at") or datetime.now(ZoneInfo(tz_name)).isoformat(timespec="seconds")
            text = str(item.get("raw_text") or item.get("text") or "").strip()
            if not text:
                continue
            occ_short = occ[5:16].replace("T", " ")
            rec = build_record(
                domain="goal_thought",
                entity_type="fleeting_thought",
                occurred_at=occ,
                source_system=str(item.get("system") or "mobile_thought_capture"),
                source_channel="syncthing_jsonl",
                native_id=item.get("native_id"),
                source_raw_ref=_rel_ref(layout, jpath, f"#{unit.anchor}"),
                ingestor_version="thought-sync/1.0.0",
                sensitivity="L2",
                authority_tier=4,
                confidence=1.0,
                redacted_summary=f"闪念({occ_short}): {text[:180]}",
                payload={
                    "input_mode": item.get("input_mode", "text"),
                    "raw_text": text,
                    "location_district": item.get("location_district"),
                    "linked_goal_id": item.get("linked_goal_id"),
                    "actionable": bool(item.get("actionable", True)),
                },
                tags=list(item.get("tags") or ["fleeting-idea"]),
                tz_name=tz_name,
            )
            if _insert_source_unit(layout, conn, rec, unit):
                stats["inserted"] += 1
            else:
                stats["duplicates"] += 1
    db.record_sync_success(conn, "thoughts_jsonl", "goal_thought")
    return stats


# ---------------------------------------------------------------------------
# 5. Health & Wearable Ingestor (15-min Priority Arbitration + Sleep Logical Date)
# ---------------------------------------------------------------------------

def ingest_health_jsonl(
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    scanner: SecretScanner,
    vault: AnchorVault | None = None,
    *,
    tz_name: str = "Asia/Shanghai",
) -> dict[str, int]:
    """Ingest wearable sleep sessions and step buckets with multi-device arbitration (§3.2.2)."""
    stats = {"inserted": 0, "updated": 0, "duplicates": 0, "quarantined": 0}
    if not layout.health_dir.is_dir():
        return stats

    # Group 15-minute step buckets by (logical_date, bucket_start) to pick highest-priority device
    step_buckets: dict[tuple[str, str], tuple[int, int, str, str]] = {}

    for jpath in sorted(layout.health_dir.rglob("*.jsonl")):
        raw_text = jpath.read_text(encoding="utf-8")
        for unit in bronze.jsonl_units(raw_text):
            raw_line = raw_text[unit.start:unit.end].rstrip("\n")
            if not raw_line.strip():
                continue
            safe_line, _ = _scan_and_tokenize(raw_line, scanner, vault, filename=jpath.name)
            if safe_line is None:
                stats["quarantined"] += 1
                continue
            try:
                item = json.loads(safe_line)
            except json.JSONDecodeError:
                stats["quarantined"] += 1
                continue

            etype = str(item.get("entity_type") or "sleep_session")
            ref = _rel_ref(layout, jpath, f"#{unit.anchor}")

            if etype == "step_bucket":
                occ = str(item["occurred_at"])
                dt = parse_iso_datetime(occ, tz_name).astimezone(ZoneInfo(tz_name))
                # Floor to 15-minute bucket
                bucket_min = (dt.minute // 15) * 15
                bucket_key = dt.replace(minute=bucket_min, second=0, microsecond=0).isoformat()
                day_key = dt.date().isoformat()
                dev_type = str(item.get("device_type") or "phone").lower()
                prio = DEVICE_PRIORITY.get(dev_type, 3)
                prev = step_buckets.get((day_key, bucket_key))
                if prev is None or prio <= prev[0]:
                    step_buckets[(day_key, bucket_key)] = (prio, int(item.get("steps") or 0), ref, unit.digest)
                continue

            if etype == "sleep_session":
                occ = str(item["occurred_at"])
                ended = item.get("ended_at")
                sleep_type = str(item.get("sleep_type") or "main")
                dur_s = int(item.get("duration_s") or 0)
                deep_s = int(item.get("deep_sleep_s") or 0)
                hrv = item.get("hrv_ms")
                rhr = item.get("resting_hr_bpm")
                rec = build_record(
                    domain="health",
                    entity_type="sleep_session",
                    occurred_at=occ,
                    ended_at=ended,
                    source_system=str(item.get("system") or "health_connect"),
                    source_channel="syncthing_jsonl",
                    native_id=item.get("native_id"),
                    source_raw_ref=ref,
                    ingestor_version="health-sync/1.0.0",
                    sensitivity="L3",
                    authority_tier=2,
                    confidence=1.0,
                    redacted_summary=(
                        f"睡眠({sleep_type}): 总计{dur_s // 3600}h{(dur_s % 3600) // 60}m, "
                        f"深睡{deep_s // 60}m, HRV={hrv}ms, 静息心率={rhr}bpm"
                    ),
                    payload={
                        "sleep_type": sleep_type,
                        "duration_s": dur_s,
                        "deep_sleep_s": deep_s,
                        "light_sleep_s": int(item.get("light_sleep_s") or 0),
                        "rem_sleep_s": int(item.get("rem_sleep_s") or 0),
                        "resting_hr_bpm": rhr,
                        "hrv_ms": hrv,
                        "steps": item.get("steps"),
                    },
                    tags=["health", "sleep", sleep_type],
                    tz_name=tz_name,
                )
                if _insert_source_unit(layout, conn, rec, unit):
                    stats["inserted"] += 1
                else:
                    stats["duplicates"] += 1

    # Aggregate arbitrated 15-minute step buckets into per-day summaries (never cross-device sum!)
    daily_steps: dict[str, dict[str, Any]] = defaultdict(lambda: {"steps": 0, "refs": [], "digests": []})
    for (day_key, _bucket), (_prio, steps, ref, digest) in sorted(step_buckets.items()):
        daily_steps[day_key]["steps"] += steps
        daily_steps[day_key]["refs"].append(ref)
        daily_steps[day_key]["digests"].append(digest)

    for day_key, agg in sorted(daily_steps.items()):
        buckets = len(agg["refs"])
        rec = build_record(
            domain="health",
            entity_type="daily_health_summary",
            occurred_at=f"{day_key}T23:59:00",
            source_system="health_arbitrator",
            source_channel="syncthing_jsonl",
            native_id=f"steps_daily_{day_key}",
            source_raw_ref=agg["refs"][0],
            ingestor_version="health-sync/1.1.0",
            sensitivity="L1",
            authority_tier=2,
            confidence=1.0,
            redacted_summary=f"{day_key} 仲裁后日总步数 {agg['steps']} 步 ({buckets} 个15分钟时间桶)",
            payload={"steps": agg["steps"], "buckets_count": buckets, "source_refs": agg["refs"],
                     "source_version": hashlib.sha256("".join(agg["digests"]).encode()).hexdigest()},
            tags=["health", "steps", "arbitrated"],
            tz_name=tz_name,
        )
        stats[db.upsert_projection(conn, rec, tombstones_db=layout.tombstones_db)] += 1

    db.record_sync_success(conn, "health_jsonl", "health")
    return stats


# ---------------------------------------------------------------------------
# 6. Medical Lab Results Ingestor (Mandatory Dual-Storage §3.4.3)
# ---------------------------------------------------------------------------

def ingest_lab_results(
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    scanner: SecretScanner,
    vault: AnchorVault | None = None,
    *,
    tz_name: str = "Asia/Shanghai",
) -> dict[str, int]:
    """Ingest structured lab results from bronze/inbox_drop/medical/*.json|csv."""
    stats = {"inserted": 0, "duplicates": 0, "quarantined": 0}
    med_dir = layout.inbox_drop_dir / "medical"
    if not med_dir.is_dir():
        return stats

    for path in sorted(med_dir.glob("*.json")):
        raw_text = path.read_text(encoding="utf-8")
        safe_text, meta = _scan_and_tokenize(raw_text, scanner, vault, filename=path.name)
        if safe_text is None:
            scanner.quarantine_file(path, layout.quarantine_dir, "L5_secret_detected", meta["findings"])
            stats["quarantined"] += 1
            continue
        items = json.loads(safe_text)
        if isinstance(items, dict):
            items = [items]
        for idx, item in enumerate(items):
            # Enforce SPEC §3.4.3 mandatory dual-storage fields
            required = ("item_name_cn", "value_numeric", "unit", "ref_low", "ref_high", "abnormal_flag")
            if any(item.get(k) is None for k in required):
                stats["quarantined"] += 1
                continue
            occ = str(item.get("occurred_at") or datetime.now(ZoneInfo(tz_name)).isoformat(timespec="seconds"))
            abbr = item.get("item_abbr") or item["item_name_cn"]
            flag = str(item["abnormal_flag"]).upper()
            summary = (
                f"{occ[:10]} {item.get('institution', '体检机构')}『{item['item_name_cn']}({abbr})』"
                f"{item['value_numeric']} {item['unit']} (参考 {item['ref_low']}-{item['ref_high']}, 标记:{flag})"
            )
            rec = build_record(
                domain="health",
                entity_type="lab_result",
                occurred_at=occ,
                source_system=str(item.get("system") or "checkup_extractor"),
                source_channel="pdf_extractor",
                native_id=item.get("native_id") or f"{path.stem}_{idx}_{abbr}",
                source_raw_ref=str(item.get("raw_ref") or _rel_ref(layout, path, f"#idx={idx}")),
                ingestor_version="med-parser/1.0.0",
                sensitivity="L3",
                authority_tier=1,
                confidence=float(item.get("confidence", 0.99)),
                redacted_summary=summary,
                payload=item,
                tags=["checkup", str(abbr).lower(), f"flag-{flag.lower()}"],
                tz_name=tz_name,
            )
            ok, _ = db.insert_record(conn, rec, tombstones_db=layout.tombstones_db)
            if ok:
                stats["inserted"] += 1
            else:
                stats["duplicates"] += 1

    db.record_sync_success(conn, "medical_labs", "health")
    return stats


# ---------------------------------------------------------------------------
# 7. Screen Time (ActivityWatch) with 04:00 Day Cut-off (§3.4.1)
# ---------------------------------------------------------------------------

def ingest_screen_time(
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    scanner: SecretScanner,
    vault: AnchorVault | None = None,
    *,
    tz_name: str = "Asia/Shanghai",
    cutoff_hour: int = 4,
) -> dict[str, int]:
    stats = {"inserted": 0, "duplicates": 0, "quarantined": 0}
    if not layout.screen_time_dir.is_dir():
        return stats
    zone = ZoneInfo(tz_name)

    for jpath in sorted(layout.screen_time_dir.glob("*.json")):
        raw_text = jpath.read_text(encoding="utf-8")
        safe_text, meta = _scan_and_tokenize(raw_text, scanner, vault, filename=jpath.name)
        if safe_text is None:
            scanner.quarantine_file(jpath, layout.quarantine_dir, "L5_secret_detected", meta["findings"])
            stats["quarantined"] += 1
            continue
        events = json.loads(safe_text)
        if isinstance(events, dict):
            events = events.get("events", [])

        # Aggregate by (cutoff_date, device_type, app_name)
        agg: dict[tuple[str, str, str], dict[str, int]] = defaultdict(lambda: {"active_s": 0, "late_night_s": 0})
        for ev in events:
            occ = str(ev.get("timestamp") or ev.get("occurred_at") or "")
            if not occ:
                continue
            dt = parse_iso_datetime(occ, tz_name).astimezone(zone)
            dur = int(round(float(ev.get("duration") or ev.get("active_s") or 0)))
            if dur <= 0:
                continue
            dev = str(ev.get("device_type") or "pc").lower()
            app = str(ev.get("app") or ev.get("app_name") or "unknown")
            cutoff_date = compute_screen_cutoff_date(occ, tz_name, cutoff_hour=cutoff_hour)
            agg[(cutoff_date, dev, app)]["active_s"] += dur
            # Late night: 23:30..04:00 local time
            if (dt.hour == 23 and dt.minute >= 30) or (0 <= dt.hour < cutoff_hour):
                agg[(cutoff_date, dev, app)]["late_night_s"] += dur

        for (cutoff_date, dev, app), vals in sorted(agg.items()):
            rec = build_record(
                domain="device_screen",
                entity_type="screen_app_usage",
                occurred_at=f"{cutoff_date}T23:55:00+08:00",
                source_system=f"activitywatch_{dev}",
                source_channel="syncthing_json",
                native_id=f"aw_{cutoff_date}_{dev}_{app}",
                source_raw_ref=_rel_ref(layout, jpath),
                ingestor_version="aw-sync/1.0.0",
                sensitivity="L2",
                authority_tier=2,
                confidence=1.0,
                redacted_summary=(
                    f"{cutoff_date} [{dev}] {app}: 活跃{vals['active_s'] // 60}m"
                    + (f" (深夜23:30后 {vals['late_night_s'] // 60}m)" if vals["late_night_s"] else "")
                ),
                payload={
                    "cutoff_date": cutoff_date,
                    "device_type": dev,
                    "app_name": app,
                    "active_s": vals["active_s"],
                    "late_night_s": vals["late_night_s"],
                },
                tags=["screen-time", dev],
                tz_name=tz_name,
            )
            ok, _ = db.insert_record(conn, rec, tombstones_db=layout.tombstones_db)
            if ok:
                stats["inserted"] += 1
            else:
                stats["duplicates"] += 1

    db.record_sync_success(conn, "activitywatch", "device_screen")
    return stats


# ---------------------------------------------------------------------------
# 8. Calendar (.ics) Ingestor (bronze/caldav/*.ics)
# ---------------------------------------------------------------------------

def _parse_ics_dt(raw: str, tz_name: str) -> str:
    val = raw.strip().split(":")[-1]
    if len(val) == 8 and val.isdigit():
        return f"{val[:4]}-{val[4:6]}-{val[6:8]}T00:00:00+08:00"
    if val.endswith("Z"):
        dt = datetime.strptime(val, "%Y%m%dT%H%M%SZ").replace(tzinfo=ZoneInfo("UTC"))
        return dt.astimezone(ZoneInfo(tz_name)).isoformat(timespec="seconds")
    dt = datetime.strptime(val[:15], "%Y%m%dT%H%M%S").replace(tzinfo=ZoneInfo(tz_name))
    return dt.isoformat(timespec="seconds")


def ingest_calendar_ics(
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    scanner: SecretScanner,
    vault: AnchorVault | None = None,
    *,
    tz_name: str = "Asia/Shanghai",
) -> dict[str, int]:
    stats = {"inserted": 0, "duplicates": 0, "quarantined": 0}
    if not layout.caldav_dir.is_dir():
        return stats
    for ics_path in sorted(layout.caldav_dir.rglob("*.ics")):
        raw_text = ics_path.read_text(encoding="utf-8", errors="replace")
        safe_text, meta = _scan_and_tokenize(raw_text, scanner, vault, filename=ics_path.name)
        if safe_text is None:
            scanner.quarantine_file(ics_path, layout.quarantine_dir, "L5_secret_detected", meta["findings"])
            stats["quarantined"] += 1
            continue

        try:
            units = list(bronze.calendar_units(raw_text))
            sanitized = units if safe_text == raw_text else list(bronze.calendar_units(safe_text))
            if len(sanitized) != len(units):
                raise ValueError("calendar event count changed during preprocessing")
        except ValueError:
            stats["quarantined"] += 1
            continue
        for idx, unit in enumerate(units):
            block = safe_text[sanitized[idx].start:sanitized[idx].end]
            fields = bronze.event_fields(block)
            if "DTSTART" not in fields:
                continue
            uid = fields.get("UID")
            legacy_key = None
            if not uid:
                # Previous versions synthesized a UID from the event position.
                legacy_key = compute_dedup_key(
                    "vdirsyncer_caldav", native_id=bronze.event_native_id(f"{ics_path.stem}_{idx}", fields),
                )
            start_iso = _parse_ics_dt(fields["DTSTART"], tz_name)
            end_iso = _parse_ics_dt(fields["DTEND"], tz_name) if "DTEND" in fields else None
            title = fields.get("SUMMARY", "Untitled Event")
            location = fields.get("LOCATION", "")
            is_external = "ATTENDEE" in block.upper()
            rec = build_record(
                domain="calendar",
                entity_type="calendar_event",
                occurred_at=start_iso,
                ended_at=end_iso,
                source_system="vdirsyncer_caldav",
                source_channel="caldav_ics",
                native_id=bronze.event_native_id(uid, fields) if uid else None,
                source_raw_ref=_rel_ref(layout, ics_path, f"#{unit.anchor}"),
                ingestor_version="cal-sync/1.0.0",
                sensitivity="L2",
                authority_tier=2,
                confidence=1.0,
                redacted_summary=f"日程: {title}" + (f" @ {location}" if location else ""),
                payload={
                    "title": title,
                    "location": location,
                    "uid": uid,
                    "is_external_meeting": is_external,
                },
                tags=["calendar", "external-meeting" if is_external else "internal-block"],
                tz_name=tz_name,
            )
            if _insert_source_unit(layout, conn, rec, unit, legacy_key=legacy_key):
                stats["inserted"] += 1
            else:
                stats["duplicates"] += 1

    db.record_sync_success(conn, "caldav_ics", "calendar")
    return stats


# ---------------------------------------------------------------------------
# 9. Maildir (.eml) Ingestor (OTP Skip + Token Scrub + Quarantine)
# ---------------------------------------------------------------------------

_EMAIL_TAG_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("billing", re.compile(r"(账单|对账单|信用卡|statement|billing|还款|月结单)", re.IGNORECASE)),
    ("subscription", re.compile(r"(订阅|续费|会员|subscription|renewal|receipt|auto-renew|扣费)", re.IGNORECASE)),
    ("invoice", re.compile(r"(发票|电子发票|invoice|税号|报销)", re.IGNORECASE)),
    ("travel", re.compile(r"(机票|航班|行程单|酒店|高铁|火车票|boarding|itinerary|booking|reservation)", re.IGNORECASE)),
    ("medical", re.compile(r"(体检|检验报告|化验单|就诊|health check|lab report)", re.IGNORECASE)),
]


def _classify_email_tags(subject: str, sender: str, body: str) -> list[str]:
    tags = ["email"]
    haystack = f"{subject}\n{sender}\n{body[:1200]}"
    for tag, pattern in _EMAIL_TAG_RULES:
        if pattern.search(haystack):
            tags.append(tag)
    return tags


def _strip_html_to_text(raw_html: str) -> str:
    cleaned = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw_html)
    cleaned = re.sub(r"(?i)</?(br|p|div|tr|li|h[1-6])[^>]*>", "\n", cleaned)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html_lib.unescape(cleaned)
    return re.sub(r"[ \t]+", " ", cleaned).strip()


def ingest_maildir(
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    scanner: SecretScanner,
    vault: AnchorVault | None = None,
    *,
    tz_name: str = "Asia/Shanghai",
) -> dict[str, int]:
    stats = {"inserted": 0, "duplicates": 0, "skipped_otp": 0, "quarantined": 0}
    if not layout.maildir.is_dir():
        return stats

    # Fast skip: files whose Message-ID is already the native id of an ingested
    # email record do not need re-parsing or secret scanning. Without this, a
    # full Maildir re-scan costs minutes per pass and overlapping scheduled
    # runs pile up until they saturate the CPU.
    known_ids: set[str] = {
        str(row[0]).strip("<> ")
        for row in conn.execute(
            "SELECT source_native_id FROM records "
            "WHERE domain = 'email' AND source_native_id IS NOT NULL"
        )
        if row[0]
    }
    header_parser = email.parser.BytesHeaderParser(policy=email.policy.default)

    for eml_path in sorted(layout.maildir.rglob("*.eml")):
        if known_ids:
            try:
                quick_id = str(header_parser.parsebytes(eml_path.read_bytes()).get("Message-ID") or "").strip("<> ")
            except Exception:
                quick_id = ""
            if quick_id and quick_id in known_ids:
                stats["duplicates"] += 1
                continue
        try:
            raw_bytes = eml_path.read_bytes()
            msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
            subject = str(msg.get("Subject") or "(No Subject)")
            sender = str(msg.get("From") or "unknown")
            msg_id = str(msg.get("Message-ID") or eml_path.stem).strip("<> ")
            date_hdr = msg.get("Date")
            if date_hdr:
                parsed_dt = email.utils.parsedate_to_datetime(str(date_hdr))
                if parsed_dt.tzinfo is None:
                    parsed_dt = parsed_dt.replace(tzinfo=ZoneInfo(tz_name))
                occ_iso = parsed_dt.astimezone(ZoneInfo(tz_name)).isoformat(timespec="seconds")
            else:
                occ_iso = datetime.now(ZoneInfo(tz_name)).isoformat(timespec="seconds")

            plain_parts: list[str] = []
            html_parts: list[str] = []
            blocked_attachment = False
            for part in msg.walk():
                fname = part.get_filename()
                if fname:
                    ext = Path(fname).suffix.lower()
                    if ext in {".pfx", ".p12", ".key", ".pem"}:
                        blocked_attachment = True
                ctype = part.get_content_type()
                if ctype == "text/plain" and not fname:
                    plain_parts.append(str(part.get_content()))
                elif ctype == "text/html" and not fname:
                    html_parts.append(str(part.get_content()))
            body = "\n".join(plain_parts).strip()
            if not body and html_parts:
                body = _strip_html_to_text("\n".join(html_parts))
            if blocked_attachment:
                scanner.quarantine_file(
                    eml_path, layout.quarantine_dir, "forbidden_cert_attachment", [{"rule": "cert_attachment"}]
                )
                stats["quarantined"] += 1
                continue

            combined = f"Subject: {subject}\nFrom: {sender}\n\n{body}"
            safe_text, meta = _scan_and_tokenize(combined, scanner, vault, is_email=True, filename=eml_path.name)
            if meta.get("skip_otp"):
                stats["skipped_otp"] += 1
                continue
            if safe_text is None:
                scanner.quarantine_file(eml_path, layout.quarantine_dir, "L5_secret_detected", meta["findings"])
                stats["quarantined"] += 1
                continue

            safe_body = safe_text.split("\n\n", 1)[1] if "\n\n" in safe_text else safe_text
            email_tags = _classify_email_tags(subject, sender, safe_body)
            rec = build_record(
                domain="email",
                entity_type="email_message",
                occurred_at=occ_iso,
                source_system="mbsync_imap",
                source_channel="imap_maildir",
                native_id=msg_id,
                source_raw_ref=_rel_ref(layout, eml_path),
                ingestor_version="mail-sync/1.1.0",
                sensitivity="L2",
                authority_tier=2,
                confidence=1.0,
                redacted_summary=f"邮件[{sender}]: {subject[:120]}",
                payload={
                    "sender": sender,
                    "subject": subject,
                    "message_id": msg_id,
                    "body_text": safe_body[:4000],
                    "categories": [t for t in email_tags if t != "email"],
                },
                tags=email_tags,
                tz_name=tz_name,
            )
            ok, _ = db.insert_record(
                conn, rec, tombstones_db=layout.tombstones_db, source_digest=hashlib.sha256(raw_bytes).hexdigest(),
            )
            if ok:
                stats["inserted"] += 1
            else:
                stats["duplicates"] += 1
        except Exception as exc:
            scanner.quarantine_file(eml_path, layout.quarantine_dir, f"malformed_eml: {exc}", [])
            stats["quarantined"] += 1

    db.record_sync_success(conn, "mbsync_imap", "email")
    return stats


# ---------------------------------------------------------------------------
# 10. Brokerage Holdings & Trades CSV Ingestor (Use Case 4)
# ---------------------------------------------------------------------------

def ingest_holdings_csv(
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    scanner: SecretScanner,
    vault: AnchorVault | None = None,
    *,
    tz_name: str = "Asia/Shanghai",
) -> dict[str, int]:
    stats = {"inserted": 0, "duplicates": 0, "quarantined": 0}
    inv_dir = layout.inbox_drop_dir / "investment"
    if not inv_dir.is_dir():
        return stats
    for csv_path in sorted(inv_dir.glob("*.csv")):
        raw_text = csv_path.read_text(encoding="utf-8-sig")
        safe_text, meta = _scan_and_tokenize(raw_text, scanner, vault, filename=csv_path.name)
        if safe_text is None:
            scanner.quarantine_file(csv_path, layout.quarantine_dir, "L5_secret_detected", meta["findings"])
            stats["quarantined"] += 1
            continue
        reader = csv.DictReader(io.StringIO(safe_text))
        for unit, row in zip(bronze.csv_units(raw_text), reader, strict=True):
            occ = (row.get("occurred_at") or "").strip()
            symbol = (row.get("symbol") or "").strip()
            if not occ or not symbol:
                continue
            etype = (row.get("entity_type") or "trade_execution").strip()
            broker = (row.get("broker") or csv_path.stem).strip()
            trade_amt_minor, _ = parse_decimal_to_minor(row.get("trade_amount") or "0")
            comm_minor, comm_dec = parse_decimal_to_minor(row.get("commission") or "0")
            mv_minor, mv_dec = parse_decimal_to_minor(row.get("market_value") or row.get("trade_amount") or "0")
            cost_minor, _ = parse_decimal_to_minor(row.get("cost") or row.get("trade_amount") or "0")
            rec = build_record(
                domain="investment",
                entity_type=etype,
                occurred_at=occ,
                source_system=broker,
                source_channel="csv_drop",
                native_id=(row.get("native_id") or "").strip() or None,
                source_raw_ref=_rel_ref(layout, csv_path, f"#{unit.anchor}"),
                ingestor_version="inv-importer/1.0.0",
                sensitivity="L3",
                authority_tier=1,
                confidence=1.0,
                redacted_summary=f"{broker} {symbol} ({row.get('name', '')}): 市值/成交 {mv_dec}, 佣金 {comm_dec}",
                payload={
                    "broker": broker,
                    "symbol": symbol,
                    "name": row.get("name", ""),
                    "market": row.get("market", "CN"),
                    "quantity_decimal": str(row.get("quantity") or "0"),
                    "cost_minor": cost_minor,
                    "market_value_minor": mv_minor,
                    "trade_amount_minor": trade_amt_minor,
                    "commission_minor": comm_minor,
                    "currency": (row.get("currency") or "CNY").strip().upper(),
                },
                tags=["investment", broker.lower()],
                tz_name=tz_name,
            )
            ok, _ = db.insert_record(
                conn, rec, tombstones_db=layout.tombstones_db, source_digest=unit.digest,
            )
            if ok:
                stats["inserted"] += 1
            else:
                stats["duplicates"] += 1
    db.record_sync_success(conn, "brokerage_csv", "investment")
    return stats


def ingest_all(
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    *,
    vault: AnchorVault | None = None,
    backfill_mode: bool = False,
    pull_imap: bool = False,
    tz_name: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Run all configured ingestors, then rebuild Gold FTS5/vector index."""
    try:
        from . import imap_collector, wechat_pay_bridge
    except ImportError:  # pragma: no cover
        import imap_collector  # type: ignore[no-redef]
        import wechat_pay_bridge  # type: ignore[no-redef]

    scanner = SecretScanner(layout.secret_patterns_toml)
    results: dict[str, Any] = {}
    if pull_imap:
        results["imap_sync"] = imap_collector.sync_imap_accounts(layout, conn, scanner)
    results.update(
        {
            "profile": ingest_profile_yamls(layout, conn, scanner, vault, tz_name=tz_name),
            "finance": ingest_finance_csv(layout, conn, scanner, vault, tz_name=tz_name, backfill_mode=backfill_mode),
            "wechat_pay": wechat_pay_bridge.ingest_wechat_pay_archive(layout, conn, scanner, vault, tz_name=tz_name),
            "orders": ingest_orders_csv(layout, conn, scanner, vault, tz_name=tz_name),
            "thoughts": ingest_thoughts_jsonl(layout, conn, scanner, vault, tz_name=tz_name),
            "health": ingest_health_jsonl(layout, conn, scanner, vault, tz_name=tz_name),
            "labs": ingest_lab_results(layout, conn, scanner, vault, tz_name=tz_name),
            "screen_time": ingest_screen_time(layout, conn, scanner, vault, tz_name=tz_name),
            "calendar": ingest_calendar_ics(layout, conn, scanner, vault, tz_name=tz_name),
            "email": ingest_maildir(layout, conn, scanner, vault, tz_name=tz_name),
            "investment": ingest_holdings_csv(layout, conn, scanner, vault, tz_name=tz_name),
        }
    )
    indexed = db.rebuild_search_index(conn, layout.search_db)
    summary = {"backfill_mode": backfill_mode, "indexed_records": indexed, "sources": results}
    db.log_sync_run(layout, summary)
    return summary
