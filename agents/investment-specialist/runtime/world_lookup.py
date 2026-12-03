"""只读 URI 联邦查询 world-historian 宏观与行业线程。

通过 SQLite 只读 URI（``file:...?mode=ro``）查询
``var/world-historian/chronicle.sqlite``，超时 3 秒；库不存在、被锁定或
schema 不匹配时一律优雅返回空列表——投研流水线绝不因外部账本故障而中断，
也绝不持有对 world-historian 状态的任何写权限。
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any, Sequence

DEFAULT_TIMEOUT_SECONDS = 3.0
DEFAULT_LIMIT = 10


def repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def chronicle_path() -> Path:
    data_dir = os.environ.get("PAP_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "world-historian" / "chronicle.sqlite"
    return repo_root() / "var" / "world-historian" / "chronicle.sqlite"


def _connect_ro(db_path: Path, timeout: float) -> sqlite3.Connection:
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def query(
    terms: Sequence[str],
    *,
    db_path: Path | str | None = None,
    limit: int = DEFAULT_LIMIT,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> list[dict[str, Any]]:
    """Search world-historian threads/events for each term; [] on any failure."""
    path = Path(db_path) if db_path is not None else chronicle_path()
    cleaned = [str(term).strip() for term in terms if str(term).strip()]
    if not path.is_file() or not cleaned:
        return []
    results: list[dict[str, Any]] = []
    try:
        conn = _connect_ro(path, timeout)
    except sqlite3.Error:
        return []
    try:
        for term in cleaned:
            pattern = f"%{term}%"
            if _has_table(conn, "threads"):
                for row in conn.execute(
                    """SELECT id, title, status, priority, updated_at
                       FROM threads WHERE title LIKE ?
                       ORDER BY updated_at DESC LIMIT ?""",
                    (pattern, limit),
                ):
                    results.append({"kind": "thread", "term": term, **dict(row)})
            if _has_table(conn, "events"):
                for row in conn.execute(
                    """SELECT id, title, summary, occurred_at, reported_at, confidence
                       FROM events WHERE summary LIKE ? OR title LIKE ?
                       ORDER BY COALESCE(reported_at, occurred_at) DESC LIMIT ?""",
                    (pattern, pattern, limit),
                ):
                    results.append({"kind": "event", "term": term, **dict(row)})
            if len(results) >= limit * max(1, len(cleaned)):
                break
    except sqlite3.Error:
        return results  # partial results beat failing the whole research run
    finally:
        conn.close()
    return results


def industry_context(
    *,
    sector: str | None = None,
    name: str | None = None,
    extra_terms: Sequence[str] = (),
    db_path: Path | str | None = None,
    limit: int = DEFAULT_LIMIT,
) -> list[dict[str, Any]]:
    """宏观政策与产业链上下游线索的便捷入口（供 cli context / 周审使用）。"""
    terms: list[str] = []
    if sector:
        # "电力设备/电池" -> ["电力设备", "电池"]
        terms.extend(part.strip() for part in str(sector).replace("\\", "/").split("/") if part.strip())
    if name:
        terms.append(str(name).strip())
    terms.extend(str(term) for term in extra_terms)
    return query(terms, db_path=db_path, limit=limit)
