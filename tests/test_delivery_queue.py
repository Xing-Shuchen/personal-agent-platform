"""Offline delivery failures, restarts and overlapping scheduler workers."""

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event

import pytest

from pap import cli, scheduler

NOW = datetime(2026, 10, 2, 10, tzinfo=timezone.utc)


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setattr(scheduler, "_now", lambda: NOW)
    return tmp_path / scheduler.DEFAULT_DELIVERY_QUEUE


def enqueue(path, rid, **extra):
    return scheduler._queue_deferred_delivery(
        path, run_id=rid, job_key="demo/job", response=f"message-{rid}",
        deliver_at=NOW, channel="mail", account="demo", target="recipient", **extra,
    )


def drain(path, send, now=NOW):
    return scheduler._drain_deferred_deliveries(
        path, now=now, run_log=path.with_name("runs.jsonl"), target=None, sender=send,
    )


def successful(calls):
    def send(command, **kwargs):
        calls.append(command[-1])
        return subprocess.CompletedProcess(command, 0, "", "")
    return send


def test_checkpoint_each_receipt_before_audit_and_deduplicate_after_restart(queue, monkeypatch):
    for rid in ("a", "b", "c"):
        enqueue(queue, rid)
    calls = []
    append = scheduler.append_jsonl
    def write(path, event):
        if event.get("run_id") == "b":
            raise OSError("audit offline")
        append(path, event)

    with monkeypatch.context() as m:
        m.setattr(scheduler, "append_jsonl", write)
        outcomes = drain(queue, successful(calls))
    assert [result.audit_error for result in outcomes] == ["", "OSError", ""]
    enqueue(queue, "a")
    drain(queue, successful(calls))
    assert calls == ["message-a", "message-b", "message-c"]
    data = json.loads(queue.read_text())
    assert not data["entries"] and len(data["receipts"]) == 3
    assert "message-" not in queue.read_text() and "recipient" not in queue.read_text()


def test_branch_id_is_stable_and_different_even_for_identical_payloads(queue):
    ids = [enqueue(queue, "same", branch=branch) for branch in ("general", "politics", "general")]
    assert ids[0] == ids[2] and ids[0] != ids[1]
    calls = []
    assert [r.message_id for r in drain(queue, successful(calls))] == ids[:2]
    assert calls == ["message-same", "message-same"]
    assert not drain(queue, successful(calls))


def test_network_wait_does_not_lock_queue_or_let_second_worker_take_claim(queue):
    started, release = Event(), Event()
    enqueue(queue, "a")
    calls = []
    def blocked(command, **kwargs):
        started.set()
        assert release.wait(8)
        return successful(calls)(command)

    with ThreadPoolExecutor(2) as pool:
        pending = pool.submit(drain, queue, blocked)
        try:
            assert started.wait(3)
            pool.submit(enqueue, queue, "b").result(timeout=3)
            pool.submit(drain, queue, successful(calls)).result(timeout=3)
            assert calls == ["message-b"]
        finally:
            release.set()
        pending.result(timeout=3)
    assert calls == ["message-b", "message-a"]
    assert not json.loads(queue.read_text())["entries"]


@pytest.mark.parametrize("damage", [b'{"entries": [', b'{"entries": [null]}', b'\xff', b'{}'])
def test_corrupt_queue_kept_byte_for_byte_and_error_reported(queue, damage):
    queue.parent.mkdir(parents=True)
    queue.write_bytes(damage)
    result, = drain(queue, successful([]))
    assert result.status == "queue-error"
    preserved, = queue.parent.glob(queue.name + ".corrupt-*")
    assert preserved.read_bytes() == damage
    enqueue(queue, "fresh")
    assert json.loads(queue.read_text())["entries"][0]["run_id"] == "fresh"
    assert preserved.read_bytes() == damage


@pytest.mark.parametrize("failure", ["timeout", "lost-ack", "crash"])
def test_uncertain_delivery_requires_reconciliation_before_retry(queue, tmp_path, monkeypatch,
                                                                 capsys, failure):
    message_id = enqueue(queue, "uncertain")
    calls = []
    def uncertain(command, **kwargs):
        result = successful(calls)(command)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 60)
        if failure == "crash":
            raise SystemExit()
        from pap import delivery
        def no_space(*args, **kwargs):
            raise OSError("disk full")
        m.setattr(delivery, "save_json", no_space)
        return result

    with monkeypatch.context() as m:
        if failure == "crash":
            with pytest.raises(SystemExit):
                drain(queue, uncertain)
        else:
            result, = drain(queue, uncertain)
            assert result.status == "deferred-unknown"
    drain(queue, successful(calls), NOW + timedelta(hours=1))
    assert calls == ["message-uncertain"]
    item, = json.loads(queue.read_text())["entries"]
    assert item["status"] == "unknown" and item["attempts"] == 1
    root = ["--root", str(tmp_path)]
    assert cli.main(["delivery", "list", *root]) == 0
    output = capsys.readouterr().out
    assert message_id in output and "unknown" in output
    assert "message-uncertain" not in output and "recipient" not in output
    outcome = "not-sent" if failure == "crash" else "sent"
    resolve = ["delivery", "resolve", message_id, "--outcome", outcome, *root]
    assert cli.main(resolve) == 0
    assert cli.main(resolve) != 0
    assert calls == ["message-uncertain"]
    drain(queue, successful(calls), NOW + timedelta(hours=2))
    assert len(calls) == (2 if outcome == "not-sent" else 1)
    assert not json.loads(queue.read_text())["entries"]


