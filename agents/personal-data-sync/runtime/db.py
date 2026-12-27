"""Medallion storage manager & SQLite core for Personal Data Full Sync (SPEC v0.11 §4.2, §4.4, §5.1.2).

State root resolution order:
1. explicit ``pds_root`` argument / ``--pds-root`` CLI flag;
2. ``PAP_PDS_ROOT`` environment variable;
3. ``${PAP_DATA_DIR}/personal-data-sync``;
4. ``<repo>/var/personal-data-sync``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
from collections import Counter
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from .schema import (
        arbitrate_conflict,
        parse_iso_datetime,
        to_utc_ms,
        validate_record,
    )
    from .security import DEFAULT_EGRESS_POLICY_YAML, DEFAULT_SECRET_PATTERNS_TOML
except ImportError:  # pragma: no cover
    from schema import (  # type: ignore[no-redef]
        arbitrate_conflict,
        parse_iso_datetime,
        to_utc_ms,
        validate_record,
    )
    from security import (  # type: ignore[no-redef]
        DEFAULT_EGRESS_POLICY_YAML,
        DEFAULT_SECRET_PATTERNS_TOML,
    )

AGENT_NAME = "personal-data-sync"
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"

DEFAULT_SOURCES_YAML = """# PDS data source toggles, paths, and SLA thresholds (SPEC v0.11 §4.1)
version: 1
timezone: Asia/Shanghai
sources:
  profile: {enabled: true, sla_hours: 2160}
  finance: {enabled: true, sla_hours: 840}
  orders: {enabled: true, sla_hours: 336}
  thoughts: {enabled: true, sla_hours: 168}
  health: {enabled: true, sla_hours: 36}
  labs: {enabled: true, sla_hours: 8760}
  screen_time: {enabled: true, sla_hours: 36}
  calendar: {enabled: true, sla_hours: 24}
  email: {enabled: true, sla_hours: 24}
  investment: {enabled: true, sla_hours: 168}
exclude_paths:
  - "**/nda/**"
  - "**/confidential/**"
"""

DEFAULT_ENTITY_ALIASES_YAML = """# Person and merchant canonical alias table (SPEC v0.11 §3.2.3)
version: 1
merchants:
  "深圳市腾讯计算机系统有限公司": "tencent"
  "财付通-微信会员": "tencent"
  "京东商城": "jd"
  "北京京东世纪信息技术有限公司": "jd"
  "美团点评": "meituan"
  "上海汉涛信息咨询有限公司": "meituan"
persons: {}
"""


def repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def default_pds_root() -> Path:
    env_root = os.environ.get("PAP_PDS_ROOT")
    if env_root:
        return Path(env_root).expanduser()
    data_dir = os.environ.get("PAP_DATA_DIR")
    if data_dir:
        return Path(data_dir).expanduser() / AGENT_NAME
    return repo_root() / "var" / AGENT_NAME


class PDSLayout:
    """Typed path helper for the Medallion directory tree (§4.2)."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root is not None else default_pds_root()
        self.config_dir = self.root / "config"
        self.bronze_dir = self.root / "bronze"
        self.silver_dir = self.root / "silver"
        self.gold_dir = self.root / "gold"
        self.logs_dir = self.root / "logs"

        self.sources_yaml = self.config_dir / "sources.yaml"
        self.aliases_yaml = self.config_dir / "entity_aliases.yaml"
        self.egress_policy_yaml = self.config_dir / "egress_policy.yaml"
        self.secret_patterns_toml = self.config_dir / "secret_patterns.toml"

        self.inbox_drop_dir = self.bronze_dir / "inbox_drop"
        self.quarantine_dir = self.bronze_dir / "quarantine"
        self.maildir = self.bronze_dir / "maildir"
        self.caldav_dir = self.bronze_dir / "caldav"
        self.health_dir = self.bronze_dir / "health"
        self.screen_time_dir = self.bronze_dir / "screen_time"
        self.location_dir = self.bronze_dir / "location"
        self.thoughts_dir = self.bronze_dir / "thoughts"
        self.tombstones_db = self.bronze_dir / ".tombstones.db"

        self.core_db = self.silver_dir / "pds_core.sqlite"
        self.ledger_dir = self.silver_dir / "ledger"
        self.ledger_file = self.ledger_dir / "main.beancount"
        self.profile_dir = self.silver_dir / "profile"
        self.drafts_dir = self.silver_dir / "drafts"
        self.vault_db = self.silver_dir / "vault_anchors.sqlcipher"

        self.snapshot_md = self.gold_dir / "PANORAMA_SNAPSHOT.md"
        self.search_db = self.gold_dir / "pds_search.sqlite"
        self.digests_dir = self.gold_dir / "digests"

        self.sync_runs_log = self.logs_dir / "sync_runs.jsonl"
        self.audit_egress_log = self.logs_dir / "audit_egress.jsonl"


