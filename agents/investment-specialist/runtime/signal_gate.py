"""本地分层门控：静默过滤 + 衔接 pap/dismiss.py 与 pap/gate.py。

铁律（SPEC v0.10 §6.3）：常规无异动交易日与 INLINE 维持评级研报只在本地
``ledger.sqlite`` 落盘并写 paplog 事件，**绝不调用 ``pap.gate.decide()``**，
以免污染全局指数级拒绝退避计数器（4h→32h）。只有 P0/P1 实质异动才申请
外发配额：

- P0（priority=95）：inbox 新研报拆解完成、holding 触发 THESIS_STOP_BREACH、
  巨潮高优风险公告（立案 / 业绩预亏 / 大股东减持）——穿透夜间静默窗；
- P1（priority=80）：holding/core 预期差 UPGRADE/DOWNGRADE/NARRATIVE_SHIFT、
  收盘扫描命中 VOL_BREAKOUT_UP / HIGH_VOL_STALL / RSI_BULL_DIV / RSI_BEAR_DIV
  或涨跌停——服从夜间免打扰窗口。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Sequence

AGENT_NAME = "investment-specialist"

P0_PRIORITY = 95
P1_PRIORITY = 80
DEFAULT_COOLDOWN_TRADING_DAYS = 3

# 收盘扫描中构成 P1 的技术信号（涨跌停通过 limit_status 单独进入）。
P1_SIGNAL_FLAGS = frozenset({
    "VOL_BREAKOUT_UP", "HIGH_VOL_STALL", "RSI_BULL_DIV", "RSI_BEAR_DIV",
})
# 硬风控信号：dismiss 屏蔽与冷却都不能压制它。
HARD_RISK_SIGNALS = frozenset({"THESIS_STOP_BREACH"})
# 巨潮高优风险公告关键词（P0）。
HIGH_RISK_DISCLOSURE_KEYWORDS = ("立案", "业绩预亏", "大股东减持")

SignalKeyPrefix = "invest"


@dataclass
class SignalCandidate:
    """One potential user-facing interruption, pre-gate."""

    canonical_id: str
    signal_name: str
    trade_date: str  # 'YYYY-MM-DD'
    level: str | None  # 'P0' | 'P1' | None(本地静默)
    dedupe_key: str | None = None
    watch_tier: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
    doc_id: str | None = None

    @property
    def signal_key(self) -> str:
        # Market alerts cool down by symbol and signal. Separate reports
        # are independent even if they move the same forecast on the same day.
        key = f"{SignalKeyPrefix}:{self.canonical_id}:{self.signal_name}"
        return f"{key}:{self.doc_id}" if self.doc_id else key

    @property
    def priority(self) -> int | None:
        if self.level == "P0":
            return P0_PRIORITY
        if self.level == "P1":
            return P1_PRIORITY
        return None


def _emit_paplog(event: str, attributes: dict[str, Any]) -> None:
    """Best-effort paplog telemetry; never fails the gate pipeline."""
    try:
        from paplog import observe

        observe.event(
            f"investment_specialist.{event}",
            agent={"id": AGENT_NAME},
            attributes=attributes,
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 候选构造
# ---------------------------------------------------------------------------

def candidates_from_snapshot(
    instrument: dict[str, Any],
    snapshot: dict[str, Any],
) -> list[SignalCandidate]:
    """把一条 market_snapshots 行翻译成分层候选（含本地静默级）。"""
    canonical_id = instrument["canonical_id"]
    tier = str(instrument.get("watch_tier") or "watch")
    trade_date = str(snapshot.get("trade_date"))
    candidates: list[SignalCandidate] = []
    flags = snapshot.get("signal_flags") or []
    if isinstance(flags, str):
        flags = json.loads(flags or "[]")

    for flag in flags:
        if flag == "THESIS_STOP_BREACH":
            # 止损触发只对持仓构成 P0；非持仓逻辑卡的破位仍走 P1 提醒。
            level = "P0" if tier == "holding" else "P1"
            candidates.append(SignalCandidate(
                canonical_id=canonical_id, signal_name=flag, trade_date=trade_date,
                level=level, watch_tier=tier,
                dedupe_key=f"invest:{canonical_id}:{flag}:{trade_date}",
                details={"close_raw": snapshot.get("close_raw")},
            ))
        elif flag in P1_SIGNAL_FLAGS:
            candidates.append(SignalCandidate(
                canonical_id=canonical_id, signal_name=flag, trade_date=trade_date,
                level="P1", watch_tier=tier,
                dedupe_key=f"invest:{canonical_id}:{flag}:{trade_date}",
                details={"pct_chg": snapshot.get("pct_chg"),
                         "vol_zscore_20d": snapshot.get("vol_zscore_20d")},
            ))
        else:
            # MA 交叉 / RS 标签等常规信息：只落库，不打扰。
            candidates.append(SignalCandidate(
                canonical_id=canonical_id, signal_name=flag, trade_date=trade_date,
                level=None, watch_tier=tier,
            ))

    limit_status = snapshot.get("limit_status") or "NORMAL"
    if limit_status in ("LIMIT_UP", "LIMIT_DOWN"):
        candidates.append(SignalCandidate(
            canonical_id=canonical_id, signal_name=limit_status, trade_date=trade_date,
            level="P1", watch_tier=tier,
            dedupe_key=f"invest:{canonical_id}:{limit_status}:{trade_date}",
            details={"close_raw": snapshot.get("close_raw")},
        ))
    return candidates


def candidate_from_claim(
    instrument: dict[str, Any], claim_result: dict[str, Any]
) -> SignalCandidate | None:
    """研报预期差候选：holding/core 且实质变动才升 P1；INLINE 静默落库。"""
    doc_id = claim_result.get("doc_id")
    if not isinstance(doc_id, str) or not doc_id.strip():
        raise ValueError("report signal requires doc_id")
    verdict = claim_result.get("delta_verdict")
    canonical_id = instrument["canonical_id"]
    tier = str(instrument.get("watch_tier") or "watch")
    trade_date = str(claim_result.get("created_at") or datetime.now().date().isoformat())[:10]
    if verdict in ("UPGRADE", "DOWNGRADE", "NARRATIVE_SHIFT") and tier in ("holding", "core"):
        return SignalCandidate(
            canonical_id=canonical_id, signal_name=f"CLAIM_{verdict}",
            trade_date=trade_date, level="P1", watch_tier=tier,
            doc_id=doc_id, dedupe_key=f"invest:{canonical_id}:{doc_id}:{verdict}",
            details={"eps_delta_pct": claim_result.get("eps_delta_pct"),
                     "compared_fy_year": claim_result.get("compared_fy_year")},
        )
    return SignalCandidate(
        canonical_id=canonical_id, signal_name=f"CLAIM_{verdict or 'UNKNOWN'}", doc_id=doc_id,
        trade_date=trade_date, level=None, watch_tier=tier,
    )


def candidate_from_disclosure(
    canonical_id: str, title: str, trade_date: str, *, watch_tier: str = "watch"
) -> SignalCandidate:
    """公告候选：命中高优风险关键词即 P0（不限持仓层级——风险就是风险）。"""
    hit = next((kw for kw in HIGH_RISK_DISCLOSURE_KEYWORDS if kw in (title or "")), None)
    if hit:
        return SignalCandidate(
            canonical_id=canonical_id, signal_name=f"RISK_DISCLOSURE_{hit}",
            trade_date=trade_date, level="P0", watch_tier=watch_tier,
            dedupe_key=f"invest:{canonical_id}:disclosure:{hit}:{trade_date}",
            details={"title": title},
        )
    return SignalCandidate(
        canonical_id=canonical_id, signal_name="DISCLOSURE_ROUTINE",
        trade_date=trade_date, level=None, watch_tier=watch_tier,
    )


def candidate_from_inbox_report(canonical_ids: Sequence[str], trade_date: str, *, doc_id: str) -> list[SignalCandidate]:
    """inbox 手动投递的新研报完成拆解 → P0（用户主动投递即最高意愿）。"""
    return [
        SignalCandidate(
            canonical_id=canonical_id, signal_name="INBOX_REPORT_READY",
            trade_date=trade_date, level="P0",
            doc_id=doc_id, dedupe_key=f"invest:{canonical_id}:inbox-report:{doc_id}",
        )
        for canonical_id in canonical_ids
    ]


# ---------------------------------------------------------------------------
# 第一层：本地静默过滤（dismiss + 交易日冷却）
# ---------------------------------------------------------------------------

def default_is_trading_day(day: date) -> bool:
    """Offline weekday approximation; adapters can inject exact calendars."""
    return day.weekday() < 5


def trading_days_between(
    start: date, end: date, is_trading_day: Callable[[date], bool] | None = None
) -> int:
    """Count trading days in (start, end]; 0 when end <= start."""
    if end <= start:
        return 0
    check = is_trading_day or default_is_trading_day
    from datetime import timedelta

    count = 0
    cursor = start
    while cursor < end:
        cursor += timedelta(days=1)
        if check(cursor):
            count += 1
    return count


def is_dismissed(
    canonical_id: str,
    signal_name: str,
    *,
    dismissed_entries: list[dict[str, Any]] | None = None,
    dismiss_db_path: Path | None = None,
) -> bool:
    """pap.dismiss 永久屏蔽命中检查（THESIS_STOP_BREACH 硬风控豁免）。"""
    if signal_name in HARD_RISK_SIGNALS:
        return False
    if dismissed_entries is None:
        try:
            from pap import dismiss as pap_dismiss

            kwargs = {"db_path": dismiss_db_path} if dismiss_db_path else {}
            dismissed_entries = pap_dismiss.dismissed(AGENT_NAME, **kwargs)
        except Exception:
            dismissed_entries = []
    haystack_parts = [canonical_id, signal_name]
    haystack = " ".join(str(part) for part in haystack_parts).casefold()
    for entry in dismissed_entries:
        for term in entry.get("terms") or []:
            if str(term).strip() and str(term).strip().casefold() in haystack:
                return True
    return False


def cooldown_suppressed(
    conn: Any,
    candidate: SignalCandidate,
    *,
    is_trading_day: Callable[[date], bool] | None = None,
    cooldown_days: int = DEFAULT_COOLDOWN_TRADING_DAYS,
) -> bool:
    """同一信号键距上次触发未满 ``cooldown_days`` 个交易日 → 本地抑制。"""
    if candidate.signal_name in HARD_RISK_SIGNALS:
        return False
    row = conn.execute(
        "SELECT triggered_trade_date, expires_after_count FROM signal_cooldowns WHERE signal_key = ?",
        (candidate.signal_key,),
    ).fetchone()
    if row is None:
        return False
    try:
        last = date.fromisoformat(str(row["triggered_trade_date"]))
        today = date.fromisoformat(candidate.trade_date)
    except (TypeError, ValueError):
        return False
    window = int(row["expires_after_count"] or cooldown_days)
    elapsed = trading_days_between(last, today, is_trading_day)
    return elapsed < window


def record_cooldown(
    conn: Any,
    candidate: SignalCandidate,
    *,
    cooldown_days: int = DEFAULT_COOLDOWN_TRADING_DAYS,
    now: str | None = None,
) -> None:
    try:
        from .db import set_cooldown
    except ImportError:  # pragma: no cover - script-mode fallback
        from db import set_cooldown  # type: ignore[no-redef]
    set_cooldown(
        conn, candidate.signal_key, candidate.canonical_id, candidate.signal_name,
        candidate.trade_date, cooldown_trading_days=cooldown_days, now=now,
    )


# ---------------------------------------------------------------------------
# 分层评估入口
# ---------------------------------------------------------------------------

def _default_decide(
    dedupe_key: str, priority: int, *, now: datetime | None, db_path: Path | None
) -> dict[str, Any]:
    import os

    from pap import gate

    kwargs: dict[str, Any] = {}
    if now is not None:
        kwargs["now"] = now
    if db_path is None:
        # 本地测试/隔离部署可重定向 gate 状态文件，避免污染真实 var/state。
        env_db = os.environ.get("PAP_INVEST_GATE_DB")
        if env_db:
            db_path = Path(env_db)
    if db_path is not None:
        kwargs["db_path"] = db_path
    return gate.decide(AGENT_NAME, dedupe_key, priority, **kwargs)


def evaluate(
    conn: Any,
    candidates: Sequence[SignalCandidate],
    *,
    now: datetime | None = None,
    gate_db_path: Path | None = None,
    decide: Callable[..., dict[str, Any]] | None = None,
    is_trading_day: Callable[[date], bool] | None = None,
    dismissed_entries: list[dict[str, Any]] | None = None,
    dismiss_db_path: Path | None = None,
    cooldown_days: int = DEFAULT_COOLDOWN_TRADING_DAYS,
) -> dict[str, Any]:
    """Run the layered gate over candidates.

    - level=None（常规波动 / INLINE 研报）：静默落库，绝不调用 pap.gate；
    - dismiss 命中（硬风控除外）或冷却期内：本地抑制；
    - P0/P1：调用 ``pap.gate.decide``（可注入替身），放行后刷新冷却账本。
    """
    result: dict[str, Any] = {"allowed": [], "suppressed": [], "silent": [], "gate_calls": 0}
    for candidate in candidates:
        entry = {
            "canonical_id": candidate.canonical_id,
            "signal_name": candidate.signal_name,
            "trade_date": candidate.trade_date,
            "level": candidate.level,
        }
        if candidate.level is None:
            entry["reason"] = "local-silent"
            result["silent"].append(entry)
            _emit_paplog("signal.silent", entry)
            continue
        if is_dismissed(candidate.canonical_id, candidate.signal_name,
                        dismissed_entries=dismissed_entries,
                        dismiss_db_path=dismiss_db_path):
            entry["reason"] = "dismissed"
            result["suppressed"].append(entry)
            _emit_paplog("signal.suppressed", entry)
            continue
        if cooldown_suppressed(conn, candidate, is_trading_day=is_trading_day,
                               cooldown_days=cooldown_days):
            entry["reason"] = "cooldown"
            result["suppressed"].append(entry)
            _emit_paplog("signal.suppressed", entry)
            continue

        dedupe_key = candidate.dedupe_key or f"{candidate.signal_key}:{candidate.trade_date}"
        priority = candidate.priority or P1_PRIORITY
        if decide is not None:
            decision = decide(dedupe_key, priority, now=now, db_path=gate_db_path)
        else:
            decision = _default_decide(dedupe_key, priority, now=now, db_path=gate_db_path)
        result["gate_calls"] += 1
        decision = dict(decision)
        entry["priority"] = priority
        entry["dedupe_key"] = dedupe_key
        entry["gate"] = {"allowed": bool(decision.get("allowed")),
                         "reason": decision.get("reason")}
        if decision.get("allowed") is True:
            record_cooldown(conn, candidate, cooldown_days=cooldown_days)
            result["allowed"].append(entry)
            _emit_paplog("signal.allowed", entry)
        else:
            entry["reason"] = f"gate-denied: {decision.get('reason')}"
            result["suppressed"].append(entry)
            _emit_paplog("signal.suppressed", entry)
    return result
