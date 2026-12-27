"""纯 Python 确定性技术指标、复权联动折算与信号标记计算。

只依赖标准库（``math`` / ``statistics`` / ``dataclasses``）。均线排列、ATR、
RSI、成交量 Z-Score、相对基准超额收益、52 周回撤、除权折算与全部信号标签
都在此计算——大模型永远不"心算"这些数字（SPEC v0.10 §1.1 原则 2）。

坐标系统一约定：qfq（前复权）序列按**最新交易日**的 ``adj_factor`` 归一，
因此最新一根 K 线的 qfq 价格与其不复权现价同尺度，ATR/止损等价格量天然
可直接与 ``close_raw`` 比较。
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from datetime import date
from typing import Any, Sequence

MIN_BARS_DEFAULT = 60
STANDARD_LOOKBACK = 260

# 信号标签的确定性输出顺序（THESIS_STOP_BREACH 为最高优先级风控信号）。
FLAG_ORDER = (
    "THESIS_STOP_BREACH",
    "MA_BULL_CROSS",
    "MA_BEAR_CROSS",
    "VOL_BREAKOUT_UP",
    "HIGH_VOL_STALL",
    "RSI_BULL_DIV",
    "RSI_BEAR_DIV",
    "RS_LEADER",
    "RS_LAGGARD",
)


class QuantError(ValueError):
    """Raised when a bar series cannot support deterministic indicator math."""


@dataclass(frozen=True)
class QuantParams:
    """指标窗口与信号阈值；默认值与 profile/config.yaml 保持一致。"""

    min_bars: int = MIN_BARS_DEFAULT
    ma_windows: tuple[int, int, int] = (20, 50, 200)
    atr_period: int = 14
    rsi_period: int = 14
    vol_window: int = 20
    week_high_lookback: int = 252
    rs_window: int = 20
    vol_breakout_pct: float = 4.0
    vol_breakout_z: float = 2.0
    stall_vol_z: float = 2.5
    stall_price_percentile: float = 85.0
    stall_body_pct: float = 1.0
    stall_shadow_body_ratio: float = 2.0
    rsi_div_points: float = 3.0
    rsi_div_lookback: int = 60
    new_extreme_window: int = 20  # 创近 20 日收盘新高/新低窗口
    rs_threshold_pct: float = 8.0
    regime_cross_epsilon: float = 0.01  # |MA20/MA50 - 1| < 1% 视为交叉观察区

    @classmethod
    def from_config(cls, config: dict[str, Any] | None) -> "QuantParams":
        """Merge profile/config.yaml ``quant`` + ``thresholds`` sections."""
        if not config:
            return cls()
        quant = dict(config.get("quant") or {})
        thresholds = dict(config.get("thresholds") or {})
        merged: dict[str, Any] = {}
        mapping = {
            "min_bars": "min_bars",
            "atr_period": "atr_period",
            "rsi_period": "rsi_period",
            "vol_zscore_window": "vol_window",
            "week_high_lookback": "week_high_lookback",
            "rs_window": "rs_window",
            "vol_breakout_pct": "vol_breakout_pct",
            "vol_breakout_z": "vol_breakout_z",
            "stall_vol_z": "stall_vol_z",
            "stall_price_percentile": "stall_price_percentile",
            "stall_body_pct": "stall_body_pct",
            "stall_shadow_body_ratio": "stall_shadow_body_ratio",
            "rsi_div_points": "rsi_div_points",
            "rsi_div_lookback": "rsi_div_lookback",
            "rs_threshold_pct": "rs_threshold_pct",
        }
        for source in (quant, thresholds):
            for config_key, field_name in mapping.items():
                if config_key in source and source[config_key] is not None:
                    merged[field_name] = source[config_key]
        windows = quant.get("ma_windows")
        if isinstance(windows, (list, tuple)) and len(windows) == 3:
            merged["ma_windows"] = tuple(int(w) for w in windows)
        params = cls(**merged)
        if params.min_bars < 5:
            raise QuantError("min_bars must be at least 5")
        return params


# ---------------------------------------------------------------------------
# 复权序列
# ---------------------------------------------------------------------------

def qfq_series(bars: Sequence[Any]) -> list[dict[str, Any]]:
    """Normalize raw OHLC to forward-adjusted (qfq) prices on the latest day."""
    if not bars:
        raise QuantError("empty bar series")
    ordered = sorted(bars, key=lambda bar: bar.trade_date)
    latest_factor = float(ordered[-1].adj_factor)
    if latest_factor <= 0:
        raise QuantError("latest adj_factor must be positive")
    series: list[dict[str, Any]] = []
    for bar in ordered:
        qfq = bar.qfq(latest_factor)
        series.append({
            "trade_date": bar.trade_date,
            "open": qfq["open"], "high": qfq["high"],
            "low": qfq["low"], "close": qfq["close"],
            "volume": float(bar.volume),
            "close_raw": float(bar.close_raw),
            "adj_factor": float(bar.adj_factor),
            "turnover_pct": bar.turnover_pct,
        })
    return series


def detect_adj_factor_jump(
    prev_adj_factor: float | None, curr_adj_factor: float, *, tol: float = 1e-6
) -> float | None:
    """除权除息跳变检测：返回折算比例 ``prev / curr``，无跳变返回 None。

    10 转 10 场景：close_raw 减半、adj_factor 翻倍 → ratio = 0.5，
    在途逻辑卡的全部价位乘以 0.5，止损绝不被除权缺口误触发。
    """
    if prev_adj_factor is None or prev_adj_factor <= 0 or curr_adj_factor <= 0:
        return None
    ratio = prev_adj_factor / curr_adj_factor
    if abs(ratio - 1.0) <= tol:
        return None
    return ratio


PRICE_FIELDS = ("entry_low", "entry_high", "reference_price", "target_price", "stop_loss")


def rescale_thesis_prices(thesis: dict[str, Any], ratio: float, curr_adj_factor: float) -> dict[str, Any]:
    """Scale all price anchors of a thesis by the corporate-action ratio."""
    if not all(math.isfinite(v) and v > 0 for v in (ratio, curr_adj_factor)):
        raise QuantError("price ratio and adjustment factor must be finite and positive")
    scaled = dict(thesis)
    for field in PRICE_FIELDS:
        value = thesis.get(field)
        if value is not None:
            scaled[field] = round(float(value) * ratio, 6)
    if "kill_criteria" in thesis:
        rules = []
        for rule in thesis["kill_criteria"]:
            copied = dict(rule)
            if copied.get("type") == "price_close_below":
                copied["value"] = round(float(copied["value"]) * ratio, 6)
            rules.append(copied)
        scaled["kill_criteria"] = rules
        scaled.pop("kill_criteria_json", None)  # raw database representation is now obsolete
    scaled["basis_adj_factor"] = curr_adj_factor
    mid = mid_entry(scaled)
    if scaled.get("target_price") is not None and mid is not None and scaled.get("stop_loss"):
        risk = mid - float(scaled["stop_loss"])
        if risk > 0:
            scaled["rr_ratio"] = (float(scaled["target_price"]) - mid) / risk
    return scaled


def mid_entry(record: dict[str, Any]) -> float | None:
    """MidEntry = (entry_low + entry_high) / 2；区间缺失时回退 reference_price。"""
    low, high = record.get("entry_low"), record.get("entry_high")
    if low is not None and high is not None:
        return (float(low) + float(high)) / 2.0
    if record.get("reference_price") is not None:
        return float(record["reference_price"])
    return None


# ---------------------------------------------------------------------------
# 指标原语
# ---------------------------------------------------------------------------

def sma(values: Sequence[float], n: int) -> float | None:
    if n <= 0 or len(values) < n:
        return None
    return sum(values[-n:]) / n


def sma_series(values: Sequence[float], n: int) -> list[float | None]:
    """Simple moving average per index; ``None`` where the window is incomplete."""
    out: list[float | None] = [None] * len(values)
    if n <= 0:
        return out
    running = 0.0
    for i, value in enumerate(values):
        running += value
        if i >= n:
            running -= values[i - n]
        if i >= n - 1:
            out[i] = running / n
    return out


def atr(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float], n: int = 14) -> float | None:
    """Wilder-smoothed Average True Range."""
    if len(closes) < n + 1 or n <= 0:
        return None
    trs: list[float] = []
    for i in range(1, len(closes)):
        high, low, prev_close = highs[i], lows[i], closes[i - 1]
        trs.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    value = sum(trs[:n]) / n
    for tr in trs[n:]:
        value = (value * (n - 1) + tr) / n
    return value


def rsi_series(closes: Sequence[float], n: int = 14) -> list[float | None]:
    """Wilder-smoothed RSI per index; ``None`` until the first full window."""
    out: list[float | None] = [None] * len(closes)
    if len(closes) < n + 1 or n <= 0:
        return out
    gains, losses = [], []
    for i in range(1, len(closes)):
        change = closes[i] - closes[i - 1]
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
    avg_gain = sum(gains[:n]) / n
    avg_loss = sum(losses[:n]) / n

    def _rsi(avg_gain: float, avg_loss: float) -> float:
        if avg_loss == 0:
            return 100.0 if avg_gain > 0 else 50.0
        rs = avg_gain / avg_loss
        return 100.0 - 100.0 / (1.0 + rs)

    out[n] = _rsi(avg_gain, avg_loss)
    for i in range(n + 1, len(closes)):
        avg_gain = (avg_gain * (n - 1) + gains[i - 1]) / n
        avg_loss = (avg_loss * (n - 1) + losses[i - 1]) / n
        out[i] = _rsi(avg_gain, avg_loss)
    return out


def rsi(closes: Sequence[float], n: int = 14) -> float | None:
    series = rsi_series(closes, n)
    return series[-1] if series else None


def vol_zscore(volumes: Sequence[float], n: int = 20) -> float | None:
    """Z-Score of today's volume against the n-day window ending today."""
    if len(volumes) < n or n < 2:
        return None
    window = list(volumes[-n:])
    mean = statistics.fmean(window)
    std = statistics.pstdev(window)
    if std == 0:
        return 0.0
    return (window[-1] - mean) / std


