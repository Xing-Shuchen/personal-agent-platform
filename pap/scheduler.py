"""Platform scheduler: resolve due manifest jobs and invoke their skills."""

from __future__ import annotations

import fcntl
import hashlib
import logging
import os
import secrets
import subprocess
import re
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

from .delivery import DELIVERY_RETRY_DELAY, MAX_DELIVERY_ATTEMPTS, DeliveryQueue, DeliveryResult
from .run import RunResult, invoke, is_retryable, normalize_terminal_response
from .schedule import matches_schedule
from .spec import AgentSpec, ProactiveJob, load_platform, parse_deliver_at
from .state import append_jsonl, load_json, save_json
from paplog import observe as paplog
from paplog.core import ulid

DEFAULT_SCHEDULER_STATE = Path("var/state/scheduler-state.json")
DEFAULT_DELIVERY_QUEUE = Path("var/state/delivery-queue.json")
MAX_CATCHUP = timedelta(hours=24)
RESERVATION_TTL = timedelta(hours=6)  # 必须大于最长单次运行时长（PAP_RUN_TIMEOUT_SECONDS=14400s，2026-09-21 由 3600s 上调），否则超长运行会被后续 tick 重复认领
RETRY_DELAY = timedelta(minutes=5)
MAX_ATTEMPTS_PER_SLOT = 3
GATEWAY_RETRY_MAX_ATTEMPTS = 12
GATEWAY_UNAVAILABLE_MARKERS = (
    "gateway.auth.token is configured as a secret reference",
    "lost the connection to openclaw",
    "gateway agent call connection closed",
    "econnrefused",
    "socket hang up",
)
JITTER_MAX_MINUTES = 5
LEAK_MARKERS = (
    "<invoke name=",
    "</｜｜DSML｜",
    "｜｜DSML｜｜",
    "sqlite3.connect(",
    "The tool run finished, but no final summary was produced.",
)


def gateway_unavailable(*texts: str | None) -> bool:
    """True when the runner's own words name gateway unavailability."""

    haystack = " ".join(text for text in texts if text).lower()
    return any(marker in haystack for marker in GATEWAY_UNAVAILABLE_MARKERS)


def _now() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


@contextmanager
def _locked_state(path: Path) -> Iterator[dict[str, Any]]:
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        state = load_json(path, {"version": 1, "jobs": {}})
        state.setdefault("version", 1)
        state.setdefault("jobs", {})
        yield state
        save_json(path, state)
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


@dataclass
class DueJob:
    spec: AgentSpec
    job: ProactiveJob
    slot: datetime
    jitter_minutes: int = 0
    claim_id: str | None = None
    claimed_monotonic: float = 0.0

    @property
    def key(self) -> str:
        return f"{self.spec.name}/{self.job.name}"


def _jitter_minutes(seed: str, job_key: str, slot: datetime) -> int:
    """Return a stable, uniformly distributed +/- five-minute slot offset.

    The scheduler sees each slot repeatedly while polling every minute.  A
    state-backed seed makes its offset random when first deployed, yet stable
    across those polls and across restarts.  That stability is what lets a
    negative offset run before the nominal cron minute without duplicates.
    """
    if JITTER_MAX_MINUTES == 0:
        return 0
    material = f"{seed}:{job_key}:{slot.isoformat(timespec='minutes')}".encode("utf-8")
    value = int.from_bytes(hashlib.sha256(material).digest()[:8], "big")
    return value % (JITTER_MAX_MINUTES * 2 + 1) - JITTER_MAX_MINUTES


def _target_interval_seconds(schedule: str) -> int | None:
    """Expose declared cadence when the repository's schedule syntax states it."""
    match = re.fullmatch(r"every\s+(\d+)\s*([mhd])", schedule.strip(), re.I)
    if not match:
        return None
    return int(match.group(1)) * {"m": 60, "h": 3600, "d": 86400}[match.group(2).lower()]


