"""Offline interleavings for slot reservations and delivery checkpoints."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from pap import cli, scheduler
from pap.run import RunResult

NOW = datetime(2026, 10, 2, 10, tzinfo=timezone.utc)
KEY = "sample/job"


@pytest.fixture(autouse=True)
def isolated_clock_and_route(monkeypatch):
    monkeypatch.setattr(scheduler, "JITTER_MAX_MINUTES", 0)
    monkeypatch.setattr(scheduler, "_now", lambda: NOW)
    monkeypatch.setenv("PAP_OPENCLAW_CHANNEL", "channel")
    monkeypatch.setenv("PAP_OPENCLAW_ACCOUNT", "account")
    monkeypatch.setenv("PAP_OPENCLAW_DELIVERY_TARGET", "primary")


def platform(root, *, schedule="* * * * *", delivery="local", split=False, second=False, **options):
    agent = root / "agents/sample"
    skill = agent / "profile/skills/demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("offline")
    job = dict(name="job", skill="demo", schedule=schedule, delivery=delivery, **options)
    jobs = [job, dict(job, name="next")] if second else [job]
    (agent / "agent.yaml").write_text(yaml.safe_dump({
        "apiVersion": "pap/v1", "kind": "Agent",
        "metadata": {"name": "sample", "description": "Test"},
        "spec": {"enabled": True, "profile": {"name": "sample"},
                 "proactive": {"enabled": True, "class": "ambient", "desired_jobs": jobs}},
    }))
    if split:
        path = root / "var/config/agents.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("agents:\n  sample:\n    enabled: true\n    jobs:\n      job:\n"
                        "        politics_route: {channel: other, account: second, target: alternate}\n")


def done(rid, *, status="success", text="reply", error=""):
    failed = status == "failed"
    return RunResult(rid, "sample", "demo", status, int(failed), text, error, NOW.isoformat(),
                     NOW.isoformat(), {}, "runner" if failed else "")


def state(root):
    return json.loads((root / scheduler.DEFAULT_SCHEDULER_STATE).read_text())


def records(root):
    return [json.loads(line) for line in (root / "var/state/runs.jsonl").read_text().splitlines()]


@pytest.mark.parametrize("late", ["success", "failed", "crash"])
def test_out_of_order_completion_cannot_settle_another_slot(tmp_path, monkeypatch, late):
    platform(tmp_path)
    later = NOW + timedelta(minutes=1)
    def invoke(**kwargs):
        if kwargs["trigger"]["scheduled_for"] == NOW.isoformat():
            result, = scheduler.tick(tmp_path, now=later)
            assert result.run.run_id == "newer-failure"
            if late == "crash":
                raise RuntimeError("old worker crash")
            return done("older", status=late)
        return done("newer-failure", status="failed", error="ECONNREFUSED")

    monkeypatch.setattr(scheduler, "invoke", invoke)
    scheduler.tick(tmp_path, now=NOW)
    row = state(tmp_path)["jobs"][KEY]
    assert (row["last_slot"], row["last_run_id"]) == (later.isoformat(timespec="minutes"), "newer-failure")
    assert row["last_status"] == "failed" and row["last_retryable"]
    assert row["last_failure_class"] == "gateway_unavailable"
    assert any(r.get("run_id") == "older" or r["event"] == "tick.job_error" for r in records(tmp_path))


def test_older_retry_is_not_lost_or_allowed_to_roll_back_the_latest_slot(tmp_path, monkeypatch):
    platform(tmp_path, schedule="0,1 10 * * *")
    calls = iter([done("failed", status="failed"), done("latest"), done("retry")])
    monkeypatch.setattr(scheduler, "invoke", lambda **_: next(calls))
    scheduler.tick(tmp_path, now=NOW)
    scheduler.tick(tmp_path, now=NOW + timedelta(minutes=1))
    latest = state(tmp_path)["jobs"][KEY]
    assert latest["last_run_id"] == "latest"
    retry_time = NOW + scheduler.RETRY_DELAY
    before = state(tmp_path)
    preview, = scheduler.tick(tmp_path, now=retry_time, dry_run=True)
    assert preview.slot == NOW.isoformat(timespec="minutes") and before == state(tmp_path)
    retry, = scheduler.tick(tmp_path, now=retry_time)
    assert retry.run.run_id == "retry" and retry.slot == preview.slot
    assert state(tmp_path)["jobs"][KEY] == latest
    assert not scheduler.due_jobs(tmp_path, now=retry_time + scheduler.RETRY_DELAY, reserve=False)


@pytest.mark.parametrize("late_error", [True, False])
def test_expired_claim_cannot_overwrite_or_redeliver_same_slot(tmp_path, monkeypatch, late_error):
    platform(tmp_path, schedule="0 10 * * *", delivery="user-home")
    sent = []
    attempts = []
    def sender(cmd, **_):
        sent.append(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def invoke(**kwargs):
        attempts.append(kwargs["trigger"]["claim_id"])
        if len(attempts) == 1:
            scheduler.tick(tmp_path, now=NOW + scheduler.RESERVATION_TTL, sender=sender)
            if late_error:
                raise RuntimeError("stale worker")
            return done("obsolete", text="do not send")
        return done("reclaimed", text="current")

    monkeypatch.setattr(scheduler, "invoke", invoke)
    scheduler.tick(tmp_path, now=NOW, sender=sender)
    row = state(tmp_path)["jobs"][KEY]
    assert len(set(attempts)) == 2 and row["attempts"] == 2
    assert row["last_run_id"] == "reclaimed" and row["last_status"] == "success"
    assert sent == ["current"]


def test_job_waiting_behind_slow_dispatch_revalidates_its_lease(tmp_path, monkeypatch):
    platform(tmp_path, schedule="0 10 * * *", second=True)
    calls = []
    def invoke(**kwargs):
        calls.append(kwargs["trigger"]["job_name"])
        if calls == ["job"]:
            scheduler.tick(tmp_path, now=NOW + scheduler.RESERVATION_TTL)
        return done("run-" + str(len(calls)))

    monkeypatch.setattr(scheduler, "invoke", invoke)
    scheduler.tick(tmp_path, now=NOW)
    assert calls.count("next") == 1
    assert state(tmp_path)["jobs"]["sample/next"]["last_status"] == "success"


def test_active_retry_and_a_new_schedule_get_separate_attempts_after_restart(tmp_path, monkeypatch):
    platform(tmp_path)
    calls = []
    def invoke(**kwargs):
        calls.append(kwargs["trigger"])
        return done(f"r{len(calls)}", status="failed" if len(calls) == 1 else "success")
    monkeypatch.setattr(scheduler, "invoke", invoke)
    scheduler.tick(tmp_path, now=NOW)
    first = state(tmp_path)["jobs"][KEY]["claim_id"]
    at = NOW + scheduler.RETRY_DELAY
    latest, retry = scheduler.tick(tmp_path, now=at)
    assert latest.slot == at.isoformat(timespec="minutes") and retry.slot == NOW.isoformat(timespec="minutes")
    assert len({first, *(item["claim_id"] for item in calls)}) == 3
    assert state(tmp_path)["jobs"][KEY]["last_run_id"] == latest.run.run_id
    assert not state(tmp_path)["pending_slots"][KEY]
    assert not scheduler.tick(tmp_path, now=at)


def test_expired_final_reservation_is_closed_and_old_attempt_does_not_revive_it(tmp_path):
    platform(tmp_path, schedule="0 10 * * *")
    for i in range(scheduler.MAX_ATTEMPTS_PER_SLOT):
        final, = scheduler.due_jobs(tmp_path, now=NOW + i * scheduler.RESERVATION_TTL)
    exhausted = NOW + scheduler.MAX_ATTEMPTS_PER_SLOT * scheduler.RESERVATION_TTL
    assert not scheduler.due_jobs(tmp_path, now=exhausted)
    path = tmp_path / scheduler.DEFAULT_SCHEDULER_STATE
    assert not scheduler._settle_slot(path, final, {"last_status": "success"})
    assert state(tmp_path)["jobs"][KEY]["last_failure_kind"] == "claim-expired"


def test_broken_queue_and_audit_do_not_strand_reserved_slots(tmp_path, monkeypatch):
    platform(tmp_path, second=True)
    path = tmp_path / scheduler.DEFAULT_DELIVERY_QUEUE
    path.parent.mkdir(parents=True)
    path.write_bytes(b"{")
    def broken(*args, **kwargs):
        raise OSError("audit offline")
    def invoke(**kwargs):
        if kwargs["trigger"]["job_id"] == KEY:
            raise RuntimeError("one broken job")
        return done("healthy")
    monkeypatch.setattr(scheduler, "invoke", invoke)
    monkeypatch.setattr(scheduler, "append_jsonl", broken)
    batch = scheduler.tick(tmp_path, now=NOW)
    assert len(batch) == 2
    jobs = state(tmp_path)["jobs"]
    assert jobs[KEY]["last_status"] == "failed"
    assert jobs["sample/next"]["last_status"] == "success"
    assert next(path.parent.glob(path.name + ".corrupt-*")).read_bytes() == b"{"