def ensure_layout(pds_root: Path | None = None) -> PDSLayout:
    """Create full Medallion directory tree with strict 0700/0600 permissions (§6.5)."""
    layout = PDSLayout(pds_root)
    dirs = [
        layout.root,
        layout.config_dir,
        layout.bronze_dir,
        layout.inbox_drop_dir / "finance",
        layout.inbox_drop_dir / "orders",
        layout.inbox_drop_dir / "medical",
        layout.inbox_drop_dir / "docs",
        layout.quarantine_dir,
        layout.maildir,
        layout.caldav_dir,
        layout.health_dir,
        layout.screen_time_dir,
        layout.location_dir,
        layout.thoughts_dir,
        layout.silver_dir,
        layout.ledger_dir,
        layout.profile_dir,
        layout.drafts_dir,
        layout.gold_dir,
        layout.digests_dir,
        layout.logs_dir,
    ]
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(layout.root, 0o700)
    except OSError:
        pass

    defaults = {
        layout.sources_yaml: DEFAULT_SOURCES_YAML,
        layout.aliases_yaml: DEFAULT_ENTITY_ALIASES_YAML,
        layout.egress_policy_yaml: DEFAULT_EGRESS_POLICY_YAML.lstrip(),
        layout.secret_patterns_toml: DEFAULT_SECRET_PATTERNS_TOML.lstrip(),
        layout.ledger_file: "; Personal Data Full Sync — Beancount main ledger\noption \"operating_currency\" \"CNY\"\n",
    }
    for path, content in defaults.items():
        if not path.exists():
            path.write_text(content, encoding="utf-8")
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    return layout


def connect_core(db_path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    if read_only:
        uri = f"file:{db_path.resolve()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return conn
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass
    return conn


def apply_migrations(conn: sqlite3.Connection) -> list[str]:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version     TEXT PRIMARY KEY,
            applied_at  TEXT NOT NULL
        )
        """
    )
    applied = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
    newly_applied: list[str] = []
    for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        version = sql_file.stem
        if version in applied:
            continue
        sql_text = sql_file.read_text(encoding="utf-8")
        # Strip PRAGMA lines so executescript/transaction stays clean
        cleaned = "\n".join(
            line for line in sql_text.splitlines() if not line.strip().upper().startswith("PRAGMA ")
        )
        conn.executescript(cleaned)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
            (version, datetime.now(timezone.utc).isoformat(timespec="seconds")),
        )
        conn.commit()
        newly_applied.append(version)
    return newly_applied


def init_tombstones_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tombstones (
            dedup_key   TEXT PRIMARY KEY,
            purged_at   TEXT NOT NULL,
            reason      TEXT
        )
        """
    )
    conn.commit()
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass
    return conn


def is_tombstoned_dedup_key(
    tombstones_db: Path, dedup_key: str, *, legacy_key: str | None = None,
) -> bool:
    if not tombstones_db.is_file():
        return False
    conn = init_tombstones_db(tombstones_db)
    try:
        row = conn.execute(
            "SELECT 1 FROM tombstones WHERE dedup_key IN (?, ?)", (dedup_key, legacy_key)
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def add_tombstone_dedup_key(tombstones_db: Path, dedup_key: str, reason: str = "user_forget") -> None:
    conn = init_tombstones_db(tombstones_db)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO tombstones (dedup_key, purged_at, reason) VALUES (?, ?, ?)",
            (dedup_key, datetime.now(timezone.utc).isoformat(timespec="seconds"), reason),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Search Index (Gold: SQLite FTS5 + Lightweight Offline Cosine Vector Index)
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]", re.IGNORECASE)