def _latest_jittered_due(
    job: ProactiveJob,
    *,
    job_key: str,
    start_exclusive: datetime,
    now: datetime,
    seed: str,
) -> tuple[datetime, int] | None:
    """Find the newest canonical slot whose jittered dispatch time has arrived.

    Search slightly into the future because a negative offset may make the
    next nominal slot eligible up to five minutes early.
    """
    window = timedelta(minutes=JITTER_MAX_MINUTES)
    cursor = (now + window).replace(second=0, microsecond=0)
    lower = (start_exclusive - window).replace(second=0, microsecond=0)
    while cursor >= lower:
        if matches_schedule(job.schedule, cursor, timezone_name=job.timezone):
            jitter = _jitter_minutes(seed, job_key, cursor)
            if cursor + timedelta(minutes=jitter) <= now:
                return cursor, jitter
        cursor -= timedelta(minutes=1)
    return None


@dataclass
class TickResult:
    job_key: str
    slot: str
    run: RunResult | None
    delivery: str


def _retry_at(entry: dict[str, Any]) -> datetime | None:
    """Apply the attempt budget to one slot, independently of any later one."""
    attempts = int(entry.get("attempts", 0))
    if entry.get("last_status") == "reserved":
        reserved = _parse_time(entry.get("reserved_at"))
        return reserved + RESERVATION_TTL if reserved and attempts < MAX_ATTEMPTS_PER_SLOT else None
    if entry.get("last_status") != "failed" or entry.get("last_retryable") is not True:
        return None
    cap = (GATEWAY_RETRY_MAX_ATTEMPTS if entry.get("last_failure_class") == "gateway_unavailable"
           else MAX_ATTEMPTS_PER_SLOT)
    finished = _parse_time(entry.get("last_finished_at"))
    return finished + RETRY_DELAY if finished and attempts < cap else None


def _reserve_slot(due: DueJob, entry: dict[str, Any], now: datetime) -> None:
    due.claim_id = secrets.token_hex(16)
    due.claimed_monotonic = time.monotonic()
    entry.update({
        "last_slot": due.slot.isoformat(timespec="minutes"),
        "last_jitter_minutes": due.jitter_minutes,
        "dispatch_at": (due.slot + timedelta(minutes=due.jitter_minutes)).isoformat(timespec="minutes"),
        "reserved_at": now.isoformat(timespec="seconds"),
        "claim_id": due.claim_id, "last_status": "reserved", "last_run_id": None,
        "attempts": int(entry.get("attempts", 0)) + 1,
    })
    for key in ("last_failure_kind", "last_failure_class", "last_retryable", "last_delivery",
                "last_finished_at", "last_deliveries"):
        entry.pop(key, None)


def _owned_slot(state: dict[str, Any], due: DueJob) -> dict[str, Any] | None:
    slot = due.slot.isoformat(timespec="minutes")
    entry = state.get("jobs", {}).get(due.key, {})
    if entry.get("last_slot") != slot:
        entry = state.get("pending_slots", {}).get(due.key, {}).get(slot, {})
    if (due.claim_id and entry.get("last_slot") == slot and entry.get("claim_id") == due.claim_id
            and entry.get("last_status") == "reserved"):
        return entry
    return None


def _begin_dispatch(path: Path, due: DueJob) -> bool:
    # Waiting behind another job (or a delivery) can consume the lease.
    # Use elapsed time so --now simulations do not mix clocks with the host.
    with _locked_state(path) as state:
        entry = _owned_slot(state, due)
        elapsed = timedelta(seconds=max(0.0, time.monotonic() - due.claimed_monotonic))
        if entry is None or elapsed >= RESERVATION_TTL:
            return False
        reserved = _parse_time(entry["reserved_at"])
        entry["reserved_at"] = (reserved + elapsed).isoformat(timespec="seconds")
        return True


