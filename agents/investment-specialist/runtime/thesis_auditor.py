"""盈亏比硬约束校验、Red-Team 完整性与证伪指标核验。

投资建议入库前的唯一裁判（SPEC v0.10 §6.4）。所有约束都是确定性的：
几何合法性、RR 硬门槛强制降级、反方死因推演不少于 3 条、Kill Criteria
至少 1 条且机器/周审可核验。会话侧的自信在这里不算数。
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Sequence

DEFAULT_MIN_RR_RATIO = 2.5
LONG_STANCES = ("LONG", "WATCH_PULLBACK")
STOP_REQUIRED_STANCES = ("LONG", "WATCH_PULLBACK", "HOLD")
STANCES = ("LONG", "WATCH_PULLBACK", "HOLD", "TRIM", "AVOID")
STATUSES = ("DRAFT", "ACTIVE", "TRIGGERED_STOP", "INVALIDATED", "CLOSED")

KILL_CRITERIA_TYPES = ("price_close_below", "fundamental_metric", "event_deadline")
_METRIC_OPS = ("<", "<=", ">", ">=")

_BULLET_SPLIT = re.compile(r"(?:^|\n)\s*(?:[-*•]|\d+[.、)])\s*")


class ThesisAuditError(ValueError):
    """Raised when a thesis bundle violates a hard constraint."""


def mid_entry(bundle: dict[str, Any]) -> float:
    low, high = bundle.get("entry_low"), bundle.get("entry_high")
    if low is not None and high is not None:
        if float(low) > float(high):
            raise ThesisAuditError("entry_low must not exceed entry_high")
        return (float(low) + float(high)) / 2.0
    if bundle.get("reference_price") is None:
        raise ThesisAuditError("reference_price is required (mid-entry fallback)")
    return float(bundle["reference_price"])


def compute_rr(target: float, mid: float, stop: float) -> float:
    risk = mid - stop
    if risk <= 0:
        raise ThesisAuditError("stop_loss must be strictly below mid-entry")
    return (target - mid) / risk


def validate_geometry(stance: str, mid: float, target: float | None, stop: float | None) -> None:
    """``Target > MidEntry > StopLoss > 0`` 硬约束（LONG / WATCH_PULLBACK）。"""
    if stance in STOP_REQUIRED_STANCES and stop is None:
        raise ThesisAuditError(f"stance {stance} requires stop_loss")
    if stance in LONG_STANCES:
        if target is None:
            raise ThesisAuditError(f"stance {stance} requires target_price")
        if not (stop is not None and stop > 0):
            raise ThesisAuditError(f"stance {stance} requires stop_loss > 0")
        if not (target > mid > stop > 0):
            raise ThesisAuditError(
                f"price geometry violated: require target({target}) > mid_entry({mid}) "
                f"> stop_loss({stop}) > 0"
            )


def normalize_red_team(value: Any) -> list[str]:
    """Red-Team Pre-mortem：非空且不少于 3 条独立反方死因推演。"""
    if isinstance(value, Sequence) and not isinstance(value, str):
        items = [str(item).strip() for item in value if str(item).strip()]
    elif isinstance(value, str):
        parts = [part.strip() for part in _BULLET_SPLIT.split(value) if part.strip()]
        items = parts if len(parts) >= 3 else [line.strip() for line in value.splitlines() if line.strip()]
    else:
        items = []
    # 去重后仍需 >= 3 条独立要点
    unique = list(dict.fromkeys(items))
    if len(unique) < 3:
        raise ThesisAuditError(
            "red_team_premortem must contain at least 3 independent counter-arguments "
            f"(got {len(unique)})"
        )
    return unique


def normalize_kill_criteria(value: Any) -> list[dict[str, Any]]:
    """至少 1 条机器/周审可核验的证伪规则。"""
    if isinstance(value, str):
        raise ThesisAuditError("kill_criteria must be a JSON array of rule objects")
    if not isinstance(value, Sequence) or not value:
        raise ThesisAuditError("kill_criteria must contain at least 1 verifiable rule")
    rules: list[dict[str, Any]] = []
    for index, raw in enumerate(value):
        if not isinstance(raw, dict):
            raise ThesisAuditError(f"kill_criteria[{index}] must be an object")
        rule = dict(raw)
        kind = rule.get("type")
        if kind not in KILL_CRITERIA_TYPES:
            raise ThesisAuditError(
                f"kill_criteria[{index}].type must be one of {KILL_CRITERIA_TYPES}, got {kind!r}"
            )
        if kind == "price_close_below":
            if not isinstance(rule.get("value"), (int, float)) or isinstance(rule.get("value"), bool):
                raise ThesisAuditError(f"kill_criteria[{index}]: price_close_below requires numeric value")
        elif kind == "fundamental_metric":
            if not rule.get("metric") or not isinstance(rule.get("metric"), str):
                raise ThesisAuditError(f"kill_criteria[{index}]: fundamental_metric requires metric")
            if rule.get("op") not in _METRIC_OPS:
                raise ThesisAuditError(
                    f"kill_criteria[{index}]: fundamental_metric op must be one of {_METRIC_OPS}"
                )
            if not isinstance(rule.get("value"), (int, float)) or isinstance(rule.get("value"), bool):
                raise ThesisAuditError(f"kill_criteria[{index}]: fundamental_metric requires numeric value")
        elif kind == "event_deadline":
            by_date = rule.get("by_date")
            try:
                date.fromisoformat(str(by_date))
            except (TypeError, ValueError):
                raise ThesisAuditError(
                    f"kill_criteria[{index}]: event_deadline requires by_date 'YYYY-MM-DD'"
                ) from None
            if not rule.get("expected") or not isinstance(rule.get("expected"), str):
                raise ThesisAuditError(f"kill_criteria[{index}]: event_deadline requires expected")
        rules.append(rule)
    return rules


def audit_thesis(bundle: dict[str, Any], *, min_rr_ratio: float = DEFAULT_MIN_RR_RATIO) -> dict[str, Any]:
    """Validate one thesis bundle; returns the normalized ledger record.

    ``LONG`` 请求在 ``RR < min_rr_ratio`` 时被**代码层强制降级**为
    ``WATCH_PULLBACK``，并标记 ``downgraded_reason = "rr_below_floor"``。
    """
    if not isinstance(bundle, dict):
        raise ThesisAuditError("thesis bundle must be a JSON object")
    canonical_id = bundle.get("canonical_id")
    if not canonical_id or ":" not in str(canonical_id):
        raise ThesisAuditError("thesis bundle requires canonical_id '<MARKET>:<SYMBOL>'")
    stance = bundle.get("stance")
    if stance not in STANCES:
        raise ThesisAuditError(f"stance must be one of {STANCES}, got {stance!r}")

    mid = mid_entry(bundle)
    target = bundle.get("target_price")
    stop = bundle.get("stop_loss")
    target = float(target) if target is not None else None
    stop = float(stop) if stop is not None else None
    validate_geometry(stance, mid, target, stop)

    rr = None
    downgraded_reason = None
    if target is not None and stop is not None:
        rr = compute_rr(target, mid, stop)
        if stance == "LONG" and rr < min_rr_ratio:
            stance = "WATCH_PULLBACK"
            downgraded_reason = "rr_below_floor"

    bull_thesis = bundle.get("bull_thesis")
    if not isinstance(bull_thesis, str) or not bull_thesis.strip():
        raise ThesisAuditError("bull_thesis must be a non-empty string")
    red_team = normalize_red_team(bundle.get("red_team_premortem"))
    kill_criteria = normalize_kill_criteria(bundle.get("kill_criteria"))

    as_of = bundle.get("as_of") or date.today().isoformat()
    try:
        date.fromisoformat(str(as_of))
    except (TypeError, ValueError):
        raise ThesisAuditError("as_of must be 'YYYY-MM-DD'") from None
    market, symbol = str(canonical_id).split(":", 1)
    compact = re.sub(r"[^A-Za-z0-9]", "", symbol).upper()
    thesis_id = f"THESIS-{market.upper()}{compact}-{str(as_of).replace('-', '')}"

    record: dict[str, Any] = {
        "thesis_id": thesis_id,
        "canonical_id": canonical_id,
        "stance": stance,
        "status": bundle.get("status") or "ACTIVE",
        "reference_price": float(bundle.get("reference_price") or mid),
        "entry_low": bundle.get("entry_low"),
        "entry_high": bundle.get("entry_high"),
        "target_price": target,
        "stop_loss": stop,
        "rr_ratio": rr,
        "basis_adj_factor": float(bundle.get("basis_adj_factor") or 1.0),
        "bull_thesis": bull_thesis.strip(),
        "red_team_premortem": red_team,
        "kill_criteria": kill_criteria,
        "supporting_docs": list(bundle.get("supporting_docs") or []),
    }
    if record["status"] not in STATUSES:
        raise ThesisAuditError(f"status must be one of {STATUSES}, got {record['status']!r}")
    result = {"record": record}
    if downgraded_reason:
        result["downgraded_reason"] = downgraded_reason
    return result


# ---------------------------------------------------------------------------
# 周审：在途 ACTIVE 逻辑卡的确定性核验
# ---------------------------------------------------------------------------

def audit_active_theses(
    theses: Sequence[dict[str, Any]],
    *,
    latest_snapshots: dict[str, dict[str, Any]] | None = None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """核对价格止损、Kill Criteria 到期与兑现状态；返回逐卡审计结果。

    仅做确定性核验，不改写论点：状态机流转（TRIGGERED_STOP / INVALIDATED /
    CLOSED）由 CLI 在用户/技能确认后落库。
    """
    today = today or date.today()
    snapshots = latest_snapshots or {}
    findings: list[dict[str, Any]] = []
    for thesis in theses:
        canonical_id = thesis["canonical_id"]
        snapshot = snapshots.get(canonical_id) or {}
        close_raw = snapshot.get("close_raw")
        entry: dict[str, Any] = {
            "thesis_id": thesis["thesis_id"],
            "canonical_id": canonical_id,
            "stance": thesis["stance"],
            "status": thesis["status"],
            "stop_loss": thesis.get("stop_loss"),
            "close_raw": close_raw,
            "stop_distance_pct": None,
            "stop_breached": None,
            "criteria": [],
            "last_audited_at": thesis.get("last_audited_at"),
        }
        stop = thesis.get("stop_loss")
        if close_raw is not None and stop:
            entry["stop_distance_pct"] = round((float(close_raw) / float(stop) - 1.0) * 100.0, 4)
            entry["stop_breached"] = float(close_raw) <= float(stop)
        for rule in thesis.get("kill_criteria") or []:
            kind = rule.get("type")
            state: dict[str, Any] = {"type": kind, "rule": rule, "verdict": "UNVERIFIED"}
            if kind == "price_close_below" and close_raw is not None:
                state["verdict"] = (
                    "TRIGGERED" if float(close_raw) <= float(rule.get("value")) else "OK"
                )
            elif kind == "event_deadline":
                try:
                    deadline = date.fromisoformat(str(rule.get("by_date")))
                except (TypeError, ValueError):
                    deadline = None
                if deadline is not None and deadline < today:
                    # 期限已过：兑现与否需要证据核验，这里标记为待人工/会话裁决。
                    state["verdict"] = "DEADLINE_PASSED"
                    state["expected"] = rule.get("expected")
            elif kind == "fundamental_metric":
                state["verdict"] = "PENDING_FUNDAMENTALS"
                state["window"] = rule.get("window")
            entry["criteria"].append(state)
        findings.append(entry)
    return findings
