from __future__ import annotations

from typing import List, Dict, Any
from data import provider_diagnostics
import os
import logging
import asyncio
from datetime import datetime, timedelta

try:
    import httpx
except Exception:
    httpx = None

from utils.async_runner import run_sync
from utils import httpx_client

logger = logging.getLogger(__name__)


def _resolved_api_key() -> str:
    """Massive (formerly Polygon.io) credential consolidation.

    One resolved secret: ``MASSIVE_API_KEY`` wins, ``POLYGON_API_KEY`` is the
    backward-compatible alias.  Never require both variables.
    """
    return (os.getenv("MASSIVE_API_KEY") or "").strip() or (os.getenv("POLYGON_API_KEY") or "").strip()


def _resolved_base_url() -> str:
    return (os.getenv("MASSIVE_API_BASE_URL") or "").strip() or "https://api.polygon.io"


def _enabled() -> bool:
    raw = os.getenv("MASSIVE_MARKET_DATA_ENABLED")
    if raw is None:
        return True  # polygon behaviour unchanged unless explicitly disabled
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


# Polygon names indices, currencies and crypto with prefixes; the platform
# passes canonical symbols (NAS100, GBPUSD, BTCUSDT), which Polygon would look
# up as stock tickers and answer with no results.
_POLYGON_INDEX = {
    "NAS100": "I:NDX", "US100": "I:NDX", "USTEC": "I:NDX", "NDX": "I:NDX",
    "US500": "I:SPX", "SPX500": "I:SPX", "SPX": "I:SPX", "US30": "I:DJI", "DJI": "I:DJI",
    "GER40": "I:DAX", "DE40": "I:DAX", "UK100": "I:UKX", "JP225": "I:NI225", "VIX": "I:VIX",
}
_FIAT = {"USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD", "SEK", "NOK", "DKK", "SGD", "HKD",
         "ZAR", "MXN", "TRY", "PLN", "CNH"}


def polygon_ticker(symbol: str) -> str:
    raw = str(symbol or "").upper().strip()
    if ":" in raw:
        return raw
    compact = raw.replace("/", "").replace("-", "").replace("_", "")
    if compact in _POLYGON_INDEX:
        return _POLYGON_INDEX[compact]
    if len(compact) == 6 and compact[:3] in _FIAT and compact[3:] in _FIAT:
        return f"C:{compact}"
    for quote in ("USDT", "USDC", "USD"):
        if compact.endswith(quote) and len(compact) > len(quote) and compact[:-len(quote)] not in _FIAT:
            if compact.startswith(("XAU", "XAG", "XPT", "XPD")):
                return f"C:{compact[:3]}USD"
            return f"X:{compact[:-len(quote)]}USD"
    return compact


# US stocks trade 6.5 hours (390 minutes) a day, 5 days a week. 15 Dec 2026: the window
# was a flat 30 days for intraday and 200 days for daily bars, which holds only ~84
# 4h bars and ~138 daily bars for a stock, below the 200 bars discovered strategies
# need (strategies/discovered.MIN_BARS). The window now covers the requested bars.
_SESSION_MINUTES = 390
_MAX_LOOKBACK_DAYS = 730


def lookback_days(multiplier: int, timespan: str, limit: int) -> int:
    """Calendar days needed for ``limit`` bars of a stock (the slowest session)."""
    bars = max(1, int(limit))
    if timespan == "day":
        trading_days = bars * max(1, int(multiplier))
    else:
        bar_minutes = max(1, int(multiplier)) * (60 if timespan == "hour" else 1)
        per_day = max(1, _SESSION_MINUTES // bar_minutes)
        trading_days = -(-bars // per_day)
    calendar_days = -(-trading_days * 7 // 5) + 10  # weekends plus holidays
    return int(min(_MAX_LOOKBACK_DAYS, max(7, calendar_days)))


async def _async_get_candles(symbol: str, timeframe: str, limit: int = 200) -> List[Dict[str, Any]]:
    api_key = _resolved_api_key()
    if not api_key or not _enabled():
        logger.debug("polygon_adapter: massive/polygon disabled or key not set")
        provider_diagnostics.note("polygon", "api_key_missing_or_disabled")
        return []
    if httpx is None:
        provider_diagnostics.note("polygon", "httpx_unavailable")
        return []
    symbol = polygon_ticker(symbol)

    # Map timeframe
    tf_map = {
        "1m": ("1", "minute"),
        "3m": ("3", "minute"),
        "5m": ("5", "minute"),
        "15m": ("15", "minute"),
        "30m": ("30", "minute"),
        "1h": ("1", "hour"),
        "4h": ("4", "hour"),
        "1d": ("1", "day"),
    }
    interval = tf_map.get(str(timeframe or "").strip().lower())
    if interval is None:
        provider_diagnostics.note("polygon", f"unsupported_timeframe:{timeframe}")
        return []
    multiplier, timespan = interval
    requested_limit = max(1, min(5000, int(limit)))

    # Prefix symbol for asset type heuristic
    if ":" not in symbol and symbol.isupper():
        # keep as-is; callers may pass prefixed symbol
        pass

    end_date = datetime.now()
    start_date = end_date - timedelta(days=lookback_days(int(multiplier), timespan, requested_limit))
    url = f"{_resolved_base_url()}/v2/aggs/ticker/{symbol}/range/{multiplier}/{timespan}/{start_date.strftime('%Y-%m-%d')}/{end_date.strftime('%Y-%m-%d')}"
    # The API limit counts base aggregates, not output candles. Request newest
    # bars first so a bounded response does not select the start of the month.
    base_multiplier = int(multiplier) * (60 if timespan == "hour" else 1)
    params = {"adjusted": "true", "sort": "desc", "limit": min(50000, requested_limit * base_multiplier), "apiKey": api_key}
    request_timeout = 2.5

    async def _do():
        # Resolve client inside _do() so test patches to get_client are respected at call time
        _client = httpx_client.get_client("polygon")
        if _client is None:
            logger.debug("polygon_adapter: httpx client unavailable")
            return []
        resp = await _client.get(url, params=params, timeout=request_timeout)
        if resp.status_code != 200:
            provider_diagnostics.note("polygon", f"http_{resp.status_code}")
            return []
        data = resp.json()
        results = data.get("results", [])
        if not results:
            provider_diagnostics.note("polygon", f"empty_response:{data.get('status') or 'no_results'}")
            return []
        candles = []
        for bar in results:
            try:
                candles.append(
                    {
                        "timestamp": int(bar["t"]),
                        "open": float(bar["o"]),
                        "high": float(bar["h"]),
                        "low": float(bar["l"]),
                        "close": float(bar["c"]),
                        "volume": float(bar.get("v", 0)),
                    }
                )
            except Exception:
                continue
        return sorted(candles, key=lambda candle: candle["timestamp"])[-requested_limit:]

    try:
        return await asyncio.wait_for(
            httpx_client.retry_async(_do, retries=2, backoff=1.0),
            timeout=request_timeout,
        )
    except Exception as e:
        logger.debug("polygon_adapter error: %s", e)
        return []


def get_candles(symbol: str, timeframe: str, limit: int = 200) -> List[Dict[str, Any]]:
    return run_sync(_async_get_candles(symbol, timeframe, limit=limit))