def _settle_slot(path: Path, due: DueJob, fields: dict[str, Any]) -> bool:
    """Conditionally finish just this attempt. Old slots cannot update the job head."""
    with _locked_state(path) as state:
        entry = _owned_slot(state, due)
        if entry is None:
            return False
        entry.update(fields)
        if entry is state["jobs"][due.key]:
            if entry["last_status"] == "success":
                entry.pop("notify_signature", None)
        elif _retry_at(entry) is None:
            state["pending_slots"][due.key].pop(entry["last_slot"], None)
        return True


def due_jobs(
    root: Path,
    *,
    now: datetime | None = None,
    state_path: Path | None = None,
    reserve: bool = True,
) -> list[DueJob]:
    """Find new slots and outstanding retries, optionally reserving each attempt."""
    root = Path(root).resolve()
    now = (now or _now()).replace(second=0, microsecond=0)
    state_path = Path(state_path or root / DEFAULT_SCHEDULER_STATE)
    specs = load_platform(root)
    found: list[DueJob] = []

    state_context = (
        _locked_state(state_path)
        if reserve
        else nullcontext(load_json(state_path, {"version": 1, "jobs": {}}))
    )
    with state_context as state:
        # Keep one random seed in scheduler state.  It is not a credential; it
        # only makes each job/slot's jitter stable across ticks and restarts.
        if reserve:
            jitter_seed = state.setdefault("jitter_seed", secrets.token_hex(16))
        else:
            jitter_seed = state.get("jitter_seed", "pap-scheduler-jitter-preview-v1")
        previous_tick = _parse_time(state.get("last_tick_at"))
        lower = previous_tick or (now - timedelta(minutes=1))
        # A last_tick_at in the future (clock jump, VM resume, an operator's
        # `tick --now` mistake) would invert the scan window and silently stall
        # the whole scheduler; clamp the lower bound to just before this tick.
        lower = min(lower, now - timedelta(minutes=1))
        lower = max(lower, now - MAX_CATCHUP)
        job_state = state.setdefault("jobs", {})
        for spec in specs:
            if not spec.enabled:
                continue
            for job in spec.jobs:
                if not job.enabled:
                    # §40: declared, auditable, not yet scheduled. Preview ticks
                    # must not emit these: scheduler_health derives missed runs
                    # from due/skipped counts, and a dry-run never dispatches.
                    if reserve:
                        _observe("pap.schedule.skipped", job={"id": f"{spec.name}/{job.name}", "definition_version": "sha256:" + hashlib.sha256(spec.source_path.read_bytes()).hexdigest() if spec.source_path and spec.source_path.is_file() else None},
                                     agent={"id": spec.name}, attributes={"reason": "disabled", "tracking_class": spec.proactive_class})
                    continue
                key = f"{spec.name}/{job.name}"
                entry = job_state.get(key, {})
                previous_slot = _parse_time(entry.get("last_slot"))
                pending = state.setdefault("pending_slots", {}).setdefault(key, {})
                jittered_due = _latest_jittered_due(
                    job, job_key=key, start_exclusive=lower, now=now, seed=jitter_seed,
                )
                slot, jitter_minutes = jittered_due or (None, 0)
                if slot is not None and (previous_slot is None or previous_slot < slot):
                    if previous_slot and (entry.get("last_status") == "reserved" or _retry_at(entry)):
                        entry["last_slot"] = previous_slot.isoformat(timespec="minutes")
                        pending[entry["last_slot"]] = entry
                    latest = DueJob(spec=spec, job=job, slot=slot, jitter_minutes=jitter_minutes)
                    found.append(latest)
                    entry = {k: v for k, v in entry.items() if k == "notify_signature"}
                    if reserve:
                        _observe("pap.schedule.due", job={
                            "id": key, "definition_version": "sha256:" + hashlib.sha256(spec.source_path.read_bytes()).hexdigest()
                            if spec.source_path and spec.source_path.is_file() else None,
                        }, agent={"id": spec.name}, attributes={
                            "scheduled_for": slot.isoformat(), "due_at": now.isoformat(),
                            "schedule_lag_ms": max(0, (now - slot).total_seconds() * 1000),
                            "tracking_class": spec.proactive_class,
                            "target_interval_s": _target_interval_seconds(job.schedule),
                        })
                        job_state[key] = entry
                        _reserve_slot(latest, entry, now)

                # New work comes first. Recover older failed/abandoned slots
                # independently, even on a cadence shorter than the retry delay.
                for attempt in [entry, *pending.values()]:
                    retry_at = _retry_at(attempt)
                    retry_slot = _parse_time(attempt.get("last_slot"))
                    if retry_slot is None:
                        continue
                    reserved_at = _parse_time(attempt.get("reserved_at"))
                    running = attempt.get("last_status") == "reserved"
                    if running and reserved_at and now < reserved_at + RESERVATION_TTL:
                        continue
                    if attempt is not entry and (now - retry_slot > MAX_CATCHUP or retry_at is None):
                        pending.pop(attempt["last_slot"], None)
                        continue
                    if running and reserved_at and retry_at is None:
                        attempt.update(last_status="failed", last_failure_kind="claim-expired",
                                       last_retryable=False, last_finished_at=now.isoformat(timespec="seconds"))
                    if retry_at is None or retry_at > now:
                        continue
                    retry = DueJob(spec=spec, job=job, slot=retry_slot,
                                   jitter_minutes=int(attempt.get("last_jitter_minutes", 0)))
                    found.append(retry)
                    if reserve:
                        _reserve_slot(retry, attempt, now)
        if reserve:
            state["last_tick_at"] = now.isoformat(timespec="seconds")
            state["jobs"] = job_state
    return found


