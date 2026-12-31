"""
Live Price Fetcher with Circuit Breaker - Task 5 Fix

This module:
- Implements strict asset routing: Crypto (USDT/*) → Binance/Bybit, Stocks → Yahoo
- Uses Circuit Breaker pattern for each provider
- Provides automatic failover on rate limits/geo-blocks
- Prevents "Ghost Price" from wrong provider
"""

from utils.binance_endpoints import BINANCE_SPOT_DATA_URL
import os
import logging
import asyncio
import time
from typing import Optional, Dict, Any, List
from dataclasses import dataclass, replace
from collections import deque
from datetime import datetime, timezone

from core.market_catalog import get_market
from data.provider_types import (
    BreakerState,
    FinalQuotePolicy,
    LivePriceFailure,
    LivePriceQuote,
    ProviderHealthState,
    QuoteKind,
)

logger = logging.getLogger(__name__)


# ============================================================================
# Circuit Breaker Configuration
# ============================================================================


@dataclass
class PriceCircuitConfig:
    """Configuration for price circuit breaker."""

    failure_threshold: int = 3  # Open after 3 failures
    window_seconds: float = 60.0  # Track failures in 60s window
    open_seconds: float = 30.0  # Stay open for 30s


class PriceCircuitBreaker:
    """Circuit breaker for price providers."""

    def __init__(self, config: Optional[PriceCircuitConfig] = None):
        self.config = config or PriceCircuitConfig()
        self._failures: deque[float] = deque()
        self._open_until: float = 0.0

    def _now(self) -> float:
        return time.time()

    def _prune(self, now_ts: float) -> None:
        window_start = now_ts - self.config.window_seconds
        while self._failures and self._failures[0] < window_start:
            self._failures.popleft()

    def allow(self) -> bool:
        now_ts = self._now()
        if now_ts < self._open_until:
            return False
        self._prune(now_ts)
        return True

    def record_success(self) -> None:
        self._failures.clear()
        self._open_until = 0.0

    def record_failure(self) -> bool:
        now_ts = self._now()
        self._failures.append(now_ts)
        self._prune(now_ts)

        if len(self._failures) >= self.config.failure_threshold:
            self._open_until = now_ts + self.config.open_seconds
            return True
        return False


# Provider circuit breakers
_price_breakers: Dict[str, PriceCircuitBreaker] = {}


def _get_breaker(provider: str) -> PriceCircuitBreaker:
    """Get or create circuit breaker for provider."""
    if provider not in _price_breakers:
        _price_breakers[provider] = PriceCircuitBreaker()
    return _price_breakers[provider]


# ============================================================================
# Asset Routing Logic
# ============================================================================


def _is_crypto(asset: str) -> bool:
    """Check if asset is crypto (USDT, USDC, BUSD, etc.)."""
    a = (asset or "").upper().strip()
    return a.endswith("USDT") or a.endswith("USDC") or a.endswith("BUSD") or a.endswith("BTC") or a.endswith("ETH")


def _provider_is_configured(provider: str) -> bool:
    provider = str(provider or "").lower()
    if provider == "metaapi":
        owner_present = bool(
            (os.getenv("TELEGRAM_OWNER_ID") or "").strip()
            or (os.getenv("OWNER_TELEGRAM_ID") or "").strip()
            or (os.getenv("OWNER_IDS") or "").strip()
        )
        return bool(
            (os.getenv("META_API_TOKEN") or os.getenv("METAAPI_TOKEN") or "").strip()
            and (
                os.getenv("META_API_MARKET_DATA_ACCOUNT_ID")
                or os.getenv("META_API_ACCOUNT_ID")
                or os.getenv("METAAPI_ACCOUNT_ID")
                or owner_present
            )
        )
    if provider == "oanda":
        return bool(
            (os.getenv("OANDA_API_KEY") or os.getenv("OANDA_TOKEN") or "").strip()
            and (os.getenv("OANDA_ACCOUNT_ID") or "").strip()
        )
    if provider == "twelvedata":
        return bool((os.getenv("TWELVEDATA_API_KEY") or os.getenv("TWELVE_DATA_API_KEY") or "").strip())
    if provider == "polygon":
        return bool((os.getenv("POLYGON_API_KEY") or "").strip())
    if provider == "fcs":
        return bool((os.getenv("FCS_API_KEY") or os.getenv("FCS_API_SECRET") or "").strip())
    if provider == "fmp":
        return bool((os.getenv("FMP_API_KEY") or "").strip())
    if provider == "tradingview":
        return str(os.getenv("TRADINGVIEW_QUOTES_ENABLED", "1")).strip().lower() in {"1", "true", "yes", "on"}
    return True


def _get_providers_for_asset(asset: str) -> List[str]:
    """Return a fast, asset-correct live quote route.

    Configured broker/keyed providers are tried before public endpoints. Missing
    credentials are removed from the route so they do not consume the overall
    quote deadline. Metals and FX can use a trusted MetaApi broker quote.
    """
    try:
        from services.asset_mapper import classify_asset

        cls = str(classify_asset(asset)).lower()
    except Exception:
        cls = "crypto" if _is_crypto(asset) else "stock"
    if cls == "crypto":
        # Deep USDT books first (14 Dec 2026: OKX spreads 0.02-2.8 bp on the
        # majors).  Coinbase answers USDT requests from its USD book converted
        # at USDT-USD, so it stays a sound fallback rather than the lead.
        providers = ["okx", "binance", "bybit", "coinbase", "cryptocompare", "yahoo"]
    elif cls in {"forex", "commodity"}:
        providers = ["metaapi", "oanda", "fmp", "twelvedata", "fcs", "tradingview", "yahoo"]
    elif cls == "index":
        # 26 Nov 2026: OANDA (free practice API) quotes index CFDs in real time.
        providers = ["metaapi", "oanda", "fmp", "twelvedata", "polygon", "tradingview", "yahoo"]
    else:
        providers = ["fmp", "twelvedata", "polygon", "yahoo"]
    return [provider for provider in providers if _provider_is_configured(provider)]


# ============================================================================
# Price Fetching Functions
# ============================================================================


async def _fetch_binance_price(symbol: str) -> Optional[float]:
    """Fetch price from Binance public API."""
    import requests

    breaker = _get_breaker("binance")
    if not breaker.allow():
        return None

    try:
        sym = symbol.upper().replace("/", "").replace("-", "")
        if not sym.endswith("USDT") and not sym.endswith("USDC"):
            sym += "USDT"

        url = f"{BINANCE_SPOT_DATA_URL}/api/v3/ticker/price?symbol={sym}"
        resp = await asyncio.to_thread(requests.get, url, timeout=5)

        if resp.ok:
            data = resp.json()
            price = data.get("price")
            if price:
                breaker.record_success()
                return float(price)

        breaker.record_failure()
        return None

    except Exception as e:
        breaker.record_failure()
        logger.debug(f"[price] Binance error for {symbol}: {e}")
        return None


async def _fetch_bybit_price(symbol: str) -> Optional[float]:
    """Fetch price from Bybit public API."""
    import requests

    breaker = _get_breaker("bybit")
    if not breaker.allow():
        return None

    try:
        sym = symbol.upper().replace("/", "").replace("-", "")

        url = "https://api.bybit.com/v5/market/ticker"
        params = {
            "category": "spot",
            "symbol": sym,
        }

        resp = await asyncio.to_thread(requests.get, url, params=params, timeout=5)

        if resp.ok:
            data = resp.json()
            if str(data.get("retCode", "1")) == "0":
                result = data.get("result", {})
                price = result.get("lastPrice")
                if price:
                    breaker.record_success()
                    return float(price)

        breaker.record_failure()
        return None

    except Exception as e:
        breaker.record_failure()
        logger.debug(f"[price] Bybit error for {symbol}: {e}")
        return None


