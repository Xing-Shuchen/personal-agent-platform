"""Data lifecycle operations: forget/purge, portable export, observation promotion,
and mandatory citation verification (SPEC v0.11 §5.3, §6.8, §7.2).
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
import tarfile
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

try:
    from . import db, snapshot
    from .schema import build_record
    from .security import AnchorVault
except ImportError:  # pragma: no cover
    import db  # type: ignore[no-redef]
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

    where = ["status != 'tombstoned'"]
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

    rows = conn.execute(
        f"SELECT record_id, dedup_key, source_raw_ref FROM records WHERE {' AND '.join(where)}",
        params,
    ).fetchall()
    if not rows:
        return {"matched": 0, "tombstoned": 0, "bronze_purged": 0}

    ids = [r["record_id"] for r in rows]
    placeholders = ",".join("?" for _ in ids)
    conn.execute(f"UPDATE records SET status = 'tombstoned' WHERE record_id IN ({placeholders})", ids)
    conn.commit()

    # Physically delete from Gold search index
    if layout.search_db.is_file():
        sconn = db.connect_search(layout.search_db)
        try:
            sconn.execute(f"DELETE FROM records_fts WHERE record_id IN ({placeholders})", ids)
            sconn.execute(f"DELETE FROM records_vec WHERE record_id IN ({placeholders})", ids)
            sconn.commit()
        finally:
            sconn.close()

    bronze_purged = 0
    if purge_bronze:
        # Record dedup_key hashes in bronze/.tombstones.db to block re-ingestion
        for r in rows:
            db.add_tombstone_dedup_key(layout.tombstones_db, r["dedup_key"])
            rel_path_str, _, anchor = str(r["source_raw_ref"]).partition("#")
            bpath = (layout.root / rel_path_str).resolve()
            if not bpath.is_file() or not str(bpath).startswith(str(layout.bronze_dir.resolve())):
                continue
            m = re.match(r"L(\d+)$", anchor)
            if m and bpath.suffix.lower() in (".jsonl", ".csv"):
                line_idx = int(m.group(1)) - 1
                lines = bpath.read_text(encoding="utf-8", errors="replace").splitlines()
                if 0 <= line_idx < len(lines):
                    lines[line_idx] = ""
                    bpath.write_text("\n".join(ln for ln in lines if ln) + "\n", encoding="utf-8")
                    bronze_purged += 1
            else:
                bpath.unlink(missing_ok=True)
                bronze_purged += 1

        # Permanently delete tombstoned rows and VACUUM free pages
        conn.execute(f"DELETE FROM record_links WHERE primary_record_id IN ({placeholders}) OR linked_record_id IN ({placeholders})", ids + ids)
        conn.execute(f"DELETE FROM records WHERE record_id IN ({placeholders})", ids)
        conn.commit()
        conn.execute("VACUUM")

    # Recompile PANORAMA_SNAPSHOT.md immediately
    snap = snapshot.compile_panorama_snapshot(layout, conn, vault=vault)
    return {
        "matched": len(rows),
        "tombstoned": len(rows),
        "bronze_purged": bronze_purged,
        "snapshot_recompiled": True,
        "snapshot_compile_ms": snap["compile_ms"],
    }


def promote_observation(
    layout: db.PDSLayout,
    conn: sqlite3.Connection,
    observation_id: str,
    *,
    approve: bool = True,
    tz_name: str = "Asia/Shanghai",
) -> dict[str, Any]:
    """Approve or reject a Tier-5 staging observation (§5.3.4)."""
    row = conn.execute(
        "SELECT * FROM staging_observations WHERE observation_id = ?",
        (observation_id,),
    ).fetchone()
    if row is None:
        raise KeyError(f"Observation not found: {observation_id}")
    now_iso = datetime.now(ZoneInfo(tz_name)).isoformat(timespec="seconds")
    if not approve:
        conn.execute(
            "UPDATE staging_observations SET status = 'rejected', reviewed_at = ? WHERE observation_id = ?",
            (now_iso, observation_id),
        )
        conn.commit()
        return {"observation_id": observation_id, "status": "rejected"}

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
    db.insert_record(conn, rec, tombstones_db=layout.tombstones_db)
    conn.execute(
        """
        UPDATE staging_observations
        SET status = 'approved', promoted_record_id = ?, reviewed_at = ?
        WHERE observation_id = ?
        """,
        (rec["record_id"], now_iso, observation_id),
    )
    conn.commit()
    db.rebuild_search_index(conn, layout.search_db)
    return {
        "observation_id": observation_id,
        "status": "approved",
        "promoted_record_id": rec["record_id"],
    }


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
