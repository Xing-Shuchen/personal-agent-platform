"""Shared lifecycle of native book records and their local corrections."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable
from enum import Enum
from typing import Any

from .knowledge import supersede_pending_for_trace
from .pipeline import _repair_trace_index_best_effort
from .store import Library, LibrarianError, _json, _now


def _revise(lib: Library, owner_id: str, prior: dict[str, Any], *,
            fields: dict[str, Any] | None = None, asset: dict[str, Any] | None = None,
            status: str = "active", reason: str, source_id: str) -> dict[str, Any]:
    revised = json.loads(_json(prior))
    revised.update({"revision": prior["revision"] + 1,
                    "supersedes_revision": prior["revision"],
                    "created_at": _now(), "status": status})
    if fields:
        revised.update(fields)
    if asset:
        revised["source"]["raw_payload"] = asset
        revised["provenance"] = [asset]
    lib._put(revised)
    supersede_pending_for_trace(lib, owner_id, prior, revised)
    lib._event(owner_id, "reading.trace.corrected", "reading_trace", revised["id"],
               revised["revision"], {"trace_id": revised["id"],
               "previous_revision": prior["revision"], "revision": revised["revision"],
               "reason": reason}, source_id)
    return revised


class NativeRecords(Enum):
    KOODO = ("Koodo", "koodo_native_records", "note_key")
    WEREAD = ("WeRead", "weread_native_records", "record_key")

    def __init__(self, label: str, table: str, key: str):
        self.label = label
        self.table = table
        self.key = key
        self.where = f"WHERE owner_id=? AND source_id=? AND {key}=?"

    def _finish(self, lib: Library, row: sqlite3.Row, state: str) -> None:
        lib.db.execute(
            f"UPDATE {self.table} SET state=?,pending_sha256=NULL,pending_asset=NULL {self.where}",
            (state, row["owner_id"], row["source_id"], row[self.key]))

    def replay(self, lib: Library, row: sqlite3.Row, digest: str) -> str | None:
        if row["state"] == "pending" and row["pending_sha256"] == digest:
            return "pending"
        if row["accepted_sha256"] != digest:
            return None
        if row["state"] == "deleted":
            # A locally retained correction stays active while its source is absent.
            trace = lib.get(row["owner_id"], "ReadingTrace", row["trace_id"])
            if trace["status"] == "superseded":
                return None
        if row["state"] != "active":
            self._finish(lib, row, "active")
        return "unchanged"

    def remove(self, lib: Library, row: sqlite3.Row,
               matches: Callable[[Library, dict], bool]) -> str:
        owner, source = row["owner_id"], row["source_id"]
        prior = lib.get(owner, "ReadingTrace", row["trace_id"])
        if row["state"] == "pending" or not matches(lib, prior):
            # A pending deletion has no source asset. Give each disappearance
            # its own review digest, stable across repeats of the same snapshot.
            if row["state"] != "pending" or row["pending_asset"] is not None:
                digest = hashlib.sha256(uuid.uuid4().bytes).hexdigest()
                lib.db.execute(
                    f"UPDATE {self.table} SET state='pending',pending_sha256=?,pending_asset=NULL {self.where}",
                    (digest, owner, source, row[self.key]))
            return "pending"
        _revise(lib, owner, prior, status="superseded",
                reason=f"{self.label} source record removed", source_id=source)
        self._finish(lib, row, "deleted")
        return "deleted"

    def pending(self, lib: Library, owner_id: str) -> list[dict[str, Any]]:
        if not owner_id:
            raise LibrarianError("VALIDATION_FAILED", "trusted owner required")
        rows = lib.db.execute(
            f"SELECT n.source_id,n.{self.key},n.trace_id,n.pending_sha256,r.revision AS trace_revision, "
            f"n.pending_asset IS NULL AS removal FROM {self.table} n JOIN records r "
            "ON r.owner_id=n.owner_id AND r.id=n.trace_id AND r.model='ReadingTrace' AND r.current=1 "
            f"WHERE n.owner_id=? AND n.state='pending' ORDER BY n.source_id,n.{self.key}", (owner_id,))
        result = []
        for row in rows:
            item = dict(row)
            if item.pop("removal"):
                item["conflict_type"] = "deletion"
            result.append(item)
        return result

    def reconcile(self, lib: Library, owner_id: str, source_id: str, key: str,
                  revision: int, accept_source: bool, digest: str | None,
                  read_fields: Callable[[sqlite3.Row, dict], dict]) -> dict[str, Any]:
        if not isinstance(accept_source, bool):
            raise LibrarianError("VALIDATION_FAILED", "explicit source decision required")
        with lib.transaction():
            row = lib.db.execute(f"SELECT * FROM {self.table} {self.where}",
                                 (owner_id, source_id, key)).fetchone()
            if row is None:
                raise LibrarianError("UNAUTHORIZED", "record not found for owner")
            if row["state"] != "pending":
                raise LibrarianError("INVALID_STATE_TRANSITION", "record has no pending change")
            prior = lib.get(owner_id, "ReadingTrace", row["trace_id"])
            if prior["revision"] != revision or not digest or row["pending_sha256"] != digest:
                raise LibrarianError("REVISION_CONFLICT", "source or local revision changed; refresh it")
            if row["pending_asset"] is None:
                revised = _revise(
                    lib, owner_id, prior, status="superseded" if accept_source else "active",
                    reason=f"{self.label} source removal " + ("accepted" if accept_source else "declined"),
                    source_id=source_id)
                self._finish(lib, row, "deleted")
            else:
                asset = json.loads(row["pending_asset"])
                if asset.get("sha256") != digest:
                    raise LibrarianError("REVISION_CONFLICT", "pending source asset changed")
                fields = read_fields(row, json.loads(lib._read_object(asset)))
                revised = _revise(
                    lib, owner_id, prior, fields=fields if accept_source else None, asset=asset,
                    reason=f"{self.label} source edit " + ("accepted" if accept_source
                                                           else "linked; user correction retained"),
                    source_id=source_id)
                lib.db.execute(
                    f"UPDATE {self.table} SET accepted_sha256=pending_sha256,state='active',"
                    f"pending_sha256=NULL,pending_asset=NULL {self.where}", (owner_id, source_id, key))
        _repair_trace_index_best_effort(lib, owner_id)
        return revised
