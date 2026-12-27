"""SQLite connector, versioned migrations, and ledger helpers.

Runtime state lives under ``var/investment-specialist/`` (git-ignored). The
database path resolution order is:

1. explicit ``path`` argument / ``--db`` CLI flag;
2. ``${PAP_DATA_DIR}/investment-specialist/ledger.sqlite``;
3. ``<repo>/var/investment-specialist/ledger.sqlite``.

Migrations are plain SQL files under ``runtime/migrations/`` recorded in a
``schema_migrations`` ledger; applying them twice is a no-op. ``PRAGMA`` lines
inside migration scripts are skipped by the migrator (journal mode cannot be
changed inside a transaction) and re-applied deterministically at connect time.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from functools import wraps
from pathlib import Path
from typing import Any, Iterable, Iterator

AGENT_NAME = "investment-specialist"

MARKETS = ("CN", "US", "HK")
CURRENCY_BY_MARKET = {"CN": "CNY", "US": "USD", "HK": "HKD"}
WATCH_TIERS = ("holding", "core", "watch", "candidate")
# Automatic registration must never demote a user-maintained tier.
_TIER_RANK = {"holding": 3, "core": 2, "watch": 1, "candidate": 0}


class LedgerError(ValueError):
    """Raised when a ledger write would violate an invariant."""


def repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def default_state_dir() -> Path:
    data_dir = os.environ.get("PAP_DATA_DIR")
    if data_dir:
        return Path(data_dir) / AGENT_NAME
    return repo_root() / "var" / AGENT_NAME


def default_db_path(state_dir: Path | None = None) -> Path:
    return Path(state_dir or default_state_dir()) / "ledger.sqlite"


def ensure_state_dirs(state_dir: Path) -> Path:
    for child in ("inbox", "pending", "archive", "snapshots"):
        (state_dir / child).mkdir(parents=True, exist_ok=True)
    return state_dir


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def today_str() -> str:
    return date.today().isoformat()


# ---------------------------------------------------------------------------
# Connection & migrations
# ---------------------------------------------------------------------------

_PRAGMA_LINE = re.compile(r"^\s*PRAGMA\b", re.IGNORECASE)


def _strip_pragmas(script: str) -> str:
    return "\n".join(
        line for line in script.splitlines() if not _PRAGMA_LINE.match(line)
    )


def connect(path: Path | str | None = None, *, state_dir: Path | None = None) -> sqlite3.Connection:
    """Open (and migrate) the ledger database with WAL + FK pragmas applied."""
    if str(path) == ":memory:":
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        migrate(conn)
        return conn
    db_path = Path(path) if path is not None else default_db_path(state_dir)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> list[str]:
    """Apply unapplied migrations; safe to call on every connect (idempotent)."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    applied = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
    migrations_dir = Path(__file__).resolve().parent / "migrations"
    completed: list[str] = []
    for sql_path in sorted(migrations_dir.glob("*.sql")):
        if sql_path.stem in applied:
            continue
        script = _strip_pragmas(sql_path.read_text(encoding="utf-8"))
        conn.executescript(script)
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            (sql_path.stem, now_iso()),
        )
        conn.commit()
        completed.append(sql_path.stem)
    return completed


