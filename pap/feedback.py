"""Durable candidate judgements and replayable, event-time cooldowns."""

from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
import json
import sqlite3
from typing import Any, Iterable, Mapping
from uuid import uuid4

from .retrieval import pair_family_key, update_cooldown


DDL = """
CREATE TABLE IF NOT EXISTS retrieval_feedback (
    seq INTEGER PRIMARY KEY, run_id TEXT, candidate_id TEXT, decision_version INTEGER,
    status TEXT NOT NULL, pair_key TEXT, at TEXT NOT NULL, rejection_id TEXT UNIQUE,
    UNIQUE(run_id, candidate_id, decision_version)
);
CREATE VIEW IF NOT EXISTS current_feedback AS
    SELECT f.* FROM retrieval_feedback f WHERE f.decision_version IS NULL OR NOT EXISTS (
        SELECT 1 FROM retrieval_feedback newer WHERE newer.run_id=f.run_id
        AND newer.candidate_id=f.candidate_id AND newer.decision_version>f.decision_version
    );
"""


def append(db: sqlite3.Connection, *, at: str, status: str, pair_key: str | None,
           run_id: str = "", candidate_id: str = "", version: int | None = None,
           agent: str = "", evidence_ids: Iterable[str] = (), family_ids: Iterable[str] = (),
           recall_channels: Iterable[str] = (), reason_code: str = "",
           anchor_refs: Iterable[str] = ()) -> None:
    rejection_id = None
    if status == "rejected":
        rejection_id = "rej_" + uuid4().hex
        db.execute(
            """INSERT INTO candidate_rejections(event_id,run_id,agent,candidate_id,evidence_ids_json,
               family_ids_json,recall_channels_json,reason_code,pair_family_key,at,anchor_refs_json)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (rejection_id, run_id, agent, candidate_id, json.dumps(list(evidence_ids)),
             json.dumps(list(family_ids)), json.dumps(list(recall_channels)), reason_code,
             pair_key, at, json.dumps(list(dict.fromkeys(anchor_refs)))))
    db.execute(
        """INSERT INTO retrieval_feedback(run_id,candidate_id,decision_version,status,pair_key,at,rejection_id)
           VALUES(?,?,?,?,?,?,?)""", (run_id, candidate_id, version, status, pair_key, at, rejection_id))


def _events(db: sqlite3.Connection):
    # Preserve pre-upgrade negatives and order equal timestamps by append sequence.
    return db.execute("""
        SELECT * FROM (
            SELECT f.seq, f.pair_key, COALESCE(r.at,f.at) AS at, r.reason_code, r.anchor_refs_json
              FROM current_feedback f LEFT JOIN candidate_rejections r ON r.event_id=f.rejection_id
            UNION ALL
            SELECT 0, r.pair_family_key, r.at, r.reason_code, r.anchor_refs_json
              FROM candidate_rejections r WHERE NOT EXISTS (
                SELECT 1 FROM retrieval_feedback f WHERE f.rejection_id=r.event_id)
        ) ORDER BY julianday(at), seq""")


def project(db: sqlite3.Connection) -> dict[str, int]:
    """Replace the materialization within the caller's write transaction."""
    history = defaultdict(deque)
    state = {}
    rejects = 0
    for row in _events(db):
        pair, reason, at = row["pair_key"], row["reason_code"], row["at"]
        instant = datetime.fromisoformat(at.replace("Z", "+00:00"))
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=timezone.utc)
        if reason is None:
            for code in ("LEXICAL_COLLISION", "OBVIOUS_CONNECTION"):
                key = ("pair_family", pair, code)
                if key in state:
                    history[key].clear()
                    state[key] = (0, None, 0.0, state[key][3], at)
            continue
        rejects += 1
        scopes = []
        if reason in {"LEXICAL_COLLISION", "OBVIOUS_CONNECTION"}:
            scopes.append(("pair_family", pair, reason))
        if reason in {"LEXICAL_COLLISION", "OBVIOUS_CONNECTION", "WEAK_CONNECTION", "MODEL_REJECT_OTHER"}:
            scopes.extend(("anchor", anchor, reason) for anchor in json.loads(row["anchor_refs_json"] or "[]"))
        for key in scopes:
            kind = key[0]
            recent = history[key]
            recent.append((instant, pair))
            cutoff = instant - timedelta(days=7)
            horizon = cutoff if kind == "anchor" else instant - timedelta(days=14)
            while recent[0][0] < horizon:
                recent.popleft()
            count = len(recent)
            if kind == "anchor":
                qualified = reason == "LEXICAL_COLLISION" and len({p for _, p in recent}) >= 3
                level = count - 2
            else:
                qualified = count >= 3 or (count == 2 and recent[0][0] >= cutoff)
                level = count - 1
            policy = update_cooldown(level, scope_kind=kind, at=instant) if qualified else {}
            last_positive = state[key][4] if key in state else None
            state[key] = (count, policy.get("cooldown_until"), policy.get("penalty", min(1.0, count / 3)),
                          at, last_positive)
    db.execute("DELETE FROM cooldown_state")
    db.executemany(
        """INSERT INTO cooldown_state(scope_kind,scope_key,reason_code,reject_count,cooldown_until,
           penalty,last_reject_at,last_positive_at) VALUES(?,?,?,?,?,?,?,?)""",
        [(*scope, *values) for scope, values in state.items()])
    return {"rejection_events": rejects, "cooldown_rows": len(state)}


