#!/usr/bin/env python3
"""Install PAP agent skills into their OpenClaw agent workspaces.

Reads each ``agents/*/agent.yaml`` and tracks its installed files in that agent's
existing OpenClaw workspace. Workspace profile files remain OpenClaw-owned.
Job declarations remain owned by ``pap tick``; this installer intentionally
creates no OpenClaw automations or cron jobs.

Dry-run by default; pass ``--apply`` to actually write.

Usage:
    python scripts/install_agents.py [--apply] [--root .] [--openclaw-home ~/.openclaw]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pap.readiness import check_job  # noqa: E402
from pap.routing import resolve_route  # noqa: E402
from pap.skill_install import sync_skills  # noqa: E402
from pap.spec import AgentSpec, load_platform  # noqa: E402


def _real_home() -> str:
    """True user home even when $HOME is redirected (cron, daemons, sandboxes)."""
    import getpass
    import pwd

    try:
        return pwd.getpwnam(getpass.getuser()).pw_dir
    except KeyError:
        return os.path.expanduser("~")


def default_openclaw_home() -> Path:
    return Path(_real_home()) / ".openclaw"


def openclaw_workspace_dir(openclaw_home: Path, agent_name: str) -> Path:
    return openclaw_home / f"workspace-{agent_name}"


def plan_jobs(spec: AgentSpec, root: Path | None = None) -> list[dict]:
    """Describe platform-owned jobs; the installer never creates cron jobs."""
    if root is None:
        root = spec.source_path.resolve().parents[2] if spec.source_path else Path.cwd()
    plan = []
    for job in spec.jobs:
        route = resolve_route(job)
        plan.append({
            "name": job.name,
            "schedule": job.schedule,
            "skill": job.skill,
            "args": job.args,
            "attach_to_session": job.attach_to_session,
            "delivery": route.delivery,
            "session": route.session,
            "route": route.status,
            "enabled": spec.enabled and job.enabled,
            "readiness": check_job(root, job).describe(),
        })
    return plan


def _install(spec: AgentSpec, root: Path, workspace: Path, *, apply: bool) -> bool:
    source = root / "agents" / spec.name / "profile" / "skills"
    try:
        changes = sync_skills(source, workspace, apply=apply)
    except (ValueError, OSError) as exc:
        print(f"[{spec.name}] ERROR: {exc}", file=sys.stderr)
        return False
    conflict = any(change.action == "conflict" for change in changes)
    prefix = "BLOCKED " if conflict else "" if apply else "DRY-RUN "
    for change in changes:
        reason = f" ({change.reason})" if change.reason else ""
        print(f"[{spec.name}] {prefix}{change.action} skills/{change.name}{reason}")
    if not changes:
        print(f"[{spec.name}] skills up to date")
    if conflict and apply:
        print(f"[{spec.name}] local conflicts, workspace left unchanged", file=sys.stderr)
        return False
    return True


def cmd_list(specs: list[AgentSpec], root: Path, openclaw_home: Path) -> int:
    print(f"OpenClaw home: {openclaw_home}")
    ok = True
    for spec in specs:
        print(f"\nagent: {spec.name}  (enabled={spec.enabled}, proactive={spec.proactive_enabled})")
        workspace_dir = openclaw_workspace_dir(openclaw_home, spec.name)
        print(f"  OpenClaw workspace: {workspace_dir}")
        if not spec.proactive_enabled:
            print("  no platform jobs (proactive disabled)")
        for job in plan_jobs(spec, root):
            print(f"  platform job {job['name']}: '{job['schedule']}' skill={job['skill']} "
                  f"delivery={job['delivery']} session={job['session']} route={job['route']} "
                  f"enabled={job['enabled']} readiness={job['readiness']} "
                  f"args={json.dumps(job['args'], ensure_ascii=False)}")
        if not spec.enabled:
            print("  skill install skipped until enabled in var/config/agents.yaml")
            continue
        if not _install(spec, root, workspace_dir, apply=False):
            ok = False
    return 0 if ok else 1


def cmd_apply(specs: list[AgentSpec], root: Path, openclaw_home: Path, dry_run: bool) -> int:
    if not openclaw_home.is_dir():
        print(f"ERROR: OpenClaw home not found: {openclaw_home}", file=sys.stderr)
        return 1
    workspace_dirs = {
        spec.name: openclaw_workspace_dir(openclaw_home, spec.name) for spec in specs if spec.enabled
    }
    for workspace_dir in workspace_dirs.values():
        if not workspace_dir.is_dir():
            print(f"ERROR: OpenClaw workspace dir not found: {workspace_dir}", file=sys.stderr)
            return 1

    ok = True
    for spec in specs:
        if spec.enabled and not _install(spec, root, workspace_dirs[spec.name], apply=not dry_run):
            ok = False

    if dry_run:
        print("\nDry run only. Re-run with --apply to write changes.")
    print("Scheduling remains platform-owned. Configure one system cron entry for `pap tick`.")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install platform agent skills into OpenClaw workspaces")
    parser.add_argument("--apply", action="store_true", help="actually write (default: dry run)")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--openclaw-home", default=str(default_openclaw_home()))
    parser.add_argument("--list-only", action="store_true", help="just show the plan")
    args = parser.parse_args(argv)

    root = Path(args.root)
    specs = load_platform(root)

    openclaw_home = Path(args.openclaw_home).expanduser()
    if args.list_only:
        return cmd_list(specs, root, openclaw_home)
    return cmd_apply(specs, root, openclaw_home, dry_run=not args.apply)


if __name__ == "__main__":
    sys.exit(main())