async def _fetch_cryptocompare_price(symbol: str) -> Optional[float]:
    """Fetch price from CryptoCompare."""
    import requests

    breaker = _get_breaker("cryptocompare")
    if not breaker.allow():
        return None

    try:
        # Parse symbol (BTCUSDT -> BTC,USDT)
        sym = symbol.upper().replace("/", "").replace("-", "")
        base = sym
        quote = "USDT"

        for q in ("USDT", "USDC", "BUSD", "USD"):
            if sym.endswith(q):
                base = sym[: -len(q)]
                quote = q
                break

        api_key = os.getenv("CRYPTOCOMPARE_API_KEY", "").strip()

        url = "https://min-api.cryptocompare.com/data/price"
        params = {
            "fsym": base,
            "tsyms": quote,
        }
        if api_key:
            params["api_key"] = api_key

        resp = await asyncio.to_thread(requests.get, url, params=params, timeout=5)

        if resp.ok:
            data = resp.json()
            price = data.get(quote)
            if price:
                breaker.record_success()
                return float(price)

        breaker.record_failure()
        return None

    except Exception as e:
        breaker.record_failure()
        logger.debug(f"[price] CryptoCompare error for {symbol}: {e}")
        return None


async def _fetch_yahoo_price(symbol: str) -> Optional[float]:
    """Fetch price from Yahoo Finance using provider-correct symbol mapping.

    Previous code treated every non-USD ticker as FX and converted symbols like
    META into META=X. That can return no data/ghost data and is one root cause
    of stale stock signals. Use services.asset_mapper for stocks, FX,
    commodities, and crypto fallbacks, and query the correct /chart endpoint.
    """
    import requests

    breaker = _get_breaker("yahoo")
    if not breaker.allow():
        return None

    try:
        try:
            from services.asset_mapper import map_symbol

            sym = map_symbol(symbol, "yfinance") or symbol.upper().strip()
        except Exception:
            sym = symbol.upper().strip()
        if not sym:
            breaker.record_failure()
            return None

        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
        resp = await asyncio.to_thread(requests.get, url, timeout=5)

        if resp.ok:
            data = resp.json()
            chart = data.get("chart", {})
            result = chart.get("result", [])
            if result:
                meta = result[0].get("meta", {}) or {}
                price = meta.get("regularMarketPrice") or meta.get("previousClose") or meta.get("chartPreviousClose")
                if price:
                    breaker.record_success()
                    return float(price)

        breaker.record_failure()
        return None

    except Exception as e:
        breaker.record_failure()
        logger.debug(f"[price] Yahoo error for {symbol}: {e}")
        return None


async def _fetch_polygon_price(symbol: str) -> Optional[float]:
    """Fetch price from Polygon.io."""
    import requests

    breaker = _get_breaker("polygon")
    if not breaker.allow():
        return None

    try:
        api_key = os.getenv("POLYGON_API_KEY", "").strip()
        if not api_key:
            return None

        # Clean symbol
        sym = symbol.upper().replace("/", "").replace("-", "")

        url = f"https://api.polygon.io/v2/aggs/ticker/{sym}/prev"
        params = {"apiKey": api_key}

        resp = await asyncio.to_thread(requests.get, url, params=params, timeout=5)

        if resp.ok:
            data = resp.json()
            results = data.get("results", [])
            if results:
                price = results[0].get("c")  # Close price
                if price:
                    breaker.record_success()
                    return float(price)

        breaker.record_failure()
        return None

    except Exception as e:
        breaker.record_failure()
        logger.debug(f"[price] Polygon error for {symbol}: {e}")
        return None


# ============================================================================
# Typed Provider Adapters
# ============================================================================


def _epoch_seconds(value: Any) -> float | None:
    try:
        timestamp = float(value)
        if timestamp <= 0:
            return None
        if timestamp > 10_000_000_000_000_000:
            timestamp /= 1_000_000_000.0
        elif timestamp > 10_000_000_000:
            timestamp /= 1000.0
        return timestamp
    except (TypeError, ValueError):
        try:
            normalized = str(value or "").strip().replace(" UTC", "+00:00").replace("Z", "+00:00")
            parsed = datetime.fromisoformat(normalized)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except (TypeError, ValueError):
            return None


def _provider_identity(symbol: str, provider: str) -> tuple[str, str, str]:
    from services.asset_mapper import canonicalize_symbol, classify_asset, map_symbol

    canonical = canonicalize_symbol(symbol)
    provider_symbol = map_symbol(canonical, "yfinance" if provider == "yahoo" else provider)
    return canonical, str(provider_symbol or ""), classify_asset(canonical)


def _typed_failure(
    symbol: str,
    provider: str,
    reason: str,
    *,
    retryable: bool = True,
    breaker_state: str = BreakerState.CLOSED.value,
) -> LivePriceFailure:
    canonical, provider_symbol, asset_class = _provider_identity(symbol, provider)
    return LivePriceFailure(
        symbol=canonical,
        provider=provider,
        provider_symbol=provider_symbol,
        asset_class=asset_class,
        reason=reason,
        retryable=retryable,
        breaker_state=breaker_state,
    )


def _typed_quote(
    *,
    symbol: str,
    provider: str,
    price: Any,
    source_timestamp: Any,
    started: float,
    received_at: float,
    bid: Any = None,
    ask: Any = None,
    quote_kind: str = QuoteKind.TICKER.value,
    market_status: str = "unknown",
    confidence_reasons: tuple[str, ...] = (),
) -> LivePriceQuote | LivePriceFailure:
    canonical, provider_symbol, asset_class = _provider_identity(symbol, provider)
    try:
        numeric_price = float(price)
        numeric_bid = float(bid) if bid not in (None, "") else None
        numeric_ask = float(ask) if ask not in (None, "") else None
    except (TypeError, ValueError):
        return _typed_failure(symbol, provider, "invalid_price_payload")
    if numeric_price <= 0:
        return _typed_failure(symbol, provider, "non_positive_price")
    completed_at = time.time()
    source_time = _epoch_seconds(source_timestamp)
    reasons = list(confidence_reasons)
    if source_time is not None:
        reasons.append("provider_source_timestamp")
    if numeric_bid is not None and numeric_ask is not None:
        reasons.append("bid_ask_available")
    return LivePriceQuote(
        symbol=canonical,
        provider_symbol=provider_symbol,
        asset_class=asset_class,
        price=numeric_price,
        bid=numeric_bid,
        ask=numeric_ask,
        provider=provider,
        fetched_at=completed_at,
        received_at=received_at,
        completed_at=completed_at,
        source_timestamp=source_time,
        latency_ms=int((time.perf_counter() - started) * 1000),
        quote_kind=quote_kind,
        market_status=market_status,
        provider_health=ProviderHealthState.HEALTHY.value,
        breaker_state=BreakerState.CLOSED.value,
        confidence=1.0 if source_time is not None else 0.5,
        confidence_reasons=tuple(reasons),
        untrusted_reason=None if source_time is not None else "missing_source_timestamp",
    )


async def _fetch_binance_quote(symbol: str) -> LivePriceQuote | LivePriceFailure:
    import requests

    provider = "binance"
    breaker = _get_breaker(provider)
    if not breaker.allow():
        return _typed_failure(symbol, provider, "circuit_open", breaker_state=BreakerState.OPEN.value)
    started = time.perf_counter()
    try:
        canonical, provider_symbol, _ = _provider_identity(symbol, provider)
        sym = provider_symbol or canonical.replace("/", "").replace("-", "")
        if not sym.endswith(("USDT", "USDC")):
            sym += "USDT"
        response = await asyncio.to_thread(
            requests.get,
            BINANCE_SPOT_DATA_URL + "/api/v3/ticker/24hr",
            params={"symbol": sym},
            timeout=5,
        )
        received_at = time.time()
        if not response.ok:
            breaker.record_failure()
            return _typed_failure(symbol, provider, f"http_status:{response.status_code}")
        payload = response.json() or {}
        quote = _typed_quote(
            symbol=symbol,
            provider=provider,
            price=payload.get("lastPrice"),
            bid=payload.get("bidPrice"),
            ask=payload.get("askPrice"),
            source_timestamp=payload.get("closeTime"),
            started=started,
            received_at=received_at,
            quote_kind=QuoteKind.BID_ASK.value,
            market_status="open",
        )
        if isinstance(quote, LivePriceQuote):
            breaker.record_success()
        else:
            breaker.record_failure()
        return quote
    except Exception as exc:
        breaker.record_failure()
        logger.debug("[price] Binance typed quote error for %s: %s", symbol, exc)
        return _typed_failure(symbol, provider, f"provider_error:{type(exc).__name__}")


