from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List

from utils.async_runner import run_sync
from utils import httpx_client
from data.connectors.sdk_adapters import COINBASE_USDT_RATE_PRODUCT, coinbase_product, crypto_pair

logger = logging.getLogger(__name__)


def _normalize_product(symbol: str) -> str:
    pair = crypto_pair(symbol)
    return pair.replace("/", "-") if pair else ""


def _convert_usd_to_usdt(usd_bars: List[Dict[str, Any]], rate_bars: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Divide USD-book OHLC by the USDT-USD close of the same bar.

    A bar with no USDT-USD bar uses the newest earlier rate; bars older than the
    first rate are dropped rather than converted with a guessed rate.
    """
    rates = sorted((int(b["timestamp"]), float(b["close"])) for b in rate_bars if float(b.get("close") or 0) > 0)
    if not rates:
        return []
    out: List[Dict[str, Any]] = []
    index = 0
    current = None
    for bar in sorted(usd_bars, key=lambda b: int(b["timestamp"])):
        ts = int(bar["timestamp"])
        while index < len(rates) and rates[index][0] <= ts:
            current = rates[index][1]
            index += 1
        if current is None:
            continue
        out.append({
            "timestamp": ts,
            "open": float(bar["open"]) / current,
            "high": float(bar["high"]) / current,
            "low": float(bar["low"]) / current,
            "close": float(bar["close"]) / current,
            "volume": float(bar.get("volume") or 0.0),
        })
    return out


def _granularity_seconds(timeframe: str) -> int:
    return {
        "1m": 60,
        "5m": 300,
        "15m": 900,
        "1h": 3600,
        "1d": 86400,
    }.get((timeframe or "").strip().lower(), 0)


_FOUR_HOURS_MS = 4 * 3600 * 1000


def _aggregate_4h(hourly: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Coinbase has no 4h granularity (60/300/900/3600/21600/86400 s). Build UTC-aligned
    4h bars from 1h bars; only buckets with all four hours are kept, except the newest
    (still forming, as on every venue). Production 11 Nov 2026: 4h always came back empty
    from Coinbase, wasting one of the two crypto provider attempts."""
    buckets: Dict[int, List[Dict[str, Any]]] = {}
    for bar in hourly:
        ts = int(bar["timestamp"])
        buckets.setdefault(ts - ts % _FOUR_HOURS_MS, []).append(bar)
    keys = sorted(buckets)
    out: List[Dict[str, Any]] = []
    for index, key in enumerate(keys):
        bars = sorted(buckets[key], key=lambda b: int(b["timestamp"]))
        if len(bars) < 4 and index != len(keys) - 1:
            continue
        out.append({
            "timestamp": key,
            "open": bars[0]["open"],
            "high": max(b["high"] for b in bars),
            "low": min(b["low"] for b in bars),
            "close": bars[-1]["close"],
            "volume": sum(float(b.get("volume") or 0.0) for b in bars),
        })
    return out


async def _async_get_candles(symbol: str, timeframe: str, limit: int = 200, timeout: int = 10) -> List[Dict[str, Any]]:
    if (timeframe or "").strip().lower() == "4h":
        hourly = await _async_get_candles(symbol, "1h", limit=300, timeout=timeout)
        return _aggregate_4h(hourly)[-int(limit or 200):]
    resolved = coinbase_product(symbol)
    if resolved is None:
        return []
    product, convert = resolved
    if convert:
        usd_bars, rate_bars = await asyncio.gather(
            _async_get_product_candles(product, timeframe, limit, timeout),
            _async_get_product_candles(COINBASE_USDT_RATE_PRODUCT, timeframe, limit, timeout),
        )
        return _convert_usd_to_usdt(usd_bars, rate_bars)
    return await _async_get_product_candles(product, timeframe, limit, timeout)


async def _async_get_product_candles(product: str, timeframe: str, limit: int, timeout: float) -> List[Dict[str, Any]]:
    client = httpx_client.get_client("coinbase")
    if client is None:
        return []

    request_timeout = min(2.5, max(0.1, float(timeout)))
    params = {"granularity": _granularity_seconds(timeframe)}
    if not product or not params["granularity"]:
        return []

    async def _do():
        resp = await client.get(
            f"https://api.exchange.coinbase.com/products/{product}/candles",
            params=params,
            timeout=request_timeout,
        )
        if resp.status_code != 200:
            logger.debug("coinbase_adapter HTTP %s %s", resp.status_code, getattr(resp, "text", "")[:200])
            return []
        rows = resp.json() or []
        if not isinstance(rows, list):
            return []
        out: List[Dict[str, Any]] = []
        for row in rows[: int(limit or 200)]:
            try:
                # [time_seconds, low, high, open, close, volume]
                out.append(
                    {
                        "timestamp": int(row[0]) * 1000,
                        "open": float(row[3]),
                        "high": float(row[2]),
                        "low": float(row[1]),
                        "close": float(row[4]),
                        "volume": float(row[5] or 0.0),
                    }
                )
            except Exception:
                continue
        out.sort(key=lambda c: int(c.get("timestamp") or 0))
        return out

    try:
        return await asyncio.wait_for(httpx_client.retry_async(_do, retries=2, backoff=0.5), timeout=request_timeout)
    except Exception as exc:
        logger.debug("coinbase_adapter error: %s", exc)
        return []


def get_candles(symbol: str, timeframe: str, limit: int = 200, timeout: int = 10) -> List[Dict[str, Any]]:
    return run_sync(_async_get_candles(symbol, timeframe, limit=limit, timeout=timeout))