def percentile_of(values: Sequence[float], x: float) -> float:
    """Percentile rank of ``x`` within ``values`` (share of values <= x, in %)."""
    if not values:
        return 0.0
    below = sum(1 for value in values if value <= x)
    return 100.0 * below / len(values)


def ma_regime(ma20: float | None, ma50: float | None, ma200: float | None,
              *, cross_epsilon: float = 0.01) -> str | None:
    """BULL_ALIGN / BEAR_ALIGN / REVERSAL_WATCH / CONSOLIDATION（确定性判据见下）。

    - MA20 > MA50 > MA200 → BULL_ALIGN；MA20 < MA50 < MA200 → BEAR_ALIGN；
    - 其余情形中，MA20 与 MA50 距离在 ``cross_epsilon``（默认 1%）以内视为
      交叉观察区 → REVERSAL_WATCH；
    - 剩下的一律 CONSOLIDATION。
    """
    if ma20 is None or ma50 is None or ma200 is None:
        return None
    if ma20 > ma50 > ma200:
        return "BULL_ALIGN"
    if ma20 < ma50 < ma200:
        return "BEAR_ALIGN"
    if ma50 and abs(ma20 / ma50 - 1.0) < cross_epsilon:
        return "REVERSAL_WATCH"
    return "CONSOLIDATION"


