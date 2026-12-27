"""pds-mcp standard read-only tool interface & stdio JSON-RPC server
(SPEC v0.11 §5.1.2, §6.3, §6.7).

Exposes all 6 tools:
1. pds_query_sql
2. pds_search_hybrid
3. pds_get_record_lineage
4. pds_check_calendar_freebusy
5. pds_render_local_draft
6. pds_propose_observation
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

try:
    from . import db
    from .schema import SENSITIVITY_RANK, generate_ulid, parse_iso_datetime
    from .security import (
        AnchorVault,
        EgressGateway,
        PolicyViolationError,
        SecretScanner,
        sanitize_external_email_text,
    )
except ImportError:  # pragma: no cover
    import db  # type: ignore[no-redef]
    from schema import SENSITIVITY_RANK, generate_ulid, parse_iso_datetime  # type: ignore[no-redef]
    from security import (  # type: ignore[no-redef]
        AnchorVault,
        EgressGateway,
        PolicyViolationError,
        SecretScanner,
        sanitize_external_email_text,
    )


_FORBIDDEN_SQL_RE = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|ATTACH|DETACH|PRAGMA|VACUUM|REINDEX)\b",
    re.IGNORECASE,
)


class PDSMCPToolbox:
    """Enforces Session Profiles, ?mode=ro, 5s timeout, 200-row cap, Egress audit & Circuit Breaker."""

    def __init__(
        self,
        layout: db.PDSLayout,
        *,
        vault: AnchorVault | None = None,
        gateway: EgressGateway | None = None,
        query_timeout_s: float = 5.0,
        max_rows_cap: int = 200,
    ) -> None:
        self.layout = layout
        self.vault = vault
        self.scanner = SecretScanner(layout.secret_patterns_toml)
        self.gateway = gateway or EgressGateway(
            layout.audit_egress_log,
            policy_path=layout.egress_policy_yaml,
            scanner=self.scanner,
            vault=vault,
        )
        self.query_timeout_s = query_timeout_s
        self.max_rows_cap = max_rows_cap

    def _open_ro_core(self) -> sqlite3.Connection:
        conn = db.connect_core(self.layout.core_db, read_only=True)
        deadline = time.monotonic() + self.query_timeout_s

        def _progress() -> int:
            return 1 if time.monotonic() > deadline else 0

        conn.set_progress_handler(_progress, 1000)
        return conn

    # ------------------------------------------------------------------
    # Tool 1: pds_query_sql
    # ------------------------------------------------------------------
    def pds_query_sql(
        self,
        sql: str,
        *,
        max_rows: int = 200,
        session_profile: str = "Profile_A",
    ) -> dict[str, Any]:
        self.gateway.check_profile_tool(session_profile, "pds_query_sql")
        cleaned = sql.strip().rstrip(";")
        if not cleaned or not re.match(r"^(SELECT|WITH)\b", cleaned, re.IGNORECASE):
            raise PolicyViolationError("pds_query_sql only allows read-only SELECT / WITH queries")
        if _FORBIDDEN_SQL_RE.search(cleaned) or ";" in cleaned:
            raise PolicyViolationError("pds_query_sql rejected forbidden SQL keyword or multi-statement")

        cap = max(1, min(int(max_rows), self.max_rows_cap))
        conn = self._open_ro_core()
        try:
            cur = conn.execute(cleaned)
            cols = [d[0] for d in (cur.description or [])]
            fetched = cur.fetchmany(cap + 1)
            truncated = len(fetched) > cap
            rows = [dict(zip(cols, r)) for r in fetched[:cap]]
        finally:
            conn.close()

        domains = sorted({str(r["domain"]) for r in rows if "domain" in r and r["domain"]}) or ["silver_sql"]
        max_sens = "L3" if any(r.get("sensitivity") == "L3" for r in rows) else "L2"
        serialized = json.dumps({"columns": cols, "rows": rows, "truncated": truncated}, ensure_ascii=False)
        safe_json, audit = self.gateway.sanitize_and_audit(
            serialized,
            session_profile=session_profile,
            tool_name="pds_query_sql",
            domains_accessed=domains,
            max_sensitivity=max_sens,
        )
        result = json.loads(safe_json)
        result["row_count"] = len(result["rows"])
        result["audit_id"] = audit["audit_id"]
        return result

    # ------------------------------------------------------------------
    # Tool 2: pds_search_hybrid (FTS5 BM25 + Cosine Vector)
    # ------------------------------------------------------------------
    def pds_search_hybrid(
        self,
        query: str,
        *,
        domains: list[str] | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        top_k: int = 10,
        session_profile: str = "Profile_A",
    ) -> dict[str, Any]:
        profile = self.gateway.check_profile_tool(session_profile, "pds_search_hybrid")
        max_allowed_rank = SENSITIVITY_RANK[profile["max_sensitivity"]]
        k = max(1, min(int(top_k), 50))

        sconn = db.connect_search(self.layout.search_db, read_only=True)
        try:
            # 1. BM25 FTS5 candidates
            tokens = re.findall(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]", query)
            bm25_scores: dict[str, float] = {}
            if tokens:
                fts_q = " OR ".join(f'"{t}"' for t in tokens[:16])
                try:
                    fts_rows = sconn.execute(
                        """
                        SELECT record_id, bm25(records_fts) AS score
                        FROM records_fts
                        WHERE records_fts MATCH ?
                        ORDER BY score ASC
                        LIMIT 100
                        """,
                        (fts_q,),
                    ).fetchall()
                    for r in fts_rows:
                        # SQLite bm25 is negative (more negative = better)
                        bm25_scores[r["record_id"]] = 1.0 / (1.0 + max(0.0, -float(r["score"])) * 0.1)
                        bm25_scores[r["record_id"]] = max(0.0, -float(r["score"]))
                except sqlite3.OperationalError:
                    pass

            # Normalize BM25
            max_bm = max(bm25_scores.values()) if bm25_scores else 1.0
            if max_bm <= 0:
                max_bm = 1.0

            # 2. Vector similarity over filtered domain/date/sensitivity
            q_vec = db.compute_hashed_embedding(query)
            where = ["1=1"]
            params: list[Any] = []
            if domains:
                placeholders = ",".join("?" for _ in domains)
                where.append(f"domain IN ({placeholders})")
                params.extend(domains)
            if date_from:
                where.append("logical_date >= ?")
                params.append(date_from)
            if date_to:
                where.append("logical_date <= ?")
                params.append(date_to)

            vec_rows = sconn.execute(
                f"SELECT * FROM records_vec WHERE {' AND '.join(where)}",
                params,
            ).fetchall()

            scored: list[tuple[float, dict[str, Any]]] = []
            for r in vec_rows:
                if SENSITIVITY_RANK.get(r["sensitivity"], 99) > max_allowed_rank:
                    continue
                v = json.loads(r["vec_json"])
                cos = max(0.0, db.cosine_similarity(q_vec, v))
                bm = bm25_scores.get(r["record_id"], 0.0) / max_bm
                combined = 0.55 * bm + 0.45 * cos
                if combined <= 0.0:
                    continue
                summary = str(r["summary"])
                if r["domain"] == "email":
                    summary = sanitize_external_email_text(summary)
                scored.append((
                    combined,
                    {
                        "record_id": r["record_id"],
                        "domain": r["domain"],
                        "logical_date": r["logical_date"],
                        "sensitivity": r["sensitivity"],
                        "authority_tier": int(r["authority_tier"]),
                        "raw_ref": r["raw_ref"],
                        "score": round(combined, 4),
                        "snippet": summary,
                    },
                ))
        finally:
            sconn.close()

        scored.sort(key=lambda x: x[0], reverse=True)
        hits = [item for _, item in scored[:k]]
        doms = sorted({h["domain"] for h in hits}) or (domains or ["search"])
        max_sens = "L0"
        for h in hits:
            if SENSITIVITY_RANK.get(h["sensitivity"], 0) > SENSITIVITY_RANK[max_sens]:
                max_sens = h["sensitivity"]

        serialized = json.dumps({"query": query, "hits": hits}, ensure_ascii=False)
        safe_json, audit = self.gateway.sanitize_and_audit(
            serialized,
            session_profile=session_profile,
            tool_name="pds_search_hybrid",
            domains_accessed=doms,
            max_sensitivity=max_sens,
        )
        out = json.loads(safe_json)
        out["audit_id"] = audit["audit_id"]
        return out

    # ------------------------------------------------------------------
    # Tool 3: pds_get_record_lineage
    # ------------------------------------------------------------------
    def pds_get_record_lineage(
        self,
        record_id: str,
        *,
        session_profile: str = "Profile_A",
    ) -> dict[str, Any]:
        self.gateway.check_profile_tool(session_profile, "pds_get_record_lineage")
        conn = self._open_ro_core()
        try:
            row = conn.execute(
                "SELECT * FROM records WHERE record_id = ? AND status != 'tombstoned'",
                (record_id,),
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise KeyError(f"Record not found or tombstoned: {record_id}")

        raw_ref = str(row["source_raw_ref"])
        rel_path_str, _, anchor = raw_ref.partition("#")
        bronze_path = (self.layout.root / rel_path_str).resolve()
        excerpt = ""
        if bronze_path.is_file() and str(bronze_path).startswith(str(self.layout.root.resolve())):
            lines = bronze_path.read_text(encoding="utf-8", errors="replace").splitlines()
            m = re.match(r"L(\d+)(?:-L(\d+))?", anchor)
            if m:
                start = max(1, int(m.group(1)) - 2)
                end = min(len(lines), int(m.group(2) or m.group(1)) + 2)
                excerpt = "\n".join(f"L{i}: {lines[i - 1]}" for i in range(start, end + 1))
            else:
                excerpt = "\n".join(lines[:40])

        if row["domain"] == "email" and excerpt:
            excerpt = sanitize_external_email_text(excerpt)

        payload_obj = {
            "record_id": row["record_id"],
            "domain": row["domain"],
            "logical_date": row["logical_date"],
            "authority_tier": int(row["authority_tier"]),
            "raw_ref": raw_ref,
            "redacted_summary": row["redacted_summary"],
            "bronze_excerpt": excerpt,
        }
        if row["entity_type"] == "daily_health_summary":
            payload_obj["source_refs"] = json.loads(row["payload_json"]).get("source_refs", [raw_ref])
        safe_json, audit = self.gateway.sanitize_and_audit(
            json.dumps(payload_obj, ensure_ascii=False),
            session_profile=session_profile,
            tool_name="pds_get_record_lineage",
            domains_accessed=[row["domain"]],
            max_sensitivity=row["sensitivity"],
        )
        out = json.loads(safe_json)
        out["audit_id"] = audit["audit_id"]
        return out

    # ------------------------------------------------------------------
    # Tool 4: pds_check_calendar_freebusy
    # ------------------------------------------------------------------
    def pds_check_calendar_freebusy(
        self,
        start_iso: str,
        end_iso: str,
        *,
        session_profile: str = "Profile_A",
    ) -> dict[str, Any]:
        profile = self.gateway.check_profile_tool(session_profile, "pds_check_calendar_freebusy")
        start_dt = parse_iso_datetime(start_iso)
        end_dt = parse_iso_datetime(end_iso)
        start_ms = int(start_dt.timestamp() * 1000)
        end_ms = int(end_dt.timestamp() * 1000)

        conn = self._open_ro_core()
        try:
            rows = conn.execute(
                """
                SELECT record_id, occurred_at, ended_at, payload_json
                FROM records
                WHERE status = 'active' AND domain = 'calendar'
                  AND occurred_at_utc_ms <= ?
                ORDER BY occurred_at_utc_ms ASC
                """,
                (end_ms,),
            ).fetchall()
        finally:
            conn.close()

        busy_blocks: list[dict[str, Any]] = []
        for r in rows:
            ev_start = parse_iso_datetime(r["occurred_at"])
            ev_end = parse_iso_datetime(r["ended_at"]) if r["ended_at"] else ev_start
            if int(ev_end.timestamp() * 1000) < start_ms:
                continue
            p = json.loads(r["payload_json"] or "{}")
            if profile["calendar_mode"] == "freebusy_only":
                busy_blocks.append({
                    "status": "BUSY",
                    "start": r["occurred_at"],
                    "end": r["ended_at"] or r["occurred_at"],
                })
            else:
                busy_blocks.append({
                    "record_id": r["record_id"],
                    "status": "BUSY",
                    "start": r["occurred_at"],
                    "end": r["ended_at"] or r["occurred_at"],
                    "title": p.get("title"),
                    "location": p.get("location"),
                    "is_external_meeting": bool(p.get("is_external_meeting")),
                })

        sens = "L0" if profile["calendar_mode"] == "freebusy_only" else "L2"
        payload_obj = {
            "window_start": start_iso,
            "window_end": end_iso,
            "busy_count": len(busy_blocks),
            "busy_blocks": busy_blocks,
        }
        safe_json, audit = self.gateway.sanitize_and_audit(
            json.dumps(payload_obj, ensure_ascii=False),
            session_profile=session_profile,
            tool_name="pds_check_calendar_freebusy",
            domains_accessed=["calendar"],
            max_sensitivity=sens,
        )
        out = json.loads(safe_json)
        out["audit_id"] = audit["audit_id"]
        return out

    # ------------------------------------------------------------------
    # Tool 5: pds_render_local_draft (Offline L4 Backfill — Never Returns Plaintext!)
    # ------------------------------------------------------------------
    def pds_render_local_draft(
        self,
        template_markdown: str,
        output_filename: str,
        *,
        channel: str = "email_draft",
        session_profile: str = "Profile_A",
    ) -> dict[str, Any]:
        """Fill `{{TOKEN}}` locally from AnchorVault and write to disk; NEVER return filled text."""
        self.gateway.check_profile_tool(session_profile, "pds_render_local_draft")
        if channel not in ("email_draft", "doc"):
            raise ValueError("channel must be 'email_draft' or 'doc'")
        safe_name = Path(output_filename).name
        if not safe_name or safe_name in (".", ".."):
            raise ValueError(f"Invalid output_filename: {output_filename!r}")

        vault = self.vault or AnchorVault(self.layout.vault_db)
        filled_text, tokens_filled = vault.render_placeholders(template_markdown)
        dest_dir = self.layout.drafts_dir / channel
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / safe_name
        dest_path.write_text(filled_text, encoding="utf-8")
        try:
            os.chmod(dest_path, 0o600)
        except OSError:
            pass

        # Explicitly return only metadata — filled L4 plaintext stays strictly offline!
        return {
            "status": "draft_written_locally",
            "channel": channel,
            "output_path": str(dest_path),
            "tokens_filled_count": tokens_filled,
            "draft_sha256": hashlib.sha256(filled_text.encode("utf-8")).hexdigest(),
            "requires_human_review_and_send": True,
        }

    # ------------------------------------------------------------------
    # Tool 6: pds_propose_observation (Tier-5 Quarantine)
    # ------------------------------------------------------------------
    def pds_propose_observation(
        self,
        domain: str,
        summary: str,
        payload_json: dict[str, Any],
        *,
        session_profile: str = "Profile_A",
    ) -> dict[str, Any]:
        self.gateway.check_profile_tool(session_profile, "pds_propose_observation")
        scan = self.scanner.scan_text(summary + " " + json.dumps(payload_json, ensure_ascii=False))
        if scan.blocked:
            raise PolicyViolationError(f"Observation rejected: L5 secret detected ({scan.findings})")
        obs_id = f"obs_{generate_ulid()}"
        now_iso = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
        conn = db.connect_core(self.layout.core_db, read_only=False)
        try:
            conn.execute(
                """
                INSERT INTO staging_observations (
                    observation_id, domain, summary, payload_json, proposed_at, status
                ) VALUES (?, ?, ?, ?, ?, 'pending')
                """,
                (obs_id, domain, summary, json.dumps(payload_json, ensure_ascii=False), now_iso),
            )
            conn.commit()
        finally:
            conn.close()
        return {
            "observation_id": obs_id,
            "status": "pending",
            "authority_tier": 5,
            "quarantined_until_confirmed": True,
        }


# ---------------------------------------------------------------------------
# Stdio JSON-RPC 2.0 MCP Server Loop
# ---------------------------------------------------------------------------

TOOL_DEFINITIONS = [
    {
        "name": "pds_query_sql",
        "description": "Execute read-only SQL SELECT/WITH against Silver views (v_transactions, v_lab_results, v_sleep_daily, v_holdings, v_screen_daily, v_subscriptions). Max 200 rows, 5s timeout.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sql": {"type": "string"},
                "max_rows": {"type": "integer", "default": 200},
            },
            "required": ["sql"],
        },
    },
    {
        "name": "pds_search_hybrid",
        "description": "Hybrid BM25 + vector search over Gold search index with anti-injection wrapping for emails.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "domains": {"type": "array", "items": {"type": "string"}},
                "date_from": {"type": "string"},
                "date_to": {"type": "string"},
                "top_k": {"type": "integer", "default": 10},
            },
            "required": ["query"],
        },
    },
    {
        "name": "pds_get_record_lineage",
        "description": "Fetch Bronze raw file excerpt for a Silver record_id for 100% literal verification.",
        "inputSchema": {
            "type": "object",
            "properties": {"record_id": {"type": "string"}},
            "required": ["record_id"],
        },
    },
    {
        "name": "pds_check_calendar_freebusy",
        "description": "Check calendar conflicts and busy blocks between start_iso and end_iso.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "start_iso": {"type": "string"},
                "end_iso": {"type": "string"},
            },
            "required": ["start_iso", "end_iso"],
        },
    },
    {
        "name": "pds_render_local_draft",
        "description": "Locally backfill L4 placeholders into an offline draft file without returning plaintext to the model.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "template_markdown": {"type": "string"},
                "output_filename": {"type": "string"},
                "channel": {"type": "string", "enum": ["email_draft", "doc"], "default": "email_draft"},
            },
            "required": ["template_markdown", "output_filename"],
        },
    },
    {
        "name": "pds_propose_observation",
        "description": "Append a Tier-5 passive observation to staging_observations awaiting confirmation.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "domain": {"type": "string"},
                "summary": {"type": "string"},
                "payload_json": {"type": "object"},
            },
            "required": ["domain", "summary", "payload_json"],
        },
    },
]


def serve_stdio(toolbox: PDSMCPToolbox, session_profile: str = "Profile_A") -> None:  # pragma: no cover
    """Minimal JSON-RPC 2.0 stdio loop compatible with MCP clients."""
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        req = json.loads(line)
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}
        try:
            if method == "initialize":
                result: Any = {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "pds-mcp", "version": "1.0.0"},
                    "capabilities": {"tools": {}},
                }
            elif method == "tools/list":
                result = {"tools": TOOL_DEFINITIONS}
            elif method == "tools/call":
                name = params.get("name")
                args = params.get("arguments") or {}
                fn = getattr(toolbox, name, None)
                if fn is None or not name.startswith("pds_"):
                    raise ValueError(f"Unknown tool: {name}")
                tool_out = fn(**args, session_profile=session_profile)
                result = {"content": [{"type": "text", "text": json.dumps(tool_out, ensure_ascii=False)}]}
            else:
                result = {}
            resp = {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()