async def _fetch_bybit_quote(symbol: str) -> LivePriceQuote | LivePriceFailure:
    import requests

    provider = "bybit"
    breaker = _get_breaker(provider)
    if not breaker.allow():
        return _typed_failure(symbol, provider, "circuit_open", breaker_state=BreakerState.OPEN.value)
    started = time.perf_counter()
    try:
        canonical, provider_symbol, _ = _provider_identity(symbol, provider)
        sym = provider_symbol or canonical.replace("/", "").replace("-", "")
        response = await asyncio.to_thread(
            requests.get,
            "https://api.bybit.com/v5/market/tickers",
            params={"category": "spot", "symbol": sym},
            timeout=5,
        )
        received_at = time.time()
        payload = response.json() if response.ok else {}
        rows = (payload.get("result") or {}).get("list") or []
        if not response.ok or str(payload.get("retCode", "1")) != "0" or not rows:
            breaker.record_failure()
            return _typed_failure(symbol, provider, f"invalid_response:{getattr(response, 'status_code', 'unknown')}")
        row = rows[0] or {}
        quote = _typed_quote(
            symbol=symbol,
            provider=provider,
            price=row.get("lastPrice"),
            bid=row.get("bid1Price"),
            ask=row.get("ask1Price"),
            source_timestamp=payload.get("time"),
            started=started,
            received_at=received_at,
            quote_kind=QuoteKind.BID_ASK.value,
            market_status="open",
        )
        if isinstance(quote, LivePriceQuote):
            breaker.record_success()
        else:
            breaker.record_failure()
        return quote
    except Exception as exc:
        breaker.record_failure()
        logger.debug("[price] Bybit typed quote error for %s: %s", symbol, exc)
        return _typed_failure(symbol, provider, f"provider_error:{type(exc).__name__}")


async def _fetch_cryptocompare_quote(symbol: str) -> LivePriceQuote | LivePriceFailure:
    import requests

    provider = "cryptocompare"
    breaker = _get_breaker(provider)
    if not breaker.allow():
        return _typed_failure(symbol, provider, "circuit_open", breaker_state=BreakerState.OPEN.value)
    started = time.perf_counter()
    try:
        canonical, _, _ = _provider_identity(symbol, provider)
        compact = canonical.replace("/", "").replace("-", "")
        base, quote_currency = compact, "USD"
        for suffix in ("USDT", "USDC", "BUSD", "USD"):
            if compact.endswith(suffix):
                base, quote_currency = compact[: -len(suffix)], "USD"
                break
        params = {"fsyms": base, "tsyms": quote_currency}
        api_key = os.getenv("CRYPTOCOMPARE_API_KEY", "").strip()
        if api_key:
            params["api_key"] = api_key
        response = await asyncio.to_thread(
            requests.get,
            "https://min-api.cryptocompare.com/data/pricemultifull",
            params=params,
            timeout=5,
        )
        received_at = time.time()
        payload = response.json() if response.ok else {}
        row = ((payload.get("RAW") or {}).get(base) or {}).get(quote_currency) or {}
        if not response.ok or not row:
            breaker.record_failure()
            return _typed_failure(symbol, provider, f"invalid_response:{getattr(response, 'status_code', 'unknown')}")
        quote = _typed_quote(
            symbol=symbol,
            provider=provider,
            price=row.get("PRICE"),
            bid=row.get("BID"),
            ask=row.get("ASK"),
            source_timestamp=row.get("LASTUPDATE"),
            started=started,
            received_at=received_at,
            quote_kind=QuoteKind.TICKER.value,
            market_status="open",
        )
        if isinstance(quote, LivePriceQuote):
            breaker.record_success()
        else:
            breaker.record_failure()
        return quote
    except Exception as exc:
        breaker.record_failure()
        logger.debug("[price] CryptoCompare typed quote error for %s: %s", symbol, exc)
        return _typed_failure(symbol, provider, f"provider_error:{type(exc).__name__}")


async def _fetch_metaapi_quote(symbol: str) -> LivePriceQuote | LivePriceFailure:
    """Fetch a fresh broker-native FX/metals quote through MetaApi."""
    provider = "metaapi"
    account_id = str(
        os.getenv("META_API_MARKET_DATA_ACCOUNT_ID")
        or os.getenv("META_API_ACCOUNT_ID")
        or os.getenv("METAAPI_ACCOUNT_ID")
        or ""
    ).strip()
    if not _provider_is_configured(provider):
        return _typed_failure(symbol, provider, "provider_not_configured", retryable=False)
    started = time.perf_counter()
    try:
        from services.asset_mapper import map_symbol
        from services.mt5_client import (
            get_live_quote as get_metaapi_live_quote,
            get_user_mt5_account_id,
        )

        if not account_id:
            owner_raw = (
                str(os.getenv("TELEGRAM_OWNER_ID") or os.getenv("OWNER_TELEGRAM_ID") or os.getenv("OWNER_IDS") or "")
                .replace(";", ",")
                .split(",")[0]
                .strip()
            )
            if owner_raw:
                try:
                    account_id = str(await get_user_mt5_account_id(int(owner_raw)) or "").strip()
                except (TypeError, ValueError):
                    account_id = ""
        if not account_id:
            return _typed_failure(symbol, provider, "market_data_account_missing", retryable=False)
        provider_symbol = map_symbol(symbol, "mt5") or str(symbol or "").upper()
        row = await get_metaapi_live_quote(account_id, provider_symbol)
        received_at = time.time()
        if not row or not row.get("trusted"):
            return _typed_failure(symbol, provider, "missing_or_stale_broker_quote")
        quoted_at = row.get("quoted_at")
        source_timestamp = quoted_at.timestamp() if hasattr(quoted_at, "timestamp") else quoted_at
        return _typed_quote(
            symbol=symbol,
            provider=provider,
            price=row.get("mid"),
            bid=row.get("bid"),
            ask=row.get("ask"),
            source_timestamp=source_timestamp,
            started=started,
            received_at=received_at,
            quote_kind=QuoteKind.BID_ASK.value,
            market_status="open",
            confidence_reasons=("broker_native_quote",),
        )
    except Exception as exc:
        logger.debug("[price] MetaApi typed quote error for %s: %s", symbol, exc)
        return _typed_failure(symbol, provider, f"provider_error:{type(exc).__name__}")