def test_legacy_split_entries_keep_distinct_identity_and_freeze_route_on_retry(queue, monkeypatch):
    queue.parent.mkdir(parents=True)
    old = {"job_key": "demo/job", "run_id": "old", "deliver_at": NOW.isoformat()}
    queue.write_text(json.dumps({"entries": [{**old, "response": "a"}, {**old, "response": "b"}]}))
    monkeypatch.setenv("PAP_OPENCLAW_CHANNEL", "test")
    monkeypatch.setenv("PAP_OPENCLAW_ACCOUNT", "original")
    calls = []
    def send(command, **kwargs):
        calls.append((command[command.index("--account") + 1], command[-1]))
        return subprocess.CompletedProcess(command, int(len(calls) == 1), "", "")
    def run(now):
        return scheduler._drain_deferred_deliveries(
            queue, now=now, run_log=queue.with_name("runs.jsonl"), target="local", sender=send,
        )
    first, second = run(NOW)
    assert first.message_id != second.message_id
    monkeypatch.setenv("PAP_OPENCLAW_ACCOUNT", "changed")
    retry, = run(NOW + scheduler.DELIVERY_RETRY_DELAY)
    assert first.message_id == retry.message_id
    assert calls == [("original", "a"), ("original", "b"), ("original", "a")]


def test_read_errors_and_future_versions_never_destroy_the_queue(queue, monkeypatch):
    from pathlib import Path
    enqueue(queue, "a")
    raw = queue.read_bytes()
    read_text = Path.read_text
    def unreadable(path, **kwargs):
        if path == queue:
            raise OSError("transient I/O error")
        return read_text(path, **kwargs)
    calls = []
    with monkeypatch.context() as m:
        m.setattr(Path, "read_text", unreadable)
        result, = drain(queue, successful(calls))
        assert result.status == "queue-error"
    assert queue.read_bytes() == raw and not calls
    future = b'{"version": 100, "entries": []}'
    queue.write_bytes(future)
    result, = drain(queue, successful(calls))
    assert result.status == "queue-error" and queue.read_bytes() == future
    assert not list(queue.parent.glob(queue.name + ".corrupt-*"))


def test_unwritten_claim_blocks_send_and_telemetry_failure_does_not_lose_ack(queue, monkeypatch):
    from pap import delivery
    enqueue(queue, "a")
    calls = []
    def broken(*args, **kwargs):
        raise OSError("offline")
    with monkeypatch.context() as m:
        m.setattr(delivery, "save_json", broken)
        assert drain(queue, successful(calls))[0].status == "queue-error"
    assert not calls
    monkeypatch.setattr(scheduler.paplog, "event", broken)
    assert drain(queue, successful(calls))[0].status == "deferred-sent"
    assert not drain(queue, successful(calls))
    assert calls == ["message-a"]


def test_delayed_completion_cannot_overwrite_operator_resolution_or_a_new_claim(queue):
    from pap.delivery import DeliveryQueue, SENDING_GRACE
    mid = enqueue(queue, "a")
    store = DeliveryQueue(queue)
    old = store.claim(mid, NOW)
    assert store.claim(mid, NOW) is None
    then = NOW + SENDING_GRACE
    assert store.snapshot(then)[0]["status"] == "unknown"
    store.resolve(mid, "not-sent", then)
    new = store.claim(mid, then + scheduler.DELIVERY_RETRY_DELAY)
    assert new and old["attempt_id"] != new["attempt_id"]
    with pytest.raises(ValueError):
        store.finish(old, "sent", then)
    assert store.snapshot(then)[0]["attempt_id"] == new["attempt_id"]
    store.finish(new, "sent", then + scheduler.DELIVERY_RETRY_DELAY)
    assert not store.snapshot(then)


def test_legacy_proactive_message_without_candidate_receipt_is_retired(queue):
    scheduler._queue_deferred_delivery(
        queue, run_id="legacy", job_key="intelligence/intelligence-pulse",
        response="stale", deliver_at=NOW, channel="mail", account="demo", target="recipient")
    calls = []
    outcome, = drain(queue, successful(calls))
    assert not calls and outcome.status == "deferred-superseded"
    assert drain(queue, successful(calls)) == []
