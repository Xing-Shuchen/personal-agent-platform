"""Data lifecycle operations: forget/purge, portable export, observation promotion,
and mandatory citation verification (SPEC v0.11 §5.3, §6.8, §7.2).
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import tarfile
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

try:
    from . import bronze, db, payments, snapshot
    from .schema import build_record
    from .security import AnchorVault
except ImportError:  # pragma: no cover
    import bronze  # type: ignore[no-redef]
    import db  # type: ignore[no-redef]
    import payments
    import snapshot  # type: ignore[no-redef]
    from schema import build_record  # type: ignore[no-redef]
    from security import AnchorVault  # type: ignore[no-redef]


_CITATION_RE = re.compile(
    r"\[ref:\s*([a-z]{3,6}_[0-9A-HJKMNP-TV-Z]{26})(?:\s*\|\s*(\d{4}-\d{2}-\d{2}))?(?:\s*\|\s*Tier([1-5]))?\s*\]"
)


def forget_records(
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    *,
    record_id: str | None = None,
    domain: str | None = None,
    before: str | None = None,
    purge_bronze: bool = False,
    vault: AnchorVault | None = None,
) -> dict[str, Any]:
    """Soft-tombstone or hard-purge records across Bronze, Silver, and Gold (§6.8.1)."""
    if not record_id and not domain:
        raise ValueError("Must specify either record_id or domain")
    if conn.in_transaction:
        raise ValueError("Finish pending writes before forgetting records")

    # A hidden record is still eligible for physical erasure.
    where = [] if purge_bronze else ["status != 'tombstoned'"]
    params: list[Any] = []
    if record_id:
        where.append("record_id = ?")
        params.append(record_id)
    if domain:
        where.append("domain = ?")
        params.append(domain)
    if before:
        where.append("logical_date < ?")
        params.append(before)

    key = hashlib.sha256(json.dumps([record_id, domain, before, purge_bronze]).encode()).hexdigest()
    job = _commit_forget(layout, conn, where, params, key, purge_bronze)
    if job is None:
        return {"status": "not_matched", "matched": 0, "tombstoned": 0, "bronze_purged": 0}
    if job["vacuum_pending"]:
        conn.execute("VACUUM")
        with conn:
            conn.execute("UPDATE forget_maintenance SET vacuum_pending=0 WHERE id=?", (job["id"],))
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        snap = snapshot.compile_panorama_snapshot(layout, conn, vault=vault)
        conn.execute("DELETE FROM forget_maintenance WHERE id=?", (job["id"],))
    return {
        "status": "purged" if purge_bronze else "tombstoned",
        "matched": job["matched"], "tombstoned": job["matched"], "bronze_purged": job["bronze_purged"],
        "resumed": job["resumed"], "snapshot_recompiled": True, "snapshot_compile_ms": snap["compile_ms"],
    }


def _commit_forget(
    layout: db.PDSLayout, conn: sqlite3.Connection, where: list[str], params: list[Any],
    key: str, purge_bronze: bool,
) -> dict[str, Any] | None:
    # Hold the write lock from selection through compaction. A concurrent purge
    # must see the survivors' new anchors before it can plan its own edits.
    has_search = layout.search_db.is_file()
    with ExitStack() as attached:
        if has_search:
            conn.execute("ATTACH DATABASE ? AS gold", (str(layout.search_db),))
            attached.callback(conn.execute, "DETACH DATABASE gold")
        if purge_bronze:
            conn.execute("ATTACH DATABASE ? AS bronze_guard", (str(layout.tombstones_db),))
            attached.callback(conn.execute, "DETACH DATABASE bronze_guard")

        with conn, ExitStack() as undo:
            conn.execute("BEGIN IMMEDIATE")
            # A retry must finish the original batch, not erase new arrivals
            # that now happen to match the same domain or date range.
            pending = conn.execute("SELECT * FROM forget_maintenance WHERE request_key=?", (key,)).fetchone()
            if pending:
                return {**dict(pending), "resumed": True}
            rows = conn.execute(
                "SELECT record_id, dedup_key, source_raw_ref FROM records WHERE " + " AND ".join(where),
                params,
            ).fetchall()
            if not rows:
                return None

            targets = {r["record_id"]: r["source_raw_ref"] for r in rows}
            # Domain purges and rebases can each exceed SQLite's variable limit.
            ids = json.dumps(list(targets))
            selected = "SELECT value FROM json_each(:ids)"
            linked_payments = conn.execute(
                f"SELECT DISTINCT primary_record_id FROM record_links WHERE link_type='enrichment_item' "
                f"AND linked_record_id IN ({selected})", {"ids": ids},
            ).fetchall()
            edits = bronze.plan_purge(layout.root, conn, targets) if purge_bronze else []
            bronze.rebase_step_sources(conn, edits)
            moved = {rid: move for edit in edits for rid, move in edit.moved.items()}
            upgraded = {rid: key for edit in edits for rid, key in edit.legacy_keys.items()}
            if moved:
                conn.executemany(
                    "UPDATE records SET source_raw_ref = ?, dedup_key = COALESCE(?, dedup_key) WHERE record_id = ?",
                    [(move.ref, upgraded.get(rid), rid) for rid, move in moved.items()],
                )
                conn.executemany(
                    "INSERT OR IGNORE INTO bronze_units (record_id, digest) VALUES (?, ?)",
                    [(rid, move.digest) for rid, move in moved.items() if move.digest],
                )

            if has_search:
                changed = json.dumps(list(moved))
                for table in ("records_fts", "records_vec"):
                    conn.execute(f"DELETE FROM gold.{table} WHERE record_id IN ({selected})", {"ids": ids})
                    if moved:
                        conn.execute(
                            f"UPDATE gold.{table} SET raw_ref = (SELECT r.source_raw_ref FROM records r "
                            f"WHERE r.record_id = {table}.record_id) WHERE record_id IN ({selected})",
                            {"ids": changed},
                        )

            if purge_bronze:
                now = datetime.now(timezone.utc).isoformat(timespec="seconds")
                conn.executemany(
                    "INSERT OR IGNORE INTO bronze_guard.tombstones (dedup_key, purged_at, reason) "
                    "VALUES (?, ?, 'user_forget')",
                    [(upgraded.get(r["record_id"], r["dedup_key"]), now) for r in rows],
                )
                conn.execute(
                    f"DELETE FROM record_links WHERE primary_record_id IN ({selected}) "
                    f"OR linked_record_id IN ({selected})", {"ids": ids},
                )
                conn.execute(f"DELETE FROM records WHERE record_id IN ({selected})", {"ids": ids})
                for edit in edits:
                    bronze.replace_source(edit.path, edit.before, edit.after)
                    undo.callback(bronze.replace_source, edit.path, edit.after, edit.before)
            else:
                conn.execute(
                    f"UPDATE records SET status='tombstoned' WHERE record_id IN ({selected})", {"ids": ids},
                )

            for (payment_id,) in linked_payments:
                payments.refresh_items(conn, payment_id)

            job = {"request_key": key, "matched": len(rows), "bronze_purged": len(rows) if purge_bronze else 0,
                   "vacuum_pending": int(purge_bronze), "resumed": False}
            job["id"] = conn.execute(
                "INSERT INTO forget_maintenance (request_key,matched,bronze_purged,vacuum_pending) "
                "VALUES (:request_key,:matched,:bronze_purged,:vacuum_pending)", job,
            ).lastrowid
            # Keep file undo actions armed until all three databases commit.
            conn.commit()
            undo.pop_all()
            return job


def promote_observation(
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    observation_id: str,
    *,
    approve: bool = True,
    tz_name: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Commit a review and its actual record reference as a single decision."""
    if conn.in_transaction:
        raise ValueError("review requires an idle connection")
    desired = "approved" if approve else "rejected"
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM staging_observations WHERE observation_id = ?", (observation_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"Observation not found: {observation_id}")
        if row["status"] not in ("pending", desired):
            raise ValueError(f"Observation already {row['status']}")
        record_id = None
        if approve:
            record_id = _confirmed_record(layout, conn, row, tz_name)
        if row["status"] == "pending":
            conn.execute(
                """UPDATE staging_observations SET status=?, promoted_record_id=?, reviewed_at=?
                   WHERE observation_id=? AND status='pending'""",
                (desired, record_id, datetime.now(ZoneInfo(tz_name)).isoformat(timespec="seconds"), observation_id),
            )
        elif approve and row["promoted_record_id"] != record_id:
            # Repair a pre-upgrade dangling pointer without changing the decision.
            conn.execute("UPDATE staging_observations SET promoted_record_id=? WHERE observation_id=?",
                         (record_id, observation_id))

    result = {"observation_id": observation_id, "status": desired}
    if approve:
        result["promoted_record_id"] = record_id
        db.rebuild_search_index(conn, layout.search_db)
    return result


