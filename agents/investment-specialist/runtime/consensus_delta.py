"""跨财年同口径 EPS 对齐与预期差（Delta）/ 叙事漂移比对。

年报季基准年切换（FY Rollover）是预期差错判的头号来源：4 月新研报的
``fy1_year=2027`` 绝不能与旧研报的 ``2026E`` 直接对比。本模块在**相同预测
日历年份**上对齐新旧 EPS，全部计算确定性完成（SPEC v0.10 §6.1 阶段二）。
"""

from __future__ import annotations

import json
import re
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

LOOKBACK_DAYS_DEFAULT = 180
UPGRADE_PCT = 10.0
DOWNGRADE_PCT = -10.0
INLINE_BAND_PCT = 5.0
NARRATIVE_JACCARD_FLOOR = 0.30

VERDICTS = ("UPGRADE", "DOWNGRADE", "NARRATIVE_SHIFT", "INLINE", "INITIATION")

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_FY_KEYS = (("fy1_year", "fy1_eps_est"), ("fy2_year", "fy2_eps_est"), ("fy3_year", "fy3_eps_est"))


class ConsensusError(ValueError):
    """Raised when a claim lacks the fields needed for same-FY alignment."""


def fy_forecasts(claim: dict[str, Any]) -> dict[int, float]:
    """Map calendar year -> EPS estimate from the fy1/fy2/fy3 columns."""
    forecasts: dict[int, float] = {}
    for year_key, eps_key in _FY_KEYS:
        year, eps = claim.get(year_key), claim.get(eps_key)
        if year is not None and eps is not None:
            forecasts[int(year)] = float(eps)
    return forecasts


def _as_list(value: Any) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return []
        return parsed if isinstance(parsed, list) else []
    return []


def cjk_bigrams(text: str) -> set[str]:
    """中文双字切词（CJK 2-gram）用于叙事漂移比对。"""
    chars = _CJK_RE.findall(text or "")
    return {"".join(pair) for pair in zip(chars, chars[1:])}


def narrative_tokens(claim: dict[str, Any]) -> set[str]:
    """标准化 catalyst_tags + 催化剂文本 CJK 2-gram 的综合 token 集合。"""
    tokens: set[str] = set()
    for tag in _as_list(claim.get("catalyst_tags") or claim.get("catalyst_tags_json")):
        if isinstance(tag, str) and tag.strip():
            tokens.add(tag.strip().casefold())
    catalysts = _as_list(claim.get("catalysts") or claim.get("catalysts_json"))
    for catalyst in catalysts:
        if isinstance(catalyst, dict):
            tokens.update(cjk_bigrams(str(catalyst.get("text", ""))))
        elif isinstance(catalyst, str):
            tokens.update(cjk_bigrams(catalyst))
    return tokens


def jaccard(a: Iterable[str], b: Iterable[str]) -> float:
    set_a, set_b = set(a), set(b)
    if not set_a and not set_b:
        return 1.0
    union = set_a | set_b
    if not union:
        return 1.0
    return len(set_a & set_b) / len(union)


def _parse_ts(value: Any) -> datetime | None:
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if not isinstance(value, datetime):
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def effective_time(claim: dict[str, Any]) -> datetime | None:
    return _parse_ts(claim.get("published_at")) or _parse_ts(claim.get("created_at"))


def _eligible_priors(
    new_claim: dict[str, Any], priors: Sequence[dict[str, Any]], year: int,
    now: datetime | None, lookback_days: int,
) -> list[dict[str, Any]]:
    end = effective_time(new_claim) or _parse_ts(now) or datetime.now(timezone.utc)
    start = end - timedelta(days=lookback_days)
    eligible = []
    for prior in priors:
        if new_claim.get("doc_id") and prior.get("doc_id") == new_claim["doc_id"]:
            continue
        stamp = effective_time(prior)
        if stamp is not None and start <= stamp < end and year in fy_forecasts(prior):
            eligible.append((stamp, str(prior.get("doc_id") or ""), prior))
    eligible.sort(key=lambda item: item[:2])
    return [item[2] for item in eligible]