def rs_excess_pct(closes: Sequence[float], bench_closes: Sequence[float], n: int = 20) -> float | None:
    """近 n 日相对基准超额涨跌幅 (%)；基准序列不足时返回 None。"""
    if len(closes) < n + 1 or len(bench_closes) < n + 1:
        return None
    stock_ret = closes[-1] / closes[-1 - n] - 1.0
    bench_ret = bench_closes[-1] / bench_closes[-1 - n] - 1.0
    return (stock_ret - bench_ret) * 100.0


def drawdown_from_high_pct(closes: Sequence[float], n: int = 252) -> float | None:
    """距 n 日（默认 52 周）前复权高点回撤 (%)；非正值。"""
    if not closes:
        return None
    window = closes[-n:]
    high = max(window)
    if high <= 0:
        return None
    return (closes[-1] / high - 1.0) * 100.0


def _align_benchmark_closes(series: Sequence[dict[str, Any]], bench: Sequence[Any]) -> list[float]:
    """Benchmark closes restricted to the instrument's trade dates."""
    bench_qfq = qfq_series(bench)
    by_date = {row["trade_date"]: row["close"] for row in bench_qfq}
    return [by_date[row["trade_date"]] for row in series if row["trade_date"] in by_date]


# ---------------------------------------------------------------------------
# 主入口：快照 + 信号标签
# ---------------------------------------------------------------------------