def _tokenize_for_vec(text: str) -> list[str]:
    """Tokenize mixed English/Chinese text into unigrams + CJK bigrams for semantic matching."""
    raw = _TOKEN_RE.findall((text or "").lower())
    out = list(raw)
    for i in range(len(raw) - 1):
        if len(raw[i]) == 1 and len(raw[i + 1]) == 1 and raw[i] >= "\u4e00" and raw[i + 1] >= "\u4e00":
            out.append(raw[i] + raw[i + 1])
    return out


def compute_hashed_embedding(text: str, dims: int = 128) -> list[float]:
    """Deterministic L2-normalized feature-hashing vector (128-dim, offline, zero deps)."""
    vec = [0.0] * dims
    counts = Counter(_tokenize_for_vec(text))
    for tok, cnt in counts.items():
        h = int(hashlib.md5(tok.encode("utf-8")).hexdigest()[:8], 16)
        idx = h % dims
        sign = 1.0 if ((h >> 8) & 1) == 0 else -1.0
        vec[idx] += sign * (1.0 + math.log1p(cnt))
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [round(v / norm, 6) for v in vec]
    return vec


def cosine_similarity(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def connect_search(db_path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    if read_only:
        uri = f"file:{db_path.resolve()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        return conn
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5(
            record_id UNINDEXED,
            domain UNINDEXED,
            logical_date UNINDEXED,
            sensitivity UNINDEXED,
            raw_ref UNINDEXED,
            content,
            tokenize = 'unicode61'
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS records_vec (
            record_id       TEXT PRIMARY KEY,
            domain          TEXT NOT NULL,
            logical_date    TEXT NOT NULL,
            sensitivity     TEXT NOT NULL,
            authority_tier  INTEGER NOT NULL,
            raw_ref         TEXT NOT NULL,
            summary         TEXT NOT NULL,
            vec_json        TEXT NOT NULL
        )
        """
    )
    conn.commit()
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass
    return conn


def rebuild_search_index(core_conn: sqlite3.Connection, search_db_path: Path) -> int:
    """Rebuild gold/pds_search.sqlite from active Silver records."""
    sconn = connect_search(search_db_path)
    try:
        sconn.execute("DELETE FROM records_fts")
        sconn.execute("DELETE FROM records_vec")
        rows = core_conn.execute(
            """
            SELECT record_id, domain, entity_type, logical_date, sensitivity,
                   authority_tier, source_raw_ref, tags_json, redacted_summary, payload_json
            FROM records
            WHERE status = 'active'
            """
        ).fetchall()
        count = 0
        for r in rows:
            # Index redacted_summary + tags + safe text fields from payload
            payload = json.loads(r["payload_json"])
            extra_bits = []
            for key in ("raw_text", "subject", "body_text", "raw_description", "counterparty",
                        "item_name_cn", "service_name", "title", "notes", "summary"):
                val = payload.get(key)
                if isinstance(val, str) and val.strip():
                    extra_bits.append(val.strip())
            tags = " ".join(json.loads(r["tags_json"] or "[]"))
            content = " ".join(
                bit for bit in (r["redacted_summary"], tags, " ".join(extra_bits)) if bit
            )
            # Add spaced CJK characters to help unicode61 FTS5 match Chinese substrings
            cjk_spaced = re.sub(r"([\u4e00-\u9fff])", r" \1 ", content)
            sconn.execute(
                """
                INSERT INTO records_fts (record_id, domain, logical_date, sensitivity, raw_ref, content)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (r["record_id"], r["domain"], r["logical_date"], r["sensitivity"], r["source_raw_ref"], cjk_spaced),
            )
            vec = compute_hashed_embedding(content)
            sconn.execute(
                """
                INSERT INTO records_vec (
                    record_id, domain, logical_date, sensitivity, authority_tier, raw_ref, summary, vec_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r["record_id"],
                    r["domain"],
                    r["logical_date"],
                    r["sensitivity"],
                    int(r["authority_tier"]),
                    r["source_raw_ref"],
                    r["redacted_summary"],
                    json.dumps(vec),
                ),
            )
            count += 1
        sconn.commit()
        return count
    finally:
        sconn.close()


def initialize(pds_root: Path | None = None) -> tuple[PDSLayout, sqlite3.Connection]:
    layout = ensure_layout(pds_root)
    conn = connect_core(layout.core_db)
    apply_migrations(conn)
    init_tombstones_db(layout.tombstones_db).close()
    connect_search(layout.search_db).close()
    return layout, conn


# ---------------------------------------------------------------------------
# Record Insertion (Idempotent + Tombstone Guard + Conflict Arbitration)
# ---------------------------------------------------------------------------

def insert_record(
    conn: sqlite3.Connection,
    record: dict[str, Any],
    *,
    tombstones_db: Path | None = None,
    source_digest: str | None = None,
    legacy_key: str | None = None,
    commit: bool = True,
) -> tuple[bool, str]:
    """Idempotently insert a validated PDSRecord v1 into Silver `records`.

    Returns ``(inserted: bool, action: str)`` where action is one of:
    ``"inserted"``, ``"duplicate_ignored"``, ``"tombstoned_skipped"``.
    """
    validate_record(record)
    ts = record["timestamps"]
    src = record["source"]
    gov = record["governance"]
    dedup_key = gov["dedup_key"]
    if tombstones_db is not None and is_tombstoned_dedup_key(
        tombstones_db, dedup_key, legacy_key=legacy_key
    ):
        return False, "tombstoned_skipped"

    # Without a native ID the fallback dedup key can include a line number
    # or occurrence index. Compaction can change both for an unchanged row.
    if source_digest and not src.get("native_id") and conn.execute(
        """SELECT 1 FROM records r LEFT JOIN bronze_units u USING(record_id)
           WHERE r.source_raw_ref = ? AND r.source_system = ?
             AND (u.digest = ? OR (u.digest IS NULL AND r.dedup_key = ?))""",
        (src["raw_ref"], src["system"], source_digest, legacy_key),
    ).fetchone():
        return False, "duplicate_ignored"
    occ_ms = to_utc_ms(parse_iso_datetime(ts["occurred_at"], ts["timezone"]))

    cur = conn.execute(
        """
        INSERT INTO records (
            record_id, schema_version, domain, entity_type,
            occurred_at, ended_at, occurred_at_utc_ms, logical_date, timezone,
            ingested_at, valid_until,
            source_system, source_channel, source_native_id, source_raw_ref, source_ingestor_version,
            sensitivity, authority_tier, confidence, dedup_key, status,
            supersedes_id, contains_bystander_pii, tags_json, redacted_summary, payload_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(dedup_key) DO NOTHING
        """,
        (
            record["record_id"],
            record["schema_version"],
            record["domain"],
            record["entity_type"],
            ts["occurred_at"],
            ts.get("ended_at"),
            occ_ms,
            ts["logical_date"],
            ts["timezone"],
            ts["ingested_at"],
            ts.get("valid_until"),
            src["system"],
            src["channel"],
            src.get("native_id"),
            src["raw_ref"],
            src.get("ingestor_version"),
            gov["sensitivity"],
            int(gov["authority_tier"]),
            float(gov["confidence"]),
            dedup_key,
            gov["status"],
            gov.get("supersedes_id"),
            1 if gov.get("contains_bystander_pii") else 0,
            json.dumps(record.get("tags", []), ensure_ascii=False),
            record["redacted_summary"],
            json.dumps(record["payload"], ensure_ascii=False),
        ),
    )
    if cur.rowcount and source_digest:
        conn.execute(
            "INSERT INTO bronze_units (record_id, digest) VALUES (?, ?)",
            (record["record_id"], source_digest),
        )
    if commit:
        conn.commit()
    if cur.rowcount == 0:
        return False, "duplicate_ignored"
    return True, "inserted"


def upsert_projection(
    conn: sqlite3.Connection, record: dict[str, Any], *, tombstones_db: Path,
    source_digest: str | None = None, legacy_key: str | None = None,
) -> str:
    """Refresh a rebuildable fact in place, preserving citations and user withdrawals."""
    if record["entity_type"] not in {"daily_health_summary", "calendar_event"}:
        raise ValueError("only rebuildable projections can be updated in place")
    validate_record(record)
    source = record["source"]
    gov = record["governance"]
    ts = record["timestamps"]
    with nullcontext() if conn.in_transaction else conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        old = conn.execute(
            "SELECT r.*,u.digest FROM records r LEFT JOIN bronze_units u USING(record_id) WHERE dedup_key=?",
            (gov["dedup_key"],),
        ).fetchone()
        if old is None:
            inserted, _ = insert_record(conn, record, tombstones_db=tombstones_db, commit=False,
                                        source_digest=source_digest, legacy_key=legacy_key)
            return "inserted" if inserted else "duplicates"
        if (old["entity_type"] != record["entity_type"] or old["source_system"] != source["system"]
                or old["status"] not in {"active", "superseded"}):
            return "duplicates"
        fields = {
            "occurred_at": ts["occurred_at"], "ended_at": ts.get("ended_at"),
            "occurred_at_utc_ms": to_utc_ms(parse_iso_datetime(ts["occurred_at"], ts["timezone"])),
            "logical_date": ts["logical_date"], "timezone": ts["timezone"],
            "source_raw_ref": source["raw_ref"], "source_ingestor_version": source["ingestor_version"],
            "redacted_summary": record["redacted_summary"], "status": gov["status"],
            "tags_json": json.dumps(record["tags"], ensure_ascii=False),
            "payload_json": json.dumps(record["payload"], ensure_ascii=False),
        }
        if old["digest"] == source_digest and all(old[key] == value for key, value in fields.items()):
            return "duplicates"
        assignments = ", ".join(f"{key}=:{key}" for key in fields)
        conn.execute(
            f"UPDATE records SET {assignments}, ingested_at=:ingested_at WHERE record_id=:record_id",
            {**fields, "ingested_at": ts["ingested_at"], "record_id": old["record_id"]},
        )
        if source_digest:
            conn.execute(
                "INSERT INTO bronze_units(record_id,digest) VALUES (?,?) "
                "ON CONFLICT(record_id) DO UPDATE SET digest=excluded.digest", (old["record_id"], source_digest),
            )
        return "updated"


def upsert_with_arbitration(
    conn: sqlite3.Connection,
    existing_record_id: str,
    incoming: dict[str, Any],
    *,
    is_state_evolution: bool = False,
    tombstones_db: Path | None = None,
) -> str:
    """Apply 5-tier conflict arbitration against an existing record (§3.3)."""
    row = conn.execute("SELECT * FROM records WHERE record_id = ?", (existing_record_id,)).fetchone()
    if row is None:
        _, action = insert_record(conn, incoming, tombstones_db=tombstones_db)
        return action
    existing = row_to_record(row)
    decision = arbitrate_conflict(existing, incoming, is_state_evolution=is_state_evolution)
    if decision == "keep_existing":
        return "kept_existing"
    if decision == "append_evolution":
        inserted, _ = insert_record(conn, incoming, tombstones_db=tombstones_db)
        return "appended_evolution" if inserted else "duplicate_ignored"
    if decision == "supersede_existing":
        incoming["governance"]["supersedes_id"] = existing_record_id
        inserted, _ = insert_record(conn, incoming, tombstones_db=tombstones_db, commit=False)
        if inserted:
            conn.execute(
                "UPDATE records SET status = 'superseded' WHERE record_id = ?",
                (existing_record_id,),
            )
            conn.commit()
            return "superseded_existing"
        return "duplicate_ignored"
    # needs_review: keep both active/needs_review and flag for weekly review
    incoming["governance"]["status"] = "needs_review"
    inserted, _ = insert_record(conn, incoming, tombstones_db=tombstones_db, commit=False)
    conn.execute(
        "UPDATE records SET status = 'needs_review' WHERE record_id = ?",
        (existing_record_id,),
    )
    conn.commit()
    return "flagged_needs_review" if inserted else "duplicate_ignored"


def row_to_record(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "record_id": row["record_id"],
        "schema_version": row["schema_version"],
        "domain": row["domain"],
        "entity_type": row["entity_type"],
        "timestamps": {
            "occurred_at": row["occurred_at"],
            "ended_at": row["ended_at"],
            "logical_date": row["logical_date"],
            "timezone": row["timezone"],
            "ingested_at": row["ingested_at"],
            "valid_until": row["valid_until"],
        },
        "source": {
            "system": row["source_system"],
            "channel": row["source_channel"],
            "native_id": row["source_native_id"],
            "raw_ref": row["source_raw_ref"],
            "ingestor_version": row["source_ingestor_version"],
        },
        "governance": {
            "sensitivity": row["sensitivity"],
            "authority_tier": int(row["authority_tier"]),
            "confidence": float(row["confidence"]),
            "dedup_key": row["dedup_key"],
            "status": row["status"],
            "supersedes_id": row["supersedes_id"],
            "contains_bystander_pii": bool(row["contains_bystander_pii"]),
        },
        "tags": json.loads(row["tags_json"] or "[]"),
        "redacted_summary": row["redacted_summary"],
        "payload": json.loads(row["payload_json"] or "{}"),
    }


# ---------------------------------------------------------------------------
# Sync Cursors & Exponential Backoff (§4.4.2)
# ---------------------------------------------------------------------------

BACKOFF_SCHEDULE_MINUTES = (1, 5, 15, 60)


def get_sync_cursor(conn: sqlite3.Connection, source_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT * FROM v_sync_progress
        WHERE source_id = ?
        """,
        (source_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def is_in_backoff(cursor_row: dict[str, Any] | None) -> bool:
    if not cursor_row or not cursor_row.get("backoff_until"):
        return False
    try:
        until = datetime.fromisoformat(str(cursor_row["backoff_until"]))
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) < until
    except ValueError:
        return False


def record_sync_success(
    conn: sqlite3.Connection,
    source_id: str,
    domain: str,
    cursor_value: str | None = None,
    *,
    advanced: bool = True,
) -> None:
    """Separate a healthy scan from the arrival of new or changed data."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.execute(
        """
        INSERT INTO sync_cursors (
            source_id, domain, cursor_value, last_success_at, last_attempt_at,
            consecutive_failures, backoff_until, last_error
        ) VALUES (?, ?, ?, ?, ?, 0, NULL, NULL)
        ON CONFLICT(source_id) DO UPDATE SET
            domain = excluded.domain,
            cursor_value = COALESCE(excluded.cursor_value, sync_cursors.cursor_value),
            last_success_at = excluded.last_success_at,
            last_attempt_at = excluded.last_attempt_at,
            consecutive_failures = 0,
            backoff_until = NULL,
            last_error = NULL
        """,
        (source_id, domain, cursor_value, now, now),
    )
    conn.execute(
        """INSERT INTO source_progress(source_id,first_scan_at,last_data_at) VALUES (?,?,?)
           ON CONFLICT(source_id) DO UPDATE SET
             last_data_at=COALESCE(excluded.last_data_at,source_progress.last_data_at)""",
        (source_id, now, now if advanced else None),
    )
    conn.commit()


def record_sync_failure(
    conn: sqlite3.Connection,
    source_id: str,
    domain: str,
    error_msg: str,
) -> dict[str, Any]:
    now_dt = datetime.now(timezone.utc)
    row = conn.execute(
        "SELECT consecutive_failures FROM sync_cursors WHERE source_id = ?",
        (source_id,),
    ).fetchone()
    failures = (int(row["consecutive_failures"]) if row else 0) + 1
    minutes = BACKOFF_SCHEDULE_MINUTES[min(failures - 1, len(BACKOFF_SCHEDULE_MINUTES) - 1)]
    backoff_until = (now_dt + timedelta(minutes=minutes)).isoformat(timespec="seconds")
    now_iso = now_dt.isoformat(timespec="seconds")
    conn.execute(
        """
        INSERT INTO sync_cursors (
            source_id, domain, last_attempt_at, consecutive_failures, backoff_until, last_error
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_id) DO UPDATE SET
            last_attempt_at = excluded.last_attempt_at,
            consecutive_failures = excluded.consecutive_failures,
            backoff_until = excluded.backoff_until,
            last_error = excluded.last_error
        """,
        (source_id, domain, now_iso, failures, backoff_until, error_msg[:500]),
    )
    conn.commit()
    return {
        "source_id": source_id,
        "consecutive_failures": failures,
        "backoff_minutes": minutes,
        "backoff_until": backoff_until,
        "alert_required": failures >= 5,
    }


def log_sync_run(layout: PDSLayout, summary: dict[str, Any]) -> None:
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **summary,
    }
    with layout.sync_runs_log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
