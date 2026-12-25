"""Binance public spot market-data host.

``data-api.binance.vision`` is Binance's documented host for public market data
only (klines, tickers, depth, exchangeInfo).  Measured 14 Dec 2026 from a cloud
region: ``api.binance.com`` answered 451 (restricted location) while
``data-api.binance.vision`` answered 200.  Trading and account endpoints are
never served from it, so this constant must only be used for public reads.
"""

from __future__ import annotations

import os

BINANCE_SPOT_DATA_URL = (
    os.getenv("BINANCE_MARKET_DATA_BASE_URL") or "https://data-api.binance.vision"
).strip().rstrip("/")

__all__ = ["BINANCE_SPOT_DATA_URL"]
