"""Durable per-branch outbox. File locks never span a transport call."""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .state import file_lock, save_json

MAX_DELIVERY_ATTEMPTS = 3
DELIVERY_RETRY_DELAY = timedelta(minutes=5)
# The sender has a 60-second timeout. An abandoned attempt is ambiguous,
# even after this grace period. Never infer a negative acknowledgement.
SENDING_GRACE = timedelta(minutes=2)
RECEIPT_LIMIT = 1024
Record = dict[str, Any]


@dataclass(frozen=True)
class DeliveryResult:
    """Public outcome. No response, channel credentials or recipient."""

    status: str
    message_id: str = ""
    run_id: str = ""
    job_key: str = ""
    branch: str = ""
    attempts: int = 0
    error: str = ""
    audit_error: str = ""

    @property
    def failed(self) -> bool:
        return bool(self.error or self.audit_error) or self.status in {
            "failed", "unconfigured", "unknown", "expired", "queue-error",
            "deferred-retrying", "deferred-expired", "deferred-unknown",
            "notify-failed", "notify-unknown",
        }

    @classmethod
    def from_entry(cls, entry: Record, status: str, *, error: str = "") -> DeliveryResult:
        return cls(status, entry["message_id"], entry["run_id"], entry["job_key"],
                   entry["branch"], entry["attempts"], error)


def merge_deliveries(previous: dict[str, str], updates: dict[str, str]) -> dict[str, str]:
    """A concurrent drain can finish before the original tick records its plan."""
    merged = previous.copy()
    for branch, status in updates.items():
        old = merged.get(branch, "")
        if old in {"sent", "notified", "deferred-sent", "deferred-expired"}:
            continue
        if old.startswith("deferred-") and not status.startswith("deferred-"):
            continue
        merged[branch] = status
    return merged


def delivery_summary(statuses: dict[str, str]) -> str:
    """Backwards-compatible human display. Exit codes use the individual outcomes."""
    parts = []
    for branch, status in statuses.items():
        if branch == "general" and status == "silent" and "politics" in statuses:
            continue
        if branch == "general":
            parts.insert(0, status)
        elif branch == "politics" and statuses.get("general") not in (None, "silent"):
            parts.append(f"politics-{status}")
        else:
            parts.append(status)
    return "+".join(parts)


def message_id(run_id: str, job_key: str, branch: str) -> str:
    identity = json.dumps([run_id, job_key, branch], separators=(",", ":"))
    return hashlib.sha256(identity.encode()).hexdigest()


def _time(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("missing queue timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not parsed.tzinfo:
        raise ValueError("naive queue timestamp")
    return parsed


def _validate(data: Record) -> None:
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise ValueError("invalid delivery queue")
    version = data.get("version", 1)
    if version not in (1, 2):
        raise RuntimeError("unsupported delivery queue version")
    if version == 1:
        if "receipts" in data:
            raise ValueError("queue version missing from receipt journal")
        data.update(version=2, receipts={})
    receipts = data.get("receipts")
    if not isinstance(receipts, dict):
        raise ValueError("invalid delivery receipts")
    for key, receipt in receipts.items():
        if not isinstance(receipt, dict) or receipt.get("status") not in ("sent", "expired", "superseded"):
            raise ValueError("invalid delivery receipt")
        _time(receipt.get("finished_at"))
        if key != receipt.get("message_id"):
            raise ValueError("mismatched delivery receipt")
    seen = set(receipts)
    for i, item in enumerate(data["entries"]):
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k]
                                                for k in ("run_id", "job_key", "response")):
            raise ValueError("invalid delivery entry")
        if version == 1:
            if "status" in item or "attempt_id" in item or "message_id" in item:
                raise ValueError("cannot infer state of a partially upgraded delivery")
            # Old queues didn't label split branches. Assign once on migration,
            # before removing any entries, even when both payloads are identical.
            branch = f"legacy-{i}"
            item.update(branch=branch, status="pending", attempts=item.get("attempts", 0),
                        message_id=message_id(item["run_id"], item["job_key"], branch))
        mid = item.get("message_id")
        if (not isinstance(item.get("branch"), str) or not isinstance(mid, str) or mid in seen
                or mid != message_id(item["run_id"], item["job_key"], item["branch"])):
            raise ValueError("invalid or duplicate delivery identity")
        seen.add(mid)
        if (item.get("status") not in ("pending", "sending", "unknown")
                or type(item.get("attempts")) is not int or item["attempts"] < 0
                or any(item.get(k) is not None and not isinstance(item[k], str)
                       for k in ("target", "channel", "account", "gate_candidate_id"))):
            raise ValueError("invalid delivery state")
        _time(item.get("deliver_at"))
        if "retry_after" in item:
            _time(item["retry_after"])
        if item["status"] == "sending":
            _time(item.get("claimed_at"))
            if not item.get("attempt_id"):
                raise ValueError("missing delivery attempt")


def _due(item: Record, now: datetime) -> bool:
    return (item["status"] == "pending" and _time(item["deliver_at"]) <= now
            and ("retry_after" not in item or _time(item["retry_after"]) <= now))


def _find(data: Record, mid: str) -> Record | None:
    return next((item for item in data["entries"] if item["message_id"] == mid), None)


def _begin_attempt(item: Record, now: datetime) -> None:
    item.update(status="sending", attempts=item["attempts"] + 1,
                attempt_id=secrets.token_hex(16), claimed_at=now.isoformat())
    item.pop("retry_after", None)


