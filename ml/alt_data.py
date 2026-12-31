"""Alternative and market-context data for the model.

Schema v5 series (11 Nov 2026), each used only from the moment it was published:

* ``fear_greed``: Crypto Fear & Greed index (alternative.me), daily at 00:00 UTC,
  scaled 0-1.
* ``hy_credit_spread``: credit stress, the 60-day change of log(IEF / HYG): Treasuries
  against high-yield bonds, positive when credit weakens. It replaced the FRED spread on
  30 Dec 2026: FRED never answered the production server, so every model so far was
  trained on a constant 0 here and none has a split on it.
* ``cot_net_position``: CFTC Commitments of Traders (legacy, futures only),
  non-commercial (speculative) net position / open interest for the asset's
  market. A report dated Tuesday T is released Friday afternoon US time and is
  first used from T + 3 days 21:30 UTC. An FX pair uses base minus quote (USD
  counts as 0), so EURUSD rises when speculators add euro longs.

Market context (30 Dec 2026; the columns existed but were empty, in training or live or both):

* ``dxy_trend`` / ``vix_trend`` / ``us10y_trend`` / ``spx_trend``: change over the last
  ``ML_MACRO_TREND_BARS`` (200) daily closes;
* ``yield_spread``: US 10-year minus 13-week yield, percentage points;
* ``btc_corr``: correlation of daily returns with Bitcoin over 30 common days;
* ``funding_rate`` / ``open_interest_change``: OKX perpetual swap, last settled funding and
  the last full day's change in open interest. OKX serves about 100 days, so older rows stay 0;
* ``minutes_since_high_impact_news`` / ``minutes_until_high_impact_news`` /
  ``news_event_impact_score``: high-impact US releases within a day (0 = none). Nothing kept
  past releases before 30 Dec 2026, so rows from before the first stored event stay 0.

A daily close counts from the next UTC midnight. Training and live scoring read the same
series through ``context_at``; before, live sent 0 where training had real values.

Point-in-time use matters as much as the data: training fills each past row with
the value available *at that row's time* (``fill_frame``); live scoring reads
the same values from a cache the engine refreshes with its macro snapshot
(``refresh`` / ``live_values``), so a scan never waits on these hosts. A missing
or failed series is 0.0, like every other missing feature.
"""
from __future__ import annotations

import bisect
import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

logger = logging.getLogger(__name__)

FEATURES = ("fear_greed", "hy_credit_spread", "cot_net_position")

MACRO_FEATURES = ("dxy_trend", "vix_trend", "us10y_trend", "spx_trend", "yield_spread")
CRYPTO_FEATURES = ("funding_rate", "open_interest_change")
NEWS_FEATURES = ("minutes_since_high_impact_news", "minutes_until_high_impact_news", "news_event_impact_score")
CONTEXT_FEATURES = (*MACRO_FEATURES, *CRYPTO_FEATURES, *NEWS_FEATURES, "btc_corr")
_TREND_SYMBOLS = {"dxy_trend": "DX-Y.NYB", "vix_trend": "^VIX", "us10y_trend": "^TNX", "spx_trend": "^GSPC"}
_CREDIT_BARS = 60
_CORR_DAYS = 30
_NEWS_WINDOW_MINUTES = 1440.0
_DAY = 86400.0

FNG_URL = "https://api.alternative.me/fng/?limit=0&format=json"
COT_URL = "https://publicreporting.cftc.gov/resource/6dca-aqww.json"

