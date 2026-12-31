"""Futures candles restated at the spot price users trade.

Yahoo has no spot metals, oil or grains: its candles are futures contracts. Live quotes and
brokers show spot or CFD prices. On 30 Dec 2026 gold futures stood 0.38% (13 dollars) above spot,
so every gold entry, stop and target was that far off, and the final price check then dropped
many ideas because the market looked as if it had already moved.

The gap is measured where both sources describe the same moment: the opening price of the same
hour (or the close of the hour before it). A gap above 3% means two different contracts, natural
gas for example (11%), and nothing is adjusted: the final price check keeps refusing those.
"""

from __future__ import annotations

import logging
import os
import statistics
import threading
import time
from collections import deque
from typing import Any, Mapping

logger = logging.getLogger(__name__)

MAX_GAP = 0.03
_REFRESH_SECONDS = 1800
_RETRY_SECONDS = 300
_KEEP_SECONDS = 10 * 86400
_COLUMNS = ["last_bar_update_time", "open|60", "close[1]|60"]

_LOCK = threading.Lock()
_SAMPLES: dict[str, deque[float]] = {}
_NEXT_TRY: dict[str, float] = {}


def _enabled() -> bool:
    on = {"1", "true", "yes", "on"}
    return all(str(os.getenv(name, "1")).strip().lower() in on
               for name in ("SPOT_BASIS_ENABLED", "TRADINGVIEW_QUOTES_ENABLED"))


def ratio_from_bars(spot: Mapping[str, Any], futures: Mapping[int, tuple[float, float]]) -> float | None:
    """Spot / futures at the same instant. ``futures`` maps an hour's start to its (open, close)."""
    hour = int(spot["time"]) // 3600 * 3600
    pairs = [(spot.get("open"), futures.get(hour, (None, None))[0]),
             (spot.get("previous_close"), futures.get(hour - 3600, (None, None))[1])]
    for spot_price, futures_price in pairs:
        if spot_price and futures_price:
            ratio = float(spot_price) / float(futures_price)
            return ratio if abs(ratio - 1.0) <= MAX_GAP else None
    return None


def _spot_hour(symbol: str) -> dict[str, Any] | None:
    import requests

    from data.get_live_price import _tradingview_ticker
    from services.asset_mapper import quote_scale

    ticker = _tradingview_ticker(symbol)
    if not ticker:
        return None
    response = requests.post("https://scanner.tradingview.com/global/scan",
                             json={"symbols": {"tickers": [ticker]}, "columns": _COLUMNS}, timeout=5)
    response.raise_for_status()
    rows = (response.json() or {}).get("data") or []
    values = list(rows[0].get("d") or []) if rows else []
    if len(values) != 3 or not values[0]:
        return None
    scale = quote_scale(symbol, "tradingview")
    return {"time": values[0], "open": values[1] and float(values[1]) * scale,
            "previous_close": values[2] and float(values[2]) * scale}


def _futures_hours(futures_symbol: str) -> dict[int, tuple[float, float]]:
    from data.connectors.yfinance_adapter import _history

    frame = _history(futures_symbol, "1h", "1y")
    if frame is None or frame.empty:
        return {}
    tail = frame.tail(6)
    return {int(index.timestamp()): (float(o), float(c))
            for index, o, c in zip(tail.index, tail["Open"], tail["Close"])}


def _stored(symbol: str, value: float | None = None) -> float | None:
    """Last known ratio, shared between processes so a restart does not shift the chart."""
    try:
        from core.redis_state import state

        client = state.get_redis_sync()
        if client is None:
            return None
        key = f"spot_basis:{symbol}"
        if value is not None:
            client.set(key, f"{value:.6f}", ex=_KEEP_SECONDS)
            return value
        raw = client.get(key)
        return float(raw) if raw else None
    except Exception as exc:
        logger.debug("[spot_basis] store unavailable: %s", type(exc).__name__)
        return None


def spot_ratio(symbol: str, futures_symbol: str) -> float | None:
    """Current spot / futures ratio, measured at most every half hour; the last known one otherwise."""
    if not _enabled():
        return None
    with _LOCK:
        known = _SAMPLES.get(symbol)
        due = time.monotonic() >= _NEXT_TRY.get(symbol, 0.0)
        if due:
            _NEXT_TRY[symbol] = time.monotonic() + _RETRY_SECONDS
    if due:
        try:
            spot = _spot_hour(symbol)
            ratio = ratio_from_bars(spot, _futures_hours(futures_symbol)) if spot else None
        except Exception as exc:
            logger.info("[spot_basis] %s not measured: %s", symbol, type(exc).__name__)
            ratio = None
        if ratio is not None:
            with _LOCK:
                known = _SAMPLES.setdefault(symbol, deque(maxlen=5))
                known.append(ratio)
                _NEXT_TRY[symbol] = time.monotonic() + _REFRESH_SECONDS
            logger.info("[spot_basis] %s spot/%s=%.5f", symbol, futures_symbol, ratio)
            _stored(symbol, statistics.median(known))
    if known:
        return statistics.median(known)
    stored = _stored(symbol)
    if stored is not None and abs(stored - 1.0) <= MAX_GAP:
        with _LOCK:
            _SAMPLES.setdefault(symbol, deque(maxlen=5)).append(stored)
        return stored
    return None


def to_spot(symbol: str, futures_symbol: str, candles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Candles of ``futures_symbol`` at the spot price of ``symbol``; other markets are returned unchanged."""
    if not candles or not str(futures_symbol).endswith("=F"):
        return candles
    name = str(symbol or "").upper().strip().replace("/", "").replace("_", "")
    if name.endswith("=F"):  # the contract itself was asked for
        return candles
    ratio = spot_ratio(name, futures_symbol)
    if ratio is None:
        return candles
    return [{**row, **{key: float(row[key]) * ratio for key in ("open", "high", "low", "close") if row.get(key)}}
            for row in candles]
