"""Cognition adapters consume pre-built indexes without rebuilding at runtime."""
from __future__ import annotations

import importlib
import io
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest

from pap.cognition import Index, default_index
from pap import cli, gate, scheduler
from pap.delivery import DeliveryResult
from pap.run import RunResult
from pap.spec import AgentSpec, ProactiveJob


@pytest.fixture(params=["intelligence", "serendipity"])
def adapter(request):
    return importlib.import_module(f"agents.{request.param}.runtime.cognition")


@pytest.fixture
def vault(tmp_path, monkeypatch):
    path = tmp_path / "vault"
    path.mkdir()
    # Fixture builds must never load or download an embedding model.
    monkeypatch.setenv("PAP_CANDIDATE_RETRIEVAL_EMBEDDINGS_ENABLED", "0")
    monkeypatch.setenv("PAP_ROOT", str(tmp_path))
    return path


@pytest.fixture
def run_adapter(adapter, vault, monkeypatch, capsys):
    def run(action="prepare", **payload):
        build = Mock(side_effect=AssertionError("runtime must not build the index"))
        monkeypatch.setattr(Index, "build", build)
        monkeypatch.setenv("PAP_VAULT", str(vault))
        monkeypatch.setattr(adapter.sys, "argv", [adapter.__file__, action])
        monkeypatch.setattr(adapter.sys, "stdin", io.StringIO(json.dumps({"run_id": "runtime-test", **payload})))
        assert adapter.main() == 0
        build.assert_not_called()
        output = capsys.readouterr()
        assert output.err == ""
        return json.loads(output.out)

    return run


def save_candidate_pack(vault, agent, *, empty=False):
    index = Index(default_index(vault))
    try:
        records = [] if empty else [{"candidate_id": "candidate-test"}]
        with index.db:
            index.db.execute("INSERT INTO retrieval_runs VALUES('runtime-test',1,?,?)", (
                json.dumps({"kind": agent, "candidate_records": records}), "2026-01-01T00:00:00Z"))
    finally:
        index.close()


def seed_index(vault: Path):
    (vault / "plan.md").write_text("# Plan\nA shared mechanism changes a project constraint.\n", encoding="utf-8")
    index = Index(default_index(vault))
    try:
        index.build(vault)
    finally:
        index.close()


@pytest.mark.parametrize("state", ["absent", "empty", "zero-byte", "no-documents", "no-evidence"])
def test_prepare_missing_or_empty_index_is_not_ready(state, vault, run_adapter):
    path = default_index(vault)
    if state == "zero-byte":
        path.parent.mkdir(parents=True)
        path.touch()
    elif state != "absent":
        if state != "empty":
            seed_index(vault)
        index = Index(path)
        try:
            if state == "no-documents":
                index.db.execute("UPDATE documents SET deleted=1")
            elif state == "no-evidence":
                index.db.execute("UPDATE evidence_units SET active=0")
            index.db.commit()
        finally:
            index.close()

    result = run_adapter()

    assert set(result) == {"status", "reason"}
    assert result["status"] == "not_ready"
    assert "pre-built" in result["reason"]
    assert "PAP_VAULT" in result["reason"]
    assert "pap cognition index" in result["reason"]
    if state == "absent":
        assert not path.parent.exists()


def test_prepare_missing_vault_is_not_ready(vault, run_adapter):
    vault.rmdir()

    assert run_adapter() == {
        "status": "not_ready",
        "reason": f"PAP_VAULT is not configured or its directory is missing: {vault}",
    }
    assert not vault.exists()


def test_prebuilt_index_prepare_and_feedback_preserve_wire_contract(adapter, vault, run_adapter):
    seed_index(vault)

    result = run_adapter()

    assert set(result) == {"status", "input_text", "metadata"}
    assert result["status"] == "ready"
    pack = json.loads(result["input_text"].split("\n\n", 1)[1])
    agent = adapter.__name__.split(".")[1]
    assert pack["schema"] == f"{agent}.context-pack.v1"
    assert pack["run_id"] == "runtime-test"
    assert result["metadata"] == {
        "context_pack_id": pack["pack_hash"],
        "index_generation": pack["index_generation"],
        "retrieval_policy": "v0.6",
    }
    reply = '{"decisions": [], "text": "保留模型回复"}'
    assert run_adapter("complete", model_reply=reply) == {
        "status": "success",
        "response": "NO_REPLY",
        "metadata": {
            "context_pack": True,
            "silence_enforced": "no-candidates",
            "retrieval_feedback": {"seen": 0, "accepted": 0, "rejected": 0},
        },
    }


@pytest.mark.parametrize("error", [FileNotFoundError("index vanished"), sqlite3.OperationalError("database is locked")])
def test_feedback_failure_keeps_model_reply(error, adapter, monkeypatch, run_adapter, tmp_path, vault):
    agent = adapter.__name__.split(".")[1]
    save_candidate_pack(vault, agent)
    gate.decide(agent, "topic", 99, db_path=tmp_path / gate.DEFAULT_DB,
                run_id="runtime-test", candidate_id="candidate-test")
    complete = Mock(side_effect=error)
    monkeypatch.setattr(Index, "complete_retrieval", complete)
    reply = '{"decisions": [{"candidate_id": "candidate-test", "status": "accepted"}]}'

    assert run_adapter("complete", model_reply=reply) == {
        "status": "success",
        "response": reply,
        "metadata": {"context_pack": True, "retrieval_feedback": {"state": "skipped"},
                     "gate_candidate_id": "candidate-test"},
    }
    complete.assert_called_once_with(
        run_id="runtime-test", agent=adapter.__name__.split(".")[1],
        decisions=json.loads(reply)["decisions"],
    )


