"""Market adapters: CN (Phase 1), US (Phase 2), HK reserved (Phase 3)."""

from __future__ import annotations

from .base import DailyBar, MarketAdapter, RawDocument, bars_by_date
from .cn_market import CNMarketAdapter, limit_pct_for
from .us_market import USMarketAdapter

ADAPTERS = {"CN": CNMarketAdapter, "US": USMarketAdapter}


def get_adapter(market: str, **kwargs) -> MarketAdapter:
    """Return the adapter instance for a market code ('CN' | 'US'; HK reserved)."""
    key = (market or "").upper()
    if key == "HK":
        raise NotImplementedError("HK market adapter is reserved for Phase 3")
    if key not in ADAPTERS:
        raise ValueError(f"unknown market {market!r}; expected CN or US")
    return ADAPTERS[key](**kwargs)


__all__ = [
    "DailyBar", "MarketAdapter", "RawDocument", "bars_by_date",
    "CNMarketAdapter", "USMarketAdapter", "limit_pct_for", "get_adapter", "ADAPTERS",
]