def initialize(state_dir: Path | None = None, db_path: Path | None = None) -> tuple[Path, sqlite3.Connection]:
    """Create the var/ directory skeleton and return (state_dir, connection)."""
    if db_path is not None:
        state_dir = Path(db_path).parent if state_dir is None else state_dir
    state = ensure_state_dirs(Path(state_dir or default_state_dir()))
    conn = connect(db_path if db_path is not None else default_db_path(state))
    return state, conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Serialize the read/modify/write cycle, leaving any outer transaction in charge."""
    if conn.in_transaction:
        yield
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        yield


def _ledger_write(func):
    @wraps(func)
    def write(conn: sqlite3.Connection, *args: Any, **kwargs: Any):
        with transaction(conn):
            return func(conn, *args, **kwargs)
    return write


def _json_dumps(value: Any) -> str:
    return json.dumps(value if value is not None else [], ensure_ascii=False)


def _json_list(raw: Any) -> list:
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    try:
        value = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    return value if isinstance(value, list) else []


# ---------------------------------------------------------------------------
# instruments
# ---------------------------------------------------------------------------

def split_canonical_id(canonical_id: str) -> tuple[str, str]:
    if not isinstance(canonical_id, str) or ":" not in canonical_id:
        raise LedgerError(f"canonical_id must be '<MARKET>:<SYMBOL>', got {canonical_id!r}")
    market, _, symbol = canonical_id.partition(":")
    market = market.upper()
    if market not in MARKETS or not symbol:
        raise LedgerError(f"invalid canonical_id: {canonical_id!r}")
    return market, symbol


@_ledger_write
def upsert_instrument(
    conn: sqlite3.Connection,
    canonical_id: str,
    *,
    name: str | None = None,
    sector: str | None = None,
    benchmark_id: str | None = None,
    currency: str | None = None,
    watch_tier: str | None = None,
    avg_cost: float | None = None,
    shares: float | None = None,
    now: str | None = None,
    authoritative: bool = False,
) -> dict[str, Any]:
    """Only explicit configuration can downgrade the tier or replace user data."""
    market, symbol = split_canonical_id(canonical_id)
    now = now or now_iso()
    existing = conn.execute(
        "SELECT * FROM instruments WHERE canonical_id = ?", (canonical_id,)
    ).fetchone()
    if watch_tier is not None and watch_tier not in WATCH_TIERS:
        raise LedgerError(f"invalid watch_tier: {watch_tier!r}")
    if existing is None:
        conn.execute(
            """INSERT INTO instruments
               (canonical_id, market, symbol, name, sector, benchmark_id, currency,
                watch_tier, avg_cost, shares, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                canonical_id, market, symbol,
                name or symbol, sector, benchmark_id,
                currency or CURRENCY_BY_MARKET[market],
                watch_tier or "candidate",
                avg_cost, shares if shares is not None else 0, now,
            ),
        )
    else:
        tier = watch_tier or str(existing["watch_tier"])
        if not authoritative:
            if _TIER_RANK.get(tier, 0) < _TIER_RANK.get(str(existing["watch_tier"]), 0):
                tier = str(existing["watch_tier"])
            name = name if existing["name"] == symbol else None
            sector = sector if not existing["sector"] else None
            benchmark_id = benchmark_id if not existing["benchmark_id"] else None
            currency = avg_cost = shares = None
        conn.execute(
            """UPDATE instruments SET
                 name = COALESCE(?, name),
                 sector = COALESCE(?, sector),
                 benchmark_id = COALESCE(?, benchmark_id),
                 currency = COALESCE(?, currency),
                 watch_tier = ?,
                 avg_cost = COALESCE(?, avg_cost),
                 shares = COALESCE(?, shares),
                 updated_at = ?
               WHERE canonical_id = ?""",
            (name, sector, benchmark_id, currency, tier, avg_cost, shares, now,
             canonical_id),
        )
    row = conn.execute(
        "SELECT * FROM instruments WHERE canonical_id = ?", (canonical_id,)
    ).fetchone()
    return dict(row)


def get_instrument(conn: sqlite3.Connection, canonical_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM instruments WHERE canonical_id = ?", (canonical_id,)
    ).fetchone()
    return dict(row) if row is not None else None