def test_prepare_busy_index_is_not_ready(vault, monkeypatch, run_adapter):
    seed_index(vault)
    monkeypatch.setattr(Index, "shadow_pack", Mock(side_effect=sqlite3.OperationalError("database is locked")))

    assert run_adapter() == {
        "status": "not_ready",
        "reason": "cognition index is busy with a concurrent build; this slot was skipped",
    }


@pytest.mark.parametrize("decision", ["missing", "wrong-run", "wrong-agent", "denied", "allowed", "bad-state",
                                      "missing-pack", "unbound", "wrong-candidate", "empty-pack"])
def test_forced_prose_needs_a_matching_gate_allowance(adapter, tmp_path, run_adapter, decision, vault):
    agent = adapter.__name__.split(".")[1]
    if decision != "missing-pack":
        save_candidate_pack(vault, agent, empty=decision == "empty-pack")
    db = tmp_path / gate.DEFAULT_DB
    if decision == "bad-state":
        db.parent.mkdir(parents=True)
        db.write_text("{")
    elif decision != "missing":
        gate.decide("other" if decision == "wrong-agent" else agent, "topic", 1 if decision == "denied" else 99,
                    db_path=db, run_id="other" if decision == "wrong-run" else "runtime-test",
                    candidate_id={"unbound": None, "wrong-candidate": "another"}.get(decision, "candidate-test"))
    for _ in range(2):
        result = run_adapter("complete", model_reply="forced summary")
        assert result["response"] == ("forced summary" if decision == "allowed" else "NO_REPLY")


def test_gate_receipt_is_idempotent_and_delivery_feedback_waits_for_ack(
        adapter, tmp_path, vault, run_adapter, capsys):
    agent = adapter.__name__.split(".")[1]
    for name, text in [("1Project/plan.md", "greenhouse flowers and pollination methods " * 5),
                       ("2Area/41 新闻及事件/world.md", "---\nthread_id: t\n---\n" + "railway hill station " * 7)]:
        file = vault / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    idx = Index(default_index(vault))
    idx.build(vault)
    idx.close()
    pack = json.loads(run_adapter()["input_text"].split("\n\n", 1)[1])
    row, = pack.get("matches", pack.get("candidates"))
    db = tmp_path / gate.DEFAULT_DB
    args = ["gate", "--agent", agent, "--run-id", "runtime-test", "--candidate-id", row["candidate_id"],
            "--dedupe-key", "topic", "--priority", "97", "--message", "allowed", "--db", str(db)]
    for _ in range(2):
        assert cli.main(args) == 0
        capsys.readouterr()
    assert len(gate.history(agent, tmp_path / gate.DEFAULT_LOG)) == 2  # one decision and one preview
    payload = json.dumps({"decisions": [{"candidate_id": row["candidate_id"], "status": "delivered"}]})
    result = run_adapter("complete", model_reply=payload)
    assert result["response"] == payload
    def receipt(status):
        return DeliveryResult(status, run_id="runtime-test", job_key=f"{agent}/pulse", branch="general")
    idx = Index(default_index(vault))
    try:
        for status in ("failed", "deferred", "unknown"):
            scheduler._confirm_feedback(tmp_path, receipt(status))
        assert not idx.db.execute("SELECT 1 FROM delivered_connections").fetchone()
        for status in ("sent", "deferred-sent"):
            scheduler._confirm_feedback(tmp_path, receipt(status))
        assert idx.db.execute("SELECT count(*) FROM delivered_connections").fetchone()[0] == 1
        assert {tuple(r) for r in idx.db.execute("SELECT accepted_count,delivered_count FROM evidence_family_state")} == {(1, 1)}
    finally:
        idx.close()


@pytest.mark.parametrize("change", ["unchanged", "conflict", "missing"])
def test_queued_cognition_reply_rechecks_the_same_verdict_before_transport(
        adapter, tmp_path, vault, run_adapter, change):
    agent = adapter.__name__.split(".")[1]
    save_candidate_pack(vault, agent)
    db = tmp_path / gate.DEFAULT_DB
    gate.decide(agent, "one", 99, db_path=db, run_id="runtime-test", candidate_id="candidate-test")
    completed = run_adapter("complete", model_reply="brief")
    assert completed["response"] == "brief"
    now = datetime(2026, 8, 1, 10, tzinfo=timezone.utc)
    job = ProactiveJob("pulse", "every 4h", "demo", runtime="cognition", deliver_at="11:00 tz UTC",
                       delivery_channel="test", delivery_account="test")
    due = scheduler.DueJob(AgentSpec(agent, "test", agent), job, now)
    result = RunResult("runtime-test", agent, "demo", "success", 0, completed["response"], "",
                       now.isoformat(), now.isoformat(), {"runtime": completed["metadata"]})
    path = tmp_path / scheduler.DEFAULT_DELIVERY_QUEUE
    calls = []

    def fake(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    _, (queued,) = scheduler._route_output(
        due, result, path=path, primary_route=scheduler.resolve_route(job, target="recipient"),
        now=now, sender=fake)
    assert queued.status == "deferred" and calls == []
    if change == "conflict":
        gate.decide(agent, "two", 99, db_path=db, run_id="runtime-test", candidate_id="conflicting")
    elif change == "missing":
        db.unlink()
    later = now + timedelta(hours=1)
    outcome, = scheduler._drain_deferred_deliveries(
        path, now=later, run_log=tmp_path / "runs", target=None, sender=fake)
    assert outcome.status == ("deferred-sent" if change == "unchanged" else "deferred-superseded")
    assert len(calls) == int(change == "unchanged")
    assert not scheduler.list_deliveries(tmp_path)
