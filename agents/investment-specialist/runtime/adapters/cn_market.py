"""Phase 1: A股（CN）日线行情、复权因子、分板块涨跌停判定与公开信源骨架。

在线行情后端（``baostock`` / ``akshare``）在运行期按需动态导入；离线环境或
未安装后端时 ``fetch_daily_bars`` 抛出带明确指引的 ``RuntimeError``，
``fetch_public_disclosures`` 优雅返回空列表。确定性逻辑（归一化、涨跌停、
交易日历）不依赖任何第三方包。
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Callable, Iterable, Sequence

from .base import DailyBar, MarketAdapter, RawDocument, bars_by_date

_CENT = Decimal("0.01")

# 交易所前缀 → 涨跌幅限制（%）。顺序即匹配优先级：先长前缀后短前缀。
_LIMIT_RULES: tuple[tuple[str, float], ...] = (
    ("920", 30.0),  # 北交所新代码段
    ("689", 20.0),  # 科创板 CDR
    ("688", 20.0),  # 科创板
    ("301", 20.0),  # 创业板注册制
    ("300", 20.0),  # 创业板
    ("8", 30.0),    # 北交所
    ("4", 30.0),    # 北交所（老三板/新三板挂牌迁移段）
)

_SYMBOL_PATTERNS = (
    re.compile(r"^CN:(\d{6})$"),
    re.compile(r"^(\d{6})\.(?:SH|SS|SZ|BJ)$"),
    re.compile(r"^(?:SH|SZ|BJ)(\d{6})$"),
    re.compile(r"^(\d{6})$"),
)


def limit_pct_for(symbol: str, name: str) -> float:
    """按代码前缀与名称联合判定 A 股涨跌幅限制比例（%）。

    创业板/科创板无论是否带 ST 均为 20%；沪深主板 ST/*ST 为 5%；普通主板 10%；
    北交所 30%。
    """
    for prefix, pct in _LIMIT_RULES:
        if symbol.startswith(prefix):
            return pct
    if "ST" in (name or "").upper():
        return 5.0
    return 10.0


class CNMarketAdapter(MarketAdapter):
    market = "CN"

    def __init__(
        self,
        *,
        holidays: Iterable[date] = (),
        bar_fetcher: Callable[[str, int], Sequence[DailyBar]] | None = None,
        disclosure_fetcher: Callable[[Sequence[str], datetime], Sequence[RawDocument]] | None = None,
    ) -> None:
        # 节假日日历可由本地配置注入（离线确定性）；缺省仅按周末判定。
        self._holidays = set(holidays)
        self._bar_fetcher = bar_fetcher
        self._disclosure_fetcher = disclosure_fetcher

    # -- §3.1.1 归一化 ------------------------------------------------------
    def normalize_symbol(self, raw: str) -> str:
        value = (raw or "").strip().upper().replace(" ", "")
        for pattern in _SYMBOL_PATTERNS:
            match = pattern.match(value)
            if match:
                return f"CN:{match.group(1)}"
        raise ValueError(f"cannot normalize CN symbol from {raw!r}")

    # -- §3.1.2 交易日历 ----------------------------------------------------
    def is_trading_day(self, day: date) -> bool:
        return day.weekday() < 5 and day not in self._holidays

    # -- §3.1.3 涨跌停判定 ----------------------------------------------------
    def detect_limit_status(
        self,
        canonical_id: str,
        name: str,
        prev_close_raw: float,
        close_raw: float,
        *,
        is_unrestricted_new_listing: bool = False,
    ) -> str:
        # 新股无涨跌幅限制期间直接 NORMAL。
        if is_unrestricted_new_listing:
            return "NORMAL"
        _, symbol = canonical_id.split(":", 1)
        pct = Decimal(str(limit_pct_for(symbol, name))) / Decimal(100)
        prev = Decimal(str(prev_close_raw))
        limit_up = (prev * (Decimal(1) + pct)).quantize(_CENT, rounding=ROUND_HALF_UP)
        limit_down = (prev * (Decimal(1) - pct)).quantize(_CENT, rounding=ROUND_HALF_UP)
        close = Decimal(str(close_raw)).quantize(_CENT, rounding=ROUND_HALF_UP)
        if close >= limit_up:
            return "LIMIT_UP"
        if close <= limit_down:
            return "LIMIT_DOWN"
        return "NORMAL"

    # -- §3.1.4 日线与复权 ----------------------------------------------------
    def fetch_daily_bars(
        self, canonical_id: str, lookback_days: int = 260, *, as_index: bool = False
    ) -> list[DailyBar]:
        if self._bar_fetcher is not None:
            return bars_by_date(self._bar_fetcher(canonical_id, lookback_days))
        return bars_by_date(self._fetch_online(canonical_id, lookback_days, as_index=as_index))

    def _fetch_online(
        self, canonical_id: str, lookback_days: int, *, as_index: bool = False
    ) -> list[DailyBar]:
        """Try akshare, then baostock; both are imported lazily at runtime.

        指数（基准）走独立的 akshare 指数接口 + baostock 指数代码映射：指数代码
        与个股代码存在重叠（000905 = 中证500指数 / 厦门港务），不能仅凭首位数字
        判定交易所。
        """
        _, symbol = canonical_id.split(":", 1)
        end = date.today()
        start = end - timedelta(days=int(lookback_days * 1.6) + 30)
        if as_index:
            try:
                import akshare  # type: ignore

                frame = akshare.stock_zh_index_daily(symbol=_akshare_index_symbol(symbol))
                return _bars_from_akshare_index(frame, start)
            except Exception:
                pass
            try:
                import baostock  # type: ignore

                return _bars_from_baostock(baostock, symbol, start, end, as_index=True)
            except ImportError:
                pass
            raise RuntimeError(
                f"no CN index backend available for {canonical_id}: install the "
                "'invest' extra (akshare or baostock)"
            )
        try:
            import akshare  # type: ignore

            frame = akshare.stock_zh_a_hist(
                symbol=symbol, period="daily",
                start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"),
                adjust="hfq",
            )
            raw_frame = akshare.stock_zh_a_hist(
                symbol=symbol, period="daily",
                start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"),
                adjust="",
            )
            return _bars_from_akshare(raw_frame, frame)
        except ImportError:
            pass
        try:
            import baostock  # type: ignore

            return _bars_from_baostock(baostock, symbol, start, end)
        except ImportError:
            pass
        raise RuntimeError(
            "no CN market data backend available: install the 'invest' extra "
            "(akshare or baostock), or inject bar_fetcher for offline use"
        )

    # -- §3.1.5 公开信源 ------------------------------------------------------
    def fetch_public_disclosures(
        self, canonical_ids: Sequence[str], since_utc: datetime
    ) -> list[RawDocument]:
        """巨潮资讯网（CNINFO）公告元数据 + 公开行业/个股 RSS。

        网络后端未安装或未配置订阅源时优雅返回空列表（离线安全）。
        """
        if self._disclosure_fetcher is not None:
            return list(self._disclosure_fetcher(canonical_ids, since_utc))
        try:
            import feedparser  # type: ignore  # noqa: F401
            import httpx  # type: ignore  # noqa: F401
        except ImportError:
            return []
        return []  # 订阅源 URL 由 var/investment-specialist/feeds.yaml 在 CLI 层注入


def _to_float(value: object) -> float | None:
    try:
        if value is None or value == "" or value != value:  # NaN check
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _bars_from_akshare(raw_frame, hfq_frame) -> list[DailyBar]:
    """Build DailyBars from akshare 不复权 + 后复权 frames (adj_factor 比值)。"""
    bars: list[DailyBar] = []
    hfq_by_date = {str(row["日期"]): row for _, row in hfq_frame.iterrows()}
    for _, row in raw_frame.iterrows():
        day = str(row["日期"])
        close_raw = float(row["收盘"])
        hfq_row = hfq_by_date.get(day)
        adj_factor = 1.0
        if hfq_row is not None and close_raw:
            adj_factor = float(hfq_row["收盘"]) / close_raw
        bars.append(DailyBar(
            trade_date=date.fromisoformat(day),
            open_raw=float(row["开盘"]), high_raw=float(row["最高"]),
            low_raw=float(row["最低"]), close_raw=close_raw,
            volume=float(row["成交量"]), amount=_to_float(row.get("成交额")),
            turnover_pct=_to_float(row.get("换手率")),
            adj_factor=adj_factor,
        ))
    return bars


# 深市指数为 399/395 段，其余（000xxx 上证/中证、930xxx、H30xxx）挂在 sh。
_SZE_INDEX_PREFIXES = ("399", "395")


def _akshare_index_symbol(symbol: str) -> str:
    """akshare ``stock_zh_index_daily`` uses ``sh000300`` / ``sz399001``."""
    market = "sz" if symbol.startswith(_SZE_INDEX_PREFIXES) else "sh"
    return f"{market}{symbol}"


def _baostock_index_code(symbol: str) -> str:
    """baostock 指数代码：深市 399/395 段为 ``sz.``，其余中证/上证指数为 ``sh.``。"""
    market = "sz" if symbol.startswith(_SZE_INDEX_PREFIXES) else "sh"
    return f"{market}.{symbol}"


def _bars_from_akshare_index(frame, start: date) -> list[DailyBar]:
    """指数无复权概念，``adj_factor`` 恒为 1；frame 为 date/open/high/low/close/volume。"""
    bars: list[DailyBar] = []
    for _, row in frame.iterrows():
        day = date.fromisoformat(str(row["date"])[:10])
        if day < start:
            continue
        close_raw = float(row["close"])
        bars.append(DailyBar(
            trade_date=day,
            open_raw=float(row["open"]), high_raw=float(row["high"]),
            low_raw=float(row["low"]), close_raw=close_raw,
            volume=float(row.get("volume") or 0),
            amount=None, turnover_pct=None, adj_factor=1.0,
        ))
    return bars


def _bars_from_baostock(
    baostock, symbol: str, start: date, end: date, *, as_index: bool = False
) -> list[DailyBar]:
    if as_index:
        code = _baostock_index_code(symbol)
    else:
        code = ("sh." if symbol.startswith(("6", "9", "5")) else "sz.") + symbol
    baostock.login()
    try:
        result = baostock.query_history_k_data_plus(
            code,
            "date,open,high,low,close,volume,amount,turn,pctChg",
            start_date=start.isoformat(), end_date=end.isoformat(),
            frequency="d", adjustflag="3",
        )
        factor_result = baostock.query_history_k_data_plus(
            code, "date,close", start_date=start.isoformat(),
            end_date=end.isoformat(), frequency="d", adjustflag="1",
        )
        hfq_close = {row[0]: float(row[1]) for row in factor_result.data if row[1]}
        bars = [
            DailyBar(
                trade_date=date.fromisoformat(row[0]),
                open_raw=float(row[1]), high_raw=float(row[2]), low_raw=float(row[3]),
                close_raw=float(row[4]), volume=float(row[5] or 0),
                amount=_to_float(row[6]),
                turnover_pct=_to_float(row[7]),
                adj_factor=(hfq_close.get(row[0], float(row[4])) / float(row[4]))
                if float(row[4]) else 1.0,
            )
            for row in result.data
            if row[4]
        ]
        return bars
    finally:
        baostock.logout()
