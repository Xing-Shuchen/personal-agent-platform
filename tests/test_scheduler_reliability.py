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


def tick_cli(root, now=NOW, *extra):
    return cli.main(["tick", "--root", str(root), "--now", now.isoformat(), *extra])


def test_mixed_outcomes_exit_nonzero_and_retry_only_the_failed_branch(tmp_path, monkeypatch, capsys):
    from pap.run import runs

    platform(tmp_path, schedule="0 10 * * *", delivery="user-home", split=True)
    invoked = []
    def invoke(**kwargs):
        invoked.append(kwargs["trigger"]["job_id"])
        return done("split", text="first\n[[POLITICS]]\nsecond")
    sent = []
    def send(response, **kwargs):
        sent.append((response, kwargs["target"]))
        return "failed" if len(sent) == 1 else "sent"
    monkeypatch.setattr(scheduler, "invoke", invoke)
    monkeypatch.setattr(scheduler, "_send_message", send)
    assert tick_cli(tmp_path) == 1
    assert "failed+politics-deferred" in capsys.readouterr().out
    job = state(tmp_path)["jobs"][KEY]
    assert job["last_status"] == "success"
    assert job["last_deliveries"] == {"general": "failed", "politics": "deferred"}
    path = tmp_path / scheduler.DEFAULT_DELIVERY_QUEUE
    initial = json.loads(path.read_text())["entries"]
    assert {r["branch"]: r["attempts"] for r in initial} == {"general": 1, "politics": 0}
    assert len({r["message_id"] for r in initial}) == 2

    batch = scheduler.tick(tmp_path, now=NOW + timedelta(minutes=1))
    assert not batch and not batch.failed
    progress, = batch.deferred
    assert (progress.branch, progress.status) == ("politics", "deferred-sent")
    history, = runs(tmp_path / "var/state/runs.jsonl")
    assert history["deliveries"] == {"general": "failed", "politics": "deferred-sent"}
    assert "failed" in history["delivery"]
    assert state(tmp_path)["jobs"][KEY]["last_deliveries"] == history["deliveries"]
    assert tick_cli(tmp_path, NOW + scheduler.DELIVERY_RETRY_DELAY) == 0
    assert "deferred-sent" in capsys.readouterr().out
    assert invoked == [KEY]
    assert sent == [("first", "primary"), ("second", "alternate"), ("first", "primary")]
    assert not json.loads(path.read_text())["entries"]
    assert state(tmp_path)["jobs"][KEY]["last_deliveries"] == {
        "general": "deferred-sent", "politics": "deferred-sent",
    }


def test_immediate_claim_precedes_send_and_timeout_needs_manual_check(tmp_path, monkeypatch):
    platform(tmp_path, schedule="0 10 * * *", delivery="user-home")
    monkeypatch.setattr(scheduler, "invoke", lambda **_: done("uncertain"))
    queue = tmp_path / scheduler.DEFAULT_DELIVERY_QUEUE
    attempts = []
    def send(command, **kwargs):
        record, = json.loads(queue.read_text())["entries"]
        attempts.append((record["status"], record["attempts"], record["message_id"]))
        raise subprocess.TimeoutExpired(command, 60)
    batch = scheduler.tick(tmp_path, now=NOW, sender=send)
    assert batch.failed
    item, = batch
    assert item.run.status == "success"
    result, = item.deliveries
    assert result.status == "unknown" and result.failed
    assert attempts == [("sending", 1, result.message_id)]
    scheduler.tick(tmp_path, now=NOW + timedelta(hours=1), sender=send)
    assert len(attempts) == 1
    assert cli.main(["delivery", "resolve", result.message_id, "--outcome", "sent",
                     "--root", str(tmp_path)]) == 0
    assert state(tmp_path)["jobs"][KEY]["last_deliveries"] == {"general": "deferred-sent"}


