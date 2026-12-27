"""Bind gated proactive replies and learned delivery state to the actual run."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from . import gate
from .cognition import Index, default_index


def complete(root: Path, agent: str, request: dict[str, Any], index_path: Path) -> dict[str, Any]:
    rid = request.get("run_id")
    verdict = gate.decision_for_run(agent, rid, root / gate.DEFAULT_DB)
    reason = None if verdict and verdict.allowed else ("gate-denied" if verdict else "missing-gate")
    reply = request.get("model_reply") or "NO_REPLY"
    try:
        envelope = json.loads(reply) if isinstance(reply, str) else reply
    except (TypeError, json.JSONDecodeError):
        envelope = None
    decisions = envelope.get("decisions") if isinstance(envelope, dict) else None
    # Model judgement can accept an item. Only a transport receipt confirms it.
    judgements = []
    for item in decisions if isinstance(decisions, list) else []:
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or item.get("decision")).lower() == "delivered":
            item = dict(item, status="accepted")
        judgements.append(item)
    index = None
    verified = False
    candidate = verdict.get("candidate_id") if verdict else None
    try:
        if not index_path.is_file():
            raise FileNotFoundError(index_path)
        index = Index(index_path)
        row = index.db.execute(
            "SELECT metadata_json FROM retrieval_runs WHERE retrieval_run_id=?", (rid,)).fetchone()
        pack = json.loads(row[0]) if row else {}
        ids = {item["candidate_id"] for item in pack.get("candidate_records", [])
               if isinstance(item, dict) and isinstance(item.get("candidate_id"), str)}
        if not ids:
            reason = "no-candidates"
        elif pack.get("kind") != agent or (not reason and candidate not in ids):
            reason = "candidate-mismatch"
        elif not reason:
            verified = True
        feedback = index.complete_retrieval(run_id=rid, agent=agent, decisions=judgements)
    except (FileNotFoundError, sqlite3.OperationalError):
        # A failed learning write must not invalidate an already verified
        # candidate. A missing pack, however, cannot authorize a message.
        feedback = {"state": "skipped"}
    finally:
        if index is not None:
            index.close()
    metadata = {"context_pack": True, "retrieval_feedback": feedback}
    if verified:
        metadata["gate_candidate_id"] = candidate
    else:
        metadata["silence_enforced"] = reason or "missing-pack"
        reply = "NO_REPLY"
    return {"status": "success", "response": reply, "metadata": metadata}


def confirm(root: Path, agent: str, run_id: str) -> None:
    verdict = gate.decision_for_run(agent, run_id, root / gate.DEFAULT_DB)
    if not verdict or not verdict.allowed or not verdict.get("candidate_id"):
        return
    vault = Path(os.environ.get("PAP_VAULT", Path.home() / "Documents/Obsidian")).expanduser()
    path = default_index(vault)
    if not path.is_file():
        return
    index = Index(path)
    try:
        index.complete_retrieval(run_id=run_id, agent=agent, decisions=[
            {"candidate_id": verdict["candidate_id"], "status": "delivered"}])
    finally:
        index.close()