async def _fetch_fcs_quote(symbol: str) -> LivePriceQuote | LivePriceFailure:
    """Fetch a timestamped FCS v4 FX/commodity quote when configured."""
    import requests

    provider = "fcs"
    api_key = (os.getenv("FCS_API_KEY") or os.getenv("FCS_API_SECRET") or "").strip()
    if not api_key:
        return _typed_failure(symbol, provider, "provider_not_configured", retryable=False)
    breaker = _get_breaker(provider)
    if not breaker.allow():
        return _typed_failure(symbol, provider, "circuit_open", breaker_state=BreakerState.OPEN.value)

    started = time.perf_counter()
    compact = str(symbol or "").upper().replace("/", "").replace("-", "").replace("_", "")
    try:
        from services.asset_mapper import classify_asset

        asset_class = str(classify_asset(compact) or "").lower()
    except Exception:
        asset_class = "forex"
    fcs_symbol = {
        "XAGUSD": "SILVER",
        "SILVER": "SILVER",
        "WTI": "OSX",
        "USOIL": "OSX",
    }.get(compact, compact)
    data_type = "commodity" if asset_class == "commodity" else "forex"

    try:
        response = await asyncio.to_thread(
            requests.get,
            "https://api-v4.fcsapi.com/forex/latest",
            params={"symbol": fcs_symbol, "type": data_type, "access_key": api_key},
            timeout=5,
        )
        received_at = time.time()
        payload = response.json() if response.ok else {}
        response_data = payload.get("response") if isinstance(payload, dict) else None
        row = None
        if isinstance(response_data, list) and response_data:
            row = response_data[0] if isinstance(response_data[0], dict) else None
        elif isinstance(response_data, dict):
            data_rows = response_data.get("data")
            if isinstance(data_rows, list) and data_rows and isinstance(data_rows[0], dict):
                row = data_rows[0]
            else:
                row = response_data

        active = row.get("active") if isinstance(row, dict) else None
        if (
            not isinstance(active, dict)
            and isinstance(row, dict)
            and any(key in row for key in ("c", "close", "b", "bid", "a", "ask"))
        ):
            active = row

        if (
            not response.ok
            or not isinstance(payload, dict)
            or payload.get("status") is False
            or not isinstance(active, dict)
        ):
            breaker.record_failure()
            provider_code = payload.get("code") if isinstance(payload, dict) else None
            reason = (
                f"provider_error_code:{provider_code}"
                if provider_code not in (None, 200, "200")
                else f"invalid_response:{getattr(response, 'status_code', 'unknown')}"
            )
            return _typed_failure(symbol, provider, reason)
        bid = active.get("b") or active.get("bid")
        ask = active.get("a") or active.get("ask")
        price = active.get("c") or active.get("close")
        if price is None and bid is not None and ask is not None:
            try:
                price = (float(bid) + float(ask)) / 2.0
            except (TypeError, ValueError):
                price = None
        source_timestamp = (
            active.get("t")
            or active.get("timestamp")
            or active.get("tm")
            or row.get("t")
            or row.get("timestamp")
            or row.get("tm")
            or (payload.get("info") or {}).get("server_time")
        )
        if source_timestamp is None:
            breaker.record_failure()
            return _typed_failure(symbol, provider, "source_timestamp_missing")
        quote = _typed_quote(
            symbol=symbol,
            provider=provider,
            price=price,
            bid=bid,
            ask=ask,
            source_timestamp=source_timestamp,
            started=started,
            received_at=received_at,
            quote_kind=QuoteKind.BID_ASK.value if bid is not None and ask is not None else QuoteKind.TICKER.value,
            market_status="open",
            confidence_reasons=("timestamped_fcs_quote",),
        )
        if isinstance(quote, LivePriceQuote):
            breaker.record_success()
        else:
            breaker.record_failure()
        return quote
    except Exception as exc:
        breaker.record_failure()
        logger.debug("[price] FCS typed quote error for %s: %s", symbol, exc)
        return _typed_failure(symbol, provider, f"provider_error:{type(exc).__name__}")


def _yfinance_last_bar(provider_symbol: str) -> tuple[float, float] | None:
    """Latest Yahoo market price and its exact tick time via the yfinance client (cached ~4 s).

    25 Nov 2026: the plain ``requests`` call below is answered HTTP 429 by Yahoo from the server,
    while the yfinance client (same host, browser-like session) keeps working for candles; every
    index, FX-cross and metal delivery was blocked with quote_unavailable. The bar's own start time
    is the quote timestamp, so freshness is still proven, never assumed. The timestamp is Yahoo's
    ``regularMarketTime`` (the last tick), not the bar start, so the final-send age limits
    (15 s FX/metals, 30 s indices/stocks) apply to the real tick age.
    """
    try:
        from data.connectors.yfinance_adapter import _history_with_meta

        _df, meta = _history_with_meta(provider_symbol, "1m", "1d")
    except Exception:
        return None
    try:
        price = float(meta.get("regularMarketPrice") or 0)
        raw_time = meta.get("regularMarketTime")
        # yfinance converts it to a pandas Timestamp; the raw chart API sends epoch seconds.
        ts = float(raw_time.timestamp()) if hasattr(raw_time, "timestamp") else float(raw_time or 0)
    except (TypeError, ValueError):
        return None
    return (price, ts) if price > 0 and ts > 0 else None


async def _fetch_yahoo_quote(symbol: str) -> LivePriceQuote | LivePriceFailure:
    import requests

    provider = "yahoo"
    breaker = _get_breaker(provider)
    started = time.perf_counter()
    try:
        canonical, provider_symbol, _ = _provider_identity(symbol, provider)
        if not provider_symbol:
            return _typed_failure(symbol, provider, "unsupported_symbol", retryable=False)
        if str(os.getenv("YAHOO_QUOTE_VIA_YFINANCE", "1")).strip().lower() in {"1", "true", "yes", "on"}:
            bar = await asyncio.to_thread(_yfinance_last_bar, provider_symbol)
            if bar is not None:
                if provider_symbol.endswith("=F"):  # a futures price: restate it at spot, as the candles are
                    from data.spot_basis import spot_ratio

                    ratio = await asyncio.to_thread(spot_ratio, canonical, provider_symbol)
                    bar = (bar[0] * (ratio or 1.0), bar[1])
                quote = _typed_quote(symbol=symbol, provider=provider, price=bar[0], source_timestamp=bar[1],
                                     started=started, received_at=time.time(),
                                     quote_kind=QuoteKind.TICKER.value, market_status="unknown",
                                     confidence_reasons=("yfinance_last_1m_bar",))
                if isinstance(quote, LivePriceQuote):
                    breaker.record_success()
                    return quote
    except Exception as exc:
        logger.debug("[price] Yahoo (yfinance) quote error for %s: %s", symbol, exc)
    if not breaker.allow():
        return _typed_failure(symbol, provider, "circuit_open", breaker_state=BreakerState.OPEN.value)
    try:
        _, provider_symbol, _ = _provider_identity(symbol, provider)
        if not provider_symbol:
            return _typed_failure(symbol, provider, "unsupported_symbol", retryable=False)
        response = await asyncio.to_thread(
            requests.get,
            f"https://query1.finance.yahoo.com/v8/finance/chart/{provider_symbol}",
            params={"interval": "1m", "range": "1d"},
            timeout=5,
        )
        received_at = time.time()
        payload = response.json() if response.ok else {}
        rows = (payload.get("chart") or {}).get("result") or []
        if not response.ok or not rows:
            breaker.record_failure()
            return _typed_failure(symbol, provider, f"invalid_response:{getattr(response, 'status_code', 'unknown')}")
        meta = rows[0].get("meta") or {}
        regular_price = meta.get("regularMarketPrice")
        regular_time = meta.get("regularMarketTime")
        if regular_price and regular_time:
            quote = _typed_quote(
                symbol=symbol,
                provider=provider,
                price=regular_price,
                bid=meta.get("bid"),
                ask=meta.get("ask"),
                source_timestamp=regular_time,
                started=started,
                received_at=received_at,
                quote_kind=QuoteKind.TICKER.value,
                market_status=str(meta.get("marketState") or "unknown").lower(),
            )
        else:
            previous_close = meta.get("previousClose") or meta.get("chartPreviousClose")
            if not previous_close:
                breaker.record_failure()
                return _typed_failure(symbol, provider, "live_price_missing")
            quote = _typed_quote(
                symbol=symbol,
                provider=provider,
                price=previous_close,
                source_timestamp=None,
                started=started,
                received_at=received_at,
                quote_kind=QuoteKind.PREVIOUS_CLOSE.value,
                market_status="closed",
                confidence_reasons=("analysis_only_previous_close",),
            )
        if isinstance(quote, LivePriceQuote):
            breaker.record_success()
        else:
            breaker.record_failure()
        return quote
    except Exception as exc:
        breaker.record_failure()
        logger.debug("[price] Yahoo typed quote error for %s: %s", symbol, exc)
        return _typed_failure(symbol, provider, f"provider_error:{type(exc).__name__}")