def test_queue_only_retries_and_expiration_set_exit_code_without_rerunning_job(tmp_path, monkeypatch,
                                                                              capsys):
    platform(tmp_path, schedule="0 10 * * *", delivery="user-home")
    calls = []
    def fail(response, **kwargs):
        calls.append(kwargs.get("message_id"))
        return "failed"
    monkeypatch.setattr(scheduler, "_send_message", fail)
    monkeypatch.setattr(scheduler, "invoke", lambda **_: done("run", text="private-body"))
    assert tick_cli(tmp_path) == 1
    monkeypatch.setattr(scheduler, "invoke", lambda **_: pytest.fail("do not regenerate a delivery"))
    for i in range(1, scheduler.MAX_DELIVERY_ATTEMPTS):
        when = NOW + i * scheduler.DELIVERY_RETRY_DELAY
        assert tick_cli(tmp_path, when, "--dry-run") == 0 and len(calls) == i
        assert tick_cli(tmp_path, when) == 1
    output = capsys.readouterr().out
    assert "deferred-retrying" in output and "deferred-expired" in output
    assert "private-body" not in output and "primary" not in output
    assert calls[0] and len(set(calls)) == 1 and len(calls) == scheduler.MAX_DELIVERY_ATTEMPTS
    job = state(tmp_path)["jobs"][KEY]
    assert job["last_status"] == "success" and job["last_delivery"] == "deferred-expired"
    assert tick_cli(tmp_path, NOW + timedelta(hours=1)) == 0
    assert len(calls) == scheduler.MAX_DELIVERY_ATTEMPTS


def test_old_queue_result_cannot_change_newer_slot(tmp_path, monkeypatch):
    platform(tmp_path, schedule="0,1 10 * * *", delivery="user-home")
    replies = iter([done("older"), done("newer")])
    monkeypatch.setattr(scheduler, "invoke", lambda **_: next(replies))
    monkeypatch.setattr(scheduler, "_send_message",
                        lambda *a, **k: "failed" if k["run_id"] == "older" else "sent")
    scheduler.tick(tmp_path, now=NOW)
    scheduler.tick(tmp_path, now=NOW + timedelta(minutes=1))
    latest = state(tmp_path)["jobs"][KEY]
    assert latest["last_run_id"] == "newer"
    queue_only = scheduler.tick(tmp_path, now=NOW + scheduler.DELIVERY_RETRY_DELAY)
    assert not queue_only and queue_only.failed
    assert queue_only.deferred[0].status == "deferred-retrying"
    assert state(tmp_path)["jobs"][KEY] == latest


def test_notify_failure_is_visible_and_does_not_suppress_next_attempt(tmp_path, monkeypatch):
    platform(tmp_path, notify={"target": "target", "account": "account", "channel": "local"})
    monkeypatch.setattr(scheduler, "invoke",
                        lambda **_: done("r", status="not_ready", text="NOT_READY", error="missing"))
    sent = []
    def send(*args, **kwargs):
        sent.append(1)
        return "failed" if len(sent) == 1 else "sent"
    monkeypatch.setattr(scheduler, "_send_message", send)
    assert tick_cli(tmp_path) == 1
    assert tick_cli(tmp_path, NOW + timedelta(minutes=1)) == 0
    assert len(sent) == 2


def test_queue_error_fails_cli_but_still_settles_current_job(tmp_path, monkeypatch, capsys):
    platform(tmp_path, schedule="0 10 * * *")
    monkeypatch.setattr(scheduler, "invoke", lambda **_: done("good"))
    path = tmp_path / scheduler.DEFAULT_DELIVERY_QUEUE
    path.parent.mkdir(parents=True)
    path.write_bytes(b"{}")
    assert tick_cli(tmp_path) == 1
    assert "queue-error" in capsys.readouterr().out
    assert state(tmp_path)["jobs"][KEY]["last_run_id"] == "good"