# CFTC market name prefixes (legacy futures-only report).
COT_MARKETS = {
    "EUR": "EURO FX - CHICAGO MERCANTILE EXCHANGE",
    "GBP": "BRITISH POUND - CHICAGO MERCANTILE EXCHANGE",
    "JPY": "JAPANESE YEN - CHICAGO MERCANTILE EXCHANGE",
    "CHF": "SWISS FRANC - CHICAGO MERCANTILE EXCHANGE",
    "CAD": "CANADIAN DOLLAR - CHICAGO MERCANTILE EXCHANGE",
    "AUD": "AUSTRALIAN DOLLAR - CHICAGO MERCANTILE EXCHANGE",
    "NZD": "NZ DOLLAR - CHICAGO MERCANTILE EXCHANGE",
    "XAU": "GOLD - COMMODITY EXCHANGE INC.",
    "XAG": "SILVER - COMMODITY EXCHANGE INC.",
    "WTI": "WTI-PHYSICAL - NEW YORK MERCANTILE EXCHANGE",
    "SPX": "E-MINI S&P 500 - CHICAGO MERCANTILE EXCHANGE",
    "NDX": "NASDAQ MINI - CHICAGO MERCANTILE EXCHANGE",
    "DJI": "DJIA x $5 - CHICAGO BOARD OF TRADE",
    "BTC": "BITCOIN - CHICAGO MERCANTILE EXCHANGE",
}
_FX = ("EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD", "USD")
_ASSET_TO_MARKET = {
    "XAUUSD": "XAU", "GOLD": "XAU", "XAGUSD": "XAG", "SILVER": "XAG",
    "WTI": "WTI", "USOIL": "WTI", "BRENT": "WTI", "UKOIL": "WTI",
    "US500": "SPX", "SPX500": "SPX", "NAS100": "NDX", "US100": "NDX", "US30": "DJI",
    "BTCUSDT": "BTC", "BTCUSD": "BTC",
}
_COT_RELEASE_LAG = timedelta(days=3, hours=21, minutes=30)

_lock = threading.Lock()
_series: dict[str, tuple[list[float], list[float]]] = {}  # name -> (epoch seconds available, value)
_loaded_at: dict[str, float] = {}
_retry_at: dict[str, float] = {}  # failed series: no new attempt before this time
_wanted_crypto: dict[str, float] = {}  # assets live scoring asked for; the next refresh loads them
_btc_closes: dict[int, float] = {}  # UTC day number -> BTC close
_corr_cache: dict[str, tuple[int, int, float]] = {}


def _enabled() -> bool:
    return str(os.getenv("ML_ALT_DATA_ENABLED", "1")).strip().lower() in {"1", "true", "yes", "on"}


def _ttl() -> float:
    try:
        return max(600.0, float(os.getenv("ML_ALT_DATA_TTL_SECONDS", "21600") or 21600))
    except ValueError:
        return 21600.0


def _get(url: str, params: dict[str, Any] | None = None, timeout: float = 20.0) -> Any:
    import httpx

    response = httpx.get(url, params=params, timeout=timeout, headers={"User-Agent": "signalrank-ml/1.0"},
                         follow_redirects=True)
    response.raise_for_status()
    return response


def _store(name: str, points: Iterable[tuple[float, float]]) -> None:
    ordered = sorted((float(t), float(v)) for t, v in points)
    with _lock:
        _series[name] = ([t for t, _ in ordered], [v for _, v in ordered])
        _loaded_at[name] = time.time()


def _fresh(name: str) -> bool:
    return name in _series and time.time() - _loaded_at.get(name, 0.0) < _ttl()


def _load_fear_greed() -> None:
    rows = (_get(FNG_URL).json() or {}).get("data") or []
    _store("fear_greed", ((int(r["timestamp"]), float(r["value"]) / 100.0) for r in rows
                          if r.get("timestamp") and r.get("value") is not None))