def _confirmed_record(layout: db.PDSLayout, conn: sqlite3.Connection, row: sqlite3.Row, tz_name: str) -> str:
    observation_id = row["observation_id"]
    payload = json.loads(row["payload_json"] or "{}")
    rec = build_record(
        domain=row["domain"],
        entity_type=str(payload.get("entity_type") or "confirmed_observation"),
        occurred_at=row["proposed_at"],
        source_system="agent_observation_confirmed",
        source_channel="manual_confirmation",
        native_id=observation_id,
        source_raw_ref=f"silver/staging_observations#{observation_id}",
        sensitivity=str(payload.get("sensitivity") or "L2"),
        authority_tier=4,  # User-confirmed observation promoted to Tier 4
        confidence=1.0,
        redacted_summary=row["summary"],
        payload=payload,
        tags=["confirmed-observation", row["domain"]],
        tz_name=tz_name,
    )
    if row["status"] == "pending":
        inserted, action = db.insert_record(conn, rec, tombstones_db=layout.tombstones_db, commit=False)
        if inserted:
            return rec["record_id"]
        if action != "duplicate_ignored":
            raise ValueError(f"Observation was not promoted: {action}")
    existing = conn.execute(
        """SELECT record_id FROM records WHERE dedup_key=? AND source_native_id=?
           AND source_system='agent_observation_confirmed' AND status='active'""",
        (rec["governance"]["dedup_key"], observation_id),
    ).fetchone()
    if not existing:
        raise ValueError("Observation has no active confirmed record")
    return existing["record_id"]