async def _fetch_fmp_quote(symbol: str) -> LivePriceQuote | LivePriceFailure:
    """Fetch a timestamped FMP stable quote for supported traditional markets."""
    import requests

    provider = "fmp"
    breaker = _get_breaker(provider)
    if not breaker.allow():
        return _typed_failure(symbol, provider, "circuit_open", breaker_state=BreakerState.OPEN.value)

    api_key = str(os.getenv("FMP_API_KEY") or "").strip()
    if not api_key:
        return _typed_failure(symbol, provider, "provider_not_configured", retryable=False)

    canonical, provider_symbol, asset_class = _provider_identity(symbol, provider)
    if asset_class not in {"forex", "commodity", "stock", "index"} or not provider_symbol:
        return _typed_failure(canonical, provider, "unsupported_symbol", retryable=False)

    started = time.perf_counter()
    try:
        response = await asyncio.to_thread(
            requests.get,
            "https://financialmodelingprep.com/stable/quote",
            params={"symbol": provider_symbol, "apikey": api_key},
            timeout=5,
        )
        received_at = time.time()
        payload = response.json() if response.ok else []
        rows = payload if isinstance(payload, list) else (payload.get("data") if isinstance(payload, dict) else [])
        row = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else None
        if not response.ok or row is None:
            breaker.record_failure()
            status = getattr(response, "status_code", "unknown")
            reason = "rate_limit:fmp" if status == 429 else f"invalid_response:{status}"
            return _typed_failure(canonical, provider, reason)

        source_timestamp = row.get("timestamp")
        if source_timestamp in (None, ""):
            breaker.record_failure()
            return _typed_failure(canonical, provider, "source_timestamp_missing")

        quote = _typed_quote(
            symbol=canonical,
            provider=provider,
            price=row.get("price"),
            source_timestamp=source_timestamp,
            started=started,
            received_at=received_at,
            quote_kind=QuoteKind.TICKER.value,
            market_status="unknown",
            confidence_reasons=("timestamped_fmp_stable_quote",),
        )
        if isinstance(quote, LivePriceQuote):
            breaker.record_success()
        else:
            breaker.record_failure()
        return quote
    except Exception as exc:
        breaker.record_failure()
        logger.debug("[price] FMP typed quote error for %s: %s", symbol, exc)
        return _typed_failure(symbol, provider, f"provider_error:{type(exc).__name__}")


async def _fetch_twelvedata_quote(symbol: str) -> LivePriceQuote | LivePriceFailure:
    """Fetch a source-timestamped quote for FX, metals, indices, and stocks."""
    import requests

    provider = "twelvedata"
    breaker = _get_breaker(provider)
    if not breaker.allow():
        return _typed_failure(symbol, provider, "circuit_open", breaker_state=BreakerState.OPEN.value)
    api_key = (os.getenv("TWELVEDATA_API_KEY") or os.getenv("TWELVE_DATA_API_KEY") or "").strip()
    if not api_key:
        return _typed_failure(symbol, provider, "provider_not_configured", retryable=False)
    canonical, provider_symbol, _ = _provider_identity(symbol, provider)
    if not provider_symbol:
        return _typed_failure(canonical, provider, "unsupported_symbol", retryable=False)

    started = time.perf_counter()
    try:
        response = await asyncio.to_thread(
            requests.get,
            "https://api.twelvedata.com/quote",
            params={"symbol": provider_symbol, "apikey": api_key},
            timeout=5,
        )
        received_at = time.time()
        payload = response.json() if response.ok else {}
        if not response.ok or str(payload.get("status") or "").lower() == "error" or payload.get("code"):
            reason = f"invalid_response:{getattr(response, 'status_code', 'unknown')}"
            if getattr(response, "status_code", None) == 429:
                reason = "rate_limit:twelvedata"
            elif payload.get("code"):
                reason = f"provider_error_code:{payload.get('code')}"

            # Some Twelve Data commodity entitlements expose timestamped
            # time-series data even when the high-demand /quote endpoint is
            # unavailable. Use one 1-minute provider-stamped bar as a fallback.
            # Downstream freshness validation still rejects stale/closed data.
            try:
                ts_response = await asyncio.to_thread(
                    requests.get,
                    "https://api.twelvedata.com/time_series",
                    params={
                        "symbol": provider_symbol,
                        "interval": "1min",
                        "outputsize": 1,
                        "timezone": "UTC",
                        "apikey": api_key,
                    },
                    timeout=5,
                )
                ts_payload = ts_response.json() if ts_response.ok else {}
                values = ts_payload.get("values") if isinstance(ts_payload, dict) else None
                if (
                    ts_response.ok
                    and str(ts_payload.get("status") or "").lower() != "error"
                    and isinstance(values, list)
                    and values
                    and isinstance(values[0], dict)
                ):
                    latest = values[0]
                    fallback_quote = _typed_quote(
                        symbol=canonical,
                        provider=provider,
                        price=latest.get("close"),
                        source_timestamp=latest.get("timestamp") or latest.get("datetime"),
                        started=started,
                        received_at=time.time(),
                        quote_kind=QuoteKind.TICKER.value,
                        market_status="unknown",
                        confidence_reasons=("quote_endpoint_fallback_time_series",),
                    )
                    if isinstance(fallback_quote, LivePriceQuote):
                        breaker.record_success()
                        return fallback_quote
                ts_status = getattr(ts_response, "status_code", "unknown")
                reason = f"{reason};time_series_unavailable:{ts_status}"
            except Exception as fallback_exc:
                logger.debug(
                    "[price] Twelve Data time-series fallback failed for %s: %s",
                    canonical,
                    fallback_exc,
                )
                reason = f"{reason};time_series_fallback_error:{type(fallback_exc).__name__}"
            breaker.record_failure()
            return _typed_failure(canonical, provider, reason)

        market_open = payload.get("is_market_open")
        quote = _typed_quote(
            symbol=canonical,
            provider=provider,
            price=payload.get("price") or payload.get("close"),
            source_timestamp=payload.get("timestamp"),
            started=started,
            received_at=received_at,
            quote_kind=QuoteKind.TICKER.value,
            market_status=("open" if market_open is True else "closed" if market_open is False else "unknown"),
        )
        if isinstance(quote, LivePriceQuote):
            breaker.record_success()
        else:
            breaker.record_failure()
        return quote
    except Exception as exc:
        breaker.record_failure()
        logger.debug("[price] Twelve Data typed quote error for %s: %s", symbol, exc)
        return _typed_failure(symbol, provider, f"provider_error:{type(exc).__name__}")


async def _fetch_oanda_quote(symbol: str) -> LivePriceQuote | LivePriceFailure:
    """Fetch a source-timestamped OANDA account pricing snapshot."""
    import requests

    provider = "oanda"
    breaker = _get_breaker(provider)
    if not breaker.allow():
        return _typed_failure(symbol, provider, "circuit_open", breaker_state=BreakerState.OPEN.value)
    api_key = (os.getenv("OANDA_API_KEY") or os.getenv("OANDA_TOKEN") or "").strip()
    account_id = str(os.getenv("OANDA_ACCOUNT_ID") or "").strip()
    if not api_key or not account_id:
        return _typed_failure(symbol, provider, "provider_not_configured", retryable=False)
    canonical, provider_symbol, _ = _provider_identity(symbol, provider)
    if not provider_symbol:
        return _typed_failure(canonical, provider, "unsupported_symbol", retryable=False)

    practice = str(os.getenv("OANDA_PRACTICE", "true") or "true").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    base_url = "https://api-fxpractice.oanda.com" if practice else "https://api-fxtrade.oanda.com"
    started = time.perf_counter()
    try:
        response = await asyncio.to_thread(
            requests.get,
            f"{base_url}/v3/accounts/{account_id}/pricing",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept-Datetime-Format": "RFC3339",
            },
            params={"instruments": provider_symbol, "includeUnitsAvailable": "false"},
            timeout=5,
        )
        received_at = time.time()
        payload = response.json() if response.ok else {}
        prices = payload.get("prices") if isinstance(payload, dict) else None
        if not response.ok or not isinstance(prices, list) or not prices:
            status = getattr(response, "status_code", "unknown")
            reason = f"invalid_response:{status}"
            if status == 429:
                reason = "rate_limit:oanda"
            elif status in (401, 403):
                reason = "auth_or_permission_denied"
            breaker.record_failure()
            return _typed_failure(canonical, provider, reason)

        row = prices[0] if isinstance(prices[0], dict) else {}
        bids = row.get("bids") if isinstance(row.get("bids"), list) else []
        asks = row.get("asks") if isinstance(row.get("asks"), list) else []
        bid = bids[0].get("price") if bids and isinstance(bids[0], dict) else row.get("closeoutBid")
        ask = asks[0].get("price") if asks and isinstance(asks[0], dict) else row.get("closeoutAsk")
        try:
            from services.asset_mapper import quote_scale

            scale = quote_scale(canonical, provider)
            bid, ask = float(bid) * scale, float(ask) * scale
            price = (bid + ask) / 2.0
        except (TypeError, ValueError):
            return _typed_failure(canonical, provider, "missing_bid_ask")
        quote = _typed_quote(
            symbol=canonical,
            provider=provider,
            price=price,
            bid=bid,
            ask=ask,
            source_timestamp=row.get("time"),
            started=started,
            received_at=received_at,
            quote_kind=QuoteKind.BID_ASK.value if bid and ask else QuoteKind.TICKER.value,
            market_status="open" if str(row.get("status") or "").lower() == "tradeable" else "closed",
        )
        if isinstance(quote, LivePriceQuote):
            breaker.record_success()
        else:
            breaker.record_failure()
        return quote
    except Exception as exc:
        breaker.record_failure()
        logger.debug("[price] OANDA typed quote error for %s: %s", symbol, exc)
        return _typed_failure(symbol, provider, f"provider_error:{type(exc).__name__}")