def pick_baseline(
    new_claim: dict[str, Any],
    priors: Sequence[dict[str, Any]],
    year: int,
    *,
    now: datetime | None = None,
    lookback_days: int = LOOKBACK_DAYS_DEFAULT,
) -> dict[str, Any]:
    """在对齐日历年 ``year`` 上选择基准 EPS。

    优先级：同机构近 ``lookback_days`` 天前次研报 → 近 ``lookback_days`` 天
    全市场同年份预测中位数 → 无基准（INITIATION）。
    """
    return _baseline(new_claim, _eligible_priors(new_claim, priors, year, now, lookback_days), year)


def _baseline(new_claim: dict[str, Any], fresh: list[dict[str, Any]], year: int) -> dict[str, Any]:
    if not fresh:
        return {"kind": "none", "eps": None, "basis": None}
    new_institution = (new_claim.get("institution") or "").strip()
    if new_institution:
        same_house = [
            claim for claim in fresh
            if (claim.get("institution") or "").strip() == new_institution
        ]
        if same_house:
            latest = same_house[-1]
            return {
                "kind": "same_institution",
                "eps": fy_forecasts(latest)[year],
                "basis": latest.get("doc_id"),
                "institution": latest.get("institution"),
            }
    estimates = [fy_forecasts(claim)[year] for claim in fresh]
    return {
        "kind": "market_median",
        "eps": statistics.median(estimates),
        "basis": f"median-of-{len(estimates)}",
        "sample_size": len(estimates),
    }


def judge(
    new_claim: dict[str, Any],
    priors: Sequence[dict[str, Any]],
    *,
    now: datetime | None = None,
    lookback_days: int = LOOKBACK_DAYS_DEFAULT,
    upgrade_pct: float = UPGRADE_PCT,
    downgrade_pct: float = DOWNGRADE_PCT,
    inline_band_pct: float = INLINE_BAND_PCT,
    jaccard_floor: float = NARRATIVE_JACCARD_FLOOR,
) -> dict[str, Any]:
    """确定性判定 ``delta_verdict``（SPEC v0.10 §6.1 阶段二）。

    返回 ``{compared_fy_year, baseline_eps, baseline_kind, eps_delta_pct,
    narrative_jaccard, delta_verdict}``；无任何历史同年份基准时为 INITIATION。
    """
    forecasts = fy_forecasts(new_claim)
    if not forecasts:
        raise ConsensusError("new claim carries no fiscal-year EPS forecast")
    year = int(new_claim.get("fy1_year") or min(forecasts))
    new_eps = forecasts.get(year)
    if new_eps is None:
        raise ConsensusError(f"new claim has no EPS estimate for aligned year {year}")

    fresh = _eligible_priors(new_claim, priors, year, now, lookback_days)
    baseline = _baseline(new_claim, fresh, year)
    result: dict[str, Any] = {
        "compared_fy_year": year,
        "new_eps": new_eps,
        "baseline_eps": baseline["eps"],
        "baseline_kind": baseline["kind"],
        "baseline_basis": baseline.get("basis"),
        "eps_delta_pct": None,
        "narrative_jaccard": None,
        "delta_verdict": "INITIATION",
    }
    if baseline["eps"] in (None, 0):
        return result

    delta_pct = (new_eps - baseline["eps"]) / abs(baseline["eps"]) * 100.0
    result["eps_delta_pct"] = round(delta_pct, 4)

    overlap = jaccard(narrative_tokens(new_claim), narrative_tokens(fresh[-1]))
    result["narrative_jaccard"] = round(overlap, 4)

    if delta_pct >= upgrade_pct:
        result["delta_verdict"] = "UPGRADE"
    elif delta_pct <= downgrade_pct:
        result["delta_verdict"] = "DOWNGRADE"
    elif (abs(delta_pct) <= inline_band_pct and overlap < jaccard_floor):
        # 数字没动、故事换了：老逻辑是否未兑现、悄悄换叙事？
        result["delta_verdict"] = "NARRATIVE_SHIFT"
    else:
        result["delta_verdict"] = "INLINE"
    return result
