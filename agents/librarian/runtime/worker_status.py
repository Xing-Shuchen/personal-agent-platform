"""Shared exit status contract for the CLI and owner-scoped review bridge."""
from __future__ import annotations

import hashlib
import json

EXIT_CODES = {"success": 0, "failed": 1, "partial_failure": 3,
              "review_required": 4, "already_running": 5}


def worker_status_key(owner: str, mode: str) -> str:
    payload = json.dumps([owner, mode], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def worker_outcome(results: list[dict]) -> str:
    active = [item for item in results if item["status"] != "already_running"]
    if not active:
        return "already_running" if results else "success"
    errors = [item for item in active if item["status"] == "error"
              and item.get("code") not in {"RECONCILIATION_REQUIRED", "REVIEW_EDIT_CONFLICT"}]
    if errors:
        return "failed" if len(errors) == len(active) else "partial_failure"
    if any(item["status"] in {"partial", "review_required", "error"} or
           item.get("counts", {}).get("pending", 0) for item in active):
        return "review_required"
    return "already_running" if len(active) < len(results) else "success"
