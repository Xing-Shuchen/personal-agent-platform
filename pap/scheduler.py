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

from . import gate
from .delivery import (
    DELIVERY_RETRY_DELAY, MAX_DELIVERY_ATTEMPTS, DeliveryQueue, DeliveryResult,
    delivery_summary, merge_deliveries, message_id as delivery_id,
)
from .readiness import check_job
from .routing import JobRoute, resolve_route
from .run import RunResult, invoke, is_retryable, job_invocation, normalize_terminal_response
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
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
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


def _tracking_attributes(spec: AgentSpec, job: ProactiveJob) -> dict[str, Any]:
    """The interaction mode and the tracked item's priority are independent."""
    attrs = {"tracking_class": spec.proactive_class, "target_interval_s": _target_interval_seconds(job.schedule)}
    priority = job.args.get("priority")
    if priority in ("urgent", "high", "normal", "low", "background"):
        attrs["priority"] = priority
    return attrs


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
    deliveries: tuple[DeliveryResult, ...] = ()
    audit_error: str = ""
    readiness: str = ""
    route: str = ""

    @property
    def failed(self) -> bool:
        return (bool(self.audit_error) or self.delivery in {"tick-error", "claim-lost"}
                or (self.run is not None and self.run.status not in {"success", "not_ready", "skipped"})
                or any(outcome.failed for outcome in self.deliveries))