def _daily_closes(symbol: str) -> dict[int, float]:
    """UTC day number -> close, finished days only (Yahoo chart history, as in the replay).

    One download serves every service for ``ML_ALT_DATA_TTL_SECONDS`` through Redis, and the last
    good copy (up to a week old) is used when Yahoo refuses the request (HTTP 429 after a burst).
    """
    import httpx

    from ml.strategy_discovery import fetch_yahoo

    key = f"signalrankai:ml:daily_closes:{symbol}"
    saved: dict[str, Any] = {}
    state: Any = None
    try:
        from core.redis_state import state

        raw = state.get_sync(key)
        saved = json.loads(raw) if raw else {}
    except Exception:
        logger.debug("[alt_data] shared closes unavailable", exc_info=True)
    stored = {int(day): float(close) for day, close in (saved.get("closes") or {}).items()}
    if len(stored) >= 30 and time.time() - float(saved.get("at") or 0.0) < _ttl():
        return stored
    with httpx.Client(timeout=20.0, headers={"User-Agent": "signalrank-research/1.0"}) as client:
        frame = fetch_yahoo(symbol, "1d", client)
    today = int(time.time() // _DAY)
    out = {int(ts.timestamp() // _DAY): float(close) for ts, close in zip(frame.index, frame["close"])}
    out = {day: out[day] for day in sorted(out)[-1500:] if day < today and out[day] > 0}
    if len(out) < 30:
        if len(stored) >= 30:
            logger.info("[alt_data] %s refused by the source; last good copy used", symbol)
            return stored
        raise ValueError("no_daily_closes")
    if state is not None:
        try:
            state.set_sync(key, json.dumps({"at": time.time(), "closes": out}), ex=7 * 86400)
        except Exception:
            logger.debug("[alt_data] shared closes not saved", exc_info=True)
    return out


def _trend_bars() -> int:
    try:
        return max(5, int(os.getenv("ML_MACRO_TREND_BARS", "200") or 200))
    except ValueError:
        return 200


def _load_trend(name: str) -> None:
    closes = sorted(_daily_closes(_TREND_SYMBOLS[name]).items())
    bars = _trend_bars()
    _store(name, (((day + 1) * _DAY, close / closes[max(0, i - bars + 1)][1] - 1.0)
                  for i, (day, close) in enumerate(closes) if i >= 1))


def _load_yield_spread() -> None:
    ten, bill = _daily_closes("^TNX"), _daily_closes("^IRX")
    _store("yield_spread", (((day + 1) * _DAY, ten[day] - bill[day]) for day in ten.keys() & bill.keys()))


def _load_hy_spread() -> None:
    treasuries, high_yield = _daily_closes("IEF"), _daily_closes("HYG")
    days = sorted(treasuries.keys() & high_yield.keys())
    ratio = [math.log(treasuries[d] / high_yield[d]) for d in days]
    _store("hy_credit_spread", (((days[i] + 1) * _DAY, ratio[i] - ratio[i - _CREDIT_BARS])
                                for i in range(_CREDIT_BARS, len(days))))


def _load_btc() -> None:
    closes = _daily_closes("BTC-USD")
    with _lock:
        _btc_closes.clear()
        _btc_closes.update(closes)
        _corr_cache.clear()
    _store("btc_close", (((day + 1) * _DAY, close) for day, close in closes.items()))


def _load_crypto(asset: str) -> None:
    from ml.strategy_discovery import okx_inst_id

    inst = okx_inst_id(asset)
    if not inst:
        raise ValueError("no_okx_market")
    swap = f"{inst}-SWAP"
    base = os.getenv("ML_OKX_URL") or "https://www.okx.com"
    funding = (_get(f"{base}/api/v5/public/funding-rate-history",
                    {"instId": swap, "limit": 400}, timeout=10.0).json() or {}).get("data") or []
    if not funding:
        raise ValueError("no_swap")
    _store(f"funding_rate:{asset}", ((int(r["fundingTime"]) / 1000.0, float(r["realizedRate"] or r["fundingRate"]))
                                     for r in funding))
    interest = (_get(f"{base}/api/v5/rubik/stat/contracts/open-interest-history",
                     {"instId": swap, "period": "1D", "limit": 100}, timeout=10.0).json() or {}).get("data") or []
    points = sorted((int(r[0]) / 1000.0, float(r[1])) for r in interest)
    _store(f"open_interest_change:{asset}", (
        (points[i][0] + _DAY, max(-1.0, min(1.0, points[i][1] / points[i - 1][1] - 1.0)))
        for i in range(1, len(points)) if points[i - 1][1] > 0))


def set_high_impact_events(event_times: Iterable[float], known_from: float | None = None) -> None:
    """High-impact US release times (epoch seconds). ``known_from``: when recording began."""
    times = sorted({float(t) for t in event_times})
    start = float(known_from) if known_from is not None else (times[0] if times else time.time())
    with _lock:
        _series["news_events"] = (times, [1.0] * len(times))
        _series["news_known_from"] = ([start], [1.0])


def news_values(when: float) -> dict[str, float]:
    """Same meaning live and in training: minutes to the nearest releases, 0 when none within a day."""
    known = _series.get("news_known_from", ([], []))[0]
    times = _series.get("news_events", ([], []))[0]
    if not known or when < known[0]:
        return {}
    index = bisect.bisect_right(times, float(when))
    since = (when - times[index - 1]) / 60.0 if index else math.inf
    until = (times[index] - when) / 60.0 if index < len(times) else math.inf
    nearest = min(since, until)
    return {
        "minutes_since_high_impact_news": round(max(1.0, since), 2) if since <= _NEWS_WINDOW_MINUTES else 0.0,
        "minutes_until_high_impact_news": round(max(1.0, until), 2) if until <= _NEWS_WINDOW_MINUTES else 0.0,
        "news_event_impact_score": round(max(0.0, 1.0 - nearest / 30.0), 6),
    }


def _load_cot(code: str) -> None:
    market = COT_MARKETS[code]
    rows = _get(COT_URL, params={
        "$select": "report_date_as_yyyy_mm_dd,noncomm_positions_long_all,noncomm_positions_short_all,open_interest_all",
        "$where": f"market_and_exchange_names='{market}'",
        "$order": "report_date_as_yyyy_mm_dd",
        "$limit": "5000",
    }).json() or []
    points = []
    for r in rows:
        try:
            day = datetime.fromisoformat(str(r["report_date_as_yyyy_mm_dd"])[:10]).replace(tzinfo=timezone.utc)
            oi = float(r["open_interest_all"])
            if oi <= 0:
                continue
            net = (float(r["noncomm_positions_long_all"]) - float(r["noncomm_positions_short_all"])) / oi
            points.append(((day + _COT_RELEASE_LAG).timestamp(), net))
        except (KeyError, TypeError, ValueError):
            continue
    _store(f"cot:{code}", points)


def _attempt(name: str, loader: Any, force: bool = False) -> bool:
    """Load one series unless it is fresh or failed recently. Never raises."""
    if not force and (_fresh(name) or time.time() < _retry_at.get(name, 0.0)):
        return False
    try:
        loader()
        _retry_at.pop(name, None)
    except Exception as exc:
        # A series that never loaded used to be retried on every engine cycle, each one waiting
        # out the full timeout (FRED, 60 s, every minute until 30 Dec 2026).
        logger.info("[alt_data] %s unavailable error=%s retry_in=600s", name, type(exc).__name__)
        _retry_at[name] = time.time() + 600.0
    return True


def refresh(force: bool = False, crypto_assets: Iterable[str] | None = None,
            budget_seconds: float = 90.0) -> dict[str, int]:
    """Load (or reload after the TTL) every series; returns points per series. Never raises.

    ``crypto_assets``: load funding and open interest for these now (training). Without it, a
    assets live scoring asked for are loaded for at most 30 seconds, so an engine cycle stays short.
    (Until 30 Dec 2026 it was four per call, which left most coins at 0 for 100 minutes after a restart.)
    """
    if not _enabled():
        return {}
    loaders = [("fear_greed", _load_fear_greed), ("hy_credit_spread", _load_hy_spread),
               ("yield_spread", _load_yield_spread), ("btc_close", _load_btc)]
    loaders += [(name, (lambda n=name: _load_trend(n))) for name in _TREND_SYMBOLS]
    loaders += [(f"cot:{code}", (lambda c=code: _load_cot(c))) for code in COT_MARKETS]
    out: dict[str, int] = {}
    for name, loader in loaders:
        _attempt(name, loader, force)
        out[name] = len(_series.get(name, ([], []))[0])
    started = time.monotonic()
    if crypto_assets is None:
        budget_seconds = min(budget_seconds, 30.0)
    for asset in list(crypto_assets if crypto_assets is not None else list(_wanted_crypto)):
        if time.monotonic() - started > budget_seconds:
            break
        if _attempt(f"funding_rate:{asset}", lambda a=asset: _load_crypto(a)):
            time.sleep(0.25)  # OKX statistics allow 5 requests per 2 s
        out[f"funding_rate:{asset}"] = len(_series.get(f"funding_rate:{asset}", ([], []))[0])
    return out


def value_at(name: str, when: float) -> float:
    """Latest value published at or before ``when`` (epoch seconds); 0.0 when none."""
    times, values = _series.get(name, ([], []))
    index = bisect.bisect_right(times, float(when)) - 1
    return float(values[index]) if index >= 0 else 0.0


def cot_codes(asset: str) -> tuple[str | None, str | None]:
    """(base market, quote market) for an asset; None means 'not covered' (or USD)."""
    symbol = str(asset or "").upper().replace("/", "").replace("_", "")
    if symbol in _ASSET_TO_MARKET:
        return _ASSET_TO_MARKET[symbol], None
    if len(symbol) == 6 and symbol[:3] in _FX and symbol[3:] in _FX:
        base, quote = symbol[:3], symbol[3:]
        return (base if base != "USD" else None), (quote if quote != "USD" else None)
    return None, None


def cot_value(asset: str, when: float) -> float:
    base, quote = cot_codes(asset)
    value = value_at(f"cot:{base}", when) if base else 0.0
    if quote:
        value -= value_at(f"cot:{quote}", when)
    return round(value, 6)


def features_at(asset: str, when: float) -> dict[str, float]:
    return {
        "fear_greed": round(value_at("fear_greed", when), 6),
        "hy_credit_spread": round(value_at("hy_credit_spread", when), 6),
        "cot_net_position": cot_value(asset, when),
    }


def _has(name: str, when: float) -> bool:
    times = _series.get(name, ([], []))[0]
    return bool(times) and times[0] <= when


def _crypto_symbol(asset: str) -> str:
    symbol = str(asset or "").upper().replace("/", "").replace("_", "").replace("-", "")
    return symbol if symbol.endswith("USDT") else ""


def context_at(asset: str, when: float) -> dict[str, float]:
    """Market context known at ``when``. A value that is not known is left out, never guessed."""
    if not _enabled():
        return {}
    out = {name: round(value_at(name, when), 6) for name in MACRO_FEATURES if _has(name, when)}
    symbol = _crypto_symbol(asset)
    for name in CRYPTO_FEATURES if symbol else ():
        if _has(f"{name}:{symbol}", when):
            out[name] = round(value_at(f"{name}:{symbol}", when), 8)
    out.update(news_values(when))
    return out


def btc_correlation_points(closes: dict[int, float]) -> list[tuple[float, float]]:
    """(available from, 30-day correlation with Bitcoin) for an asset's daily closes by UTC day."""
    import numpy as np

    days = [d for d in sorted(closes) if d in _btc_closes and closes[d] > 0]
    if len(days) <= _CORR_DAYS:
        return []
    own = np.diff(np.log([closes[d] for d in days]))
    btc = np.diff(np.log([_btc_closes[d] for d in days]))
    points = []
    for end in range(_CORR_DAYS, len(own) + 1):
        a, b = own[end - _CORR_DAYS:end], btc[end - _CORR_DAYS:end]
        value = float(np.corrcoef(a, b)[0, 1]) if a.std() > 0 and b.std() > 0 else 0.0
        points.append(((days[end] + 1) * _DAY, round(value, 6)))
    return points


def _candle_day(candle: dict[str, Any]) -> int | None:
    for key in ("open_time_ms", "timestamp_ms", "timestamp", "time"):
        raw = candle.get(key)
        if raw is None:
            continue
        try:
            if isinstance(raw, str) and not raw.replace(".", "", 1).isdigit():
                stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                raw = (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).timestamp()
            elif isinstance(raw, datetime):
                raw = (raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)).timestamp()
            seconds = float(raw)
        except (TypeError, ValueError):
            continue
        return int((seconds / 1000.0 if seconds > 1e11 else seconds) // _DAY)
    return None


def live_btc_correlation(asset: str, daily_candles: Iterable[Any]) -> float | None:
    """Correlation from the asset's own finished daily candles; None when it cannot be computed."""
    today = int(time.time() // _DAY)
    closes: dict[int, float] = {}
    for candle in daily_candles or []:
        if not isinstance(candle, dict):
            continue
        day = _candle_day(candle)
        try:
            close = float(candle.get("close") or 0.0)
        except (TypeError, ValueError):
            continue
        if day is not None and day < today and close > 0:
            closes[day] = close
    if len(closes) <= _CORR_DAYS or not _btc_closes:
        return None
    key, last = str(asset or "").upper(), max(closes)
    cached = _corr_cache.get(key)
    if cached and cached[:2] == (last, len(closes)):
        return cached[2]
    recent = {d: closes[d] for d in sorted(closes)[-(_CORR_DAYS * 2):]}
    points = btc_correlation_points(recent)
    if not points:
        return None
    _corr_cache[key] = (last, len(closes), points[-1][1])
    return points[-1][1]


def live_context(asset: str) -> dict[str, float]:
    """Current context from the cache only (no network)."""
    symbol = _crypto_symbol(asset)
    if symbol and symbol not in _wanted_crypto and len(_wanted_crypto) < 500:
        _wanted_crypto[symbol] = time.time()
    return context_at(asset, time.time())


async def load_news_history(session_factory: Any) -> int:
    """Training: high-impact US releases from ``economic_events``."""
    from sqlalchemy import text

    async with session_factory() as session:
        rows = (await session.execute(text(
            "SELECT event_date, fetched_at FROM economic_events WHERE currency='USD' AND impact='high' "
            "ORDER BY event_date LIMIT 20000"))).all()
        await session.rollback()

    def seconds(value: datetime) -> float:
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()

    if rows:
        set_high_impact_events([seconds(r[0]) for r in rows], min(seconds(r[1]) for r in rows if r[1]))
    return len(rows)


async def fill_btc_correlation(frame: Any, session_factory: Any) -> Any:
    """Set ``btc_corr`` on the bot's own rows from its daily candles, point in time per row."""
    import asyncio

    import pandas as pd
    from sqlalchemy import text

    await asyncio.to_thread(_attempt, "btc_close", _load_btc)
    if not _btc_closes or not {"asset", "created_at"} <= set(frame.columns):
        return frame
    stamps = pd.to_datetime(frame["created_at"], errors="coerce", utc=True)
    column = list(pd.to_numeric(frame["btc_corr"], errors="coerce").fillna(0.0)) if "btc_corr" in frame.columns \
        else [0.0] * len(frame)
    own = (frame["source_type"].astype(str).ne("external_replay") if "source_type" in frame.columns
           else pd.Series(True, index=frame.index)).to_numpy()
    groups: dict[str, list[int]] = {}
    for index, asset in enumerate(frame["asset"].astype(str)):
        if own[index] and not pd.isna(stamps.iloc[index]):
            groups.setdefault(asset, []).append(index)
    for asset, indexes in groups.items():
        first = min(stamps.iloc[i] for i in indexes).timestamp() - 75 * _DAY
        try:
            async with session_factory() as session:
                rows = (await session.execute(text(
                    "SELECT open_time_ms, close FROM market_candles WHERE symbol=:a AND timeframe='1d' "
                    "AND open_time_ms >= :lo ORDER BY open_time_ms"), {"a": asset, "lo": int(first * 1000)})).all()
                await session.rollback()
        except Exception:
            continue
        points = btc_correlation_points({int(r[0] // 86_400_000): float(r[1]) for r in rows if r[1]})
        times = [p[0] for p in points]
        for i in indexes:
            at = bisect.bisect_right(times, stamps.iloc[i].timestamp()) - 1
            column[i] = points[at][1] if at >= 0 else 0.0
    frame["btc_corr"] = column
    return frame


def live_values(asset: str) -> dict[str, float]:
    """Current values from the cache only (no network): for live feature building."""
    return features_at(asset, time.time())


def fill_frame(frame: Any, *, time_column: str = "created_at", asset_column: str = "asset") -> Any:
    """Set the v5 columns on a training frame, point in time per row. Returns the frame."""
    import pandas as pd

    if not _enabled():
        for column in FEATURES:
            frame[column] = 0.0
        return frame
    crypto = sorted({_crypto_symbol(a) for a in frame[asset_column].astype(str).unique()} - {""}) \
        if asset_column in frame.columns else []
    refresh(crypto_assets=crypto)
    stamps = pd.to_datetime(frame[time_column], errors="coerce", utc=True) if time_column in frame.columns else None
    assets = frame[asset_column].astype(str) if asset_column in frame.columns else None
    values: dict[str, list[float]] = {column: [] for column in FEATURES}
    # Every source gets the same definition: the bot's own rows held 0 here and replay rows real
    # values, which let the model tell the two apart instead of learning from the market.
    context: list[dict[str, float]] = []
    for index in range(len(frame)):
        stamp = stamps.iloc[index] if stamps is not None else None
        if stamp is None or pd.isna(stamp):
            for column in FEATURES:
                values[column].append(0.0)
            context.append({})
            continue
        asset = assets.iloc[index] if assets is not None else ""
        row = features_at(asset, stamp.timestamp())
        context.append(context_at(asset, stamp.timestamp()))
        for column in FEATURES:
            values[column].append(row[column])
    for column in FEATURES:
        frame[column] = values[column]
    for column in (*MACRO_FEATURES, *CRYPTO_FEATURES, *NEWS_FEATURES):
        frame[column] = [row.get(column, 0.0) for row in context]
    return frame