def _count_family(db, family, at, previous, status):
    accepted = int(status != "rejected") - int(previous in ("accepted", "delivered"))
    db.execute(
        """INSERT INTO evidence_family_state(family_id,last_llm_seen_at,llm_seen_count,
               accepted_count,delivered_count,updated_at) VALUES(?,?,?,?,?,?)
           ON CONFLICT(family_id) DO UPDATE SET last_llm_seen_at=excluded.last_llm_seen_at,
               llm_seen_count=llm_seen_count+excluded.llm_seen_count,
               accepted_count=accepted_count+excluded.accepted_count,
               delivered_count=delivered_count+excluded.delivered_count,updated_at=excluded.updated_at""",
        (family, at, int(previous is None), accepted, int(status == "delivered"), at))


def complete(db: sqlite3.Connection, run_id: str, agent: str, decisions: Iterable[Mapping[str, Any]],
             at: str) -> dict[str, int]:
    """The caller holds the write lock for the run, counters, receipt and projection."""
    totals = {"seen": 0, "accepted": 0, "rejected": 0}
    row = db.execute("SELECT metadata_json FROM retrieval_runs WHERE retrieval_run_id=?", (run_id,)).fetchone()
    if not row:
        return totals
    meta = json.loads(row[0])
    if meta.get("kind", agent) != agent:
        return totals
    records = {r["candidate_id"]: r for r in meta.get("candidate_records", [])}
    changed = False
    for decision in decisions:
        if not isinstance(decision, Mapping):
            continue
        cid = str(decision.get("candidate_id") or "")
        candidate = records.get(cid)
        status = str(decision.get("status") or decision.get("decision") or "").lower()
        status = {"accept": "accepted", "reject": "rejected"}.get(status, status)
        version = decision.get("decision_version", 1)
        if (not candidate or status not in {"accepted", "delivered", "rejected"}
                or type(version) is not int or not 1 <= version < 2**63 - 1):
            continue
        old = db.execute(
            """SELECT status,decision_version FROM current_feedback
               WHERE run_id=? AND candidate_id=? AND decision_version IS NOT NULL""", (run_id, cid)).fetchone()
        previous = old["status"] if old else None
        if previous == "delivered":
            continue  # a confirmed external delivery is a fact
        if old and status == "delivered" and "decision_version" not in decision:
            # An unversioned transport receipt supersedes the latest judgement.
            # The final signed SQLite integer is reserved for this transition.
            version = old["decision_version"] + 1
        if old and version <= old["decision_version"]:
            continue
        anchors = decision.get("anchor_refs", [])
        if not isinstance(anchors, list) or not all(isinstance(a, str) for a in anchors):
            continue
        families = list(dict.fromkeys(candidate.get("family_ids", [])))
        pair = candidate.get("pair_key")
        append(db, at=at, status=status, pair_key=pair, run_id=run_id, candidate_id=cid,
               version=version, agent=agent, family_ids=families, anchor_refs=anchors,
               evidence_ids=[candidate.get("left_evidence_id"), candidate.get("right_evidence_id")],
               recall_channels=candidate.get("retrieval", {}).get("channels", []),
               reason_code=str(decision.get("reason_code") or "MODEL_REJECT_OTHER"))
        for family in families:
            _count_family(db, family, at, previous, status)
        if status == "delivered" and pair:
            # Rejections are channel-specific. A delivery applies to the same
            # two evidence families even if a future recall uses another channel.
            canonical = pair_family_key(*families) if len(families) == 2 else None
            db.execute("""INSERT OR IGNORE INTO delivered_connections(
                              pair_key,canonical_ref,observed_at,metadata_json)
                          VALUES(?,?,?,?)""",
                       (pair, canonical, at, json.dumps({"run_id": run_id, "agent": agent})))
        changed = True
    for row in db.execute("SELECT status FROM current_feedback WHERE run_id=? AND decision_version IS NOT NULL",
                          (run_id,)):
        totals["seen"] += 1
        totals["rejected" if row[0] == "rejected" else "accepted"] += 1
    if changed:
        project(db)
        meta.update({f"model_{k}_count": v for k, v in totals.items()}, completed_at=at)
        db.execute("UPDATE retrieval_runs SET metadata_json=? WHERE retrieval_run_id=?",
                   (json.dumps(meta, ensure_ascii=False), run_id))
    return totals
