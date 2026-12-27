#!/usr/bin/env python3
"""Unified deterministic CLI (`pds-cli`) for Personal Data Full Sync (SPEC v0.11).

All commands print a single JSON object to stdout for PAP `runner: command` jobs
and SKILL.md agent workflows.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

try:
    from . import db, imap_collector, ingestors, lifecycle, mcp_tools, snapshot, wechat_pay_bridge
    from .security import AnchorVault, SecretScanner
except ImportError:  # script mode
    import db  # type: ignore[no-redef]
    import imap_collector  # type: ignore[no-redef]
    import ingestors  # type: ignore[no-redef]
    import lifecycle  # type: ignore[no-redef]
    import mcp_tools  # type: ignore[no-redef]
    import snapshot  # type: ignore[no-redef]
    import wechat_pay_bridge  # type: ignore[no-redef]
    from security import AnchorVault, SecretScanner  # type: ignore[no-redef]


def _print_json(data: Any, *, pretty: bool = False) -> None:
    if pretty:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    else:
        print(json.dumps(data, ensure_ascii=False, default=str))


def _resolve_layout(args: argparse.Namespace) -> db.PDSLayout:
    root = Path(args.pds_root) if getattr(args, "pds_root", None) else None
    return db.PDSLayout(root)


def cmd_init(args: argparse.Namespace) -> int:
    layout, conn = db.initialize(Path(args.pds_root) if args.pds_root else None)
    vault = AnchorVault(layout.vault_db)
    tokens = vault.list_tokens()
    conn.close()
    _print_json(
        {
            "status": "initialized",
            "pds_root": str(layout.root),
            "core_db": str(layout.core_db),
            "search_db": str(layout.search_db),
            "vault_db": str(layout.vault_db),
            "anchor_count": len(tokens),
        },
        pretty=args.pretty,
    )
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    layout, conn = db.initialize(Path(args.pds_root) if args.pds_root else None)
    vault = AnchorVault(layout.vault_db)
    try:
        scanner = SecretScanner(layout.secret_patterns_toml)
        src = args.source
        if src == "all":
            res = ingestors.ingest_all(
                layout,
                conn,
                vault=vault,
                backfill_mode=args.backfill_mode,
                pull_imap=getattr(args, "pull_imap", False),
            )
        elif src == "profile":
            res = {"profile": ingestors.ingest_profile_yamls(layout, conn, scanner, vault)}
        elif src == "finance":
            res = {"finance": ingestors.ingest_finance_csv(layout, conn, scanner, vault, backfill_mode=args.backfill_mode)}
        elif src == "wechat-pay":
            res = {
                "wechat_pay": wechat_pay_bridge.ingest_wechat_pay_archive(
                    layout,
                    conn,
                    scanner,
                    vault,
                    reset_cursor=getattr(args, "reset_cursor", False),
                )
            }
        elif src == "orders":
            res = {"orders": ingestors.ingest_orders_csv(layout, conn, scanner, vault)}
        elif src == "thoughts":
            res = {"thoughts": ingestors.ingest_thoughts_jsonl(layout, conn, scanner, vault)}
        elif src == "health":
            res = {"health": ingestors.ingest_health_jsonl(layout, conn, scanner, vault)}
        elif src == "labs":
            res = {"labs": ingestors.ingest_lab_results(layout, conn, scanner, vault)}
        elif src == "screen":
            res = {"screen_time": ingestors.ingest_screen_time(layout, conn, scanner, vault)}
        elif src == "calendar":
            res = {"calendar": ingestors.ingest_calendar_ics(layout, conn, scanner, vault)}
        elif src == "email":
            res = {"email": ingestors.ingest_maildir(layout, conn, scanner, vault)}
        elif src == "investment":
            res = {"investment": ingestors.ingest_holdings_csv(layout, conn, scanner, vault)}
        else:
            raise ValueError(f"Unknown source: {src}")
        if src != "all":
            res["indexed_records"] = db.rebuild_search_index(conn, layout.search_db)
    finally:
        conn.close()
    _print_json(res, pretty=args.pretty)
    return int(res.get("sources", {}).get("imap_sync", {}).get("status") in {"partial", "error"})


def cmd_sync_imap(args: argparse.Namespace) -> int:
    layout, conn = db.initialize(Path(args.pds_root) if args.pds_root else None)
    vault = AnchorVault(layout.vault_db)
    try:
        scanner = SecretScanner(layout.secret_patterns_toml)
        cfg_path = Path(args.config) if getattr(args, "config", None) else None
        sync_res = imap_collector.sync_imap_accounts(
            layout,
            conn,
            scanner,
            config_path=cfg_path,
            account_filter=getattr(args, "account", None),
            dry_run=getattr(args, "dry_run", False),
        )
        out: dict[str, Any] = {"imap_sync": sync_res}
        if not getattr(args, "dry_run", False) and not getattr(args, "no_ingest", False):
            out["email_ingest"] = ingestors.ingest_maildir(layout, conn, scanner, vault)
            if sync_res.get("total_extracted_csvs", 0) > 0:
                out["finance_ingest"] = ingestors.ingest_finance_csv(layout, conn, scanner, vault)
            out["indexed_records"] = db.rebuild_search_index(conn, layout.search_db)
    finally:
        conn.close()
    _print_json(out, pretty=args.pretty)
    return int(sync_res["status"] in {"partial", "error"})


def cmd_compile_snapshot(args: argparse.Namespace) -> int:
    layout, conn = db.initialize(Path(args.pds_root) if args.pds_root else None)
    vault = AnchorVault(layout.vault_db)
    try:
        db.rebuild_search_index(conn, layout.search_db)
        res = snapshot.compile_panorama_snapshot(layout, conn, vault=vault)
    finally:
        conn.close()
    _print_json(res, pretty=args.pretty)
    return 0


def cmd_health_screen_audit(args: argparse.Namespace) -> int:
    layout, conn = db.initialize(Path(args.pds_root) if args.pds_root else None)
    try:
        res = snapshot.detect_health_screen_anomaly(conn, target_date=args.date)
    finally:
        conn.close()
    _print_json(res, pretty=args.pretty)
    return 0


def cmd_anchor_set(args: argparse.Namespace) -> int:
    layout = db.ensure_layout(Path(args.pds_root) if args.pds_root else None)
    vault = AnchorVault(layout.vault_db)
    tok = vault.put(args.token, args.value, category=args.category)
    _print_json({"status": "stored", "token": tok, "category": args.category}, pretty=args.pretty)
    return 0


def cmd_anchor_list(args: argparse.Namespace) -> int:
    layout = _resolve_layout(args)
    vault = AnchorVault(layout.vault_db)
    _print_json({"tokens": vault.list_tokens()}, pretty=args.pretty)
    return 0


def cmd_tool(args: argparse.Namespace) -> int:
    layout = _resolve_layout(args)
    vault = AnchorVault(layout.vault_db)
    tb = mcp_tools.PDSMCPToolbox(layout, vault=vault)
    tool_args = json.loads(args.args_json) if args.args_json else {}
    fn = getattr(tb, args.name, None)
    if fn is None or not args.name.startswith("pds_"):
        raise ValueError(f"Unknown pds-mcp tool: {args.name}")
    res = fn(**tool_args, session_profile=args.profile)
    _print_json(res, pretty=args.pretty)
    return 0


def cmd_mcp_serve(args: argparse.Namespace) -> int:  # pragma: no cover
    layout = _resolve_layout(args)
    vault = AnchorVault(layout.vault_db)
    tb = mcp_tools.PDSMCPToolbox(layout, vault=vault)
    mcp_tools.serve_stdio(tb, session_profile=args.profile)
    return 0


def cmd_observations(args: argparse.Namespace) -> int:
    layout, conn = db.initialize(Path(args.pds_root) if args.pds_root else None)
    try:
        if args.action == "list":
            rows = conn.execute(
                "SELECT observation_id, domain, summary, proposed_at, status FROM staging_observations ORDER BY proposed_at DESC"
            ).fetchall()
            res: Any = {"observations": [dict(r) for r in rows]}
        elif args.action in ("approve", "reject"):
            if not args.id:
                raise ValueError("--id is required for approve/reject")
            res = lifecycle.promote_observation(layout, conn, args.id, approve=(args.action == "approve"))
        else:
            raise ValueError(f"Unknown action: {args.action}")
    finally:
        conn.close()
    _print_json(res, pretty=args.pretty)
    return 0


def cmd_forget(args: argparse.Namespace) -> int:
    layout, conn = db.initialize(Path(args.pds_root) if args.pds_root else None)
    vault = AnchorVault(layout.vault_db)
    try:
        res = lifecycle.forget_records(
            layout,
            conn,
            record_id=args.record_id,
            domain=args.domain,
            before=args.before,
            purge_bronze=args.purge_bronze,
            vault=vault,
        )
    except Exception as exc:
        _print_json({"status": "error", "error": str(exc), "error_type": type(exc).__name__}, pretty=args.pretty)
        return 1
    finally:
        conn.close()
    _print_json(res, pretty=args.pretty)
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    layout = _resolve_layout(args)
    res = lifecycle.export_portable_bundle(
        layout,
        Path(args.bundle),
        include_bronze=not args.no_bronze,
        encrypt_age_pubkey=args.encrypt_age,
    )
    _print_json(res, pretty=args.pretty)
    return 0


def cmd_verify_citations(args: argparse.Namespace) -> int:
    layout, conn = db.initialize(Path(args.pds_root) if args.pds_root else None)
    try:
        text = sys.stdin.read() if args.file == "-" else Path(args.file).read_text(encoding="utf-8")
        res = lifecycle.verify_citations(conn, text)
    finally:
        conn.close()
    _print_json(res, pretty=args.pretty)
    return 0 if res["all_valid"] else 1


def cmd_status(args: argparse.Namespace) -> int:
    layout, conn = db.initialize(Path(args.pds_root) if args.pds_root else None)
    try:
        by_domain = {
            r["domain"]: int(r["cnt"])
            for r in conn.execute(
                "SELECT domain, COUNT(*) AS cnt FROM records WHERE status = 'active' GROUP BY domain"
            ).fetchall()
        }
        cursors = [dict(r) for r in conn.execute("SELECT * FROM v_sync_progress ORDER BY source_id").fetchall()]
        pending_obs = conn.execute("SELECT COUNT(*) FROM staging_observations WHERE status = 'pending'").fetchone()[0]
        needs_review = conn.execute("SELECT COUNT(*) FROM records WHERE status = 'needs_review'").fetchone()[0]
        quarantine_cnt = len(list(layout.quarantine_dir.glob("*.err.json"))) if layout.quarantine_dir.is_dir() else 0
        staleness = snapshot.check_staleness(conn, layout)
    finally:
        conn.close()
    _print_json(
        {
            "pds_root": str(layout.root),
            "active_records_by_domain": by_domain,
            "total_active_records": sum(by_domain.values()),
            "pending_tier5_observations": pending_obs,
            "conflicts_needs_review": needs_review,
            "quarantined_files": quarantine_cnt,
            "staleness_warnings": staleness,
            "sync_cursors": cursors,
            "snapshot_exists": layout.snapshot_md.is_file(),
        },
        pretty=args.pretty,
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pds-cli", description="Personal Data Full Sync (PDFS) CLI")
    p.add_argument("--pds-root", default=None, help="Override PDS root directory")
    p.add_argument("--pretty", action="store_true", help="Pretty-print JSON output")
    sub = p.add_subparsers(dest="command", required=True)

    s_init = sub.add_parser("init", help="Initialize Medallion directory tree, SQLite DBs, and configs")
    s_init.set_defaults(func=cmd_init)

    s_ing = sub.add_parser("ingest", help="Run ingestors through L5 secret scanner & L4 vault")
    s_ing.add_argument(
        "--source",
        default="all",
        choices=[
            "all",
            "profile",
            "finance",
            "wechat-pay",
            "orders",
            "thoughts",
            "health",
            "labs",
            "screen",
            "calendar",
            "email",
            "investment",
        ],
    )
    s_ing.add_argument("--backfill-mode", action="store_true")
    s_ing.add_argument("--pull-imap", action="store_true", help="Pull configured IMAP mailboxes before ingesting")
    s_ing.add_argument("--reset-cursor", action="store_true", help="Reset incremental cursor for wechat-pay")
    s_ing.set_defaults(func=cmd_ingest)

    s_imap = sub.add_parser("sync-imap", help="Pull incremental .eml files from configured IMAP accounts")
    s_imap.add_argument("--account", default=None, help="Sync only a single named account")
    s_imap.add_argument("--config", default=None, help="Override path to imap_accounts.yaml")
    s_imap.add_argument("--dry-run", action="store_true", help="List pending UIDs without downloading")
    s_imap.add_argument("--no-ingest", action="store_true", help="Only fetch .eml files without running Maildir ingest")
    s_imap.set_defaults(func=cmd_sync_imap)

    s_snap = sub.add_parser("compile-snapshot", help="Compile Gold PANORAMA_SNAPSHOT.md and refresh search index")
    s_snap.set_defaults(func=cmd_compile_snapshot)

    s_hs = sub.add_parser("health-screen-audit", help="Run daily sleep/HRV & late-night screen attribution")
    s_hs.add_argument("--date", default=None, help="Target logical_date YYYY-MM-DD")
    s_hs.set_defaults(func=cmd_health_screen_audit)

    s_aset = sub.add_parser("anchor-set", help="Register an L4 anchor placeholder in vault_anchors.sqlcipher")
    s_aset.add_argument("--token", required=True, help="Placeholder token, e.g. {{CARD_BOC_6109}}")
    s_aset.add_argument("--value", required=True, help="Raw L4 value to encrypt")
    s_aset.add_argument("--category", default="generic")
    s_aset.set_defaults(func=cmd_anchor_set)

    s_alist = sub.add_parser("anchor-list", help="List registered L4 anchor tokens (never prints raw values)")
    s_alist.set_defaults(func=cmd_anchor_list)

    s_tool = sub.add_parser("tool", help="Invoke a pds-mcp tool directly with a session profile")
    s_tool.add_argument("name", help="Tool name (pds_query_sql, pds_search_hybrid, etc.)")
    s_tool.add_argument("--args-json", default="{}")
    s_tool.add_argument("--profile", default="Profile_A", choices=["Profile_A", "Profile_B", "Profile_C", "Profile_D"])
    s_tool.set_defaults(func=cmd_tool)

    s_mcp = sub.add_parser("mcp-serve", help="Run pds-mcp stdio JSON-RPC server")
    s_mcp.add_argument("--profile", default="Profile_A", choices=["Profile_A", "Profile_B", "Profile_C", "Profile_D"])
    s_mcp.set_defaults(func=cmd_mcp_serve)

    s_obs = sub.add_parser("observations", help="Manage Tier-5 staging_observations")
    s_obs.add_argument("action", choices=["list", "approve", "reject"])
    s_obs.add_argument("--id", default=None)
    s_obs.set_defaults(func=cmd_observations)

    s_fgt = sub.add_parser("forget", help="Tombstone or hard-purge records across Medallion layers")
    s_fgt.add_argument("--record-id", default=None)
    s_fgt.add_argument("--domain", default=None)
    s_fgt.add_argument("--before", default=None, help="YYYY-MM-DD upper bound")
    s_fgt.add_argument(
        "--purge-bronze", action="store_true",
        help="Erase verified source records. Stop if a shared file cannot be split safely.",
    )
    s_fgt.set_defaults(func=cmd_forget)

    s_exp = sub.add_parser("export", help="Export zero-vendor-lock-in portable bundle")
    s_exp.add_argument("--bundle", required=True)
    s_exp.add_argument("--no-bronze", action="store_true")
    s_exp.add_argument("--encrypt-age", default=None, help="age recipient public key")
    s_exp.set_defaults(func=cmd_export)

    s_cit = sub.add_parser("verify-citations", help="Verify [ref: ...] citations against pds_core.sqlite")
    s_cit.add_argument("file", help="Path to text file or '-' for stdin")
    s_cit.set_defaults(func=cmd_verify_citations)

    s_st = sub.add_parser("status", help="Show PDS storage, sync cursor, and staleness status")
    s_st.set_defaults(func=cmd_status)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        _print_json({"error": str(exc), "error_type": type(exc).__name__}, pretty=getattr(args, "pretty", False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