class TickBatch(list[TickResult]):
    """Iterate newly run jobs as before. Queue-only ticks can also fail."""

    def __init__(self, *, deferred: list[DeliveryResult] | None = None):
        super().__init__()
        self.deferred = deferred or []

    @property
    def failed(self) -> bool:
        return any(result.failed for result in self) or any(item.failed for item in self.deferred)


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
        if "last_deliveries" in fields:
            fields["last_deliveries"] = merge_deliveries(
                entry.get("last_deliveries", {}), fields["last_deliveries"],
            )
            fields["last_delivery"] = delivery_summary(fields["last_deliveries"])
        entry.update(fields)
        if entry is state["jobs"][due.key]:
            if entry["last_status"] != "not_ready":
                entry.pop("pending_notify_id", None)
                entry.pop("pending_notify_signature", None)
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
                    entry = {k: v for k, v in entry.items() if k in (
                        "notify_signature", "pending_notify_id", "pending_notify_signature",
                    )}
                    if reserve:
                        _observe("pap.schedule.due", job={
                            "id": key, "definition_version": "sha256:" + hashlib.sha256(spec.source_path.read_bytes()).hexdigest()
                            if spec.source_path and spec.source_path.is_file() else None,
                        }, agent={"id": spec.name}, attributes={
                            "scheduled_for": slot.isoformat(), "due_at": now.isoformat(),
                            "schedule_lag_ms": max(0, (now - slot).total_seconds() * 1000),
                            **_tracking_attributes(spec, job),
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
        return "failed" if isinstance(exc, (FileNotFoundError, PermissionError)) else "unknown"
    _observe("pap.message.send", kind="action", phase="completed" if sent.returncode == 0 else "failed",
             severity="INFO" if sent.returncode == 0 else "ERROR", execution=message_execution,
             outcome={"status": "ok" if sent.returncode == 0 else "error"},
             duration_ms=(time.monotonic() - started) * 1000,
             attributes={**message_metadata, "exit_code": sent.returncode})
    if sent.returncode < 0:  # killed after a possible remote acknowledgement
        return "unknown"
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
    route = resolve_route(job, target=target, channel=channel, account=account)
    disposition = _disposition(result, route, response)
    if disposition:
        return disposition
    return _send_message(response, run_id=result.run_id, sender=sender, **route.envelope())


def _disposition(result: RunResult, route: JobRoute, response: str) -> str | None:
    if result.status != "success":
        return "not-attempted"
    if not response or _intentional_silence(response):
        return "silent"
    if _requests_silence(response):
        return "silence-suppressed"
    if _looks_like_leaked_output(response):
        return "leaked-suppressed"
    if not route.outbound:
        return "local"
    return None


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
    item, _ = DeliveryQueue(path).enqueue(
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
    sender: Callable[..., subprocess.CompletedProcess[str]] | None, *, immediate: bool = False,
) -> DeliveryResult:
    # Queueing, retries and transport are separate steps. A conflicting
    # callback may have revoked the original allowance in the meantime.
    authorized = True
    agent = attempt["job_key"].partition("/")[0]
    if agent in gate.COGNITION_AGENTS and attempt["branch"] != "notify":
        verdict = gate.decision_for_run(agent, attempt["run_id"], queue.path.with_name(gate.DEFAULT_DB.name))
        candidate = attempt.get("gate_candidate_id")
        authorized = bool(verdict and verdict.allowed and candidate and verdict.get("candidate_id") == candidate)
    try:
        outcome = "superseded" if not authorized else _send_message(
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
        status = "unknown" if immediate else "deferred-unknown"
        return DeliveryResult.from_entry(attempt, status, error=type(exc).__name__)
    status = settled["status"]
    if status == "pending":
        status = outcome if immediate else "retrying"
    return DeliveryResult.from_entry(settled, status if immediate else f"deferred-{status}", error=error)


def _audit_delivery(run_log: Path, result: DeliveryResult, *, configured: bool) -> DeliveryResult:
    error = _append_audit(run_log, {
        "event": "run.delivery", "run_id": result.run_id, "delivery": result.status,
        "delivery_target_configured": configured, "message_id": result.message_id,
        "branch": result.branch, "attempts": result.attempts, "delivery_error": result.error,
        "deliveries": {result.branch: result.status},
    })
    return replace(result, audit_error=error)


def _drain_deferred_deliveries(
    path: Path, *, now: datetime, run_log: Path, target: str | None,
    sender: Callable[..., subprocess.CompletedProcess[str]] | None,
    state_path: Path | None = None,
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
                if item["branch"] == "notify" and state_path:
                    latest = load_json(state_path).get("jobs", {}).get(item["job_key"], {})
                    if latest.get("last_status") == "reserved":
                        continue  # let this run recheck the readiness condition
                    if latest.get("pending_notify_id") != item["message_id"]:
                        retired = queue.supersede_reminder(item["message_id"], claim_time)
                        if retired:
                            stale = DeliveryResult.from_entry(retired, "deferred-superseded")
                            results.append(_audit_delivery(run_log, stale, configured=True))
                        continue
                attempt = queue.claim(
                    item["message_id"], claim_time, **resolve_route(target=target).envelope(),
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


def resolve_delivery(root: Path, mid: str, outcome: str, *, run_log: Path,
                     state_path: Path | None = None) -> DeliveryResult:
    item = DeliveryQueue(root / DEFAULT_DELIVERY_QUEUE).resolve(mid, outcome, _now())
    status = "retrying" if item["status"] == "pending" else item["status"]
    result = DeliveryResult.from_entry(item, f"deferred-{status}")
    result = _audit_delivery(run_log, result, configured=True)
    return _record_delivery(state_path or root / DEFAULT_SCHEDULER_STATE, _confirm_feedback(root, result))


def _confirm_feedback(root: Path, result: DeliveryResult) -> DeliveryResult:
    agent = result.job_key.partition("/")[0]
    if (result.status in {"sent", "deferred-sent"} and result.branch == "general"
            and agent in gate.COGNITION_AGENTS):
        try:
            from .cognition_gate import confirm
            confirm(root, agent, result.run_id)
        except Exception as exc:
            # A learning failure must never retry a successful transport.
            _observe("pap.delivery.feedback", phase="failed", error={"type": type(exc).__name__})
    return result


def _record_delivery(path: Path, result: DeliveryResult) -> DeliveryResult:
    if not result.run_id or not path.exists():
        return result
    try:
        with _locked_state(path) as state:
            entry = state["jobs"].get(result.job_key, {})
            reminder = result.branch == "notify" and entry.get("pending_notify_id") == result.message_id
            if entry.get("last_run_id") == result.run_id or reminder:
                if reminder and result.status in ("deferred-sent", "notified"):
                    entry["notify_signature"] = entry.pop("pending_notify_signature")
                    entry.pop("pending_notify_id", None)
                branches = merge_deliveries(
                    entry.get("last_deliveries", {}), {result.branch: result.status},
                )
                entry.update(last_deliveries=branches, last_delivery=delivery_summary(branches))
    except (ValueError, OSError) as exc:
        # The outbox receipt remains authoritative after a projection failure.
        return replace(result, audit_error=type(exc).__name__)
    return result


def _submit_branch(
    path: Path, *, run_id: str, job_key: str, branch: str, response: str, now: datetime,
    target: str | None, channel: str | None, account: str | None,
    sender: Callable[..., subprocess.CompletedProcess[str]] | None,
    defer_until: datetime | None = None, gate_candidate_id: str | None = None,
) -> DeliveryResult:
    queue = DeliveryQueue(path)
    try:
        item, claimed = queue.enqueue(
            run_id=run_id, job_key=job_key, branch=branch, response=response,
            deliver_at=defer_until or now, now=now, target=target, channel=channel, account=account,
            immediate=defer_until is None, gate_candidate_id=gate_candidate_id,
        )
    except Exception as exc:
        return _queue_error(exc, {
            "run_id": run_id, "job_key": job_key, "branch": branch, "attempts": 0,
            "message_id": delivery_id(run_id, job_key, branch),
        })
    if claimed:
        return _send_claimed(queue, item, now, sender, immediate=True)
    status = item["status"]
    if status == "pending":
        status = "deferred-retrying" if item["attempts"] else "deferred"
    return DeliveryResult.from_entry(item, status)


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
    now: datetime | None,
) -> TickResult:
    """Execute one reserved slot: invoke, deliver, and settle scheduler state."""
    if not _begin_dispatch(state_path, due):
        return TickResult(due.key, due.slot.isoformat(timespec="minutes"), None, "claim-lost")
    dispatched_at = _now()
    _observe("pap.schedule.dispatched", job={"id": due.key}, agent={"id": due.spec.name},
             attributes={"scheduled_for": due.slot.isoformat(), "dispatched_at": dispatched_at.isoformat(),
                         "jitter_minutes": due.jitter_minutes, **_tracking_attributes(due.spec, due.job)})
    result = invoke(
        root=root, run_log=run_log, command_runner=command_runner,
        **job_invocation(
            due.spec, due.job, "schedule", claim_id=due.claim_id, scheduled_for=due.slot.isoformat(),
            dispatched_at=dispatched_at.isoformat(), jitter_minutes=due.jitter_minutes,
        ),
    )
    # Link the run before publishing branches. A concurrent worker can drain
    # one while this tick is still sending another.
    with _locked_state(state_path) as state:
        slot = _owned_slot(state, due)
        if slot is not None:
            slot["last_run_id"] = result.run_id
    if slot is None:
        _append_audit(run_log, {"event": "run.delivery", "run_id": result.run_id,
                               "delivery": "claim-lost", "claim_id": due.claim_id})
        return TickResult(due.key, due.slot.isoformat(timespec="minutes"), result, "claim-lost")
    primary_route = resolve_route(due.job, target=target)
    if result.status == "not_ready" and due.job.notify:
        outcomes = (_notify(due, result, state_path=state_path, path=delivery_queue_path,
                            now=now or _now(), sender=sender),)
    else:
        result, outcomes = _route_output(
            due, result, path=delivery_queue_path, primary_route=primary_route, now=now or _now(), sender=sender,
        )
    for outcome in outcomes:
        _confirm_feedback(root, outcome)
    branches = {outcome.branch: outcome.status for outcome in outcomes}
    delivery = delivery_summary(branches)
    audit_error = _append_audit(run_log, {
        "event": "run.delivery", "run_id": result.run_id, "delivery": delivery,
        "deliveries": branches, "delivery_target_configured": bool(primary_route.target), "claim_id": due.claim_id,
        "message_ids": {r.branch: r.message_id for r in outcomes if r.message_id},
        "delivery_errors": {r.branch: r.error for r in outcomes if r.error},
    })
    _settle_slot(state_path, due, {
        "last_run_id": result.run_id, "last_status": result.status,
        "last_failure_kind": getattr(result, "failure_kind", ""),
        "last_failure_class": "gateway_unavailable"
        if result.status == "failed" and gateway_unavailable(result.error) else "",
        "last_retryable": is_retryable(getattr(result, "failure_kind", ""))
        if result.status == "failed" else None,
        "last_deliveries": branches, "last_finished_at": _now().isoformat(timespec="seconds"),
    })
    return TickResult(due.key, due.slot.isoformat(timespec="minutes"), result,
                      delivery, outcomes, audit_error)


def _route_output(
    due: DueJob, result: RunResult, *, path: Path, primary_route: JobRoute, now: datetime,
    sender: Callable[..., subprocess.CompletedProcess[str]] | None,
) -> tuple[RunResult, tuple[DeliveryResult, ...]]:
    response, _ = normalize_terminal_response(result.response)
    gate_candidate = None
    if due.spec.name in gate.COGNITION_AGENTS:
        gate_candidate = result.usage.get("runtime", {}).get("gate_candidate_id")
        if not isinstance(gate_candidate, str) or not gate_candidate.strip():
            response = "NO_REPLY"
            result = replace(result, response=response)
    completed_at = _parse_time(result.completed_at) or now
    deadline = _delivery_deadline(due.job, completed_at) if due.job.deliver_at else None
    # Only local configuration chooses a destination. Model output may mark
    # the final section, never specify an account or recipient.
    political = None
    route = due.job.politics_route
    if route and result.status == "success" and primary_route.outbound:
        parts = re.split(r"(?m)^\s*\[\[POLITICS\]\]\s*$", response)
        if len(parts) > 1:
            general, politics = parts[0].strip(), parts[1].strip()
            if (len(parts) != 2 or not politics or _requests_silence(response)
                    or _looks_like_leaked_output(response) or _intentional_silence(politics)):
                general = ""
                political = DeliveryResult("suppressed", run_id=result.run_id, job_key=due.key,
                                           branch="politics")
            else:
                political = _submit_branch(
                    path, run_id=result.run_id, job_key=due.key, branch="politics", response=politics,
                    defer_until=deadline or completed_at, now=now, sender=sender,
                    gate_candidate_id=gate_candidate, **route,
                )
            response = general
            result = replace(result, response=general)
    disposition = _disposition(result, primary_route, response)
    if disposition:
        primary = DeliveryResult(disposition, run_id=result.run_id, job_key=due.key, branch="general")
    else:
        deferred = deadline if deadline and completed_at < deadline else None
        primary = _submit_branch(
            path, run_id=result.run_id, job_key=due.key, branch="general", response=response,
            defer_until=deferred, now=now, sender=sender, gate_candidate_id=gate_candidate,
            **primary_route.envelope(deferred=deferred is not None),
        )
    return result, (primary, political) if political else (primary,)


def _notify(
    due: DueJob, result: RunResult, *, state_path: Path, path: Path, now: datetime,
    sender: Callable[..., subprocess.CompletedProcess[str]] | None,
) -> DeliveryResult:
    reason = result.error.strip() or "未说明原因"
    signature = hashlib.sha256(f"{due.key}\n{reason}".encode("utf-8")).hexdigest()
    queue = DeliveryQueue(path)
    reminder = f"【PAP 提醒】任务 {due.key} 未就绪：{reason}"
    # Publish the claim under the state lock, but never hold it over transport.
    with _locked_state(state_path) as state:
        entry = _owned_slot(state, due)
        if entry is None:
            return DeliveryResult("notify-failed", run_id=result.run_id, job_key=due.key, branch="notify")
        if entry is not state["jobs"][due.key]:
            return DeliveryResult("superseded", run_id=result.run_id, job_key=due.key, branch="notify")
        if entry.get("notify_signature") == signature:
            return DeliveryResult("notified", run_id=result.run_id, job_key=due.key, branch="notify")
        entry.pop("notify_signature", None)
        previous = entry.get("pending_notify_id") if entry.get("pending_notify_signature") == signature else None
        try:
            item, claimed = queue.enqueue(
                run_id=result.run_id, job_key=due.key, branch="notify", response=reminder,
                deliver_at=now, now=now, immediate=True, previous_reminder=previous, **due.job.notify,
            )
        except Exception as exc:
            return _queue_error(exc, dict(run_id=result.run_id, job_key=due.key, branch="notify",
                                          attempts=0, message_id=delivery_id(result.run_id, due.key, "notify")))
        entry.update(pending_notify_id=item["message_id"], pending_notify_signature=signature)
    attempt = (_send_claimed(queue, item, now, sender, immediate=True) if claimed
               else DeliveryResult.from_entry(item, item["status"]))
    if attempt.status == "sent":
        return _record_delivery(state_path, replace(attempt, status="notified"))
    status = "notify-unknown" if attempt.status in ("unknown", "sending") else "notify-failed"
    return replace(attempt, status=status)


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
) -> TickBatch:
    """Run one scheduler tick. A claimed slot is never executed twice."""
    root = Path(root).resolve()
    state_path = Path(state_path or root / DEFAULT_SCHEDULER_STATE)
    delivery_queue_path = root / DEFAULT_DELIVERY_QUEUE
    run_log = Path(run_log or root / "var/state/runs.jsonl")
    target = resolve_route(target=delivery_target).target
    jobs = due_jobs(root, now=now, state_path=state_path, reserve=not dry_run)
    if dry_run:
        preview = TickBatch()
        for due in jobs:
            preview.append(TickResult(
                due.key, due.slot.isoformat(timespec="minutes"), None, "dry-run",
                readiness=check_job(root, due.job).describe(),
                route=resolve_route(due.job, target=target).status,
            ))
        return preview

    try:
        drained = _drain_deferred_deliveries(
            delivery_queue_path, now=now or _now(), run_log=run_log, target=target, sender=sender,
            state_path=state_path,
        )
    except Exception as exc:
        # Already-reserved jobs must still get their turn.
        drained = [_queue_error(exc)]
    results = TickBatch(deferred=[_record_delivery(state_path, _confirm_feedback(root, item)) for item in drained])
    for due in jobs:
        try:
            results.append(_dispatch_due_job(
                due, root=root, state_path=state_path, run_log=run_log,
                delivery_queue_path=delivery_queue_path, target=target,
                command_runner=command_runner, sender=sender, now=now,
            ))
        except Exception as exc:
            # One job crashing (misconfiguration that slipped past validate, a
            # state-write failure, a bug) must never abort the tick and strand
            # the other reserved jobs for a whole RESERVATION_TTL. Settle this
            # job as failed and non-retryable; the log and exit code show it.
            results.append(_settle_tick_error(due, exc, state_path=state_path, run_log=run_log))
    return results
