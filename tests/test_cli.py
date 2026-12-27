"""End-to-end tests: pap CLI (validate + gate) and scripts/install_agents.py."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


def run(args, cwd=REPO):
    return subprocess.run([sys.executable, "-m", "pap.cli"] + args,
                          capture_output=True, text=True, cwd=cwd)


def test_validate_repo_specs():
    """The shipped agents must validate out of the box."""
    r = run(["validate", "--root", str(REPO)])
    assert r.returncode == 0, r.stderr
    assert "agent spec(s) valid." in r.stdout
    for name in ("serendipity", "intelligence", "red-team", "world-historian", "wechat-archivist"):
        assert f"OK {name}" in r.stdout


def test_validate_json_output():
    r = run(["validate", "--root", str(REPO), "--json"])
    assert r.returncode == 0
    data = json.loads(r.stdout)
    assert {d["name"] for d in data} == {
        "cadre-tracker", "serendipity", "intelligence", "red-team", "world-historian",
        "compiler-news", "wechat-archivist", "personal-historian", "librarian",
        "investment-specialist", "personal-data-sync",
    }


def test_validate_invalid_spec_fails(tmp_path):
    bad = tmp_path / "agents" / "broken"
    bad.mkdir(parents=True)
    (bad / "agent.yaml").write_text("apiVersion: pap/v1\nkind: Nope\n", encoding="utf-8")
    r = run(["validate", "--root", str(tmp_path)])
    assert r.returncode == 1
    assert "INVALID" in r.stderr


def test_jobs_shows_local_job_model_overrides(tmp_path):
    """`pap jobs` renders per-job model pins that live in the ignored local config."""
    skill = tmp_path / "agents/sample/profile/skills/sample-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: sample-skill\ndescription: Test.\n---\n# Test\n", encoding="utf-8")
    (tmp_path / "agents/sample/agent.yaml").write_text(
        "apiVersion: pap/v1\nkind: Agent\nmetadata:\n  name: sample\n"
        "  description: Sample.\nspec:\n  profile:\n    name: sample\n"
        "    source: profile\n  proactive:\n    enabled: true\n    class: ambient\n"
        '    desired_jobs:\n      - name: pulse\n        schedule: "17 18 * * *"\n'
        "        skill: sample-skill\n        delivery: local\n", encoding="utf-8")
    config = tmp_path / "var/config"
    config.mkdir(parents=True)
    (config / "agents.yaml").write_text(
        "agents:\n  sample:\n    enabled: true\n    jobs:\n"
        "      pulse: {model: test-provider/test-model}\n", encoding="utf-8")
    r = run(["jobs", "--root", str(tmp_path)])
    assert r.returncode == 0, r.stderr
    fields = r.stdout.strip().split("\t")
    assert fields[0] == "sample/pulse"
    assert "model=test-provider/test-model" in fields


def test_tracked_manifests_ship_without_model_routes():
    """AGENTS.md: tracked files stay free of provider-specific model routes."""
    import re

    manifests = sorted((REPO / "agents").glob("*/agent.yaml"))
    assert manifests
    for manifest in manifests:
        text = manifest.read_text(encoding="utf-8")
        assert not re.search(r"^\s*model:\s*\S", text, re.MULTILINE), manifest


def test_gate_cli_allow_and_deny(tmp_path):
    db = tmp_path / "db.json"
    # priority 95 passes both daytime (>=70) and quiet-hours (>=90) bars.
    r1 = subprocess.run(
        [sys.executable, "-m", "pap.cli", "gate", "--agent", "a", "--dedupe-key", "k1",
         "--priority", "95", "--db", str(db)],
        capture_output=True, text=True, cwd=REPO)
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert json.loads(r1.stdout)["allowed"] is True

    # Immediate repeat with same key -> denied (exit 1).
    r2 = subprocess.run(
        [sys.executable, "-m", "pap.cli", "gate", "--agent", "a", "--dedupe-key", "k1",
         "--priority", "95", "--db", str(db)],
        capture_output=True, text=True, cwd=REPO)
    assert r2.returncode == 1, r2.stdout + r2.stderr
    assert "dedupe" in json.loads(r2.stdout)["reason"]


def test_gate_cli_message_audited(tmp_path):
    db = tmp_path / "db.json"
    subprocess.run(
        [sys.executable, "-m", "pap.cli", "gate", "--agent", "a", "--dedupe-key", "k",
         "--priority", "10", "--message", "candidate text", "--db", str(db)],
        capture_output=True, text=True, cwd=REPO)
    log_lines = (tmp_path / "gate-log.jsonl").read_text().splitlines()
    recs = [json.loads(l) for l in log_lines]
    assert any(rec.get("type") == "message-preview" and rec["message"] == "candidate text"
               for rec in recs)


def test_install_agents_list_only():
    r = subprocess.run(
        [sys.executable, "scripts/install_agents.py", "--list-only"],
        capture_output=True, text=True, cwd=REPO)
    assert r.returncode == 0, r.stderr
    assert "agent: serendipity" in r.stdout
    assert "15 2,5,8,11,14,17,20,23 * * *" in r.stdout
    assert "agent: intelligence" in r.stdout
    assert "10 1,4,7,10,13,16,19,22 * * *" in r.stdout
    assert "platform job serendipity-pulse" in r.stdout
    assert "platform job intelligence-pulse" in r.stdout
    assert "platform job world-follow-high" in r.stdout
    assert "cron create" not in r.stdout
    assert "OpenClaw workspace:" in r.stdout
    assert "workspace-serendipity" in r.stdout
    assert ".hermes" not in r.stdout


def test_install_agents_rejects_bad_openclaw_home():
    r = subprocess.run(
        [sys.executable, "scripts/install_agents.py", "--apply",
         "--openclaw-home", "/nonexistent-dir"],
        capture_output=True, text=True, cwd=REPO)
    assert r.returncode == 1
    assert "not found" in r.stderr


def test_runs_exposes_additive_degraded_marker(tmp_path):
    log = tmp_path / "runs.jsonl"
    record = {"event": "run.completed", "run_id": "example", "agent_id": "sample",
              "skill": "sample-skill", "status": "success", "started_at": "example-time",
              "degraded": "openclaw-empty-finalization"}
    log.write_text(json.dumps(record) + "\n")
    args = ["runs", "--root", str(tmp_path), "--runs", str(log)]
    result = run(args + ["--json"])
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)[0]["degraded"] == record["degraded"]
    result = run(args)
    assert result.returncode == 0, result.stderr
    fields = result.stdout.strip().split("\t")
    assert fields[:6] == ["example", "sample", "sample-skill", "success", "example-time", "tokens=? cost=?"]
    assert fields[6] == "degraded=openclaw-empty-finalization"