async def _fetch_coinbase_quote(symbol: str) -> LivePriceQuote | LivePriceFailure:
    """Fetch live quote from Coinbase public ticker endpoint.

    Coinbase is the most Railway-compatible crypto provider because its REST API
    is accessible from most cloud regions without geo-restrictions.
    Uses the /products/<product_id>/ticker endpoint which provides bid/ask/last.
    """
    import requests

    provider = "coinbase"
    breaker = _get_breaker(provider)
    if not breaker.allow():
        return _typed_failure(symbol, provider, "circuit_open", breaker_state=BreakerState.OPEN.value)
    started = time.perf_counter()
    try:
        from data.connectors.sdk_adapters import (
            COINBASE_USDT_RATE_PRODUCT,
            coinbase_product,
            coinbase_stream_quote,
            crypto_pair,
        )

        canonical, provider_symbol, _ = _provider_identity(symbol, provider)
        pair = crypto_pair(canonical)
        if not pair:
            return _typed_failure(symbol, provider, "invalid_spot_pair", retryable=False)
        product_id = pair.replace("/", "-")
        if os.getenv("COINBASE_QUOTE_TRANSPORT", "rest").strip().lower() == "websocket":
            payload = await asyncio.to_thread(coinbase_stream_quote, canonical, timeout=5.0)
            if not payload:
                breaker.record_failure()
                return _typed_failure(symbol, provider, "stream_quote_unavailable")
            quote = _typed_quote(symbol=symbol, provider=provider, price=payload["last"],
                                 bid=payload["bid"], ask=payload["ask"], source_timestamp=payload["timestamp"],
                                 started=started, received_at=time.time(), quote_kind=QuoteKind.BID_ASK.value,
                                 market_status="open", confidence_reasons=("websocket_source",))
            if isinstance(quote, LivePriceQuote):
                breaker.record_success()
                return replace(quote, provider_symbol=product_id)
            breaker.record_failure()
            return quote
        if os.getenv("COINBASE_QUOTE_TRANSPORT", "rest").strip().lower() != "rest":
            return _typed_failure(symbol, provider, "invalid_quote_transport", retryable=False)
        resolved = coinbase_product(canonical)
        book_id, convert = resolved if resolved else (product_id, False)
        products = [book_id] + ([COINBASE_USDT_RATE_PRODUCT] if convert else [])
        responses = await asyncio.gather(*(
            asyncio.to_thread(requests.get, f"https://api.exchange.coinbase.com/products/{product}/ticker", timeout=5)
            for product in products
        ))
        received_at = time.time()
        for response in responses:
            if not response.ok:
                reason = f"http_status:{response.status_code}"
                if response.status_code == 429:
                    reason = "rate_limit:coinbase"
                elif response.status_code in (401, 403):
                    reason = "auth_or_permission_denied"
                breaker.record_failure()
                return _typed_failure(symbol, provider, reason)
        payload = responses[0].json() or {}
        price = payload.get("price") or payload.get("last")
        bid = payload.get("bid")
        ask = payload.get("ask")
        source_time = payload.get("time")
        if convert:
            # USDT request served from the liquid USD book, divided by Coinbase's
            # own USDT-USD mid.  The quote is only as fresh as the older leg.
            rate_payload = responses[1].json() or {}
            try:
                rate_bid, rate_ask = float(rate_payload["bid"]), float(rate_payload["ask"])
            except (KeyError, TypeError, ValueError):
                breaker.record_failure()
                return _typed_failure(symbol, provider, "usdt_rate_unavailable")
            rate = (rate_bid + rate_ask) / 2.0
            if rate <= 0:
                breaker.record_failure()
                return _typed_failure(symbol, provider, "usdt_rate_unavailable")
            try:
                price = float(price) / rate
                bid = float(bid) / rate if bid not in (None, "") else None
                ask = float(ask) / rate if ask not in (None, "") else None
            except (TypeError, ValueError):
                breaker.record_failure()
                return _typed_failure(symbol, provider, "invalid_price_payload")
            legs = [_epoch_seconds(source_time), _epoch_seconds(rate_payload.get("time"))]
            source_time = None if None in legs else min(legs)
            product_id = f"{book_id}/{COINBASE_USDT_RATE_PRODUCT}"
        quote = _typed_quote(
            symbol=symbol,
            provider=provider,
            price=price,
            bid=bid,
            ask=ask,
            source_timestamp=source_time,
            started=started,
            received_at=received_at,
            quote_kind=QuoteKind.BID_ASK.value if bid and ask else QuoteKind.TICKER.value,
            market_status="open",
        )
        if isinstance(quote, LivePriceQuote):
            quote = replace(quote, provider_symbol=product_id)
            breaker.record_success()
            logger.info(
                "[price] coinbase_live_quote symbol=%s price=%s bid=%s ask=%s product=%s latency_ms=%s",
                symbol,
                price,
                bid,
                ask,
                product_id,
                quote.latency_ms,
            )
        else:
            breaker.record_failure()
        return quote
    except Exception as exc:
        breaker.record_failure()
        logger.debug("[price] Coinbase quote error for %s: %s", symbol, exc)
        return _typed_failure(symbol, provider, f"provider_error:{type(exc).__name__}")


#: TradingView scanner tickers for assets our keyed providers often miss.
#: Verified 14 Dec 2026 against scanner.tradingview.com (bid, ask,
#: update_mode=streaming, last_bar_update_time).  30 Dec 2026: the TVC pages of the official
#: cash indices stream too, and so does a NAS100 CFD.  The S&P 500 is only offered with a
#: 10-minute delay, so it is deliberately absent.  Catalogue markets carry their own ticker.
_TRADINGVIEW_TICKERS = {
    "XAUUSD": "OANDA:XAUUSD",
    "XAGUSD": "OANDA:XAGUSD",
    "GER40": "OANDA:DE30EUR",
    "DE40": "OANDA:DE30EUR",
    "US30": "OANDA:US30USD",
    "WTI": "TVC:USOIL",
    "USOIL": "TVC:USOIL",
    "BRENT": "TVC:UKOIL",
    "UKOIL": "TVC:UKOIL",
    "NAS100": "CAPITALCOM:NAS100",
    "US2000": "TVC:RUT",
    "UK100": "TVC:UKX",
    "JP225": "TVC:NI225",
    "EU50": "TVC:SX5E",
    "FRA40": "TVC:CAC40",
    "HK50": "TVC:HSI",
    "AUS200": "OANDA:AU200AUD",
}
_FX_CODES = {"USD", "EUR", "GBP", "JPY", "AUD", "NZD", "CAD", "CHF", "SEK", "NOK", "SGD", "HKD", "ZAR", "MXN", "TRY", "PLN",
             "CNH", "CZK", "HUF", "DKK"}


def _tradingview_ticker(canonical: str) -> str | None:
    value = str(canonical or "").upper().replace("/", "").replace("-", "")
    if value in _TRADINGVIEW_TICKERS:
        return _TRADINGVIEW_TICKERS[value]
    market = get_market(value)
    if market is not None:
        return market.tradingview
    if len(value) == 6 and value[:3] in _FX_CODES and value[3:] in _FX_CODES:
        return f"OANDA:{value}"
    return None


def _tradingview_price(bid: Any, ask: Any, close: Any, scale: float) -> tuple[Any, Any, Any]:
    """Last price in our unit, with bid and ask only while the last price is still between them."""
    try:
        last = float(close)
    except (TypeError, ValueError):
        return None, None, None
    try:
        low, high = float(bid), float(ask)
        slack = max(high - low, 0.0) * 0.5
        if low > 0 and low <= high and low - slack <= last <= high + slack:
            return last * scale, low * scale, high * scale
    except (TypeError, ValueError):
        pass
    return last * scale, None, None