def _intentional_silence(response: str) -> bool:
    """Recognize OpenClaw's exact intentional-silence marker, ``NO_REPLY``."""
    if not response:
        return False
    stripped = response.strip()
    if not stripped:
        return False

    return stripped == "NO_REPLY"


def _requests_silence(response: str) -> bool:
    """True when the run asked for silence: the whole response is NO_REPLY, or
    any line is exactly NO_REPLY (prose around it is the model going off-contract)."""
    return any(line.strip() == "NO_REPLY" for line in response.splitlines())


def _looks_like_leaked_output(text: str) -> bool:
    """True when a run's final text is an echo of tool use, not an answer."""
    if any(marker in text for marker in LEAK_MARKERS):
        return True
    lines = text.splitlines()
    reasoning_preambles = ("Let me ", "I'll ", "I will ", "Now let me ", "First, let me ")
    for preamble, code_line in zip(lines, lines[1:]):
        if preamble.lstrip().startswith(reasoning_preambles):
            stripped_code = code_line.lstrip()
            if ("=" in stripped_code and "(" in stripped_code) or stripped_code.startswith("<"):
                return True
    return "```python" in text


def _observe(event: str, **fields: Any) -> None:
    """Failure in telemetry cannot undo an external send or a reservation."""
    try:
        paplog.event(event, **fields)
    except Exception as exc:
        logging.getLogger(__name__).warning("Cannot record %s (%s)", event, type(exc).__name__)


def _append_audit(path: Path, event: dict[str, Any]) -> str:
    try:
        append_jsonl(path, event)
        return ""
    except Exception as exc:
        error = type(exc).__name__
        _observe("pap.delivery.audit", kind="operation", phase="failed", severity="ERROR",
                 outcome={"status": "error"}, error={"type": error})
        return error