def evaluate(
    bars: Sequence[Any],
    *,
    benchmark_bars: Sequence[Any] | None = None,
    params: QuantParams | None = None,
    limit_status: str = "NORMAL",
    active_thesis_stop: float | None = None,
    trade_date: date | None = None,
) -> dict[str, Any]:
    """Compute one ``market_snapshots`` row plus deterministic signal flags.

    ``active_thesis_stop`` must already be expressed on today's raw-price scale
    (i.e. rescaled via :func:`rescale_thesis_prices` when ``adj_factor`` jumped).
    """
    p = params or QuantParams()
    series = qfq_series(bars)
    if len(series) < p.min_bars:
        raise QuantError(
            f"need at least {p.min_bars} bars for deterministic signals, got {len(series)}"
        )
    if trade_date is not None and series[-1]["trade_date"] != trade_date:
        raise QuantError(
            f"latest bar {series[-1]['trade_date']} != requested trade_date {trade_date}"
        )
    w20, w50, w200 = p.ma_windows
    closes = [row["close"] for row in series]
    highs = [row["high"] for row in series]
    lows = [row["low"] for row in series]
    opens = [row["open"] for row in series]
    volumes = [row["volume"] for row in series]

    ma20_series = sma_series(closes, w20)
    ma50_series = sma_series(closes, w50)
    ma200_series = sma_series(closes, w200)
    rsis = rsi_series(closes, p.rsi_period)
    atr_value = atr(highs, lows, closes, p.atr_period)
    vol_z = vol_zscore(volumes, p.vol_window)

    prev_close = closes[-2]
    pct_chg = (closes[-1] / prev_close - 1.0) * 100.0 if prev_close else 0.0

    bench_closes = (
        _align_benchmark_closes(series, benchmark_bars) if benchmark_bars else None
    )
    rs_value = (
        rs_excess_pct(closes, bench_closes, p.rs_window)
        if bench_closes and len(bench_closes) == len(closes)
        else None
    )
    drawdown = drawdown_from_high_pct(closes, p.week_high_lookback)

    flags = _signal_flags(
        series=series, closes=closes, opens=opens,
        ma20_series=ma20_series, ma50_series=ma50_series, rsis=rsis,
        vol_z=vol_z, pct_chg=pct_chg, rs_value=rs_value,
        active_thesis_stop=active_thesis_stop, params=p,
    )

    snapshot = {
        "trade_date": series[-1]["trade_date"].isoformat(),
        "close_raw": series[-1]["close_raw"],
        "adj_factor": series[-1]["adj_factor"],
        "close_qfq": closes[-1],
        "pct_chg": pct_chg,
        "turnover_pct": series[-1]["turnover_pct"],
        "vol_zscore_20d": vol_z,
        "ma20_qfq": ma20_series[-1],
        "ma50_qfq": ma50_series[-1],
        "ma200_qfq": ma200_series[-1],
        "ma_regime": ma_regime(ma20_series[-1], ma50_series[-1], ma200_series[-1],
                               cross_epsilon=p.regime_cross_epsilon),
        "rsi_14": rsis[-1],
        "atr_14": atr_value,
        "rs_vs_bench_20d": rs_value,
        "drawdown_52w_high": drawdown,
        "limit_status": limit_status,
        "signal_flags": flags,
    }
    return {"snapshot": snapshot, "signal_flags": flags}