async def _fetch_tradingview_quote(symbol: str) -> LivePriceQuote | LivePriceFailure:
    """Bid/ask from TradingView's public scanner (the endpoint tradingview-ta uses).

    The source time is the scanner's ``last_bar_update_time``: it can trail the
    market by up to a minute, so the normal freshness gate decides whether the
    quote is usable.  That time belongs to the last price.  The bid and ask can
    stay frozen while the last price moves (30 Dec 2026: gold and NAS100 for over
    40 s, NAS100 0.18% away), so they are used only while they still surround it.  Unofficial endpoint: TRADINGVIEW_QUOTES_ENABLED=0 removes it.
    """
    import requests

    provider = "tradingview"
    breaker = _get_breaker(provider)
    if not breaker.allow():
        return _typed_failure(symbol, provider, "circuit_open", breaker_state=BreakerState.OPEN.value)
    started = time.perf_counter()
    try:
        from services.asset_mapper import quote_scale

        canonical, _, _ = _provider_identity(symbol, provider)
        ticker = _tradingview_ticker(canonical)
        if not ticker:
            return _typed_failure(symbol, provider, "unsupported_symbol", retryable=False)
        response = await asyncio.to_thread(
            requests.post,
            "https://scanner.tradingview.com/global/scan",
            json={"symbols": {"tickers": [ticker]},
                  "columns": ["bid", "ask", "close", "update_mode", "last_bar_update_time"]},
            timeout=5,
        )
        received_at = time.time()
        if not response.ok:
            breaker.record_failure()
            reason = "rate_limit:tradingview" if response.status_code == 429 else f"invalid_response:{response.status_code}"
            return _typed_failure(symbol, provider, reason)
        rows = (response.json() or {}).get("data") or []
        if not rows:
            breaker.record_failure()
            return _typed_failure(symbol, provider, "no_ticker_data")
        bid, ask, close, mode, bar_time = (list(rows[0].get("d") or []) + [None] * 5)[:5]
        if str(mode or "").lower() != "streaming":
            breaker.record_failure()
            return _typed_failure(symbol, provider, f"not_streaming:{mode}")
        price, bid, ask = _tradingview_price(bid, ask, close, quote_scale(canonical, provider))
        quote = _typed_quote(
            symbol=symbol, provider=provider, price=price, bid=bid, ask=ask,
            source_timestamp=bar_time, started=started, received_at=received_at,
            quote_kind=QuoteKind.BID_ASK.value if bid and ask else QuoteKind.TICKER.value,
            market_status="open",
        )
        if isinstance(quote, LivePriceQuote):
            breaker.record_success()
            return replace(quote, provider_symbol=ticker)
        breaker.record_failure()
        return quote
    except Exception as exc:
        breaker.record_failure()
        logger.debug("[price] TradingView quote error for %s: %s", symbol, exc)
        return _typed_failure(symbol, provider, f"provider_error:{type(exc).__name__}")


async def _fetch_okx_quote(symbol: str) -> LivePriceQuote | LivePriceFailure:
    """Fetch live quote from OKX public ticker endpoint.

    OKX is a reliable Railway-compatible fallback for crypto quotes.
    Uses the /api/v5/market/ticker endpoint.
    """
    import requests

    provider = "okx"
    breaker = _get_breaker(provider)
    if not breaker.allow():
        return _typed_failure(symbol, provider, "circuit_open", breaker_state=BreakerState.OPEN.value)
    started = time.perf_counter()
    try:
        canonical, provider_symbol, _ = _provider_identity(symbol, provider)
        compact = canonical.replace("/", "").replace("-", "")
        # OKX uses - separator: BTC-USDT
        base, quote = compact, "USDT"
        for suffix in ("USDT", "USDC", "USD"):
            if compact.endswith(suffix):
                base, quote = compact[: -len(suffix)], suffix
                break
        inst_id = f"{base}-{quote}"
        response = await asyncio.to_thread(
            requests.get,
            "https://www.okx.com/api/v5/market/ticker",
            params={"instId": inst_id},
            timeout=5,
        )
        received_at = time.time()
        payload = response.json() if response.ok else {}
        if not response.ok or str(payload.get("code") or "1") != "0":
            reason = f"invalid_response:{getattr(response, 'status_code', 'unknown')}"
            if not response.ok and response.status_code == 429:
                reason = "rate_limit:okx"
            breaker.record_failure()
            return _typed_failure(symbol, provider, reason)
        data_list = payload.get("data") or []
        if not data_list:
            breaker.record_failure()
            return _typed_failure(symbol, provider, "no_ticker_data")
        row = data_list[0] or {}
        price = row.get("last")
        bid = row.get("bidPx")
        ask = row.get("askPx")
        source_time = row.get("ts")
        quote = _typed_quote(
            symbol=symbol,
            provider=provider,
            price=price,
            bid=bid,
            ask=ask,
            source_timestamp=source_time,
            started=started,
            received_at=received_at,
            quote_kind=QuoteKind.BID_ASK.value if bid and ask else QuoteKind.TICKER.value,
            market_status="open",
        )
        if isinstance(quote, LivePriceQuote):
            breaker.record_success()
            logger.info(
                "[price] okx_live_quote symbol=%s price=%s bid=%s ask=%s instId=%s latency_ms=%s",
                symbol,
                price,
                bid,
                ask,
                inst_id,
                quote.latency_ms,
            )
        else:
            breaker.record_failure()
        return quote
    except Exception as exc:
        breaker.record_failure()
        logger.debug("[price] OKX quote error for %s: %s", symbol, exc)
        return _typed_failure(symbol, provider, f"provider_error:{type(exc).__name__}")


async def _fetch_polygon_quote(symbol: str) -> LivePriceQuote | LivePriceFailure:
    import requests

    provider = "polygon"
    breaker = _get_breaker(provider)
    if not breaker.allow():
        return _typed_failure(symbol, provider, "circuit_open", breaker_state=BreakerState.OPEN.value)
    api_key = os.getenv("POLYGON_API_KEY", "").strip()
    if not api_key:
        return _typed_failure(symbol, provider, "provider_not_configured", retryable=False)
    canonical, provider_symbol, asset_class = _provider_identity(symbol, provider)
    if asset_class not in {"stock", "index"} or not provider_symbol:
        return _typed_failure(symbol, provider, "unsupported_asset_class", retryable=False)
    started = time.perf_counter()
    try:
        response = await asyncio.to_thread(
            requests.get,
            f"https://api.polygon.io/v2/last/trade/{provider_symbol}",
            params={"apiKey": api_key},
            timeout=5,
        )
        received_at = time.time()
        payload = response.json() if response.ok else {}
        row = payload.get("results") or {}
        if not response.ok or not row:
            breaker.record_failure()
            return _typed_failure(
                canonical, provider, f"invalid_response:{getattr(response, 'status_code', 'unknown')}"
            )
        quote = _typed_quote(
            symbol=canonical,
            provider=provider,
            price=row.get("p"),
            source_timestamp=row.get("t"),
            started=started,
            received_at=received_at,
            quote_kind=QuoteKind.TRADE.value,
        )
        if isinstance(quote, LivePriceQuote):
            breaker.record_success()
        else:
            breaker.record_failure()
        return quote
    except Exception as exc:
        breaker.record_failure()
        logger.debug("[price] Polygon typed quote error for %s: %s", symbol, exc)
        return _typed_failure(symbol, provider, f"provider_error:{type(exc).__name__}")


async def _fetch_structured_quote(
    provider: str,
    symbol: str,
    timeout: float,
) -> LivePriceQuote | LivePriceFailure:
    adapter = {
        "coinbase": _fetch_coinbase_quote,
        "okx": _fetch_okx_quote,
        "tradingview": _fetch_tradingview_quote,
        "binance": _fetch_binance_quote,
        "bybit": _fetch_bybit_quote,
        "cryptocompare": _fetch_cryptocompare_quote,
        "metaapi": _fetch_metaapi_quote,
        "fcs": _fetch_fcs_quote,
        "fmp": _fetch_fmp_quote,
        "yahoo": _fetch_yahoo_quote,
        "twelvedata": _fetch_twelvedata_quote,
        "polygon": _fetch_polygon_quote,
        "oanda": _fetch_oanda_quote,
    }.get(provider)
    if adapter is None:
        return _typed_failure(symbol, provider, "adapter_not_registered", retryable=False)
    try:
        return await asyncio.wait_for(adapter(symbol), timeout=timeout)
    except asyncio.TimeoutError:
        return _typed_failure(symbol, provider, "provider_timeout")