def test_enqueue_error_in_one_branch_does_not_fail_model_or_skip_its_sibling(tmp_path, monkeypatch):
    from pap.delivery import DeliveryQueue

    platform(tmp_path, schedule="0 10 * * *", delivery="user-home", split=True)
    monkeypatch.setattr(scheduler, "invoke", lambda **_: done("split", text="a\n[[POLITICS]]\nb"))
    enqueue = DeliveryQueue.enqueue
    def partially_broken(self, **kwargs):
        if kwargs["branch"] == "politics":
            raise OSError("offline")
        return enqueue(self, **kwargs)
    monkeypatch.setattr(DeliveryQueue, "enqueue", partially_broken)
    calls = []
    def send(command, **kwargs):
        calls.append(command[-1])
        return subprocess.CompletedProcess(command, 0, "", "")
    batch = scheduler.tick(tmp_path, now=NOW, sender=send)
    assert batch.failed and batch[0].run.status == "success"
    assert calls == ["a"]
    assert {item.branch: item.status for item in batch[0].deliveries} == {
        "general": "sent", "politics": "queue-error",
    }


def test_concurrent_drain_finishes_before_split_job_audit_and_settlement(tmp_path, monkeypatch):
    from pap.run import runs

    platform(tmp_path, schedule="0 10 * * *", delivery="user-home", split=True)
    monkeypatch.setattr(scheduler, "invoke", lambda **_: done("same", text="one\n[[POLITICS]]\ntwo"))
    sent = []
    def sender(command, **kwargs):
        sent.append(command[-1])
        if command[-1] == "one":
            other = scheduler.tick(tmp_path, now=NOW + timedelta(minutes=1), sender=sender)
            assert [r.status for r in other.deferred] == ["deferred-sent"]
        return subprocess.CompletedProcess(command, 0, "", "")

    batch = scheduler.tick(tmp_path, now=NOW, sender=sender)
    assert sent == ["one", "two"] and not batch.failed
    expected = {"general": "sent", "politics": "deferred-sent"}
    assert state(tmp_path)["jobs"][KEY]["last_deliveries"] == expected
    history, = runs(tmp_path / "var/state/runs.jsonl")
    assert history["deliveries"] == expected
    assert history["delivery"] == "sent+politics-deferred-sent"


def test_missing_destination_can_be_configured_for_a_queued_retry(tmp_path, monkeypatch):
    platform(tmp_path, schedule="0 10 * * *", delivery="user-home")
    monkeypatch.setattr(scheduler, "invoke", lambda **_: done("missing-route"))
    monkeypatch.delenv("PAP_OPENCLAW_DELIVERY_TARGET")
    sent = []
    def sender(command, **kwargs):
        sent.append(command[command.index("--target") + 1])
        return subprocess.CompletedProcess(command, 0, "", "")
    batch = scheduler.tick(tmp_path, now=NOW, sender=sender)
    assert batch.failed and batch[0].delivery == "unconfigured" and not sent
    monkeypatch.setenv("PAP_OPENCLAW_DELIVERY_TARGET", "new-route")
    retry = scheduler.tick(tmp_path, now=NOW + scheduler.DELIVERY_RETRY_DELAY, sender=sender)
    assert not retry.failed and retry.deferred[0].status == "deferred-sent"
    assert sent == ["new-route"]


def test_failed_immediate_audit_does_not_convert_delivery_to_a_rerun(tmp_path, monkeypatch):
    platform(tmp_path, schedule="0 10 * * *", delivery="user-home")
    monkeypatch.setattr(scheduler, "invoke", lambda **_: done("one"))
    def broken(*args, **kwargs):
        raise OSError("read-only log")
    monkeypatch.setattr(scheduler, "append_jsonl", broken)
    sent = []
    def sender(command, **kwargs):
        sent.append(command[-1])
        return subprocess.CompletedProcess(command, 0, "", "")
    batch = scheduler.tick(tmp_path, now=NOW, sender=sender)
    assert batch.failed and batch[0].audit_error == "OSError"
    assert batch[0].run.status == "success" and batch[0].delivery == "sent"
    assert state(tmp_path)["jobs"][KEY]["last_status"] == "success"
    assert not scheduler.tick(tmp_path, now=NOW + scheduler.DELIVERY_RETRY_DELAY, sender=sender)
    assert sent == ["reply"]