def list_instruments(
    conn: sqlite3.Connection,
    *,
    market: str | None = None,
    tiers: Iterable[str] | None = None,
    active_only: bool = False,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM instruments"
    clauses, params = [], []
    if active_only:
        clauses.append("""(NOT EXISTS (SELECT 1 FROM watchlist_selection) OR canonical_id IN
                         (SELECT value FROM watchlist_selection, json_each(active_ids)))""")
    if market:
        clauses.append("market = ?")
        params.append(market.upper())
    if tiers:
        tiers = list(tiers)
        clauses.append(f"watch_tier IN ({','.join('?' for _ in tiers)})")
        params.extend(tiers)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY canonical_id"
    return [dict(row) for row in conn.execute(sql, params)]


# ---------------------------------------------------------------------------
# watchlist.yaml / feeds.yaml (local, untracked)
# ---------------------------------------------------------------------------

DEFAULT_PORTFOLIO_RULES: dict[str, Any] = {
    "min_rr_ratio": 2.5,
    "default_atr_stop_mult": 2.0,
    "max_single_position_pct": 20.0,
    "fx_rates_to_cny": {"CNY": 1.0, "USD": 7.2, "HKD": 0.92},
}

DEFAULT_BENCHMARKS: dict[str, str] = {"CN": "CN:000300", "US": "US:SPY", "HK": "HK:HSI"}


def load_watchlist(state_dir: Path) -> dict[str, Any]:
    """Parse the local watchlist; returns defaults when the file is absent."""
    import yaml

    path = Path(state_dir) / "watchlist.yaml"
    result: dict[str, Any] = {
        "portfolio_rules": dict(DEFAULT_PORTFOLIO_RULES),
        "benchmarks": dict(DEFAULT_BENCHMARKS),
        "instruments": [],
    }
    if not path.is_file():
        return result
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(doc, dict):
        raise LedgerError(f"{path}: top level must be a mapping")
    rules = doc.get("portfolio_rules") or {}
    if isinstance(rules, dict):
        result["portfolio_rules"].update(rules)
    benchmarks = doc.get("benchmarks") or {}
    if isinstance(benchmarks, dict):
        result["benchmarks"].update(benchmarks)
    result["has_selection"] = "instruments" in doc
    instruments = doc.get("instruments", [])
    if not isinstance(instruments, list):
        raise LedgerError(f"{path}: instruments must be a list")
    result["instruments"] = instruments
    return result


@_ledger_write
def sync_watchlist(conn: sqlite3.Connection, state_dir: Path, *, now: str | None = None) -> dict[str, Any]:
    """Mirror watchlist.yaml into the instruments table; returns rules+benchmarks."""
    watchlist = load_watchlist(Path(state_dir))
    benchmarks = watchlist["benchmarks"]
    synced = 0
    active, active_markets, seen = set(), set(), set()
    for item in watchlist["instruments"]:
        if not isinstance(item, dict):
            raise LedgerError("watchlist instruments must be mappings")
        canonical_id = item.get("canonical_id")
        if not canonical_id:
            raise LedgerError("watchlist instrument missing canonical_id")
        market, _ = split_canonical_id(canonical_id)
        if canonical_id in seen:
            raise LedgerError(f"duplicate watchlist instrument: {canonical_id}")
        seen.add(canonical_id)
        if type(item.get("enabled", True)) is not bool:
            raise LedgerError("watchlist enabled must be a boolean")
        if not item.get("enabled", True):
            continue
        position = item.get("position") or {}
        if not isinstance(position, dict):
            raise LedgerError("watchlist position must be a mapping")
        active.add(canonical_id)
        active_markets.add(market)
        upsert_instrument(
            conn,
            canonical_id,
            name=item.get("name"),
            sector=item.get("sector"),
            benchmark_id=benchmarks.get(market),
            currency=position.get("currency") or item.get("currency"),
            watch_tier=item.get("watch_tier") or "watch",
            avg_cost=position.get("avg_cost"),
            shares=position.get("shares"),
            now=now, authoritative=True,
        )
        synced += 1
    # Benchmarks must exist as instruments so close-scan can fetch them.
    for market, benchmark_id in benchmarks.items():
        if market in MARKETS and benchmark_id and ":" in str(benchmark_id):
            bm_market, bm_symbol = split_canonical_id(str(benchmark_id))
            if market in active_markets:
                active.add(benchmark_id)
            upsert_instrument(
                conn, str(benchmark_id), name=f"benchmark-{bm_symbol}",
                benchmark_id=None, currency=CURRENCY_BY_MARKET[bm_market],
                watch_tier="watch", now=now,
            )
    if watchlist.get("has_selection"):
        conn.execute("""INSERT INTO watchlist_selection VALUES(1,?)
                        ON CONFLICT(singleton) DO UPDATE SET active_ids=excluded.active_ids""",
                     (json.dumps(sorted(active)),))
    return {
        "synced": synced,
        "portfolio_rules": watchlist["portfolio_rules"],
        "benchmarks": benchmarks,
    }


def load_feeds(state_dir: Path) -> dict[str, Any]:
    import yaml

    path = Path(state_dir) / "feeds.yaml"
    if not path.is_file():
        return {"rss_feeds": [], "cninfo_alert_keywords": {"high_priority": [], "mute_keywords": []}}
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(doc, dict):
        raise LedgerError(f"{path}: top level must be a mapping")
    return doc


# ---------------------------------------------------------------------------
# source_documents
# ---------------------------------------------------------------------------

@_ledger_write
def insert_source_document(conn: sqlite3.Connection, doc: dict[str, Any], *, now: str | None = None) -> bool:
    """Register one source document; returns False (no write) on SHA-256 duplicate."""
    doc_id = doc.get("doc_id")
    if not doc_id:
        raise LedgerError("source document requires doc_id")
    if conn.execute("SELECT 1 FROM source_documents WHERE doc_id = ?", (doc_id,)).fetchone():
        return False
    canonical_id = doc.get("canonical_id")
    if canonical_id and get_instrument(conn, canonical_id) is None:
        # Keep the FK satisfiable: documents may reference candidate instruments.
        upsert_instrument(conn, canonical_id, name=doc.get("instrument_name"),
                          watch_tier="candidate", now=now)
    conn.execute(
        """INSERT INTO source_documents
           (doc_id, source_channel, canonical_id, title, institution, authors_json,
            published_at, source_url, archive_path, extracted_path, ocr_used,
            ingest_status, ingested_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            doc_id, doc["source_channel"], canonical_id, doc.get("title") or doc_id,
            doc.get("institution"), _json_dumps(doc.get("authors") or []),
            doc.get("published_at") or (now or now_iso()), doc.get("source_url"),
            doc.get("archive_path"), doc.get("extracted_path"),
            1 if doc.get("ocr_used") else 0,
            doc.get("ingest_status") or "pending", now or now_iso(),
        ),
    )
    return True


def get_document(conn: sqlite3.Connection, doc_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT d.*, COALESCE(a.attempt - 1, 0) AS retry_count, a.error AS last_error
           FROM source_documents d LEFT JOIN pdf_extraction_attempts a USING(doc_id)
           WHERE d.doc_id=? ORDER BY a.attempt DESC LIMIT 1""", (doc_id,)
    ).fetchone()
    return dict(row) if row is not None else None


def list_documents(conn: sqlite3.Connection, *, status: str | None = None) -> list[dict[str, Any]]:
    if status:
        rows = conn.execute(
            "SELECT * FROM source_documents WHERE ingest_status = ? ORDER BY ingested_at",
            (status,),
        )
    else:
        rows = conn.execute("SELECT * FROM source_documents ORDER BY ingested_at")
    return [dict(row) for row in rows]


@_ledger_write
def update_document(conn: sqlite3.Connection, doc_id: str, **fields: Any) -> None:
    if not fields:
        return
    allowed = {"ingest_status", "archive_path", "extracted_path", "ocr_used",
               "canonical_id", "title", "institution", "ingested_at"}
    unknown = set(fields) - allowed
    if unknown:
        raise LedgerError(f"update_document: unknown fields {sorted(unknown)}")
    assignments = ", ".join(f"{key} = ?" for key in sorted(fields))
    conn.execute(
        f"UPDATE source_documents SET {assignments} WHERE doc_id = ?",
        (*[fields[key] for key in sorted(fields)], doc_id),
    )


# ---------------------------------------------------------------------------
# market_snapshots
# ---------------------------------------------------------------------------

_SNAPSHOT_FIELDS = (
    "canonical_id", "trade_date", "close_raw", "adj_factor", "close_qfq", "pct_chg",
    "turnover_pct", "vol_zscore_20d", "ma20_qfq", "ma50_qfq", "ma200_qfq",
    "ma_regime", "rsi_14", "atr_14", "rs_vs_bench_20d", "drawdown_52w_high",
    "limit_status", "signal_flags_json",
)


@_ledger_write
def upsert_snapshot(conn: sqlite3.Connection, snapshot: dict[str, Any], *, now: str | None = None) -> None:
    missing = [key for key in ("canonical_id", "trade_date", "close_raw", "close_qfq", "pct_chg")
               if snapshot.get(key) is None]
    if missing:
        raise LedgerError(f"snapshot missing required fields: {missing}")
    values = {key: snapshot.get(key) for key in _SNAPSHOT_FIELDS}
    values["adj_factor"] = snapshot.get("adj_factor", 1.0)
    values["limit_status"] = snapshot.get("limit_status") or "NORMAL"
    values["signal_flags_json"] = (
        snapshot.get("signal_flags_json")
        if isinstance(snapshot.get("signal_flags_json"), str)
        else _json_dumps(snapshot.get("signal_flags") or [])
    )
    conn.execute(
        f"""INSERT INTO market_snapshots ({", ".join(_SNAPSHOT_FIELDS)}, created_at)
            VALUES ({", ".join('?' for _ in _SNAPSHOT_FIELDS)}, ?)
            ON CONFLICT(canonical_id, trade_date) DO UPDATE SET
              close_raw=excluded.close_raw, adj_factor=excluded.adj_factor,
              close_qfq=excluded.close_qfq, pct_chg=excluded.pct_chg,
              turnover_pct=excluded.turnover_pct, vol_zscore_20d=excluded.vol_zscore_20d,
              ma20_qfq=excluded.ma20_qfq, ma50_qfq=excluded.ma50_qfq,
              ma200_qfq=excluded.ma200_qfq, ma_regime=excluded.ma_regime,
              rsi_14=excluded.rsi_14, atr_14=excluded.atr_14,
              rs_vs_bench_20d=excluded.rs_vs_bench_20d,
              drawdown_52w_high=excluded.drawdown_52w_high,
              limit_status=excluded.limit_status,
              signal_flags_json=excluded.signal_flags_json,
              created_at=excluded.created_at""",
        (*[values[key] for key in _SNAPSHOT_FIELDS], now or now_iso()),
    )


def latest_snapshot(conn: sqlite3.Connection, canonical_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        """SELECT * FROM market_snapshots WHERE canonical_id = ?
           ORDER BY trade_date DESC LIMIT 1""",
        (canonical_id,),
    ).fetchone()
    if row is None:
        return None
    result = dict(row)
    result["signal_flags"] = _json_list(result.get("signal_flags_json"))
    return result


# ---------------------------------------------------------------------------
# report_claims
# ---------------------------------------------------------------------------

@_ledger_write
def insert_claim(conn: sqlite3.Connection, claim: dict[str, Any], *, now: str | None = None) -> int:
    for key in ("doc_id", "canonical_id"):
        if not claim.get(key):
            raise LedgerError(f"report claim requires {key}")
    if get_document(conn, claim["doc_id"]) is None:
        raise LedgerError(f"unknown doc_id: {claim['doc_id']!r}")
    if get_instrument(conn, claim["canonical_id"]) is None:
        upsert_instrument(conn, claim["canonical_id"], name=claim.get("instrument_name"),
                          watch_tier="candidate", now=now)
    conn.execute(
        """INSERT INTO report_claims
           (doc_id, canonical_id, rating_norm, target_price,
            fy1_year, fy1_eps_est, fy2_year, fy2_eps_est, fy3_year, fy3_eps_est,
            fy1_rev_yoy_pct, gross_margin_est, catalyst_tags_json, catalysts_json,
            assumptions_json, risks_json, provenance_json,
            compared_fy_year, eps_delta_pct, delta_verdict, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(doc_id, canonical_id) DO UPDATE SET
             rating_norm=excluded.rating_norm, target_price=excluded.target_price,
             fy1_year=excluded.fy1_year, fy1_eps_est=excluded.fy1_eps_est,
             fy2_year=excluded.fy2_year, fy2_eps_est=excluded.fy2_eps_est,
             fy3_year=excluded.fy3_year, fy3_eps_est=excluded.fy3_eps_est,
             fy1_rev_yoy_pct=excluded.fy1_rev_yoy_pct,
             gross_margin_est=excluded.gross_margin_est,
             catalyst_tags_json=excluded.catalyst_tags_json,
             catalysts_json=excluded.catalysts_json,
             assumptions_json=excluded.assumptions_json,
             risks_json=excluded.risks_json,
             provenance_json=excluded.provenance_json,
             compared_fy_year=excluded.compared_fy_year,
             eps_delta_pct=excluded.eps_delta_pct,
             delta_verdict=excluded.delta_verdict""",
        (
            claim["doc_id"], claim["canonical_id"], claim.get("rating_norm"),
            claim.get("target_price"),
            claim.get("fy1_year"), claim.get("fy1_eps_est"),
            claim.get("fy2_year"), claim.get("fy2_eps_est"),
            claim.get("fy3_year"), claim.get("fy3_eps_est"),
            claim.get("fy1_rev_yoy_pct"), claim.get("gross_margin_est"),
            _json_dumps(claim.get("catalyst_tags") or []),
            _json_dumps(claim.get("catalysts") or []),
            _json_dumps(claim.get("assumptions") or []),
            _json_dumps(claim.get("risks") or []),
            _json_dumps(claim.get("provenance") or []),
            claim.get("compared_fy_year"), claim.get("eps_delta_pct"),
            claim.get("delta_verdict"), now or now_iso(),
        ),
    )
    row = conn.execute(
        "SELECT claim_id FROM report_claims WHERE doc_id = ? AND canonical_id = ?",
        (claim["doc_id"], claim["canonical_id"]),
    ).fetchone()
    return int(row["claim_id"])


def claim_to_dict(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    claim = dict(row)
    for key in ("catalyst_tags_json", "catalysts_json", "assumptions_json",
                "risks_json", "provenance_json"):
        stripped = key[: -len("_json")]
        claim[stripped] = _json_list(claim.get(key))
    return claim


def recent_claims(
    conn: sqlite3.Connection,
    canonical_id: str,
    *,
    since_iso: str | None = None,
    exclude_doc_id: str | None = None,
    limit: int | None = 200,
) -> list[dict[str, Any]]:
    sql = """SELECT c.*, d.institution AS institution, d.published_at AS published_at
             FROM report_claims c
             JOIN source_documents d ON d.doc_id = c.doc_id
             WHERE c.canonical_id = ? AND d.ingest_status = 'ingested'"""
    params: list[Any] = [canonical_id]
    if since_iso:
        sql += " AND c.created_at >= ?"
        params.append(since_iso)
    if exclude_doc_id:
        sql += " AND c.doc_id != ?"
        params.append(exclude_doc_id)
    sql += " ORDER BY c.created_at DESC, c.claim_id DESC"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return [claim_to_dict(row) for row in conn.execute(sql, params)]


# ---------------------------------------------------------------------------
# investment_theses
# ---------------------------------------------------------------------------

_THESIS_FIELDS = (
    "thesis_id", "canonical_id", "stance", "status", "reference_price",
    "entry_low", "entry_high", "target_price", "stop_loss", "rr_ratio",
    "basis_adj_factor", "bull_thesis", "red_team_premortem", "kill_criteria_json",
    "supporting_docs_json",
)


def thesis_id_for(canonical_id: str, as_of: str) -> str:
    market, symbol = split_canonical_id(canonical_id)
    compact = re.sub(r"[^A-Za-z0-9]", "", symbol).upper()
    day = as_of.replace("-", "")
    return f"THESIS-{market}{compact}-{day}"


@_ledger_write
def upsert_thesis(conn: sqlite3.Connection, record: dict[str, Any], *, now: str | None = None) -> dict[str, Any]:
    now = now or now_iso()
    for key in ("thesis_id", "canonical_id", "stance", "reference_price", "bull_thesis"):
        if record.get(key) in (None, ""):
            raise LedgerError(f"thesis requires {key}")
    if get_instrument(conn, record["canonical_id"]) is None:
        upsert_instrument(conn, record["canonical_id"], watch_tier="candidate", now=now)
    red_team = record.get("red_team_premortem")
    if isinstance(red_team, list):
        red_team = "\n".join(str(item) for item in red_team)
    kill_criteria = record.get("kill_criteria")
    if kill_criteria is None:
        kill_criteria = record.get("kill_criteria_json") or []
    if isinstance(kill_criteria, str):
        kill_criteria = json.loads(kill_criteria)
    conn.execute(
        f"""INSERT INTO investment_theses ({", ".join(_THESIS_FIELDS)}, created_at, updated_at, last_audited_at)
            VALUES ({", ".join('?' for _ in _THESIS_FIELDS)}, ?, ?, ?)
            ON CONFLICT(thesis_id) DO UPDATE SET
              stance=excluded.stance, status=excluded.status,
              reference_price=excluded.reference_price,
              entry_low=excluded.entry_low, entry_high=excluded.entry_high,
              target_price=excluded.target_price, stop_loss=excluded.stop_loss,
              rr_ratio=excluded.rr_ratio, basis_adj_factor=excluded.basis_adj_factor,
              bull_thesis=excluded.bull_thesis,
              red_team_premortem=excluded.red_team_premortem,
              kill_criteria_json=excluded.kill_criteria_json,
              supporting_docs_json=excluded.supporting_docs_json,
              updated_at=excluded.updated_at""",
        (
            record["thesis_id"], record["canonical_id"], record["stance"],
            record.get("status") or "ACTIVE", float(record["reference_price"]),
            record.get("entry_low"), record.get("entry_high"),
            record.get("target_price"), record.get("stop_loss"), record.get("rr_ratio"),
            float(record.get("basis_adj_factor") or 1.0), record["bull_thesis"],
            red_team or "", _json_dumps(kill_criteria),
            _json_dumps(record.get("supporting_docs") or []),
            now, now, record.get("last_audited_at"),
        ),
    )
    return thesis_to_dict(conn.execute(
        "SELECT * FROM investment_theses WHERE thesis_id = ?", (record["thesis_id"],)
    ).fetchone())


def thesis_to_dict(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    thesis = dict(row)
    thesis["kill_criteria"] = _json_list(thesis.get("kill_criteria_json"))
    thesis["supporting_docs"] = _json_list(thesis.get("supporting_docs_json"))
    return thesis


def active_theses(conn: sqlite3.Connection, canonical_id: str | None = None) -> list[dict[str, Any]]:
    if canonical_id:
        rows = conn.execute(
            "SELECT * FROM investment_theses WHERE status = 'ACTIVE' AND canonical_id = ? ORDER BY thesis_id",
            (canonical_id,),
        )
    else:
        rows = conn.execute(
            "SELECT * FROM investment_theses WHERE status = 'ACTIVE' ORDER BY thesis_id"
        )
    return [thesis_to_dict(row) for row in rows]


@_ledger_write
def update_thesis(conn: sqlite3.Connection, thesis_id: str, *, now: str | None = None, **fields: Any) -> None:
    if not fields:
        return
    if "kill_criteria" in fields:
        fields["kill_criteria_json"] = _json_dumps(fields.pop("kill_criteria"))
    allowed = {"status", "stance", "reference_price", "entry_low", "entry_high",
               "target_price", "stop_loss", "rr_ratio", "basis_adj_factor",
               "last_audited_at", "kill_criteria_json"}
    unknown = set(fields) - allowed
    if unknown:
        raise LedgerError(f"update_thesis: unknown fields {sorted(unknown)}")
    assignments = ", ".join(f"{key} = ?" for key in sorted(fields))
    conn.execute(
        f"UPDATE investment_theses SET {assignments}, updated_at = ? WHERE thesis_id = ?",
        (*[fields[key] for key in sorted(fields)], now or now_iso(), thesis_id),
    )


# ---------------------------------------------------------------------------
# signal_cooldowns
# ---------------------------------------------------------------------------

def get_cooldown(conn: sqlite3.Connection, signal_key: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM signal_cooldowns WHERE signal_key = ?", (signal_key,)
    ).fetchone()
    return dict(row) if row is not None else None


def set_cooldown(
    conn: sqlite3.Connection,
    signal_key: str,
    canonical_id: str,
    signal_name: str,
    triggered_trade_date: str,
    *,
    cooldown_trading_days: int = 3,
    now: str | None = None,
) -> None:
    conn.execute(
        """INSERT INTO signal_cooldowns
           (signal_key, canonical_id, signal_name, triggered_trade_date,
            cooldown_trading_days, expires_after_count, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(signal_key) DO UPDATE SET
             triggered_trade_date=excluded.triggered_trade_date,
             cooldown_trading_days=excluded.cooldown_trading_days,
             expires_after_count=excluded.expires_after_count,
             updated_at=excluded.updated_at""",
        (signal_key, canonical_id, signal_name, triggered_trade_date,
         cooldown_trading_days, cooldown_trading_days, now or now_iso()),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# stats & backup
# ---------------------------------------------------------------------------

def stats(conn: sqlite3.Connection) -> dict[str, int]:
    tables = ("instruments", "source_documents", "report_claims",
              "market_snapshots", "investment_theses", "signal_cooldowns")
    return {table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in tables}


def snapshot_backup(db_path: Path, dest_dir: Path, *, now: datetime | None = None) -> Path:
    """Cold-backup the ledger via the SQLite online backup API."""
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"ledger-{stamp}.sqlite"
    source = sqlite3.connect(Path(db_path))
    try:
        target = sqlite3.connect(dest)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    return dest