# ============================================================================
# Primary API with Circuit Breaker & Failover
# ============================================================================


_FORBIDDEN_PROVIDERS: dict[str, float] = {}
_LAST_GOOD: dict[str, tuple[float, "LivePriceQuote"]] = {}


def _forbidden_until(provider: str) -> float:
    return _FORBIDDEN_PROVIDERS.get(provider, 0.0)


def _env_seconds(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.getenv(name, str(default)) or default))
    except ValueError:
        return default


async def get_live_price_result(
    symbol: str,
    timeout: float = 5.0,
    *,
    require_delivery_freshness: bool = False,
) -> LivePriceQuote | LivePriceFailure:
    """Get a typed quote or a typed terminal failure after provider failover.

    Analysis-only observations such as Yahoo previous close are remembered but
    do not prevent a later provider from supplying a source-timestamped quote.
    """
    if not symbol:
        return LivePriceFailure("", "none", "missing_symbol", retryable=False)

    from services.asset_mapper import canonicalize_symbol

    symbol = canonicalize_symbol(symbol)
    providers = _get_providers_for_asset(symbol)
    analysis_fallback: LivePriceQuote | None = None
    failures: list[LivePriceFailure] = []
    final_policy = FinalQuotePolicy() if require_delivery_freshness else None
    deadline = time.perf_counter() + max(0.1, float(timeout))

    for provider in providers:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            failures.append(_typed_failure(symbol, provider, "overall_timeout_budget_exhausted"))
            break
        if _forbidden_until(provider) > time.monotonic():
            failures.append(_typed_failure(symbol, provider, "skipped_not_entitled", retryable=False))
            continue
        try:
            per_attempt_timeout = max(0.1, min(2.0, remaining))
            result = await _fetch_structured_quote(provider, symbol, timeout=per_attempt_timeout)
            if isinstance(result, LivePriceFailure):
                if str(result.reason).endswith((":401", ":403")):
                    # Not entitled on this plan (production 9 Nov: polygon 403 on every
                    # stock quote): stop spending the quote budget on it for a while.
                    _FORBIDDEN_PROVIDERS[provider] = time.monotonic() + _env_seconds(
                        "PRICE_PROVIDER_FORBIDDEN_COOLDOWN_SECONDS", 1800.0)
                failures.append(result)
                logger.debug(
                    "[price] %s provider=%s failed reason=%s",
                    symbol,
                    provider,
                    result.reason,
                )
                continue

            if result.quote_kind == QuoteKind.PREVIOUS_CLOSE.value or result.source_timestamp is None:
                analysis_fallback = analysis_fallback or result
                logger.info(
                    "[price] %s provider=%s returned analysis-only quote kind=%s",
                    symbol,
                    provider,
                    result.quote_kind,
                )
                continue

            if final_policy is not None:
                max_age = final_policy.max_source_age_seconds.get(str(result.asset_class or "").lower())
                source_age = result.source_age_seconds()
                if (
                    result.is_stale
                    or source_age is None
                    or max_age is None
                    or source_age < -float(final_policy.max_future_clock_skew_seconds)
                    or source_age > float(max_age)
                ):
                    reason = result.stale_reason or (
                        f"source_age_exceeded:{float(source_age):.3f}s>{float(max_age):.3f}s"
                        if source_age is not None and max_age is not None and source_age >= 0
                        else "delivery_freshness_not_satisfied"
                    )
                    failures.append(_typed_failure(symbol, provider, reason))
                    logger.info(
                        "[price] %s provider=%s quote skipped for delivery freshness reason=%s",
                        symbol,
                        provider,
                        reason,
                    )
                    continue

            logger.info(
                "[price] %s price=%s provider=%s latency_ms=%s source_age_ms=%s request_id=%s",
                symbol,
                result.price,
                provider,
                result.latency_ms,
                int(max(0.0, result.source_age_seconds() or 0.0) * 1000),
                result.request_id,
            )
            _LAST_GOOD[symbol] = (time.monotonic(), result)
            return result
        except Exception as e:
            logger.debug("[price] %s: %s error: %s", symbol, provider, e)
            failures.append(_typed_failure(symbol, provider, f"adapter_error:{type(e).__name__}"))

    if analysis_fallback is not None:
        return analysis_fallback
    if not require_delivery_freshness:
        # One slow primary plus rate-limited fallbacks failed every provider for
        # JPM 14 times on 9 Nov while the primary answered seconds earlier. For
        # analysis paths (paper entry checks, tracking) a very recent quote is
        # better than none; delivery-fresh callers never get it.
        cached = _LAST_GOOD.get(symbol)
        if cached is not None and time.monotonic() - cached[0] <= _env_seconds("PRICE_LAST_GOOD_MAX_AGE_SECONDS", 45.0):
            logger.info("[price] %s using last good quote from %s (%.0fs old) after provider failures",
                        symbol, cached[1].provider, time.monotonic() - cached[0])
            return cached[1]
    reasons = ",".join(f"{item.provider}:{item.reason}" for item in failures[-5:]) or "no_provider_attempted"
    logger.warning("[price] All providers failed for %s reasons=%s", symbol, reasons)
    return LivePriceFailure(symbol, "all", f"all_providers_failed:{reasons}")


async def get_live_price_quote(
    symbol: str,
    timeout: float = 5.0,
) -> Optional[LivePriceQuote]:
    """Compatibility wrapper returning ``None`` instead of a typed failure."""
    result = await get_live_price_result(symbol, timeout=timeout)
    return result if isinstance(result, LivePriceQuote) else None


async def get_live_price(
    symbol: str,
    timeout: float = 5.0,
) -> Optional[float]:
    """Get live price with circuit breaker and automatic failover.

    Compatibility wrapper around get_live_price_quote. New final-send code should
    use get_live_price_quote so it can inspect provider metadata.
    """
    quote = await get_live_price_quote(symbol, timeout=timeout)
    return float(quote.price) if quote is not None else None


async def get_cached_price(
    symbol: str,
    max_age_seconds: float = 30.0,
) -> Optional[float]:
    """
    Get price with optional cache.

    Uses Redis cache if available to reduce API calls.
    """
    try:
        from core.redis_state import state

        cache_key = f"live_price:{symbol.upper()}"

        # Try cache first
        cached = await state.cache_get(cache_key)
        if cached:
            import json

            try:
                data = json.loads(cached)
                price = data.get("price")
                ts = data.get("timestamp", 0)

                if price and ts:
                    age = time.time() - ts
                    if age <= max_age_seconds:
                        return float(price)
            except Exception:
                pass

        # Fetch fresh price
        price = await get_live_price(symbol)

        if price:
            # Cache it
            import json

            await state.cache_set(
                cache_key,
                json.dumps({"price": price, "timestamp": time.time()}),
                ex=int(max_age_seconds),
            )

        return price

    except Exception as e:
        logger.debug(f"[price] Cache error: {e}")
        return await get_live_price(symbol)


# Convenience function aliases
get_price = get_live_price
fetch_price = get_live_price


# ============================================================================
# Diagnostic Functions
# ============================================================================


def get_circuit_breaker_status() -> Dict[str, Dict[str, Any]]:
    """Get circuit breaker status for all providers."""
    status = {}

    for name, breaker in _price_breakers.items():
        now = time.time()
        open_remaining = max(0.0, breaker._open_until - now) if breaker._open_until else 0.0

        status[name] = {
            "open": bool(open_remaining > 0),
            "open_remaining_s": open_remaining,
            "failures": len(breaker._failures),
        }

    return status


__all__ = [
    "LivePriceFailure",
    "LivePriceQuote",
    "get_live_price_result",
    "get_live_price_quote",
    "get_live_price",
    "get_cached_price",
    "get_price",
    "fetch_price",
    "get_circuit_breaker_status",
    "_is_crypto",
    "_get_providers_for_asset",
]