def _send_message(
    response: str,
    *,
    run_id: str,
    target: str | None,
    message_id: str | None = None,
    channel: str | None = None,
    account: str | None = None,
    sender: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str:
    """Send one already-approved user-facing message through OpenClaw."""
    command_runner = sender or subprocess.run
    channel = channel or os.environ.get("PAP_OPENCLAW_CHANNEL", "")
    account = account or os.environ.get("PAP_OPENCLAW_ACCOUNT", "")
    if not target or not channel or not account:
        return "unconfigured"
    openclaw_bin = os.environ.get("PAP_OPENCLAW_BIN", "openclaw")
    started = time.monotonic()
    message_action_id = ulid()
    message_execution = {"run_id": run_id, "operation_id": run_id, "action_id": message_action_id}
    message_metadata = {"channel": channel, "account": account, "target": target,
                        "content": {"sha256": hashlib.sha256(response.encode("utf-8")).hexdigest(), "bytes": len(response.encode("utf-8"))},
                        "action.effect": "send", "action.scope": "external"}
    if message_id:
        message_metadata["message_id"] = message_id
    _observe("pap.message.send", kind="action", phase="started",
             execution=message_execution, attributes=message_metadata)
    try:
        sent = command_runner(
            [
                openclaw_bin, "message", "send",
                "--channel", channel,
                "--account", account,
                "--target", target,
                "--message", response,
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _observe("pap.message.send", kind="action", phase="failed", severity="ERROR",
                 execution=message_execution, outcome={"status": "error"},
                 duration_ms=(time.monotonic() - started) * 1000,
                 error={"type": type(exc).__name__}, attributes=message_metadata)
        return "unknown" if isinstance(exc, subprocess.TimeoutExpired) else "failed"
    _observe("pap.message.send", kind="action", phase="completed" if sent.returncode == 0 else "failed",
             severity="INFO" if sent.returncode == 0 else "ERROR", execution=message_execution,
             outcome={"status": "ok" if sent.returncode == 0 else "error"},
             duration_ms=(time.monotonic() - started) * 1000,
             attributes={**message_metadata, "exit_code": sent.returncode})
    return "sent" if sent.returncode == 0 else "failed"


def _deliver(
    result: RunResult,
    job: ProactiveJob,
    *,
    target: str | None,
    channel: str | None = None,
    account: str | None = None,
    sender: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str:
    """Deliver user-facing run output through the OpenClaw Gateway CLI."""
    # Defense in depth for callers or older records that bypassed invoke().
    response, _ = normalize_terminal_response(result.response)
    if result.status != "success":
        return "not-attempted"
    if not response or _intentional_silence(response):
        return "silent"
    if _requests_silence(response):
        return "silence-suppressed"
    if _looks_like_leaked_output(response):
        return "leaked-suppressed"
    if job.delivery == "local":
        return "local"
    return _send_message(response, run_id=result.run_id, target=target,
                         channel=channel, account=account, sender=sender)


def _delivery_deadline(job: ProactiveJob, completed_at: datetime) -> datetime:
    hour, minute, explicit_zone = parse_deliver_at(job.deliver_at or "")
    zone = ZoneInfo(explicit_zone) if explicit_zone else (
        ZoneInfo(job.timezone) if job.timezone else _now().tzinfo
    )
    local_completed = completed_at.astimezone(zone)
    return local_completed.replace(hour=hour, minute=minute, second=0, microsecond=0)


def _queue_deferred_delivery(
    path: Path, *, run_id: str, job_key: str, response: str, deliver_at: datetime,
    target: str | None = None, channel: str | None = None, account: str | None = None,
    branch: str = "general",
) -> str:
    item = DeliveryQueue(path).enqueue(
        run_id=run_id, job_key=job_key, branch=branch, response=response,
        now=_now(), deliver_at=deliver_at, target=target, channel=channel, account=account,
    )
    return item["message_id"]


def _queue_error(exc: Exception, item: dict[str, Any] | None = None) -> DeliveryResult:
    error = type(exc).__name__
    _observe("pap.delivery.queue", kind="operation", phase="failed", severity="ERROR",
             outcome={"status": "error"}, error={"type": error})
    if item:
        return DeliveryResult.from_entry(item, "queue-error", error=error)
    return DeliveryResult("queue-error", error=error)


def _send_claimed(
    queue: DeliveryQueue, attempt: dict[str, Any], now: datetime,
    sender: Callable[..., subprocess.CompletedProcess[str]] | None,
) -> DeliveryResult:
    try:
        outcome = _send_message(
            attempt["response"], message_id=attempt["message_id"], run_id=attempt["run_id"],
            target=attempt["target"], channel=attempt["channel"], account=attempt["account"],
            sender=sender,
        )
    except Exception as exc:
        # A transport that raises after accepting a message is not safe to retry.
        outcome, error = "unknown", type(exc).__name__
    else:
        error = ""
    try:
        settled = queue.finish(attempt, outcome, now)
    except Exception as exc:
        # The durable sending claim blocks automatic replay if the ack write failed.
        return DeliveryResult.from_entry(attempt, "deferred-unknown", error=type(exc).__name__)
    status = "retrying" if settled["status"] == "pending" else settled["status"]
    return DeliveryResult.from_entry(settled, f"deferred-{status}", error=error)


def _audit_delivery(run_log: Path, result: DeliveryResult, *, configured: bool) -> DeliveryResult:
    error = _append_audit(run_log, {
        "event": "run.delivery", "run_id": result.run_id, "delivery": result.status,
        "delivery_target_configured": configured, "message_id": result.message_id,
        "branch": result.branch, "attempts": result.attempts, "delivery_error": result.error,
    })
    return replace(result, audit_error=error)


def _drain_deferred_deliveries(
    path: Path, *, now: datetime, run_log: Path, target: str | None,
    sender: Callable[..., subprocess.CompletedProcess[str]] | None,
) -> list[DeliveryResult]:
    queue = DeliveryQueue(path)
    try:
        entries = queue.snapshot(now, due_only=True)
    except Exception as exc:
        return [_queue_error(exc)]
    results = []
    started = time.monotonic()
    for item in entries:
        if item["status"] == "unknown":
            result = DeliveryResult.from_entry(item, "deferred-unknown")
        else:
            # An earlier entry might have spent a minute in the transport.
            claim_time = now + timedelta(seconds=int(time.monotonic() - started))
            try:
                attempt = queue.claim(
                    item["message_id"], claim_time, target=target,
                    channel=os.environ.get("PAP_OPENCLAW_CHANNEL"),
                    account=os.environ.get("PAP_OPENCLAW_ACCOUNT"),
                )
            except Exception as exc:
                results.append(_queue_error(exc, item))
                continue
            if not attempt:
                continue  # another worker took it or already settled it
            result = _send_claimed(queue, attempt, claim_time, sender)
        results.append(_audit_delivery(run_log, result, configured=bool(item.get("target") or target)))
    return results


def list_deliveries(root: Path) -> list[DeliveryResult]:
    entries = DeliveryQueue(root / DEFAULT_DELIVERY_QUEUE).snapshot(_now())
    return [DeliveryResult.from_entry(item, item["status"]) for item in entries]


def resolve_delivery(root: Path, mid: str, outcome: str, *, run_log: Path) -> DeliveryResult:
    item = DeliveryQueue(root / DEFAULT_DELIVERY_QUEUE).resolve(mid, outcome, _now())
    status = "retrying" if item["status"] == "pending" else item["status"]
    result = DeliveryResult.from_entry(item, f"deferred-{status}")
    return _audit_delivery(run_log, result, configured=True)


def _dispatch_due_job(
    due: DueJob,
    *,
    root: Path,
    state_path: Path,
    run_log: Path,
    delivery_queue_path: Path,
    target: str | None,
    command_runner: Callable[..., subprocess.CompletedProcess[str]] | None,
    sender: Callable[..., subprocess.CompletedProcess[str]] | None,
) -> TickResult:
    """Execute one reserved slot: invoke, deliver, and settle scheduler state."""
    if not _begin_dispatch(state_path, due):
        return TickResult(due.key, due.slot.isoformat(timespec="minutes"), None, "claim-lost")
    dispatched_at = _now()
    _observe("pap.schedule.dispatched", job={"id": due.key}, agent={"id": due.spec.name},
                 attributes={"scheduled_for": due.slot.isoformat(), "dispatched_at": dispatched_at.isoformat(), "jitter_minutes": due.jitter_minutes, "tracking_class": due.spec.proactive_class, "target_interval_s": _target_interval_seconds(due.job.schedule)})
    result = invoke(
        root=root,
        spec=due.spec,
        skill=due.job.skill,
        args=({**due.job.args, "split_politics": True}
              if due.job.politics_route else due.job.args),
        trigger={
            "type": "schedule",
            # Use the same stable key emitted by due/dispatched events so
            # one job filter follows the entire scheduler-to-run trace.
            "job_id": due.key,
            "job_name": due.job.name,
            "claim_id": due.claim_id,
            "scheduled_for": due.slot.isoformat(),
            "dispatched_at": dispatched_at.isoformat(),
            "jitter_minutes": due.jitter_minutes,
        },
        run_log=run_log,
        command_runner=command_runner,
        runtime=due.job.runtime,
        model=due.job.model,
        runner_backend=due.job.runner,
        command=due.job.command,
    )
    if _owned_slot(load_json(state_path), due) is None:
        _append_audit(run_log, {"event": "run.delivery", "run_id": result.run_id,
                               "delivery": "claim-lost", "claim_id": due.claim_id})
        return TickResult(due.key, due.slot.isoformat(timespec="minutes"), result, "claim-lost")
    target = due.job.delivery_target or target
    channel = due.job.delivery_channel or None
    account = due.job.delivery_account or None
    response, _ = normalize_terminal_response(result.response)
    completed_at = _parse_time(result.completed_at) or _now()
    deadline = _delivery_deadline(due.job, completed_at) if due.job.deliver_at else None
    # Only local configuration chooses a destination. Model output may mark
    # the final section, never specify an account or recipient.
    political_delivery = None
    route = due.job.politics_route
    if route and result.status == "success" and due.job.delivery != "local":
        parts = re.split(r"(?m)^\s*\[\[POLITICS\]\]\s*$", response)
        if len(parts) > 1:
            general = parts[0].strip()
            politics = parts[1].strip()
            result = replace(result, response=general)
            if (len(parts) != 2 or not politics or _requests_silence(response)
                    or _looks_like_leaked_output(response) or _intentional_silence(politics)):
                general = ""
                result = replace(result, response="")
                political_delivery = "suppressed"
            else:
                _queue_deferred_delivery(delivery_queue_path, run_id=result.run_id,
                                         job_key=due.key, response=politics, branch="politics",
                                         deliver_at=deadline or completed_at, **route)
                political_delivery = "deferred"
            response = general
    if (deadline is not None and completed_at < deadline and result.status == "success"
            and response and not _intentional_silence(response)
            and not _requests_silence(response) and not _looks_like_leaked_output(response)
            and due.job.delivery != "local"):
        _queue_deferred_delivery(delivery_queue_path, run_id=result.run_id, job_key=due.key,
                                 response=response, deliver_at=deadline,
                                 target=target, channel=channel, account=account)
        delivery = "deferred"
    elif result.status == "not_ready" and due.job.notify:
        reason = result.error.strip() or "未说明原因"
        signature = hashlib.sha256(f"{due.key}\n{reason}".encode("utf-8")).hexdigest()
        with _locked_state(state_path) as state:
            entry = _owned_slot(state, due)
            already_notified = entry is not None and entry.get("notify_signature") == signature
        if already_notified:
            delivery = "notified"
        else:
            notify = due.job.notify
            # Job-agnostic wording: notify can be declared on any job, not
            # only weekly reports.
            reminder = f"【PAP 提醒】任务 {due.key} 未就绪：{reason}"
            sent = _send_message(reminder, run_id=result.run_id, target=notify["target"],
                                 channel=notify["channel"], account=notify["account"], sender=sender)
            delivery = "notified" if sent == "sent" else "notify-failed"
            with _locked_state(state_path) as state:
                entry = _owned_slot(state, due)
                if entry is not None and sent == "sent":
                    entry["notify_signature"] = signature
    else:
        delivery = _deliver(result, due.job, target=target, channel=channel,
                            account=account, sender=sender)
    if political_delivery:
        delivery = (political_delivery if delivery == "silent"
                    else f"{delivery}+politics-{political_delivery}")
    _append_audit(run_log, {
        "event": "run.delivery",
        "run_id": result.run_id,
        "delivery": delivery,
        "delivery_target_configured": bool(target),
        "claim_id": due.claim_id,
    })
    _settle_slot(state_path, due, {"last_run_id": result.run_id, "last_status": result.status,
                      "last_failure_kind": getattr(result, "failure_kind", ""),
                      "last_failure_class": "gateway_unavailable"
                      if result.status == "failed" and gateway_unavailable(result.error) else "",
                      "last_retryable": is_retryable(getattr(result, "failure_kind", ""))
                      if result.status == "failed" else None,
                      "last_delivery": delivery,
                      "last_finished_at": _now().isoformat(timespec="seconds")})
    return TickResult(
        job_key=due.key,
        slot=due.slot.isoformat(timespec="minutes"),
        run=result,
        delivery=delivery,
    )


def _settle_tick_error(
    due: DueJob, exc: Exception, *, state_path: Path, run_log: Path,
) -> TickResult:
    """Settle a job whose dispatch crashed as failed, without touching others."""
    _observe("pap.tick.job_error", kind="operation", phase="failed", severity="ERROR",
                 job={"id": due.key}, agent={"id": due.spec.name},
                 outcome={"status": "error"},
                 error={"type": type(exc).__name__, "message": str(exc)[:2000]},
                 attributes={"slot": due.slot.isoformat(timespec="minutes")})
    _append_audit(run_log, {"event": "tick.job_error", "job": due.key,
                           "slot": due.slot.isoformat(timespec="minutes"), "claim_id": due.claim_id,
                           "error": f"{type(exc).__name__}: {exc}"[:1000]})
    _settle_slot(state_path, due, {"last_run_id": None, "last_status": "failed",
                      "last_failure_kind": "tick-error", "last_retryable": False,
                      "last_delivery": "tick-error",
                      "last_finished_at": _now().isoformat(timespec="seconds")})
    return TickResult(job_key=due.key, slot=due.slot.isoformat(timespec="minutes"),
                      run=None, delivery="tick-error")


def tick(
    root: Path,
    *,
    now: datetime | None = None,
    state_path: Path | None = None,
    run_log: Path | None = None,
    delivery_target: str | None = None,
    dry_run: bool = False,
    command_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    sender: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> list[TickResult]:
    """Run one scheduler tick. A claimed slot is never executed twice."""
    root = Path(root).resolve()
    state_path = Path(state_path or root / DEFAULT_SCHEDULER_STATE)
    delivery_queue_path = root / DEFAULT_DELIVERY_QUEUE
    run_log = Path(run_log or root / "var/state/runs.jsonl")
    target = delivery_target or os.environ.get("PAP_OPENCLAW_DELIVERY_TARGET")
    jobs = due_jobs(root, now=now, state_path=state_path, reserve=not dry_run)
    if dry_run:
        return [
            TickResult(job_key=due.key, slot=due.slot.isoformat(timespec="minutes"),
                       run=None, delivery="dry-run")
            for due in jobs
        ]

    tick_now = now or _now()
    _drain_deferred_deliveries(delivery_queue_path, now=tick_now, run_log=run_log,
                              target=target, sender=sender)
    results: list[TickResult] = []
    for due in jobs:
        try:
            results.append(_dispatch_due_job(
                due, root=root, state_path=state_path, run_log=run_log,
                delivery_queue_path=delivery_queue_path, target=target,
                command_runner=command_runner, sender=sender,
            ))
        except Exception as exc:
            # One job crashing (misconfiguration that slipped past validate, a
            # state-write failure, a bug) must never abort the tick and strand
            # the other reserved jobs for a whole RESERVATION_TTL. Settle this
            # job as failed and non-retryable; the log and exit code show it.
            results.append(_settle_tick_error(due, exc, state_path=state_path, run_log=run_log))
    return results
