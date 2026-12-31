"""Economic Calendar & Macro News Protector.

Fetches upcoming high-impact economic events and enforces a 30-minute
no-trade buffer around USD red-folder releases.

Providers (in priority order):
    1. Redis/DB cached normalized events
    2. Fair Economy/Forex Factory weekly JSON feed (free, no key)
    3. Finnhub (optional FINNHUB_API_KEY fallback)
    4. Static timing hints when every live source is unavailable

Usage::
    from services.economic_calendar import is_no_trade_zone, fetch_economic_events

    if await is_no_trade_zone("EURUSD"):
        return  # skip signal generation
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Cache — avoid hammering the external APIs every second
# ---------------------------------------------------------------------------
_EVENTS_CACHE: list[dict] = []
_CACHE_FETCHED_AT: Optional[datetime] = None
_CACHE_IS_FALLBACK = False
_CACHE_TTL_SECONDS = max(300, int(os.getenv("ECONOMIC_CALENDAR_CACHE_TTL_SECONDS", "3600") or 3600))
# The static fallback has no event times, so it protects nothing; retry the live feeds soon.
_FALLBACK_RETRY_SECONDS = 300
# The engine calls the gate from an executor thread; a first fetch may wait on two providers.
_SYNC_GATE_TIMEOUT_SECONDS = 20.0
_GATE_WARNING_INTERVAL_SECONDS = 600.0
# None = never warned. A 0.0 start compared against time.monotonic() (seconds
# since boot) suppressed the first warning for ten minutes after a host boot.
_LAST_GATE_WARNING: float | None = None
_REQUEST_TIMEOUT_SECONDS = max(2.0, float(os.getenv("ECONOMIC_CALENDAR_TIMEOUT_SECONDS", "8") or 8))
_FOREX_FACTORY_URL = (
    os.getenv("FOREX_FACTORY_CALENDAR_URL") or "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
).strip()
# The weekly feed stops at Saturday; over the weekend Monday's releases are only in
# next week's feed, so a Sunday scan would otherwise see no upcoming news at all.
_FOREX_FACTORY_NEXT_WEEK_URL = (
    os.getenv("FOREX_FACTORY_NEXT_WEEK_URL") or "https://nfs.faireconomy.media/ff_calendar_nextweek.json"
).strip()

# ---------------------------------------------------------------------------
# Known high-impact USD events (month, day pattern matching)
# Used as a fallback when all APIs are unavailable.
# ---------------------------------------------------------------------------
_FALLBACK_EVENTS: list[dict] = [
    {
        "title": "Non-Farm Payrolls",
        "currency": "USD",
        "impact": "high",
        "description": "First Friday of each month, 13:30 UTC",
    },
    {"title": "CPI", "currency": "USD", "impact": "high", "description": "Usually 2nd–3rd Wednesday, 13:30 UTC"},
    {"title": "FOMC Rate Decision", "currency": "USD", "impact": "high", "description": "~8 times per year, 19:00 UTC"},
    {
        "title": "GDP (Preliminary)",
        "currency": "USD",
        "impact": "high",
        "description": "Last Wednesday of month, 13:30 UTC",
    },
    {
        "title": "Core PCE Price Index",
        "currency": "USD",
        "impact": "high",
        "description": "Last Friday of month, 13:30 UTC",
    },
]

# Symbols affected by USD macro events
_USD_SENSITIVE_SYMBOLS = {
    "EURUSD",
    "GBPUSD",
    "USDJPY",
    "USDCHF",
    "AUDUSD",
    "NZDUSD",
    "USDCAD",
    "XAUUSD",
    "XAGUSD",
    "BTCUSD",
    "BTCUSDT",
    "ETHUSD",
    "ETHUSDT",
    "DXY",
    "US30",
    "US100",
    "NAS100",  # canonical name of US100: it was never matched, so the Nasdaq traded through red news
    "US500",
}

# Pre-trade buffer: no new signals N minutes before and after a red event
NO_TRADE_BUFFER_MINUTES = int(os.getenv("NO_TRADE_BUFFER_MINUTES", "30"))
REDIS_EVENTS_KEY = "signalrankai:economic_events:v1"
# The DB/Redis copies keep just-past events so the blackout after a release still applies.
RECENT_EVENT_HOURS = 2


def _normalize_symbol(symbol: str) -> str:
    """``EUR/USD``, ``eur-usd`` and ``EURUSD`` are the same instrument for the gate."""
    return re.sub(r"[^A-Z0-9]", "", str(symbol or "").upper())
VOLATILITY_BUFFER_MULTIPLIER = float(os.getenv("NEWS_VOLATILITY_BUFFER_MULTIPLIER", "1.0") or 1.0)


async def _load_events_from_redis() -> list[dict]:
    """Load events from the shared Redis cache when available."""
    try:
        from core.redis_state import state

        cached = state.get_sync(REDIS_EVENTS_KEY)
        if cached:
            events = json.loads(cached)
            if not isinstance(events, list):
                return []
            normalized = []
            for event in events:
                if not isinstance(event, dict) or event.get("source") == "fallback":
                    continue  # an old cache may hold the timeless fallback; never reuse it
                item = dict(event)
                raw_time = item.get("event_time")
                if isinstance(raw_time, str) and raw_time:
                    try:
                        item["event_time"] = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
                    except Exception:
                        item["event_time"] = None
                normalized.append(item)
            return normalized
    except Exception as exc:
        logger.debug("[economic_calendar] Redis cache unavailable: %s", exc)
    return []


async def _load_events_from_db() -> list[dict]:
    """Load upcoming economic events from the DB cache when available."""
    try:
        from db.repository import get_economic_events
        from db.session import get_session, run_with_db_retry

        async def _fetch() -> list[dict]:
            async with get_session(priority="background", label="economic_calendar_cache_read") as session:
                events = await get_economic_events(session, hours_ahead=168, hours_behind=RECENT_EVENT_HOURS)
                out = []
                for event in events:
                    impact = str(getattr(event, "impact", "") or "").lower()
                    if impact not in {"high", "medium"}:
                        continue
                    out.append(
                        {
                            "title": getattr(event, "title", ""),
                            "currency": getattr(event, "currency", ""),
                            "impact": impact,
                            "event_time": getattr(event, "event_date", None),
                            "forecast": getattr(event, "forecast", None),
                            "previous": getattr(event, "previous", None),
                            "actual": getattr(event, "actual", None),
                            "source": getattr(event, "source", None) or "db",
                        }
                    )
                return out

        return await run_with_db_retry(_fetch)
    except Exception as exc:
        logger.debug("[economic_calendar] DB cache unavailable: %s", exc)
        return []


# ---------------------------------------------------------------------------
# Fetch from Finnhub
# ---------------------------------------------------------------------------


_FEED_ANSWERED_AT: datetime | None = None
_FINNHUB_DENIED_UNTIL = datetime.min.replace(tzinfo=timezone.utc)


async def _fetch_finnhub(from_dt: datetime, to_dt: datetime) -> list[dict]:
    """Fetch economic calendar from Finnhub API.

    Docs: https://finnhub.io/docs/api/economic-calendar
    """
    global _FINNHUB_DENIED_UNTIL
    api_key = os.getenv("FINNHUB_API_KEY", "")
    if not api_key or datetime.now(timezone.utc) < _FINNHUB_DENIED_UNTIL:
        return []
    url = "https://finnhub.io/api/v1/calendar/economic"
    params = {
        "from": from_dt.strftime("%Y-%m-%d"),
        "to": to_dt.strftime("%Y-%m-%d"),
        "token": api_key,
    }
    try:
        async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT_SECONDS) as client:
            resp = await client.get(url, params=params)
            resp.raise_for_status()
            data = resp.json()
        events = []
        for e in data.get("economicCalendar", []):
            # Finnhub impact: 1=low, 2=medium, 3=high
            impact_raw = int(e.get("impact", 1))
            impact = {1: "low", 2: "medium", 3: "high"}.get(impact_raw, "low")
            if impact != "high":
                continue  # Only gate on red-folder (high) events
            try:
                event_dt = datetime.fromisoformat(e["time"].replace("Z", "+00:00"))
            except Exception:
                continue
            events.append(
                {
                    "title": e.get("event", ""),
                    "currency": e.get("country", "").upper(),
                    "impact": impact,
                    "event_time": event_dt,
                    "source": "finnhub",
                }
            )
        logger.info(f"[economic_calendar] Finnhub returned {len(events)} high-impact events")
        return events
    except httpx.HTTPStatusError as exc:
        # httpx exception text includes the full request URL. Finnhub places
        # its API token in the query string, so log only non-secret evidence.
        status = getattr(exc.response, "status_code", "unknown")
        if status in {401, 403}:
            # The calendar is not part of this key's plan: asking again every few minutes cannot help.
            _FINNHUB_DENIED_UNTIL = datetime.now(timezone.utc) + timedelta(hours=24)
        logger.warning("[economic_calendar] Finnhub fetch failed status=%s", status)
        return []
    except Exception as exc:
        logger.warning(
            "[economic_calendar] Finnhub fetch failed error_type=%s",
            type(exc).__name__,
        )
        return []


async def _fetch_forex_factory(from_dt: datetime, to_dt: datetime) -> list[dict]:
    """Fetch the free weekly calendar feed used by Forex Factory/Fair Economy."""
    global _FEED_ANSWERED_AT
    if not _FOREX_FACTORY_URL:
        return []
    try:
        payload: list = []
        async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT_SECONDS, follow_redirects=True) as client:
            response = await client.get(
                _FOREX_FACTORY_URL,
                headers={"User-Agent": "SignalRankAI/1.0 economic-calendar"},
            )
            response.raise_for_status()
            first = response.json()
            if not isinstance(first, list):
                return []
            payload.extend(first)
            if _FOREX_FACTORY_NEXT_WEEK_URL:
                try:
                    nxt = await client.get(
                        _FOREX_FACTORY_NEXT_WEEK_URL,
                        headers={"User-Agent": "SignalRankAI/1.0 economic-calendar"},
                    )
                    if nxt.status_code == 200 and isinstance(nxt.json(), list):
                        payload.extend(nxt.json())
                except Exception as exc:  # the current week remains authoritative
                    logger.info("[economic_calendar] next-week feed unavailable: %s", type(exc).__name__)

        events: list[dict] = []
        seen: set[tuple[str, str, str]] = set()
        for raw in payload:
            if not isinstance(raw, dict):
                continue
            impact = str(raw.get("impact") or "low").strip().lower()
            if impact not in {"high", "medium"}:
                continue
            raw_time = raw.get("date") or raw.get("event_time") or raw.get("time")
            try:
                event_time = datetime.fromisoformat(str(raw_time).replace("Z", "+00:00"))
                if event_time.tzinfo is None:
                    event_time = event_time.replace(tzinfo=timezone.utc)
                event_time = event_time.astimezone(timezone.utc)
            except Exception:
                continue
            if event_time < from_dt or event_time > to_dt:
                continue
            key = (str(raw.get("title") or ""), str(raw.get("country") or ""), event_time.isoformat())
            if key in seen:
                continue
            seen.add(key)
            events.append(
                {
                    "title": str(raw.get("title") or raw.get("event") or "Economic event"),
                    "currency": str(raw.get("country") or raw.get("currency") or "").upper(),
                    "impact": impact,
                    "event_time": event_time,
                    "forecast": raw.get("forecast"),
                    "previous": raw.get("previous"),
                    "actual": raw.get("actual"),
                    "source": "forex_factory",
                }
            )
        if payload:
            _FEED_ANSWERED_AT = datetime.now(timezone.utc)
        logger.info("[economic_calendar] Forex Factory feed returned %d events", len(events))
        return events
    except Exception as exc:
        logger.warning("[economic_calendar] Forex Factory feed failed: %s", exc)
        return []


def _store_events_in_redis(events: list[dict]) -> None:
    try:
        from core.redis_state import state

        serializable = []
        for event in events:
            item = dict(event)
            event_time = item.get("event_time")
            if isinstance(event_time, datetime):
                item["event_time"] = event_time.isoformat()
            serializable.append(item)
        state.set_sync(REDIS_EVENTS_KEY, json.dumps(serializable), ex=_CACHE_TTL_SECONDS)
    except Exception as exc:
        logger.debug("[economic_calendar] Redis cache write unavailable: %s", exc)


# ---------------------------------------------------------------------------
# Main public API
# ---------------------------------------------------------------------------


async def fetch_economic_events(force_refresh: bool = False) -> list[dict]:
    """Return a list of upcoming high-impact economic events.

    Results are cached for ``_CACHE_TTL_SECONDS`` seconds. ``force_refresh=True`` (the news sync)
    asks the providers first and only falls back to the Redis/DB copies when they fail. Until
    10 Dec 2026 it skipped only the in-process cache and then returned the DB copy whenever it
    held any upcoming event, so rescheduled or newly listed events and released figures were
    not picked up until every stored event had passed.
    """
    global _EVENTS_CACHE, _CACHE_FETCHED_AT, _CACHE_IS_FALLBACK

    now = datetime.now(tz=timezone.utc)
    ttl = _FALLBACK_RETRY_SECONDS if _CACHE_IS_FALLBACK else _CACHE_TTL_SECONDS
    if (
        not force_refresh
        and _CACHE_FETCHED_AT is not None
        and (now - _CACHE_FETCHED_AT).total_seconds() < ttl
        and (_EVENTS_CACHE or not _CACHE_IS_FALLBACK)
    ):
        return _EVENTS_CACHE

    from_dt = now - timedelta(hours=1)
    to_dt = now + timedelta(days=7)

    events: list[dict] = []
    if force_refresh:
        events = await _fetch_forex_factory(from_dt, to_dt)
        if not events:
            events = await _fetch_finnhub(from_dt, to_dt)
        if events:
            _EVENTS_CACHE, _CACHE_FETCHED_AT, _CACHE_IS_FALLBACK = events, now, False
            _store_events_in_redis(events)
            return events

    events = await _load_events_from_redis()
    if events:
        _EVENTS_CACHE, _CACHE_FETCHED_AT, _CACHE_IS_FALLBACK = events, now, False
        return events

    events = await _load_events_from_db()
    if events:
        _EVENTS_CACHE, _CACHE_FETCHED_AT, _CACHE_IS_FALLBACK = events, now, False
        return events

    if not force_refresh:  # a forced refresh already asked the providers above
        events = await _fetch_forex_factory(from_dt, to_dt)
        if not events:
            events = await _fetch_finnhub(from_dt, to_dt)

    if not events and _FEED_ANSWERED_AT is not None and _FEED_ANSWERED_AT >= now:
        # The feed answered and lists nothing important: a quiet week (30 Dec 2026), not a failure.
        _EVENTS_CACHE, _CACHE_FETCHED_AT, _CACHE_IS_FALLBACK = [], now, False
        logger.info("[economic_calendar] the published calendar lists no medium or high impact events ahead")
        return []
    if not events:
        logger.warning("[economic_calendar] All API providers failed; using fallback static list")
        # Emit a synthetic "unknown time" warning record so engine can still
        # see there are events — callers check is_no_trade_zone() which will
        # gracefully return False for events without event_time.
        events = [{**e, "event_time": None, "source": "fallback"} for e in _FALLBACK_EVENTS]
        # Kept in this process for a few minutes only and never shared through Redis:
        # one failed fetch used to leave every process without news protection for an hour.
        _EVENTS_CACHE, _CACHE_FETCHED_AT, _CACHE_IS_FALLBACK = events, now, True
        return events

    _EVENTS_CACHE, _CACHE_FETCHED_AT, _CACHE_IS_FALLBACK = events, now, False
    _store_events_in_redis(events)
    logger.info(f"[economic_calendar] Cache refreshed: {len(events)} events")
    return events


def calendar_status() -> dict[str, object]:
    """Whether the news gate currently has real event times (``fallback`` means it blocks nothing)."""
    sources = sorted({str(e.get("source") or "unknown") for e in _EVENTS_CACHE})
    return {
        "fallback": _CACHE_IS_FALLBACK,
        "events": len(_EVENTS_CACHE),
        "timed_events": sum(1 for e in _EVENTS_CACHE if e.get("event_time") is not None),
        "sources": sources,
        "fetched_at": _CACHE_FETCHED_AT.isoformat() if _CACHE_FETCHED_AT else None,
    }


_FIAT = {"USD", "EUR", "GBP", "JPY", "CHF", "AUD", "NZD", "CAD", "CNY", "CNH", "SEK", "NOK", "HUF", "PLN", "CZK",
         "DKK", "MXN", "ZAR", "SGD", "HKD", "TRY", "THB", "ILS"}
_INDEX_CURRENCY = {"GER40": "EUR", "GER30": "EUR", "EU50": "EUR", "FRA40": "EUR", "NTH25": "EUR", "UK100": "GBP",
                   "JP225": "JPY", "AUS200": "AUD", "HK50": "CNY", "SWI20": "CHF",
                   "ESP35": "EUR", "IT40": "EUR", "SGP30": "SGD"}


def event_currencies(symbol: str) -> set[str]:
    """Currencies whose high-impact releases move ``symbol`` (24 Nov 2026).

    Until now only USD events counted, so EURGBP, AUDCAD, GER40 or JP225 traded straight through
    their own central-bank decisions and data. FX pairs follow both legs, indices their home
    currency (US indices USD), metals and USD-quoted crypto USD. ``NEWS_WINDOW_ALL_CURRENCIES=0``
    restores the USD-only rule.
    """
    sym = _normalize_symbol(symbol)
    if str(os.getenv("NEWS_WINDOW_ALL_CURRENCIES", "1")).strip().lower() not in {"1", "true", "yes", "on"}:
        return {"USD"} if sym in _USD_SENSITIVE_SYMBOLS else set()
    out: set[str] = {"USD"} if sym in _USD_SENSITIVE_SYMBOLS else set()
    if len(sym) == 6 and sym[:3] in _FIAT | {"XAU", "XAG", "XPT", "XPD"} and sym[3:] in _FIAT:
        out |= {c for c in (sym[:3], sym[3:]) if c in _FIAT}
    if sym in _INDEX_CURRENCY:
        out.add(_INDEX_CURRENCY[sym])
    if sym.startswith("US") and sym[2:].isdigit():
        out.add("USD")
    return out


def _surprise(event: dict) -> Optional[str]:
    """``above``/``below``/``inline`` when the feed carries both actual and forecast."""
    def num(v):
        try:
            return float(re.sub(r"[^0-9.\-]", "", str(v))) if v not in (None, "") else None
        except ValueError:
            return None
    actual, forecast = num(event.get("actual")), num(event.get("forecast"))
    if actual is None or forecast is None:
        return None
    return "above" if actual > forecast else "below" if actual < forecast else "inline"


async def news_window_event(
    symbol: str,
    dt: Optional[datetime] = None,
    buffer_minutes: int = NO_TRADE_BUFFER_MINUTES,
) -> Optional[dict]:
    """The high-impact event (in a currency that moves ``symbol``) whose buffer it is inside, or None.

    Returns ``{"title", "currency", "event_time", "minutes_from_event", ...}`` (negative before the release).
    """
    currencies = event_currencies(symbol)
    if not currencies:
        return None
    now = dt or datetime.now(tz=timezone.utc)
    for event in await fetch_economic_events():
        if event.get("currency") not in currencies or event.get("impact") != "high":
            continue
        event_time: Optional[datetime] = event.get("event_time")
        if event_time is None:
            continue
        if event_time.tzinfo is None:
            event_time = event_time.replace(tzinfo=timezone.utc)
        delta = (now - event_time).total_seconds()
        if abs(delta) <= buffer_minutes * 60:
            return {"title": str(event.get("title") or "high-impact news"), "event_time": event_time.isoformat(),
                    "currency": event.get("currency"), "minutes_from_event": round(delta / 60.0, 1),
                    "forecast": event.get("forecast"), "previous": event.get("previous"),
                    "actual": event.get("actual"), "surprise": _surprise(event)}
    return None


def news_window_event_sync(
    symbol: str,
    dt: Optional[datetime] = None,
    buffer_minutes: int = NO_TRADE_BUFFER_MINUTES,
) -> Optional[dict]:
    """Thread-safe wrapper for ``news_window_event``; None when the calendar cannot be read."""
    try:
        from utils.async_runner import run_sync

        return run_sync(news_window_event(symbol, dt, buffer_minutes), timeout=_SYNC_GATE_TIMEOUT_SECONDS)
    except Exception:
        return {"title": "calendar unavailable"} if is_no_trade_zone_sync(symbol, dt, buffer_minutes) else None


async def is_no_trade_zone(
    symbol: str,
    dt: Optional[datetime] = None,
    buffer_minutes: int = NO_TRADE_BUFFER_MINUTES,
) -> bool:
    """Return True if ``symbol`` is within the no-trade buffer around a high-impact event.

    Only applies to symbols in ``_USD_SENSITIVE_SYMBOLS``.  The buffer window is
    [event_time - buffer_minutes, event_time + buffer_minutes].

    Args:
        symbol:         Canonical symbol (e.g. ``"EURUSD"``).
        dt:             The datetime to check.  Defaults to ``now(UTC)``.
        buffer_minutes: Override the buffer window.  Defaults to env
                        ``NO_TRADE_BUFFER_MINUTES`` (30).
    """
    if _normalize_symbol(symbol) not in _USD_SENSITIVE_SYMBOLS:
        return False

    now = dt or datetime.now(tz=timezone.utc)
    events = await fetch_economic_events()

    for event in events:
        if event.get("currency") != "USD":
            continue
        if event.get("impact") != "high":
            continue
        event_time: Optional[datetime] = event.get("event_time")
        if event_time is None:
            continue
        # Make sure both datetimes are timezone-aware
        if event_time.tzinfo is None:
            event_time = event_time.replace(tzinfo=timezone.utc)
        delta = abs((now - event_time).total_seconds())
        if delta <= buffer_minutes * 60:
            logger.warning(
                f"[economic_calendar] NO-TRADE ZONE: {symbol} is within {buffer_minutes}min"
                f" of '{event['title']}' at {event_time.isoformat()} "
                f"(Δ={delta:.0f}s)"
            )
            return True
    return False


async def high_impact_usd_times() -> list[float]:
    """Epoch seconds of the known high-impact USD releases."""
    out = []
    for event in await fetch_economic_events():
        when = event.get("event_time")
        if event.get("currency") == "USD" and event.get("impact") == "high" and isinstance(when, datetime):
            out.append((when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp())
    return out


async def get_macro_news_context(now: Optional[datetime] = None) -> dict[str, object]:
    """Return macro-news timing features for ML and gating.

    Exposes the latest and next high-impact USD event in minutes, plus a
    normalized pressure score that can be fed into score calibration and ML.
    """
    ref_now = now or datetime.now(tz=timezone.utc)
    events = await fetch_economic_events()
    closest_past: Optional[dict] = None
    closest_future: Optional[dict] = None
    past_delta_min: Optional[float] = None
    future_delta_min: Optional[float] = None

    for event in events:
        if event.get("currency") != "USD" or event.get("impact") != "high":
            continue
        event_time: Optional[datetime] = event.get("event_time")
        if event_time is None:
            continue
        if event_time.tzinfo is None:
            event_time = event_time.replace(tzinfo=timezone.utc)
        delta_min = (ref_now - event_time).total_seconds() / 60.0
        if delta_min >= 0:
            if past_delta_min is None or delta_min < past_delta_min:
                past_delta_min = delta_min
                closest_past = event
        else:
            future_min = abs(delta_min)
            if future_delta_min is None or future_min < future_delta_min:
                future_delta_min = future_min
                closest_future = event

    buffer_min = max(1.0, float(NO_TRADE_BUFFER_MINUTES))
    pressure = 0.0
    if future_delta_min is not None:
        pressure = max(pressure, max(0.0, 1.0 - (future_delta_min / buffer_min)))
    if past_delta_min is not None:
        pressure = max(pressure, max(0.0, 1.0 - (past_delta_min / buffer_min)))

    return {
        "minutes_since_high_impact_news": float(past_delta_min) if past_delta_min is not None else None,
        "minutes_until_high_impact_news": float(future_delta_min) if future_delta_min is not None else None,
        "last_high_impact_news_title": str((closest_past or {}).get("title") or "") if closest_past else "",
        "next_high_impact_news_title": str((closest_future or {}).get("title") or "") if closest_future else "",
        "news_event_impact_score": float(max(0.0, min(1.0, pressure))),
    }


def is_no_trade_zone_sync(
    symbol: str,
    dt: Optional[datetime] = None,
    buffer_minutes: int = NO_TRADE_BUFFER_MINUTES,
) -> bool:
    """Synchronous wrapper for ``is_no_trade_zone``, safe from any thread.

    The engine loop runs in an executor thread, where ``asyncio.get_event_loop()``
    raises; the old wrapper swallowed that and returned False, so the blackout
    never applied there. The shared runner works from any thread and is bounded.
    When the gate cannot be evaluated it still lets trading continue (existing
    policy), but says so in the log instead of failing silently.
    """
    try:
        from utils.async_runner import run_sync

        return bool(run_sync(is_no_trade_zone(symbol, dt, buffer_minutes), timeout=_SYNC_GATE_TIMEOUT_SECONDS))
    except Exception as exc:
        global _LAST_GATE_WARNING
        if _LAST_GATE_WARNING is None or time.monotonic() - _LAST_GATE_WARNING >= _GATE_WARNING_INTERVAL_SECONDS:
            _LAST_GATE_WARNING = time.monotonic()
            logger.warning("[economic_calendar] news gate unavailable, not blocking %s: %s", symbol, type(exc).__name__)
        return False


async def get_upcoming_events_summary(hours_ahead: int = 24) -> str:
    """Return a human-readable summary of upcoming high-impact events.

    Suitable for appending to signal messages or bot admin reports.
    """
    events = await fetch_economic_events()
    now = datetime.now(tz=timezone.utc)
    cutoff = now + timedelta(hours=hours_ahead)
    upcoming = []
    for e in events:
        et = e.get("event_time")
        if et is None:
            continue
        if et.tzinfo is None:
            et = et.replace(tzinfo=timezone.utc)
        if now <= et <= cutoff:
            upcoming.append(e)

    if not upcoming:
        return ""

    lines = ["⚠️ <b>Upcoming High-Impact Events</b>"]
    for e in sorted(upcoming, key=lambda x: x["event_time"]):
        et = e["event_time"]
        lines.append(f"  • {e['title']} ({e['currency']}) — {et.strftime('%d %b %H:%M')} UTC")
    return "\n".join(lines)


async def get_volatility_buffer_info() -> dict:
    """Return SL/position adjustments for current high-impact news windows."""
    if VOLATILITY_BUFFER_MULTIPLIER <= 1.0:
        return {"active": False, "sl_multiplier": 1.0, "position_reducer": 1.0, "event": None}
    now = datetime.now(tz=timezone.utc)
    events = await fetch_economic_events()
    for event in events:
        if event.get("currency") != "USD" or event.get("impact") != "high":
            continue
        event_time = event.get("event_time")
        if event_time is None:
            continue
        if event_time.tzinfo is None:
            event_time = event_time.replace(tzinfo=timezone.utc)
        if abs((now - event_time).total_seconds()) <= NO_TRADE_BUFFER_MINUTES * 60:
            return {
                "active": True,
                "sl_multiplier": VOLATILITY_BUFFER_MULTIPLIER,
                "position_reducer": 1.0 / VOLATILITY_BUFFER_MULTIPLIER,
                "event": event,
            }
    return {"active": False, "sl_multiplier": 1.0, "position_reducer": 1.0, "event": None}
