"""Phase 2: 美股（US）行情与 SEC EDGAR Atom/RSS 接口骨架。

行情后端 ``yfinance``（Apache-2.0）在运行期按需动态导入；SEC EDGAR 全文检索
Atom 订阅同样按需导入 ``feedparser`` / ``httpx``。离线环境下 ``fetch_daily_bars``
抛出带指引的 ``RuntimeError``，``fetch_public_disclosures`` 优雅返回空列表。
美股无涨跌幅限制，``detect_limit_status`` 恒返回 ``NORMAL``。
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Callable, Iterable, Sequence

from .base import DailyBar, MarketAdapter, RawDocument, bars_by_date

_SYMBOL_RE = re.compile(r"^[A-Z][A-Z.\-]{0,5}$")
_EDGAR_FORMS = ("10-K", "10-Q", "8-K")


class USMarketAdapter(MarketAdapter):
    market = "US"

    def __init__(
        self,
        *,
        holidays: Iterable[date] = (),
        bar_fetcher: Callable[[str, int], Sequence[DailyBar]] | None = None,
        disclosure_fetcher: Callable[[Sequence[str], datetime], Sequence[RawDocument]] | None = None,
        edgar_forms: Sequence[str] = _EDGAR_FORMS,
    ) -> None:
        self._holidays = set(holidays)
        self._bar_fetcher = bar_fetcher
        self._disclosure_fetcher = disclosure_fetcher
        self._edgar_forms = tuple(edgar_forms)

    def normalize_symbol(self, raw: str) -> str:
        value = (raw or "").strip().upper().replace(" ", "")
        if value.startswith("US:"):
            value = value[3:]
        if not _SYMBOL_RE.match(value):
            raise ValueError(f"cannot normalize US symbol from {raw!r}")
        return f"US:{value}"

    def is_trading_day(self, day: date) -> bool:
        # NYSE 周末与联邦假日休市；假日日历可由本地配置注入。
        return day.weekday() < 5 and day not in self._holidays

    def detect_limit_status(
        self,
        canonical_id: str,
        name: str,
        prev_close_raw: float,
        close_raw: float,
        *,
        is_unrestricted_new_listing: bool = False,
    ) -> str:
        # 美股无涨跌停板（个股熔断在交易所层面临时暂停，不产生收盘 LIMIT 状态）。
        return "NORMAL"

    def fetch_daily_bars(
        self, canonical_id: str, lookback_days: int = 260, *, as_index: bool = False
    ) -> list[DailyBar]:
        # 美股代码本身不区分个股与指数（SPY 为 ETF），as_index 仅作基准标注透传。
        if self._bar_fetcher is not None:
            return bars_by_date(self._bar_fetcher(canonical_id, lookback_days))
        return bars_by_date(self._fetch_online(canonical_id, lookback_days))

    def _fetch_online(self, canonical_id: str, lookback_days: int) -> list[DailyBar]:
        try:
            import yfinance  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "no US market data backend available: install the 'invest' extra "
                "(yfinance), or inject bar_fetcher for offline use"
            ) from exc
        _, symbol = canonical_id.split(":", 1)
        end = date.today()
        start = end - timedelta(days=int(lookback_days * 1.6) + 30)
        frame = yfinance.Ticker(symbol).history(start=start.isoformat(), end=end.isoformat())
        bars: list[DailyBar] = []
        for index, row in frame.iterrows():
            close_raw = float(row["Close"])
            adj_close = float(row.get("Adj Close", close_raw) or close_raw)
            bars.append(DailyBar(
                trade_date=index.date(),
                open_raw=float(row["Open"]), high_raw=float(row["High"]),
                low_raw=float(row["Low"]), close_raw=close_raw,
                volume=float(row["Volume"]),
                adj_factor=(adj_close / close_raw) if close_raw else 1.0,
            ))
        return bars

    def fetch_public_disclosures(
        self, canonical_ids: Sequence[str], since_utc: datetime
    ) -> list[RawDocument]:
        """SEC EDGAR Atom（10-K / 10-Q / 8-K 过滤）+ 配置的公开财经订阅源。

        网络后端未安装时优雅返回空列表（离线安全）；具体 CIK 解析与订阅源
        过滤规则由 var/investment-specialist/feeds.yaml 在 CLI 层注入。
        """
        if self._disclosure_fetcher is not None:
            return list(self._disclosure_fetcher(canonical_ids, since_utc))
        try:
            import feedparser  # type: ignore  # noqa: F401
            import httpx  # type: ignore  # noqa: F401
        except ImportError:
            return []
        return []

    def edgar_atom_url(self, cik: str, form: str = "8-K") -> str:
        """EDGAR 公司 filings Atom 订阅 URL（Phase 2 骨架，供 CLI/测试拼装）。"""
        if form not in self._edgar_forms:
            raise ValueError(f"unsupported EDGAR form {form!r}; expected one of {self._edgar_forms}")
        return (
            "https://www.sec.gov/cgi-bin/browse-edgar"
            f"?action=getcompany&CIK={cik}&type={form}&dateb=&owner=include"
            "&count=40&output=atom"
        )
