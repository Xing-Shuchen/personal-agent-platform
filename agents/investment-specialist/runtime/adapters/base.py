"""MarketAdapter protocol and shared data classes.

Every internal table, log line, and artifact uses ``<MARKET>:<SYMBOL>``
canonical ids (``CN:600519``, ``US:NVDA``, ``HK:00700``); bare numeric symbols
are never accepted at module boundaries.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date, datetime
from typing import Sequence


@dataclass(frozen=True)
class DailyBar:
    """One trading day of raw (unadjusted) OHLCV plus the cumulative
    adjustment factor. Forward-adjusted (qfq) prices are derived by
    ``quant_engine.qfq_series`` against the latest bar's factor, so the stored
    raw values never lie about what actually traded."""

    trade_date: date
    open_raw: float
    high_raw: float
    low_raw: float
    close_raw: float
    volume: float
    amount: float | None = None
    turnover_pct: float | None = None
    adj_factor: float = 1.0

    def qfq(self, latest_adj_factor: float) -> dict[str, float]:
        """Forward-adjusted OHLC normalized to the latest trading day's scale."""
        if latest_adj_factor <= 0:
            raise ValueError("latest_adj_factor must be positive")
        ratio = self.adj_factor / latest_adj_factor
        return {
            "open": self.open_raw * ratio,
            "high": self.high_raw * ratio,
            "low": self.low_raw * ratio,
            "close": self.close_raw * ratio,
        }


@dataclass(frozen=True)
class RawDocument:
    """One public disclosure / feed entry before SHA-256 dedupe and ingest."""

    source_channel: str  # 'pdf_inbox' | 'cninfo' | 'rss_feed' | 'sec_edgar'
    title: str
    published_at: str  # ISO-8601
    canonical_id: str | None = None
    source_url: str | None = None
    institution: str | None = None
    authors: tuple[str, ...] = ()
    payload: str = ""  # text used for hashing/archiving when the source is remote
    priority: str | None = None  # optional 'high' marker from keyword filters


class MarketAdapter(ABC):
    """Deterministic per-market interface (SPEC v0.10 §3.1)."""

    market: str = ""

    @abstractmethod
    def normalize_symbol(self, raw: str) -> str:
        """Normalize ``600519.SH`` / ``sh600519`` style input to ``CN:600519``."""

    @abstractmethod
    def is_trading_day(self, day: date) -> bool:
        """Market-calendar check; holidays skip close-scan jobs."""

    @abstractmethod
    def detect_limit_status(
        self,
        canonical_id: str,
        name: str,
        prev_close_raw: float,
        close_raw: float,
        *,
        is_unrestricted_new_listing: bool = False,
    ) -> str:
        """Return ``'LIMIT_UP' | 'LIMIT_DOWN' | 'NORMAL'``."""

    @abstractmethod
    def fetch_daily_bars(
        self, canonical_id: str, lookback_days: int = 260, *, as_index: bool = False
    ) -> list[DailyBar]:
        """Fetch daily bars carrying raw prices and cumulative adj factors.

        ``as_index`` marks benchmark/index instruments: their numeric code can
        collide with a listed stock (e.g. ``000905`` is both 中证500指数 and
        厦门港务), so the exchange mapping must not be inferred from the digits
        alone.
        """

    @abstractmethod
    def fetch_public_disclosures(
        self, canonical_ids: Sequence[str], since_utc: datetime
    ) -> list[RawDocument]:
        """Fetch exchange/disclosure metadata for the given instruments."""


def bars_by_date(bars: Sequence[DailyBar]) -> list[DailyBar]:
    """Deterministic ascending-by-date ordering with duplicate dates rejected."""
    ordered = sorted(bars, key=lambda bar: bar.trade_date)
    for earlier, later in zip(ordered, ordered[1:]):
        if earlier.trade_date == later.trade_date:
            raise ValueError(f"duplicate bar date: {earlier.trade_date}")
    return ordered