class DeliveryQueue:
    def __init__(self, path: Path):
        self.path = path

    def _load(self) -> Record:
        """Called under the sidecar lock. Never replace an unreadable queue."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            legacy = isinstance(data, dict) and data.get("version", 1) == 1
            _validate(data)
        except FileNotFoundError:
            return {"version": 2, "entries": [], "receipts": {}}
        except ValueError as exc:
            copy = self.path.with_name(f"{self.path.name}.corrupt-{secrets.token_hex(8)}")
            self.path.replace(copy)
            raise ValueError(f"damaged delivery queue preserved at {copy.name}") from exc
        if legacy:
            self._save(data)
        return data

    def _save(self, data: Record) -> None:
        save_json(self.path, data, durable=True)

    def enqueue(self, *, run_id: str, job_key: str, branch: str, response: str,
                deliver_at: datetime, now: datetime, target: str | None, channel: str | None,
                account: str | None, immediate: bool = False, previous_reminder: str | None = None,
                gate_candidate_id: str | None = None) -> tuple[Record, bool]:
        """Return the record and whether this caller owns a new immediate send."""
        mid = message_id(run_id, job_key, branch)
        if not all((run_id, job_key, branch, response, deliver_at.tzinfo, now.tzinfo)):
            raise ValueError("incomplete delivery")
        with file_lock(self.path):
            data = self._load()
            if mid in data["receipts"]:
                return data["receipts"][mid], False
            if branch == "notify":
                # An ack may have reached the outbox just before a crash or
                # before the first worker was able to update scheduler state.
                receipt = data["receipts"].get(previous_reminder)
                if (receipt and receipt["job_key"] == job_key and receipt["branch"] == branch
                        and receipt["status"] == "sent"):
                    return receipt, False
                # Another slot can encounter the same readiness problem before
                # the original transport finishes or an operator reconciles it.
                for earlier in data["entries"]:
                    if (earlier["job_key"] == job_key and earlier["branch"] == "notify"
                            and earlier["response"] == response
                            and earlier["status"] in ("sending", "unknown")):
                        return earlier, False
            existing = _find(data, mid)
            if existing:
                if (existing["response"] != response
                        or existing.get("gate_candidate_id") != gate_candidate_id):
                    raise ValueError("different output already queued for branch")
                if immediate and branch == "notify" and existing["status"] == "pending":
                    # A fresh readiness check can retry the same reminder.
                    _begin_attempt(existing, now)
                    self._save(data)
                    return existing, True
                return existing, False
            item = dict(run_id=run_id, job_key=job_key, branch=branch, message_id=mid,
                        response=response, target=target, channel=channel, account=account,
                        deliver_at=deliver_at.isoformat(), created_at=now.isoformat(),
                        status="pending", attempts=0)
            if gate_candidate_id is not None:
                item["gate_candidate_id"] = gate_candidate_id
            if immediate:
                _begin_attempt(item, now)
            data["entries"].append(item)
            self._save(data)
            return item, immediate

    def snapshot(self, now: datetime, *, due_only: bool = False) -> list[Record]:
        with file_lock(self.path):
            data = self._load()
            entries = []
            changed = False
            for item in data["entries"]:
                if (item["status"] == "sending"
                        and _time(item["claimed_at"]) + SENDING_GRACE <= now):
                    item["status"] = "unknown"
                    changed = True
                    entries.append(item)
                elif not due_only or _due(item, now):
                    entries.append(item)
            if changed:
                self._save(data)
            return entries

    def claim(self, mid: str, now: datetime, **defaults: str | None) -> Record | None:
        with file_lock(self.path):
            data = self._load()
            item = _find(data, mid)
            if not item or not _due(item, now):
                return None
            for key in ("channel", "account", "target"):
                item[key] = item.get(key) or defaults.get(key)
            _begin_attempt(item, now)
            self._save(data)
            return item

    def finish(self, attempt: Record, outcome: str, now: datetime) -> Record:
        with file_lock(self.path):
            data = self._load()
            item = _find(data, attempt["message_id"])
            if (not item or item["status"] not in ("sending", "unknown")
                    or item.get("attempt_id") != attempt["attempt_id"]):
                raise ValueError("delivery attempt no longer owns the message")
            return self._settle(data, item, outcome, now)

    def supersede_reminder(self, mid: str, now: datetime) -> Record | None:
        """Retire an obsolete readiness alert, never an in-flight attempt."""
        with file_lock(self.path):
            data = self._load()
            item = _find(data, mid)
            if not item or item["branch"] != "notify" or item["status"] != "pending":
                return None
            return self._settle(data, item, "superseded", now)

    def resolve(self, mid: str, outcome: str, now: datetime) -> Record:
        """Record an operator's observation. Never perform network I/O here."""
        with file_lock(self.path):
            data = self._load()
            item = _find(data, mid)
            if not item or item["status"] != "unknown" or outcome not in ("sent", "not-sent"):
                raise ValueError("only unknown deliveries can be reconciled")
            return self._settle(data, item, outcome, now)

    def _settle(self, data: Record, item: Record, outcome: str, now: datetime) -> Record:
        item.pop("attempt_id", None)
        item.pop("claimed_at", None)
        if outcome not in ("sent", "failed", "unconfigured", "not-sent", "superseded"):
            item["status"] = "unknown"
        elif outcome in ("sent", "superseded") or item["attempts"] >= MAX_DELIVERY_ATTEMPTS:
            data["entries"].remove(item)
            item = {k: item[k] for k in ("message_id", "branch", "job_key", "run_id", "attempts")}
            terminal = outcome if outcome in ("sent", "superseded") else "expired"
            item.update(status=terminal, finished_at=now.isoformat())
            receipts = data["receipts"]
            if len(receipts) >= RECEIPT_LIMIT:
                oldest = min(receipts, key=lambda mid: _time(receipts[mid]["finished_at"]))
                del receipts[oldest]
            receipts[item["message_id"]] = item
        else:
            item.update(status="pending", retry_after=(now + DELIVERY_RETRY_DELAY).isoformat())
        self._save(data)
        return item