@pytest.mark.parametrize("recovered", [False, True])
def test_queued_reminder_retries_only_while_still_relevant(tmp_path, monkeypatch, recovered):
    platform(tmp_path, schedule="0,1 10 * * *" if recovered else "0 10 * * *",
             notify={"target": "target", "account": "account", "channel": "local"})
    replies = iter([done("old", status="not_ready", text="NOT_READY", error="unavailable"),
                    done("recovered")])
    monkeypatch.setattr(scheduler, "invoke", lambda **_: next(replies))
    sent = []
    def send(command, **kwargs):
        sent.append(command[-1])
        return subprocess.CompletedProcess(command, int(len(sent) == 1), "", "")
    first = scheduler.tick(tmp_path, now=NOW, sender=send)
    assert first.failed and first[0].delivery == "notify-failed"
    assert scheduler.list_deliveries(tmp_path)[0].branch == "notify"
    if recovered:
        scheduler.tick(tmp_path, now=NOW + timedelta(minutes=1), sender=send)
    retry = scheduler.tick(tmp_path, now=NOW + scheduler.DELIVERY_RETRY_DELAY, sender=send)
    assert not retry.failed
    if recovered:
        assert len(sent) == 1 and state(tmp_path)["jobs"][KEY]["last_status"] == "success"
    else:
        assert sent == [sent[0], sent[0]]
        assert state(tmp_path)["jobs"][KEY]["notify_signature"]
    assert not scheduler.list_deliveries(tmp_path)


def test_unknown_reminder_does_not_repeat_for_the_same_reason(tmp_path, monkeypatch):
    platform(tmp_path, notify={"target": "target", "account": "account", "channel": "local"})
    replies = iter([done(str(i), status="not_ready", text="NOT_READY", error="missing") for i in range(3)])
    monkeypatch.setattr(scheduler, "invoke", lambda **_: next(replies))
    sent = []
    def send(command, **kwargs):
        sent.append(command[-1])
        raise subprocess.TimeoutExpired(command, 60)
    for n in range(2):
        batch = scheduler.tick(tmp_path, now=NOW + timedelta(minutes=n), sender=send)
        assert batch.failed and batch[0].delivery == "notify-unknown"
    assert len(sent) == 1
    pending, = scheduler.list_deliveries(tmp_path)
    assert cli.main(["delivery", "resolve", pending.message_id, "--outcome", "sent",
                     "--root", str(tmp_path)]) == 0
    assert not scheduler.tick(tmp_path, now=NOW + timedelta(minutes=2), sender=send).failed
    assert len(sent) == 1


def test_tick_accepts_utc_suffix_for_both_cli_time_and_stored_slots(tmp_path, monkeypatch):
    platform(tmp_path, schedule="0 10 * * *")
    calls = []
    def invoke(**kwargs):
        calls.append(kwargs["trigger"]["job_id"])
        return done("utc")
    monkeypatch.setattr(scheduler, "invoke", invoke)
    args = ["tick", "--root", str(tmp_path), "--now", "2026-10-02T10:00:00Z"]
    assert cli.main(args) == 0
    path = tmp_path / scheduler.DEFAULT_SCHEDULER_STATE
    data = state(tmp_path)
    data["jobs"][KEY]["last_slot"] = "2026-10-02T10:00:00Z"
    path.write_text(json.dumps(data))
    assert cli.main(args) == 0
    assert calls == [KEY]


