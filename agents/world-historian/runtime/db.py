"""SQLite migrations and atomic bundle persistence for World Historian."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

PERSONAL_RELATIONS = {
    "experienced", "affected_by", "worked_on", "discussed", "read_about",
    "anticipated", "intellectual_context", "career_context", "location_context",
    "social_context", "later_recalled",
}

# The order is also the deterministic tie-break order used by migration 0006.
ENTITY_KINDS = (
    "company", "organization", "person", "product", "model", "software",
    "benchmark", "aggregator", "media", "government", "place", "concept",
    "unknown",
)
ENTITY_KIND_SET = frozenset(ENTITY_KINDS)


class ChronicleError(ValueError):
    """Raised when a bundle would violate Chronicle invariants."""


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def default_db_path() -> Path:
    state_dir = os.environ.get("PAP_AGENT_STATE_DIR")
    base = Path(state_dir) if state_dir else repo_root() / "var" / "world-historian"
    return base / "chronicle.sqlite"


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    if str(path) == ":memory:":
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn
    db_path = Path(path or default_db_path())
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")
    with _migration_lock(db_path):
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


_MIGRATION_STEM = re.compile(r"[0-9A-Za-z_-]+")
_OWN_TRANSACTION = re.compile(r"^\s*BEGIN\s*(?:IMMEDIATE\s*|EXCLUSIVE\s*|TRANSACTION\s*)?;",
                              re.IGNORECASE | re.MULTILINE)


def _db_file(conn: sqlite3.Connection) -> Path | None:
    row = conn.execute("PRAGMA database_list").fetchone()
    name = row["file"] if row is not None else None
    return Path(name) if name else None


@contextmanager
def _migration_lock(db_file: Path | None) -> Iterator[None]:
    """Serialize migration application across processes.

    The hourly ``feeds`` command job and model runs that store bundles can
    overlap; without a shared lock two fresh-DB inits race and non-idempotent
    ALTER scripts fail with ``duplicate column name``.
    """
    if db_file is None:  # :memory: — single process by definition
        yield
        return
    lock_path = db_file.with_name(db_file.name + ".migrate.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def migrate(conn: sqlite3.Connection) -> list[str]:
    with _migration_lock(_db_file(conn)):
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        applied = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
        completed: list[str] = []
        migrations = Path(__file__).with_name("migrations")
        for path in sorted(migrations.glob("*.sql")):
            if path.stem in applied:
                continue
            if not _MIGRATION_STEM.fullmatch(path.stem):
                raise ChronicleError(f"unsafe migration filename: {path.name}")
            script = path.read_text(encoding="utf-8")
            if _OWN_TRANSACTION.search(script):
                # The script manages its own transaction; record the version
                # right after it. (Legacy shape, kept for already-shipped scripts.)
                conn.executescript(script)
                conn.execute(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (path.stem, _now()),
                )
                conn.commit()
            else:
                # One transaction for script + version record: a crash in between
                # must never re-run non-idempotent DDL (duplicate column) or leave
                # a half-applied rebuild (0006 DROP/RENAME) unrecorded.
                # PRAGMA foreign_keys is a no-op inside a transaction, so scripts
                # that rely on it (0006 drops a parent table) get enforcement
                # switched off at the connection level for the wrapped run.
                fk_enabled = conn.execute("PRAGMA foreign_keys").fetchone()[0]
                if fk_enabled:
                    conn.execute("PRAGMA foreign_keys = OFF")
                try:
                    version_sql = (
                        "INSERT INTO schema_migrations(version, applied_at) "
                        f"VALUES ('{path.stem}', '{_now()}');"
                    )
                    conn.executescript(f"BEGIN IMMEDIATE;\n{script}\n;\n{version_sql}\nCOMMIT;")
                finally:
                    if fk_enabled:
                        conn.execute("PRAGMA foreign_keys = ON")
            completed.append(path.stem)
        return completed


def initialize(path: Path | None = None) -> tuple[Path, list[str]]:
    db_path = Path(path or default_db_path())
    for child in ("raw", "reports", "cache"):
        (db_path.parent / child).mkdir(parents=True, exist_ok=True)
    with connect(db_path) as conn:
        completed = migrate(conn)
    return db_path, completed


def _stable(prefix: str, *parts: object) -> str:
    material = "\x1f".join("" if part is None else str(part).strip().casefold() for part in parts)
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:20]
    return f"{prefix}_{digest}"


def stable_id(prefix: str, *parts: object) -> str:
    """Public stable-id helper (same scheme as ``_stable``) for runtime modules
    that must insert rows with IDs consistent with ``store_bundle``."""
    return _stable(prefix, *parts)


def _json(value: object, default: object) -> str:
    return json.dumps(default if value is None else value, ensure_ascii=False, sort_keys=True)


def _items(bundle: dict[str, Any], key: str) -> list[dict[str, Any]]:
    value = bundle.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ChronicleError(f"{key} must be a list of objects")
    return value


def _required(item: dict[str, Any], key: str, where: str) -> Any:
    value = item.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ChronicleError(f"{where}.{key} is required")
    return value


def _confidence(value: object, where: str, default: float = 0.5) -> float:
    result = default if value is None else value
    if isinstance(result, bool) or not isinstance(result, (int, float)) or not 0 <= result <= 1:
        raise ChronicleError(f"{where} must be a number in 0..1")
    return float(result)


def _event_title(item: dict[str, Any]) -> str | None:
    """Validate an optional, deliberately short event heading.

    ``summary`` remains the evidence-bearing event body.  Older bundles did
    not carry a title, so absence is supported for backwards compatibility;
    the Obsidian renderer supplies a compact date-based fallback for them.
    """
    value = item.get("title")
    if value is None:
        return None
    if not isinstance(value, str):
        raise ChronicleError("event.title must be a string")
    value = " ".join(value.split())
    if not value:
        raise ChronicleError("event.title must not be empty")
    if len(value) > 60:
        raise ChronicleError("event.title must be at most 60 characters")
    return value


def _entity_kind(value: object, where: str) -> str:
    if not isinstance(value, str) or value not in ENTITY_KIND_SET:
        raise ChronicleError(
            f"{where}.kind must be one of: {', '.join(ENTITY_KINDS)}"
        )
    return value


def _ensure_entity(conn: sqlite3.Connection, name: str, kind: str, now: str,
                   aliases: object | None = None) -> str:
    """Find an entity by its casefold-stable id; upgrade an unclassified row in place.

    Entity ids are casefolded digests, so a differently-cased spelling of an
    existing name must resolve to the same row instead of colliding on the
    primary key (``UNIQUE constraint failed: entities.id`` would roll back the
    whole bundle). The first-seen spelling stays canonical.
    """
    entity_id = _stable("ent", name)
    row = conn.execute("SELECT id, kind FROM entities WHERE id = ?", (entity_id,)).fetchone()
    if row is None:
        # Legacy rows may predate the name-only stable-id scheme (ids derived
        # from name+kind). Resolve by exact name before inserting, or the
        # insert collides on UNIQUE(entities.name) and rolls back the bundle.
        row = conn.execute("SELECT id, kind FROM entities WHERE name = ?", (name,)).fetchone()
        if row is not None:
            entity_id = str(row["id"])
    if row is None:
        conn.execute(
            "INSERT INTO entities(id, name, kind, aliases_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (entity_id, name, kind, _json(aliases, []), now),
        )
        return entity_id
    existing_kind = str(row["kind"])
    if existing_kind == "unknown" and kind != "unknown":
        conn.execute("UPDATE entities SET kind = ? WHERE id = ?", (kind, entity_id))
    if aliases is not None:
        conn.execute("UPDATE entities SET aliases_json = ? WHERE id = ?",
                     (_json(aliases, []), entity_id))
    return entity_id


def store_bundle(conn: sqlite3.Connection, bundle: dict[str, Any]) -> dict[str, Any]:
    """Validate and atomically upsert one cross-referenced Chronicle bundle.

    Returns ``touched_threads``: threads whose stored content was created or
    modified by this bundle (thread upserts, events attached to a thread,
    claim changes on member events, thread-scoped questions/queries, and
    relations with a thread endpoint). Unattached events and candidate-only
    writes return an empty list, so callers can skip side effects such as
    the Obsidian export.
    """
    if not isinstance(bundle, dict):
        raise ChronicleError("bundle must be a JSON object")
    migrate(conn)
    now = _now()
    refs: dict[str, str] = {}
    counts: dict[str, int] = {}
    touched: set[str] = set()
    affected_events: set[str] = set()

    def remember(item: dict[str, Any], identifier: str) -> None:
        ref = item.get("ref")
        if ref is not None:
            if not isinstance(ref, str) or not ref:
                raise ChronicleError("bundle refs must be non-empty strings")
            if ref in refs and refs[ref] != identifier:
                raise ChronicleError(f"duplicate bundle ref {ref!r}")
            refs[ref] = identifier

    def resolve(value: object, where: str) -> str:
        if not isinstance(value, str) or not value:
            raise ChronicleError(f"{where} must be a non-empty id or ref")
        return refs.get(value, value)

    def merge_question(thread_id: str, item: dict[str, Any]) -> None:
        question = _required(item, "question", "question")
        if not isinstance(question, str) or not question.strip():
            raise ChronicleError("question must be a non-empty string")
        identifier = item.get("id")
        if not identifier:
            # Embedded strings have no id. Reuse an explicit top-level id
            # when that text identifies one question in this thread.
            matches = conn.execute("SELECT id FROM open_questions WHERE thread_id=? AND question=? LIMIT 2",
                                   (thread_id, question)).fetchall()
            if len(matches) > 1:
                raise ChronicleError("ambiguous question text; supply its id")
            identifier = matches[0][0] if matches else _stable("qst", thread_id, question)
        old = conn.execute("SELECT thread_id,status,answer_event_id FROM open_questions WHERE id=?",
                           (identifier,)).fetchone()
        if old and old["thread_id"] != thread_id:
            raise ChronicleError("question id already belongs to another thread")
        status = item.get("status", old["status"] if old else "open")
        answer = old["answer_event_id"] if old else None
        if "answer_event_ref" in item:
            ref = item["answer_event_ref"]
            answer = resolve(ref, "question.answer_event_ref") if ref is not None else None
        if item.get("status") == "open":
            answer = None
        conn.execute(
            """INSERT INTO open_questions(id,thread_id,question,status,answer_event_id,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET question=excluded.question,
               status=excluded.status,answer_event_id=excluded.answer_event_id,updated_at=excluded.updated_at""",
            (identifier, thread_id, question, status, answer, now, now))

    def ensure_entity(raw_entity: object, where: str) -> tuple[str, str]:
        if isinstance(raw_entity, str):
            name, kind, role = raw_entity, "unknown", "mentioned"
        elif isinstance(raw_entity, dict):
            name = raw_entity.get("name")
            kind = raw_entity.get("kind", "unknown")
            role = raw_entity.get("role", "mentioned")
        else:
            raise ChronicleError(f"{where} must contain strings or entity objects")
        if not isinstance(name, str) or not name.strip():
            raise ChronicleError(f"{where} must contain entity names")
        return _ensure_entity(conn, name, _entity_kind(kind, where), now), str(role)

    try:
        conn.execute("BEGIN IMMEDIATE")

        for item in _items(bundle, "sources"):
            url = str(_required(item, "canonical_url", "source"))
            title = str(_required(item, "title", "source"))
            identifier = str(item.get("id") or _stable(
                "src", url, item.get("published_at"), item.get("content_hash")
            ))
            remember(item, identifier)
            conn.execute(
                """INSERT INTO sources
                   (id, canonical_url, title, publisher, source_kind, published_at,
                    updated_at, fetched_at, content_hash, metadata_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     title=excluded.title, publisher=excluded.publisher,
                     source_kind=excluded.source_kind, updated_at=excluded.updated_at,
                     fetched_at=excluded.fetched_at, content_hash=excluded.content_hash,
                     metadata_json=excluded.metadata_json""",
                (identifier, url, title, item.get("publisher"), item.get("source_kind", "unknown"),
                 item.get("published_at"), item.get("updated_at"), item.get("fetched_at", now),
                 item.get("content_hash"), _json(item.get("metadata"), {}), now),
            )
            counts["sources"] = counts.get("sources", 0) + 1
            affected_events.update(row[0] for row in conn.execute(
                """SELECT event_id FROM claims WHERE source_id = ?
                   UNION SELECT event_id FROM quotes WHERE source_id = ? AND event_id IS NOT NULL""",
                (identifier, identifier),
            ))

        for item in _items(bundle, "entities"):
            name = str(_required(item, "name", "entity"))
            kind = _entity_kind(item.get("kind", "unknown"), "entity")
            identifier = _ensure_entity(conn, name, kind, now, item.get("aliases"))
            remember(item, identifier)
            counts["entities"] = counts.get("entities", 0) + 1

        for item in _items(bundle, "threads"):
            title = str(_required(item, "title", "thread"))
            identifier = str(item.get("id") or _stable("thr", title))
            remember(item, identifier)
            touched.add(identifier)
            # A re-declared thread must not silently reset lifecycle state that
            # the bundle omitted: an earlier CLOSE/DEMOTE (or a quiet_count the
            # follow skill accumulated) would otherwise be undone by any later
            # bundle that touches the thread. Omitted fields carry through.
            existing = conn.execute(
                "SELECT status, priority, seed_type, quiet_count FROM threads WHERE id = ?",
                (identifier,),
            ).fetchone()

            def keep_thread(value: Any, column: str, default: Any) -> Any:
                if value is not None:
                    return value
                return existing[column] if existing is not None else default

            status = keep_thread(item.get("status"), "status", "active")
            priority = keep_thread(item.get("priority"), "priority", "normal")
            seed_type = keep_thread(item.get("seed_type"), "seed_type", "user_instruction")
            quiet_count = int(keep_thread(item.get("quiet_count"), "quiet_count", 0))
            conn.execute(
                """INSERT INTO threads
                   (id, title, status, priority, seed_type, seed_text, last_checked_at,
                    next_check_at, quiet_count, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     title=excluded.title, status=excluded.status, priority=excluded.priority,
                     seed_type=COALESCE(excluded.seed_type, threads.seed_type),
                     seed_text=COALESCE(excluded.seed_text, threads.seed_text),
                     last_checked_at=COALESCE(excluded.last_checked_at, threads.last_checked_at),
                     next_check_at=COALESCE(excluded.next_check_at, threads.next_check_at),
                     quiet_count=excluded.quiet_count, updated_at=excluded.updated_at""",
                (identifier, title, status, priority,
                 seed_type, item.get("seed_text"),
                 item.get("last_checked_at"), item.get("next_check_at"),
                 quiet_count, now, now),
            )
            counts["threads"] = counts.get("threads", 0) + 1

            for question in item.get("questions", []):
                if not isinstance(question, str) or not question.strip():
                    raise ChronicleError("thread.questions must contain non-empty strings")
                merge_question(identifier, {"question": question})
            for raw_query in item.get("watch_queries", []):
                query = raw_query if isinstance(raw_query, str) else raw_query.get("query")
                kind = "exact" if isinstance(raw_query, str) else raw_query.get("kind", "exact")
                if not isinstance(query, str) or not query.strip():
                    raise ChronicleError("thread.watch_queries must contain queries")
                qid = _stable("qry", identifier, query, kind)
                conn.execute(
                    """INSERT INTO watch_queries
                       (id, thread_id, query, query_kind, active, created_at)
                       VALUES (?, ?, ?, ?, 1, ?)
                       ON CONFLICT(id) DO UPDATE SET active=1""",
                    (qid, identifier, query, kind, now),
                )
            for raw_entity in item.get("entity_names", []):
                entity_id, _ = ensure_entity(raw_entity, "thread.entity_names")
                conn.execute(
                    "INSERT OR IGNORE INTO thread_entities(thread_id, entity_id) VALUES (?, ?)",
                    (identifier, entity_id),
                )

        # Resolve links only after every thread is stored, allowing forward refs.
        # These are explicit, undirected annotations, never inferred links.
        for item in _items(bundle, "threads"):
            thread_id = str(item.get("id") or _stable("thr", item["title"]))
            for link in _items(item, "related_threads"):
                where = "thread.related_threads"
                keys = [key for key in ("thread_id", "thread_ref") if key in link]
                if len(keys) != 1:
                    raise ChronicleError(f"{where} requires exactly one of thread_id or thread_ref")
                other_id = resolve(link[keys[0]], f"{where}.{keys[0]}")
                if conn.execute("SELECT 1 FROM threads WHERE id = ?", (other_id,)).fetchone() is None:
                    raise ChronicleError(f"{where}: thread not found: {other_id!r}")
                if other_id == thread_id:
                    raise ChronicleError(f"{where}: a thread cannot relate to itself")
                kind = link.get("relation_type", "related")
                if not isinstance(kind, str) or not kind.strip():
                    raise ChronicleError(f"{where}.relation_type must be a non-empty string")
                kind = kind.strip()
                note = link.get("note")
                if note is not None and not isinstance(note, str):
                    raise ChronicleError(f"{where}.note must be a string")
                first, second = sorted((thread_id, other_id))
                conn.execute(
                    """INSERT INTO thread_relations
                       (thread_id_a, thread_id_b, relation_type, note, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(thread_id_a, thread_id_b, relation_type) DO UPDATE SET
                         note=COALESCE(excluded.note, thread_relations.note),
                         updated_at=excluded.updated_at""",
                    (first, second, kind, note, now, now),
                )
                touched.update((thread_id, other_id))
                counts["thread_relations"] = counts.get("thread_relations", 0) + 1
            # A title change also changes the endpoint label in existing peers.
            touched.update(link["thread_id"] for link in related_threads(conn, thread_id))
            touched.update(row[0] for row in conn.execute(
                """SELECT CASE WHEN src_id = ? THEN dst_id ELSE src_id END
                   FROM relations WHERE src_type = 'thread' AND dst_type = 'thread'
                     AND (src_id = ? OR dst_id = ?)""",
                (thread_id, thread_id, thread_id),
            ))

        for item in _items(bundle, "events"):
            summary = str(_required(item, "summary", "event"))
            title = _event_title(item)
            identifier = str(item.get("id") or _stable(
                "evt", summary, item.get("occurred_at"), item.get("reported_at")
            ))
            remember(item, identifier)
            # Same carry-through rule as threads: an upsert of an existing event
            # must not null/reset evidence fields the bundle omitted (a partial
            # re-declaration used to clear occurred_at/reported_at and downgrade
            # a confirmed event back to active/0.5).
            existing = conn.execute(
                "SELECT occurred_at, occurred_at_precision, reported_at, confidence, status "
                "FROM events WHERE id = ?",
                (identifier,),
            ).fetchone()

            def keep_event(value: Any, column: str, default: Any) -> Any:
                if value is not None:
                    return value
                return existing[column] if existing is not None else default

            occurred_at = keep_event(item.get("occurred_at"), "occurred_at", None)
            precision = keep_event(item.get("occurred_at_precision"),
                                   "occurred_at_precision", "unknown")
            reported_at = keep_event(item.get("reported_at"), "reported_at", None)
            confidence_raw = item.get("confidence")
            confidence = (_confidence(confidence_raw, "event.confidence")
                          if confidence_raw is not None
                          else float(keep_event(None, "confidence", 0.5)))
            status = keep_event(item.get("status"), "status", "active")
            conn.execute(
                """INSERT INTO events
                   (id, title, summary, occurred_at, occurred_at_precision, reported_at,
                    observed_at, confidence, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     title=COALESCE(excluded.title, events.title),
                     summary=excluded.summary, occurred_at=excluded.occurred_at,
                     occurred_at_precision=excluded.occurred_at_precision,
                     reported_at=excluded.reported_at, confidence=excluded.confidence,
                     status=excluded.status, updated_at=excluded.updated_at""",
                (identifier, title, summary, occurred_at, precision, reported_at,
                 item.get("observed_at", now), confidence, status, now, now),
            )
            counts["events"] = counts.get("events", 0) + 1
            for thread_ref in item.get("thread_refs", []):
                thread_id = resolve(thread_ref, "event.thread_refs[]")
                membership = conn.execute(
                    """INSERT OR IGNORE INTO thread_events
                       (thread_id, event_id, membership_confidence, created_at)
                       VALUES (?, ?, ?, ?)""",
                    (thread_id, identifier,
                     _confidence(item.get("membership_confidence"), "membership_confidence", 1.0), now),
                )
                if membership.rowcount:
                    # Derived runtime state: bundles cannot set or override it.
                    conn.execute(
                        "UPDATE threads SET last_event_ingested_at = ? WHERE id = ?",
                        (now, thread_id),
                    )
            affected_events.add(identifier)
            for raw_entity in item.get("entity_names", []):
                entity_id, role = ensure_entity(raw_entity, "event.entity_names")
                conn.execute(
                    "INSERT OR IGNORE INTO event_entities(event_id, entity_id, role) VALUES (?, ?, ?)",
                    (identifier, entity_id, role),
                )

        for item in _items(bundle, "claims"):
            statement = str(_required(item, "statement", "claim"))
            event_id = resolve(_required(item, "event_ref", "claim"), "claim.event_ref")
            source_id = resolve(_required(item, "source_ref", "claim"), "claim.source_ref")
            identifier = str(item.get("id") or _stable("clm", event_id, source_id, statement))
            remember(item, identifier)
            existing_claim = conn.execute("SELECT * FROM claims WHERE id = ?", (identifier,)).fetchone()
            if existing_claim and (event_id, source_id, statement) != (
                existing_claim["event_id"], existing_claim["source_id"], existing_claim["statement"],
            ):
                raise ChronicleError("A claim ID cannot change its event, source or statement. Insert a new claim.")

            # Defaults apply only to new assertions. Null clears a nullable
            # relation, but cannot reset required review data to defaults.
            def claim_value(key: str, default: Any) -> Any:
                if key in item:
                    return _required(item, key, "claim")
                return existing_claim[key] if existing_claim else default

            asserted_at = claim_value("asserted_at", now)
            confidence = _confidence(claim_value("confidence", 0.5), "claim.confidence")
            status = claim_value("status", "active")
            superseded = existing_claim["superseded_by"] if existing_claim else None
            if "superseded_by" in item:
                ref = item["superseded_by"]
                superseded = resolve(ref, "claim.superseded_by") if ref is not None else None
            conn.execute(
                """INSERT INTO claims
                   (id, event_id, source_id, statement, asserted_at, confidence, status,
                    superseded_by, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     asserted_at=excluded.asserted_at, confidence=excluded.confidence,
                     status=excluded.status, superseded_by=excluded.superseded_by,
                     updated_at=excluded.updated_at
                   WHERE claims.asserted_at IS NOT excluded.asserted_at
                      OR claims.confidence IS NOT excluded.confidence
                      OR claims.status IS NOT excluded.status
                      OR claims.superseded_by IS NOT excluded.superseded_by""",
                (identifier, event_id, source_id, statement, asserted_at,
                 confidence, status, superseded, now, now),
            )
            counts["claims"] = counts.get("claims", 0) + 1
            affected_events.add(event_id)

        for item in _items(bundle, "thread_states"):
            thread_id = resolve(_required(item, "thread_ref", "thread_state"), "thread_state.thread_ref")
            body = str(_required(item, "text", "thread_state"))
            provenance = item.get("provenance", "historian_generated")
            if provenance not in {"historian_generated", "manual"}:
                raise ChronicleError("thread_state.provenance must be historian_generated or manual")
            source_refs = item.get("source_refs", [])
            if not isinstance(source_refs, list):
                raise ChronicleError("thread_state.source_refs must be a list")
            source_refs = [resolve(ref, "thread_state.source_refs[]") if isinstance(ref, str) else ref for ref in source_refs]
            conn.execute(
                """INSERT INTO thread_current_states
                   (thread_id, body, provenance, source_refs_json, revision, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(thread_id) DO UPDATE SET body=excluded.body,
                     provenance=excluded.provenance, source_refs_json=excluded.source_refs_json,
                     revision=COALESCE(excluded.revision, thread_current_states.revision),
                     updated_at=excluded.updated_at""",
                (thread_id, body, provenance, _json(source_refs, []), item.get("revision"), now),
            )
            touched.add(thread_id)
            counts["thread_states"] = counts.get("thread_states", 0) + 1

        for item in _items(bundle, "quotes"):
            quote_text = str(_required(item, "quote_text", "quote"))
            summary = item.get("summary")
            if summary is not None and (not isinstance(summary, str) or not summary.strip()):
                raise ChronicleError("quote.summary must be a non-empty string when present")
            speaker = item.get("speaker")
            title = item.get("title")
            event_id = resolve(item["event_ref"], "quote.event_ref") if item.get("event_ref") else None
            source_id = resolve(item["source_ref"], "quote.source_ref") if item.get("source_ref") else None
            if event_id is None and source_id is None:
                raise ChronicleError("quote requires event_ref and/or source_ref")
            quote_format = item.get("quote_format")
            if quote_format is not None and quote_format not in ("text", "markdown"):
                raise ChronicleError("quote.quote_format must be 'text' or 'markdown'")
            identifier = str(item.get("id") or _stable(
                "qte", speaker, title, quote_text[:400]
            ))
            remember(item, identifier)
            slug = item.get("slug")
            if slug is not None and (not isinstance(slug, str) or not slug.strip()):
                raise ChronicleError("quote.slug must be a non-empty string when present")
            if slug is not None and summary is None:
                raise ChronicleError("quote.summary is required when quote.slug is present")
            prior = conn.execute(
                "SELECT event_id, quote_format FROM quotes WHERE id = ?", (identifier,)
            ).fetchone()
            if prior and prior["event_id"]:
                affected_events.add(prior["event_id"])
            if quote_format is None:
                # quote_format is NOT NULL: an omitted format keeps the stored
                # one instead of downgrading markdown quotes to text.
                quote_format = str(prior["quote_format"]) if prior else "text"
            conn.execute(
                """INSERT INTO quotes
                   (id, event_id, source_id, speaker, title, quote_text, summary, quote_format,
                    url, slug, fetched_at, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     event_id=COALESCE(excluded.event_id, quotes.event_id),
                     source_id=COALESCE(excluded.source_id, quotes.source_id),
                     speaker=COALESCE(excluded.speaker, quotes.speaker),
                     title=COALESCE(excluded.title, quotes.title),
                     quote_text=excluded.quote_text,
                     summary=COALESCE(excluded.summary, quotes.summary),
                     quote_format=excluded.quote_format,
                     url=COALESCE(excluded.url, quotes.url),
                     slug=COALESCE(excluded.slug, quotes.slug),
                     fetched_at=COALESCE(excluded.fetched_at, quotes.fetched_at),
                     updated_at=excluded.updated_at""",
                (identifier, event_id, source_id, speaker, title, quote_text, summary,
                 quote_format, item.get("url"), slug,
                 item.get("fetched_at"), now, now),
            )
            counts["quotes"] = counts.get("quotes", 0) + 1
            if event_id:
                affected_events.add(event_id)

        for item in _items(bundle, "questions"):
            thread_id = resolve(_required(item, "thread_ref", "question"), "question.thread_ref")
            touched.add(thread_id)
            merge_question(thread_id, item)
            counts["questions"] = counts.get("questions", 0) + 1

        for item in _items(bundle, "watch_queries"):
            thread_id = resolve(_required(item, "thread_ref", "watch_query"),
                                "watch_query.thread_ref")
            query = str(_required(item, "query", "watch_query"))
            kind = str(item.get("kind", "exact"))
            identifier = str(item.get("id") or _stable("qry", thread_id, query, kind))
            touched.add(thread_id)
            conn.execute(
                """INSERT INTO watch_queries
                   (id, thread_id, query, query_kind, active, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET active=excluded.active""",
                (identifier, thread_id, query, kind, 1 if item.get("active", True) else 0, now),
            )
            counts["watch_queries"] = counts.get("watch_queries", 0) + 1

        for item in _items(bundle, "relations"):
            src_id = resolve(_required(item, "src_ref", "relation"), "relation.src_ref")
            dst_id = resolve(_required(item, "dst_ref", "relation"), "relation.dst_ref")
            relation_type = str(_required(item, "relation_type", "relation"))
            identifier = str(item.get("id") or _stable("rel", src_id, dst_id, relation_type))
            conn.execute(
                """INSERT INTO relations
                   (id, src_type, src_id, dst_type, dst_id, relation_type, confidence,
                    evidence_json, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET confidence=excluded.confidence,
                     evidence_json=excluded.evidence_json, status=excluded.status,
                     updated_at=excluded.updated_at""",
                (identifier, item.get("src_type", "event"), src_id,
                 item.get("dst_type", "event"), dst_id, relation_type,
                 _confidence(item.get("confidence"), "relation.confidence"),
                 _json(item.get("evidence"), []), item.get("status", "active"), now, now),
            )
            counts["relations"] = counts.get("relations", 0) + 1
            if str(item.get("src_type", "event")) == "thread":
                touched.add(src_id)
            if str(item.get("dst_type", "event")) == "thread":
                touched.add(dst_id)

        for item in _items(bundle, "interpretations"):
            earlier = resolve(_required(item, "earlier_event_ref", "interpretation"),
                              "interpretation.earlier_event_ref")
            later = resolve(_required(item, "later_event_ref", "interpretation"),
                            "interpretation.later_event_ref")
            statement = str(_required(item, "statement", "interpretation"))
            identifier = str(item.get("id") or _stable("int", earlier, later, statement))
            conn.execute(
                """INSERT INTO interpretations
                   (id, earlier_event_id, later_event_id, statement, confidence,
                    evidence_json, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET confidence=excluded.confidence,
                     evidence_json=excluded.evidence_json, status=excluded.status,
                     updated_at=excluded.updated_at""",
                (identifier, earlier, later, statement,
                 _confidence(item.get("confidence"), "interpretation.confidence"),
                 _json(item.get("evidence"), []), item.get("status", "active"), now, now),
            )
            counts["interpretations"] = counts.get("interpretations", 0) + 1
            affected_events.update((earlier, later))

        for item in _items(bundle, "personal_links"):
            event_id = resolve(_required(item, "world_event_ref", "personal_link"),
                               "personal_link.world_event_ref")
            personal_id = str(_required(item, "personal_event_id", "personal_link"))
            relation_type = str(_required(item, "relation_type", "personal_link"))
            if relation_type not in PERSONAL_RELATIONS:
                raise ChronicleError(f"unsupported personal relation {relation_type!r}")
            explanation = str(_required(item, "explanation", "personal_link"))
            identifier = str(item.get("id") or _stable(
                "plk", event_id, personal_id, relation_type
            ))
            conn.execute(
                """INSERT INTO personal_links
                   (id, world_event_id, personal_event_id, relation_type, explanation,
                    confidence, evidence_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET explanation=excluded.explanation,
                     confidence=excluded.confidence, evidence_json=excluded.evidence_json,
                     updated_at=excluded.updated_at""",
                (identifier, event_id, personal_id, relation_type, explanation,
                 _confidence(item.get("confidence"), "personal_link.confidence"),
                 _json(item.get("evidence"), []), now, now),
            )
            counts["personal_links"] = counts.get("personal_links", 0) + 1

        for item in _items(bundle, "discovery_candidates"):
            title = str(_required(item, "title", "discovery_candidate"))
            kind = str(_required(item, "candidate_type", "discovery_candidate"))
            identifier = str(item.get("id") or _stable("can", kind, title))
            conn.execute(
                """INSERT INTO discovery_candidates
                   (id, candidate_type, title, relation_score, payload_json, status,
                    created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET relation_score=excluded.relation_score,
                     payload_json=excluded.payload_json, status=excluded.status,
                     updated_at=excluded.updated_at""",
                (identifier, kind, title,
                 _confidence(item.get("relation_score"), "candidate.relation_score"),
                 _json(item.get("payload"), {}), item.get("status", "candidate"), now, now),
            )
            counts["discovery_candidates"] = counts.get("discovery_candidates", 0) + 1

        for item in _items(bundle, "reports"):
            mode = str(_required(item, "mode", "report"))
            body = str(_required(item, "body", "report"))
            window_end = str(item.get("window_end", now))
            identifier = str(item.get("id") or _stable("rpt", mode, item.get("window_start"), window_end))
            conn.execute(
                """INSERT INTO reports
                   (id, mode, window_start, window_end, body, significance, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET body=excluded.body,
                     significance=excluded.significance""",
                (identifier, mode, item.get("window_start"), window_end, body,
                 _confidence(item.get("significance"), "report.significance"), now),
            )
            counts["reports"] = counts.get("reports", 0) + 1

        # Resolve membership from the final graph. An edit can omit every
        # thread_ref, and a moved quote invalidates both its old and new event.
        for event_id in affected_events:
            touched.update(row[0] for row in conn.execute(
                "SELECT thread_id FROM thread_events WHERE event_id = ?", (event_id,),
            ))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"refs": refs, "counts": counts, "touched_threads": sorted(touched)}


def search(conn: sqlite3.Connection, query: str, limit: int = 20) -> list[dict[str, Any]]:
    pattern = f"%{query}%"
    rows = conn.execute(
        """SELECT 'thread' AS kind, id, title AS label, updated_at AS timestamp
           FROM threads WHERE title LIKE ?
           UNION ALL
           SELECT 'event', id, summary, observed_at FROM events WHERE summary LIKE ?
           UNION ALL
           SELECT 'entity', id, name, created_at FROM entities WHERE name LIKE ?
           ORDER BY timestamp DESC LIMIT ?""",
        (pattern, pattern, pattern, limit),
    )
    return [dict(row) for row in rows]


def related_threads(conn: sqlite3.Connection, thread_id: str) -> list[dict[str, Any]]:
    """Return both directions of explicit links in stable endpoint/type order."""
    return [dict(row) for row in conn.execute(
        """SELECT t.id AS thread_id, t.title, r.relation_type, r.note
           FROM thread_relations r JOIN threads t
             ON t.id = CASE WHEN r.thread_id_a = ? THEN r.thread_id_b
                            ELSE r.thread_id_a END
           WHERE r.thread_id_a = ? OR r.thread_id_b = ?
           ORDER BY t.id, r.relation_type""",
        (thread_id, thread_id, thread_id),
    )]


def thread_detail(conn: sqlite3.Connection, thread_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
    if row is None:
        return None
    result = dict(row)
    result["related_threads"] = related_threads(conn, thread_id)
    result["questions"] = [dict(item) for item in conn.execute(
        "SELECT * FROM open_questions WHERE thread_id = ? ORDER BY created_at", (thread_id,)
    )]
    result["watch_queries"] = [dict(item) for item in conn.execute(
        "SELECT * FROM watch_queries WHERE thread_id = ? AND active = 1 ORDER BY created_at",
        (thread_id,),
    )]
    result["events"] = [dict(item) for item in conn.execute(
        """SELECT events.* FROM events JOIN thread_events ON events.id = thread_events.event_id
           WHERE thread_events.thread_id = ?
           ORDER BY COALESCE(datetime(reported_at), datetime(occurred_at), datetime(observed_at)),
                    events.id""",
        (thread_id,),
    )]
    return result


def thread_snapshot(conn: sqlite3.Connection, thread_id: str) -> dict[str, Any] | None:
    """Everything the Obsidian projection needs for one thread, or ``None``."""
    row = conn.execute("SELECT * FROM threads WHERE id = ?", (thread_id,)).fetchone()
    if row is None:
        return None
    snapshot: dict[str, Any] = dict(row)
    snapshot["related_threads"] = related_threads(conn, thread_id)
    state = conn.execute("SELECT * FROM thread_current_states WHERE thread_id = ?", (thread_id,)).fetchone()
    snapshot["current_state"] = dict(state) if state else None
    snapshot["thread_entities"] = [dict(item) for item in conn.execute(
        """SELECT entities.name, entities.kind FROM thread_entities
           JOIN entities ON entities.id = thread_entities.entity_id
           WHERE thread_entities.thread_id = ? ORDER BY entities.name""",
        (thread_id,),
    )]
    snapshot["questions"] = [dict(item) for item in conn.execute(
        "SELECT * FROM open_questions WHERE thread_id = ? ORDER BY created_at",
        (thread_id,),
    )]
    snapshot["watch_queries"] = [dict(item) for item in conn.execute(
        "SELECT * FROM watch_queries WHERE thread_id = ? AND active = 1 ORDER BY created_at",
        (thread_id,),
    )]
    # Canonical event order is by 报道时间 (reported_at), with occurred_at /
    # observed_at as fallbacks. datetime() normalizes mixed timezone offsets
    # (e.g. +00:00 vs +08:00); events.id makes the order deterministic. The
    # Obsidian projection reverses this for its newest-first display.
    events = [dict(item) for item in conn.execute(
        """SELECT events.* FROM events JOIN thread_events
           ON events.id = thread_events.event_id
           WHERE thread_events.thread_id = ?
           ORDER BY COALESCE(datetime(reported_at), datetime(occurred_at), datetime(observed_at)),
                    events.id""",
        (thread_id,),
    )]
    for event in events:
        event["claims"] = [dict(item) for item in conn.execute(
            """SELECT claims.*, sources.title AS source_title,
                      sources.publisher AS source_publisher,
                      sources.source_kind AS source_kind
               FROM claims JOIN sources ON sources.id = claims.source_id
               WHERE claims.event_id = ? ORDER BY claims.created_at, claims.id""",
            (event["id"],),
        )]
        event["entities"] = [dict(item) for item in conn.execute(
            """SELECT entities.name, entities.kind, event_entities.role
               FROM event_entities JOIN entities ON entities.id = event_entities.entity_id
               WHERE event_entities.event_id = ? ORDER BY entities.name""",
            (event["id"],),
        )]
        event["quotes"] = [dict(item) for item in conn.execute(
            """SELECT quotes.*, sources.title AS source_title,
                      sources.publisher AS source_publisher,
                      sources.source_kind AS source_kind
               FROM quotes LEFT JOIN sources ON sources.id = quotes.source_id
               WHERE quotes.event_id = ? ORDER BY quotes.created_at, quotes.id""",
            (event["id"],),
        )]
    snapshot["events"] = events
    snapshot["relations"] = [dict(item) for item in conn.execute(
        """SELECT * FROM relations
           WHERE (src_type = 'thread' AND src_id = ?)
              OR (dst_type = 'thread' AND dst_id = ?)
           ORDER BY created_at""",
        (thread_id, thread_id),
    )]
    event_ids = [event["id"] for event in events]
    interpretations: list[dict[str, Any]] = []
    if event_ids:
        placeholders = ",".join("?" for _ in event_ids)
        interpretations = [dict(item) for item in conn.execute(
            f"""SELECT * FROM interpretations
                WHERE earlier_event_id IN ({placeholders})
                   OR later_event_id IN ({placeholders})
                ORDER BY created_at""",
            (*event_ids, *event_ids),
        )]
    snapshot["interpretations"] = interpretations
    return snapshot


def all_thread_ids(conn: sqlite3.Connection) -> list[str]:
    return [row[0] for row in conn.execute("SELECT id FROM threads ORDER BY id")]


def stats(conn: sqlite3.Connection) -> dict[str, int]:
    tables = ("sources", "claims", "events", "threads", "entities", "relations",
              "interpretations", "personal_links", "discovery_candidates", "reports")
    return {table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in tables}
