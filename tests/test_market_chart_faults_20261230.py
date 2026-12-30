"""False alarms that kept metals, oil, indices and 4h coins out of the scan (30 Dec 2026)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from market.data_quality_certification import certify_market_candles


def candle(moment):
    return {"timestamp": int(moment.timestamp() * 1000), "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0,
            "volume": 10.0}


def hourly(count, skip=(), start=datetime(2026, 11, 2, tzinfo=timezone.utc)):
    return [candle(start + timedelta(hours=i)) for i in range(count) if i not in skip]


def session(zone, opened, bars, minutes, days=40, start=datetime(2026, 10, 1)):
    out = []
    for n in range(days):
        day = start + timedelta(days=n)
        if day.weekday() < 5:
            first = datetime(day.year, day.month, day.day, *opened, tzinfo=ZoneInfo(zone)).astimezone(timezone.utc)
            out += [candle(first + timedelta(minutes=minutes * k)) for k in range(bars)]
    return out


@pytest.mark.parametrize("skip,usable", [
    ((), True),
    (range(50, 59), True),  # nine lost hours long ago, as on 24 Dec
    (range(50, 70), False),  # too much missing
    ((190,), False),  # recent
])
def test_only_a_short_old_hole_is_forgiven(skip, usable):
    result = certify_market_candles(hourly(200, skip), asset_class="crypto", timeframe="1h", symbol="BTCUSDT")
    assert result.usable is usable and result.quarantined is not usable
    assert result.session_gap_count == len(skip)


@pytest.mark.parametrize("symbol,zone,opened,bars,minutes,timeframe", [
    ("US500", "America/New_York", (9, 30), 7, 60, "1h"),
    ("GER40", "Europe/Berlin", (9, 0), 9, 60, "1h"),
    ("JP225", "Asia/Tokyo", (0, 0), 1, 1440, "1d"),
    ("US30", "America/New_York", (0, 0), 1, 1440, "1d"),
])
def test_stored_cash_index_charts_are_usable(symbol, zone, opened, bars, minutes, timeframe):
    result = certify_market_candles(session(zone, opened, bars, minutes, days=80), asset_class="index",
                                    timeframe=timeframe, provider="postgres_cache", symbol=symbol)
    assert result.usable and result.feed_type == "cash_index"


def test_round_the_clock_index_prices_of_unknown_origin_are_still_refused():
    result = certify_market_candles(hourly(60), asset_class="index", timeframe="1h", provider="postgres_cache",
                                    symbol="US500")
    assert result.quarantined and "ambiguous_index_feed_type" in result.reasons


def test_charts_refused_for_holes_are_still_saved():
    import strategies

    raw = {"1h": {"candles": hourly(200, range(50, 70)), "indicators": {}},
           "4h": {"candles": [{**c, "high": 1.0} for c in hourly(60)], "indicators": {}}}
    certified = strategies._certified_strategy_market_data("BTCUSDT", "crypto", raw)
    assert certified == {}
    assert set(strategies._saveable_market_data(certified, raw)) == {"1h"}  # impossible prices are not


def test_a_hole_in_the_store_is_refilled_once(monkeypatch):
    from engine.adaptive import candle_store as store

    queued = []
    monkeypatch.setattr(store._QUEUE, "put_nowait", queued.append)
    monkeypatch.setattr(store, "ensure_local_drain", lambda: False)
    monkeypatch.setattr(store, "_capture_history_limit", lambda: 60)
    monkeypatch.setattr(store, "_LAST_SNAPSHOT", {})
    monkeypatch.setattr(store, "_LAST_REFILL", {})
    data = {"1d": {"candles": hourly(200), "source": "yfinance_connector"}}
    store.enqueue_market_snapshot("XAUUSD", data)
    data["1d"]["refill_history"] = True
    store.enqueue_market_snapshot("XAUUSD", data)
    store.enqueue_market_snapshot("XAUUSD", data)
    assert [len(q["candles"]) for q in queued] == [60, 200]


@pytest.mark.parametrize("provider_answers", [True, False])
def test_stored_charts_with_holes_go_to_the_provider_first(monkeypatch, provider_answers):
    from data import market_data as md

    start = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=199)
    stored = hourly(200, range(150, 170), start=start)
    asked = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def commit(self):
            return None

    async def recent(*_, **__):
        return stored

    async def provider(_asset, timeframe):
        asked.append(timeframe)
        return hourly(200, start=start) if provider_answers else []

    monkeypatch.setattr(md, "get_session", lambda *_, **__: Session())
    monkeypatch.setattr(md, "get_recent_candles", recent)
    monkeypatch.setattr(md, "async_get_candles", provider)
    monkeypatch.setattr(md, "validate_price_sanity", lambda *_: True)
    monkeypatch.setattr(md, "_stored_candles_refused", lambda *_: True)
    monkeypatch.setattr(md, "_yf_available", lambda: False)  # no network in tests

    async def no_overlay(*_):
        return {}

    monkeypatch.setattr(md, "_tradingview_indicators", no_overlay)
    out = asyncio.run(md.fetch_market_data_cached("XAUUSD", ["1h"]))
    assert asked == ["1h"]
    assert len(out["1h"]["candles"]) == (200 if provider_answers else 180)
    assert bool(out["1h"].get("refill_history")) is provider_answers