def _signal_flags(
    *,
    series: list[dict[str, Any]],
    closes: list[float],
    opens: list[float],
    ma20_series: list[float | None],
    ma50_series: list[float | None],
    rsis: list[float | None],
    vol_z: float | None,
    pct_chg: float,
    rs_value: float | None,
    active_thesis_stop: float | None,
    params: QuantParams,
) -> list[str]:
    """SPEC v0.10 §6.2 standard signal labels; output order follows FLAG_ORDER."""
    found: set[str] = set()
    today_raw = series[-1]["close_raw"]

    # THESIS_STOP_BREACH：最高优先级风控信号。止损价必须已按最新 adj_factor
    # 折算回当日不复权尺度（除权防误报由 cli.apply_corporate_actions 前置完成）。
    if active_thesis_stop is not None and today_raw <= active_thesis_stop:
        found.add("THESIS_STOP_BREACH")

    # MA_BULL_CROSS / MA_BEAR_CROSS：MA20 上穿/下穿 MA50 且近 5 日 MA50 斜率同向。
    ma20_now, ma50_now = ma20_series[-1], ma50_series[-1]
    ma20_prev, ma50_prev = ma20_series[-2], ma50_series[-2]
    ma50_slope_ref = ma50_series[-6] if len(ma50_series) >= 6 else None
    if None not in (ma20_now, ma50_now, ma20_prev, ma50_prev, ma50_slope_ref):
        slope5 = ma50_now - ma50_slope_ref  # type: ignore[operator]
        if ma20_now > ma50_now and ma20_prev <= ma50_prev and slope5 > 0:  # type: ignore[operator]
            found.add("MA_BULL_CROSS")
        if ma20_now < ma50_now and ma20_prev >= ma50_prev and slope5 < 0:  # type: ignore[operator]
            found.add("MA_BEAR_CROSS")

    # VOL_BREAKOUT_UP：涨幅 >= 4%、量能 Z >= 2.0 且收盘创近 20 日新高。
    high_window = closes[-params.new_extreme_window:]
    if (vol_z is not None and pct_chg >= params.vol_breakout_pct
            and vol_z >= params.vol_breakout_z
            and len(high_window) >= params.new_extreme_window
            and closes[-1] >= max(high_window)):
        found.add("VOL_BREAKOUT_UP")

    # HIGH_VOL_STALL：放量滞涨（巨量 + 高位 + 小实体或长上影）。
    if vol_z is not None and vol_z >= params.stall_vol_z and len(closes) >= 60:
        window60 = closes[-60:]
        rank = percentile_of(window60, closes[-1])
        body = closes[-1] - opens[-1]
        body_pct = (body / opens[-1] * 100.0) if opens[-1] else 0.0
        upper_shadow = series[-1]["high"] - max(closes[-1], opens[-1])
        if rank >= params.stall_price_percentile and (
            body_pct < params.stall_body_pct
            or upper_shadow > params.stall_shadow_body_ratio * abs(body)
        ):
            found.add("HIGH_VOL_STALL")

    # RSI_BULL_DIV / RSI_BEAR_DIV：价创新低（新高）而 RSI 未同步的背离。
    if rsis[-1] is not None and len(closes) >= max(params.new_extreme_window,
                                                   params.rsi_div_lookback):
        lookback = closes[-params.rsi_div_lookback:-1]
        base = len(closes) - 1 - len(lookback)
        extreme_window = closes[-params.new_extreme_window:]
        if closes[-1] <= min(extreme_window):
            prior_idx = base + min(range(len(lookback)), key=lambda i: lookback[i])
            prior_rsi = rsis[prior_idx]
            if (prior_rsi is not None and closes[-1] <= closes[prior_idx]
                    and rsis[-1] - prior_rsi >= params.rsi_div_points):  # type: ignore[operator]
                found.add("RSI_BULL_DIV")
        if closes[-1] >= max(extreme_window):
            prior_idx = base + max(range(len(lookback)), key=lambda i: lookback[i])
            prior_rsi = rsis[prior_idx]
            if (prior_rsi is not None and closes[-1] >= closes[prior_idx]
                    and prior_rsi - rsis[-1] >= params.rsi_div_points):  # type: ignore[operator]
                found.add("RSI_BEAR_DIV")

    # RS_LEADER / RS_LAGGARD：显著跑赢/跑输对应市场基准。
    if rs_value is not None:
        if rs_value >= params.rs_threshold_pct:
            found.add("RS_LEADER")
        elif rs_value <= -params.rs_threshold_pct:
            found.add("RS_LAGGARD")

    return [flag for flag in FLAG_ORDER if flag in found]
