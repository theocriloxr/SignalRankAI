"""Every asset class in the owner's broker list, and the faults found while adding them (30 Dec 2026)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from core.asset_registry import resolve_asset_spec
from core.market_catalog import (
    extended_scan_list, extended_symbols, get_market, looks_like_pair, rows, usual_spread_bp,
)

UTC = timezone.utc


@pytest.mark.parametrize("symbol", extended_symbols())
def test_every_new_market_has_one_class_everywhere(symbol):
    from core.asset_class_key import canonical_asset_class
    from data import fetcher
    from engine.price_fetcher import get_asset_class

    klass = {"forex": "fx"}.get(resolve_asset_spec(symbol).asset_class, resolve_asset_spec(symbol).asset_class)
    tests = {"crypto": fetcher.is_crypto, "fx": fetcher.is_fx, "commodity": fetcher.is_commodity,
             "index": fetcher.is_index, "stock": fetcher.is_stock}
    assert [name for name, test in tests.items() if test(symbol)] == [klass]
    assert fetcher.get_asset_type(symbol) == canonical_asset_class(symbol) == get_asset_class(symbol) == klass


def test_all_folders_of_the_broker_list_are_covered():
    symbols = set(extended_symbols())
    assert {"XPTUSD", "XPDUSD", "COPPER", "NATGAS"} <= symbols
    assert {"COFFEE", "COCOA", "SUGAR", "COTTON", "ORANGEJUICE"} <= symbols
    assert {"ESP35", "IT40", "NTH25", "SWI20", "SGP30"} <= symbols
    assert {"SPY", "GLD", "USDZAR", "USDTRY", "USDCNH"} <= symbols


def test_six_letter_names_are_not_currency_pairs():
    assert looks_like_pair("EURUSD") and looks_like_pair("XAUUSD")
    assert not any(looks_like_pair(name) for name in ("COPPER", "COFFEE", "COTTON", "NATGAS", "CORN"))


def test_gold_coin_is_crypto_and_share_tickers_are_not_gas():
    from data.fetcher import is_commodity, is_stock

    assert not is_commodity("XAUTUSDT")
    assert is_commodity("NG=F") and not is_commodity("NGG") and is_stock("NGG")


def test_corn_is_never_requested_under_the_name_of_the_etf():
    from data.connectors.yfinance_adapter import _normalize_symbol
    from services.asset_mapper import map_symbol

    assert _normalize_symbol("CORN") == map_symbol("CORN", "yfinance") == "ZC=F"
    assert map_symbol("CORN", "fmp") is None and map_symbol("CORN", "polygon") is None


def test_sessions_follow_each_exchange():
    from data.market_hours import get_market_session_status as status

    day = lambda hour: datetime(2026, 12, 29, hour, 0, tzinfo=UTC)  # noqa: E731
    assert status("COFFEE", day(14)).is_open and not status("COFFEE", day(2)).is_open
    assert status("CORN", day(4)).is_open and not status("CORN", day(14)).is_open
    assert status("SGP30", day(3)).is_open and not status("SGP30", day(14)).is_open
    assert not status("COCOA", datetime(2026, 12, 26, 14, tzinfo=UTC)).is_open


def test_gap_counts_trading_time_only():
    from market.data_quality_certification import _is_expected_closure, _missing_bars
    from core.asset_classes import AssetClass

    ms = lambda *a: int(datetime(2026, 12, *a, tzinfo=UTC).timestamp() * 1000)  # noqa: E731
    overnight = (ms(28, 18), ms(29, 9))
    assert _is_expected_closure(*overnight, AssetClass.COMMODITY, symbol="COFFEE", interval_seconds=3600)
    hole = (ms(29, 11), ms(29, 16))
    assert not _is_expected_closure(*hole, AssetClass.COMMODITY, symbol="COFFEE", interval_seconds=3600)
    assert _missing_bars(*hole, 3_600_000, "COFFEE") == 4
    assert _missing_bars(ms(28, 17), ms(29, 11), 3_600_000, "COFFEE") < 5  # not the whole night


def test_sydney_nights_are_not_missing_data():
    from market.data_quality_certification import _is_expected_closure
    from core.asset_classes import AssetClass

    ms = lambda *a: int(datetime(2026, 12, *a, tzinfo=UTC).timestamp() * 1000)  # noqa: E731
    assert _is_expected_closure(ms(29, 5), ms(29, 23), AssetClass.INDEX, symbol="AUS200")
    assert not _is_expected_closure(ms(28, 23), ms(29, 4), AssetClass.INDEX, symbol="AUS200")  # midday hole
    assert not _is_expected_closure(ms(29, 15), ms(29, 19), AssetClass.EQUITY, symbol="AAPL")


def test_cent_quoted_markets_state_pip_value_in_dollars():
    from engine.order_plan import pip_spec

    corn, copper = pip_spec("CORN"), pip_spec("COPPER")
    assert corn.contract == pytest.approx(50.0) and corn.quote == "USD"
    assert copper.contract == pytest.approx(25000.0)
    assert pip_spec("US2000").contract == 1.0


def test_live_quotes_use_the_candle_unit():
    from data.get_live_price import _tradingview_price, _tradingview_ticker
    from services.asset_mapper import quote_scale

    assert _tradingview_ticker("CORN") and quote_scale("CORN", "tradingview") == 100
    assert quote_scale("EURUSD", "tradingview") == 1
    price, bid, ask = _tradingview_price(4.34, 4.36, 4.35, 100)
    assert (price, bid, ask) == pytest.approx((435.0, 434.0, 436.0))


def test_frozen_bid_and_ask_do_not_replace_the_last_price():
    from data.get_live_price import _tradingview_price

    assert _tradingview_price(3500.0, 3500.4, 3510.0, 1) == (3510.0, None, None)
    assert _tradingview_price(3500.0, 3500.4, 3500.2, 1) == (3500.2, 3500.0, 3500.4)
    assert _tradingview_price(1, 2, None, 1) == (None, None, None)


def test_futures_candles_are_restated_at_spot(monkeypatch):
    from data import spot_basis

    hour = 1_798_671_600
    futures = {hour: (3537.4, 3534.5), hour - 3600: (3530.0, 3536.0)}
    ratio = spot_basis.ratio_from_bars({"time": hour + 900, "open": 3523.98, "previous_close": None}, futures)
    assert ratio == pytest.approx(0.99621, abs=1e-5)
    # Yahoo is ten minutes late: early in the hour only the previous close can be compared.
    late = spot_basis.ratio_from_bars({"time": hour + 60, "open": 3524.0, "previous_close": 3522.6},
                                      {hour - 3600: (3530.0, 3536.0)})
    assert late == pytest.approx(3522.6 / 3536.0)
    # Natural gas: another contract, 11% away. Never adjusted.
    assert spot_basis.ratio_from_bars({"time": hour, "open": 3.09, "previous_close": None}, {hour: (2.766, 2.77)}) is None

    monkeypatch.setattr(spot_basis, "spot_ratio", lambda name, contract: 0.99)
    bar = {"timestamp": 1, "open": 100.0, "high": 110.0, "low": 90.0, "close": 105.0, "volume": 7.0}
    assert spot_basis.to_spot("XAUUSD", "GC=F", [bar])[0]["close"] == pytest.approx(103.95)
    assert spot_basis.to_spot("XAUUSD", "GC=F", [bar])[0]["volume"] == 7.0
    assert spot_basis.to_spot("EURUSD", "EURUSD=X", [bar]) == [bar]
    assert spot_basis.to_spot("GC=F", "GC=F", [bar]) == [bar]


def test_spot_ratio_survives_a_failed_measurement(monkeypatch):
    from data import spot_basis

    monkeypatch.setattr(spot_basis, "_enabled", lambda: True)
    monkeypatch.setattr(spot_basis, "_SAMPLES", {})
    monkeypatch.setattr(spot_basis, "_NEXT_TRY", {})
    monkeypatch.setattr(spot_basis, "_stored", lambda symbol, value=None: value)
    monkeypatch.setattr(spot_basis, "_futures_hours", lambda contract: {3600: (100.0, 100.0)})
    monkeypatch.setattr(spot_basis, "_spot_hour", lambda symbol: {"time": 3700, "open": 99.5})
    assert spot_basis.spot_ratio("XAUUSD", "GC=F") == pytest.approx(0.995)
    monkeypatch.setattr(spot_basis, "_NEXT_TRY", {})

    def broken(symbol):
        raise RuntimeError("offline")

    monkeypatch.setattr(spot_basis, "_spot_hour", broken)
    assert spot_basis.spot_ratio("XAUUSD", "GC=F") == pytest.approx(0.995)


def test_wide_spread_on_a_tight_stop_is_refused(monkeypatch):
    from engine import core as engine_core

    for name in ("QUALITY_MIN_SCORE", "QUALITY_MIN_RR", "QUALITY_MIN_ML_PROB"):
        monkeypatch.setenv(name, "0")
    monkeypatch.setenv("QUALITY_MAX_STOP_LOSS_PCT", "50")
    assert usual_spread_bp("USDZAR") > 0 and not usual_spread_bp("EURUSD")

    def verdict(stop):
        return engine_core._production_quality_gate(
            {"asset": "USDZAR", "asset_class": "fx", "timeframe": "1h", "direction": "long", "entry": 18.0,
             "stop_loss": stop, "take_profit": 18.6, "score": 95.0, "rr_estimate": 2.0})[1]

    assert "quality_spread" in str(verdict(17.97))
    assert "quality_spread" not in str(verdict(17.5))


def test_extended_list_skips_what_is_already_scanned(monkeypatch):
    names = extended_scan_list(["EURUSD", "XPTUSD", "SPY"])
    assert "XPTUSD" not in names and "SPY" not in names and "COFFEE" in names
    monkeypatch.setenv("ENGINE_EXTENDED_MARKETS", "0")
    assert extended_scan_list([]) == []


def test_observation_accepts_added_and_removed_markets():
    from engine.universe_observation import capture_universe_observation, considered_sources

    considered = ["BTCUSDT", "EURUSD", "XAUUSD", "COFFEE"]
    sources, candidates = considered_sources(["BTCUSDT", "USDCUSDT"], ["EURUSD"], ["XAUUSD", "BTCUSDT"], considered)
    assert "USDCUSDT" not in candidates and set(candidates) == set(considered)
    capture_universe_observation(
        sources=sources, stages={"candidates": candidates, "profile_filtered": considered, "market_open": considered,
                                 "eligible": considered, "scheduled": considered, "selected": ["BTCUSDT", "COFFEE"]},
        discovery_source="legacy_provider_discovery", profile_filter_applied=False, universe_cap=20, batch_size=6,
        selection_policy="engine-class-round-robin-v2")


def test_indicators_without_a_value_do_not_void_the_input():
    from engine.adaptive.runtime import _computed_indicators

    assert _computed_indicators({"rsi": 50.0, "sma_200": float("nan"), "trend": "up"}) == {"rsi": 50.0, "trend": "up"}
    assert _computed_indicators(None) == {}


def test_learning_loop_retries_soon_when_the_database_is_busy(monkeypatch):
    from engine.adaptive import learning, lifecycle

    class AnalyticsWorkDeferred(Exception):
        pass

    calls = []
    stop = asyncio.Event()

    class Worker:
        async def run_once(self):
            calls.append(1)
            if len(calls) == 1:
                raise AnalyticsWorkDeferred
            stop.set()
            return {}

    monkeypatch.setattr(learning, "AdaptiveLearningWorker", Worker)
    monkeypatch.setattr(lifecycle, "_DEFERRED_RETRY_SECONDS", 0.01)
    monkeypatch.setenv("ADAPTIVE_LEARNING_STARTUP_DELAY_SECONDS", "0")
    asyncio.run(asyncio.wait_for(lifecycle.adaptive_learning_loop(stop), timeout=5))
    assert len(calls) == 2


def test_quiet_news_week_is_an_answer_not_a_failure(monkeypatch):
    from services import economic_calendar as calendar

    async def nothing(*args, **kwargs):
        return []

    async def quiet(*args, **kwargs):
        calendar._FEED_ANSWERED_AT = datetime.now(UTC) + timedelta(seconds=1)
        return []

    for name in ("_load_events_from_redis", "_load_events_from_db", "_fetch_finnhub"):
        monkeypatch.setattr(calendar, name, nothing)
    monkeypatch.setattr(calendar, "_EVENTS_CACHE", [])
    monkeypatch.setattr(calendar, "_CACHE_FETCHED_AT", None)
    monkeypatch.setattr(calendar, "_CACHE_IS_FALLBACK", False)
    monkeypatch.setattr(calendar, "_FEED_ANSWERED_AT", None)
    monkeypatch.setattr(calendar, "_fetch_forex_factory", quiet)
    refresh = calendar.fetch_economic_events
    assert asyncio.run(refresh()) == [] and calendar.calendar_status()["fallback"] is False
    monkeypatch.setattr(calendar, "_CACHE_FETCHED_AT", None)
    monkeypatch.setattr(calendar, "_FEED_ANSWERED_AT", None)
    monkeypatch.setattr(calendar, "_fetch_forex_factory", nothing)
    asyncio.run(refresh())
    assert calendar.calendar_status()["fallback"] is True


def test_catalogue_rows_are_complete():
    for market in rows("commodity", "index"):
        assert market.yahoo and market.bounds[0] < market.bounds[1] and get_market(market.symbol) is market