@pytest.mark.parametrize("available", [False, True])
def test_manual_and_scheduled_jobs_share_prerequisites_and_identity(tmp_path, monkeypatch, available):
    from pap import run
    platform(tmp_path, schedule="0 10 * * *", requires_env=["PAP_DEMO_INPUT"], args={"version": 1})
    monkeypatch.setenv("PAP_DEMO_INPUT", "input" if available else "   ")
    calls = []
    def fake(cmd, **options):
        calls.append(options["env"]["PAP_JOB_ID"])
        return subprocess.CompletedProcess(cmd, 0, "NO_REPLY", "")
    actual = run.invoke
    monkeypatch.setattr(run, "invoke", lambda **kw: actual(**kw, command_runner=fake))
    assert cli.main(["job", "run", KEY, "--root", str(tmp_path), "--arg", "version=2"]) == 0
    scheduled, = scheduler.tick(tmp_path, now=NOW, command_runner=fake)
    status = "success" if available else "skipped"
    assert scheduled.run.status == status
    manual, timer = run.runs(tmp_path / "var/state/runs.jsonl")
    assert [row["status"] for row in (manual, timer)] == [status, status]
    assert [row["trigger"]["job_name"] for row in (manual, timer)] == ["job", "job"]
    assert manual["job_id"] == timer["job_id"] == KEY
    assert manual["args"]["version"] == 2 and timer["args"]["version"] == 1
    assert calls == ([KEY, KEY] if available else [])
    assert cli.main(["invoke", "sample", "demo", "--root", str(tmp_path)]) == 0
    assert calls[-1] == ""


@pytest.mark.parametrize("overlap", ["same", "changed", "recovered"])
def test_reminder_ack_follows_only_the_same_outstanding_condition(tmp_path, monkeypatch, overlap):
    platform(tmp_path, notify={"target": "target", "account": "account", "channel": "local"})
    def missing(rid, reason="missing"):
        return done(rid, status="not_ready", text="NOT_READY", error=reason)
    newer = {"same": missing("second"), "changed": missing("second", "other"),
             "recovered": done("second")}[overlap]
    replies = iter([missing("first"), newer, missing("third")])
    monkeypatch.setattr(scheduler, "invoke", lambda **_: next(replies))
    sent, other = [], []
    def send(command, **kwargs):
        sent.append(command[-1])
        if len(sent) == 1:
            other.extend(scheduler.tick(tmp_path, now=NOW + timedelta(minutes=1), sender=send))
        return subprocess.CompletedProcess(command, 0, "", "")
    first = scheduler.tick(tmp_path, now=NOW, sender=send)
    assert first[0].delivery == "notified" and len(other) == 1
    entry = state(tmp_path)["jobs"][KEY]
    assert entry["last_run_id"] == "second"
    assert "pending_notify_id" not in entry
    if overlap == "same":
        assert other[0].delivery == "notify-unknown"
        assert entry["last_delivery"] == "notified"
    assert not scheduler.tick(tmp_path, now=NOW + timedelta(minutes=2), sender=send).failed
    assert len(sent) == {"same": 1, "changed": 3, "recovered": 2}[overlap]
    assert not scheduler.list_deliveries(tmp_path)


def test_reminder_reuses_outbox_receipt_after_lost_scheduler_update(tmp_path, monkeypatch):
    platform(tmp_path, notify={"target": "target", "account": "account", "channel": "local"})
    replies = iter([done(rid, status="not_ready", text="NOT_READY", error="reason")
                    for rid in ("first", "second")])
    monkeypatch.setattr(scheduler, "invoke", lambda **_: next(replies))
    sent = []
    def send(command, **kwargs):
        sent.append(command[-1])
        return subprocess.CompletedProcess(command, 0, "", "")
    with monkeypatch.context() as patch:
        patch.setattr(scheduler, "_record_delivery", lambda path, result: result)
        scheduler.tick(tmp_path, now=NOW, sender=send)
    assert state(tmp_path)["jobs"][KEY]["pending_notify_id"]
    again = scheduler.tick(tmp_path, now=NOW + timedelta(minutes=1), sender=send)
    assert again[0].delivery == "notified" and len(sent) == 1
    assert state(tmp_path)["jobs"][KEY]["notify_signature"]