def export_portable_bundle(
    layout: db.PDSLayout,
    dest_path: Path,
    *,
    include_bronze: bool = True,
    encrypt_age_pubkey: str | None = None,
) -> dict[str, Any]:
    """Export zero-vendor-lock-in portable archive (§6.8.2)."""
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tar_target = dest if not encrypt_age_pubkey else dest.with_suffix(dest.suffix + ".tmp.tar.gz")

    members = ["config", "silver", "gold"]
    if include_bronze:
        members.append("bronze")

    file_count = 0
    with tarfile.open(tar_target, "w:gz") as tf:
        for name in members:
            sub = layout.root / name
            if sub.exists():
                for p in sorted(sub.rglob("*")):
                    if p.is_file():
                        arcname = str(Path("pds_bundle") / p.relative_to(layout.root))
                        tf.add(p, arcname=arcname)
                        file_count += 1

    encrypted = False
    if encrypt_age_pubkey:
        age_bin = shutil.which("age")
        if not age_bin:
            tar_target.unlink(missing_ok=True)
            raise RuntimeError("`age` binary not found in PATH for --encrypt-age")
        subprocess.run(
            [age_bin, "-r", encrypt_age_pubkey, "-o", str(dest), str(tar_target)],
            check=True,
        )
        tar_target.unlink(missing_ok=True)
        encrypted = True

    return {
        "bundle_path": str(dest),
        "file_count": file_count,
        "encrypted_with_age": encrypted,
        "bytes": dest.stat().st_size,
    }


def verify_citations(conn: sqlite3.Connection, response_text: str) -> dict[str, Any]:
    """Verify 100% existence & metadata consistency of `[ref: <id> | <date> | Tier<N>]` (§5.3.1, §7.2)."""
    matches = _CITATION_RE.findall(response_text)
    verified: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []

    for rec_id, cited_date, cited_tier in matches:
        row = conn.execute(
            "SELECT record_id, logical_date, authority_tier, status FROM records WHERE record_id = ?",
            (rec_id,),
        ).fetchone()
        if row is None or row["status"] == "tombstoned":
            failures.append({"record_id": rec_id, "error": "record_not_found"})
            continue
        mismatches = []
        if cited_date and row["logical_date"] != cited_date:
            mismatches.append(f"date mismatch: cited={cited_date}, actual={row['logical_date']}")
        if cited_tier and int(row["authority_tier"]) != int(cited_tier):
            mismatches.append(f"tier mismatch: cited=Tier{cited_tier}, actual=Tier{row['authority_tier']}")
        if mismatches:
            failures.append({"record_id": rec_id, "error": "; ".join(mismatches)})
        else:
            verified.append({"record_id": rec_id, "logical_date": row["logical_date"], "tier": int(row["authority_tier"])})

    total = len(matches)
    return {
        "total_citations": total,
        "verified_count": len(verified),
        "failure_count": len(failures),
        "accuracy_rate": round(len(verified) / total, 4) if total else 1.0,
        "all_valid": len(failures) == 0,
        "failures": failures,
    }