def test_command_readiness_shared_by_preview_manual_and_timer(tmp_path, monkeypatch, capsys):
    from pap import run
    from scripts.install_agents import main as install

    private_input = tmp_path / "private-location"
    monkeypatch.setenv("DEMO_INPUT", str(private_input))
    monkeypatch.setenv("PATH", "tools")
    platform(tmp_path, runner="command", command=["tools/demo", "run"],
             requires_commands=["helper"], requires_files=["${DEMO_INPUT}/source", "${PAP_ROOT}/wrapper"],
             requires_dirs=["${DEMO_INPUT}"])
    args = ["--root", str(tmp_path)]
    assert cli.main(["validate", *args, "--json"]) == 0
    job = json.loads(capsys.readouterr().out)[0]["jobs"][0]
    expected = ["command=tools/demo", "command=helper", "file=${DEMO_INPUT}/source",
                "file=${PAP_ROOT}/wrapper", "dir=${DEMO_INPUT}"]
    assert job["readiness"] == "unconfigured" and job["missing"] == expected
    for command in (["jobs"], ["validate"], ["tick", "--dry-run", "--now", NOW.isoformat()]):
        assert cli.main([*command, *args]) == 0
        text = capsys.readouterr().out
        assert "readiness=unconfigured" in text and all(item in text for item in expected)
        assert str(private_input) not in text
    assert install([*args, "--openclaw-home", str(tmp_path / "empty"), "--list-only"]) == 0
    assert "readiness=unconfigured" in capsys.readouterr().out
    assert not (tmp_path / "var/state").exists()

    calls = []
    def fake(cmd, **options):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "NO_REPLY", "")
    actual = run.invoke
    monkeypatch.setattr(run, "invoke", lambda **kw: actual(**kw, command_runner=fake))
    assert cli.main(["job", "run", KEY, *args]) == 0
    assert "Missing job prerequisites" in capsys.readouterr().err
    batch = scheduler.tick(tmp_path, now=NOW, command_runner=fake)
    assert not batch.failed and batch[0].run.status == "skipped" and calls == []
    completed = [r for r in records(tmp_path) if r["event"] == "run.completed"]
    assert len(completed) == 2 and all(r["failure_kind"] == "config" for r in completed)
    assert all(not r["retryable"] and str(private_input) not in r["error"] for r in completed)

    private_input.mkdir()
    (private_input / "source").touch()
    (tmp_path / "wrapper").touch()
    (tmp_path / "tools").mkdir()
    for binary in ("helper", "demo"):
        path = tmp_path / "tools" / binary
        path.write_text("never execute in readiness checks")
        path.chmod(0o755)
    assert cli.main(["jobs", *args]) == 0
    assert "readiness=ready" in capsys.readouterr().out
    assert cli.main(["job", "run", KEY, *args]) == 0
    next_slot, = scheduler.tick(tmp_path, now=NOW + timedelta(minutes=1), command_runner=fake)
    assert next_slot.run.status == "success" and calls == [["tools/demo", "run"]] * 2


def test_local_job_opt_out_keeps_siblings_and_blocks_manual_runs(tmp_path, capsys):
    platform(tmp_path, second=True)
    config = tmp_path / "var/config/agents.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("agents:\n  sample:\n    enabled: true\n    jobs:\n      job: {enabled: false}\n")
    preview, = scheduler.tick(tmp_path, now=NOW, dry_run=True)
    assert preview.job_key == "sample/next"
    assert cli.main(["job", "run", KEY, "--root", str(tmp_path)]) == 2
    assert "disabled" in capsys.readouterr().err
    assert not (tmp_path / "var/state/runs.jsonl").exists()
