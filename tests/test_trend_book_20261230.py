"""Crypto Trend paper book, long-run veto, proof line and the calendar-based news pause (30 Dec 2026)."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services import trend_book as tb


def bars(closes, start=1000, spread=1.0):
    out, previous = [], closes[0]
    for i, close in enumerate(closes):
        out.append((start + i, previous, max(previous, close) + spread, min(previous, close) - spread, close))
        previous = close
    return out


FLAT = [100.0] * 40


def test_buys_the_open_after_a_breakout_and_sells_after_the_ten_day_low():
    series = bars(FLAT + [110, 120, 130, 140, 150, 160, 170, 180, 190, 200, 210, 220, 230, 240, 250, 260, 150, 149])
    coin = {"day": series[39][0]}
    events = tb.advance(coin, series)
    assert [e["type"] for e in events] == ["entering", "leaving", "closed"]
    trade = events[-1]
    assert trade["day"] == series[41][0] and trade["entry"] == 110.0  # next open, not the breakout close
    assert trade["exit"] == 150.0 and trade["exit_day"] == series[57][0]
    risk = 2 * tb._atr(series, 40)
    assert trade["r"] == pytest.approx((150 - 110) / risk - tb.COST * 110 / risk, abs=1e-3)
    assert coin["open"] is None and coin["day"] == series[-1][0]


def test_the_stop_costs_one_r_plus_costs_and_a_gap_costs_more():
    series = bars(FLAT + [110, 111, 90])
    trade = tb.advance({"day": series[39][0]}, series)[-1]
    assert trade["type"] == "closed" and -1.2 < trade["r"] < -1.0
    gapped = series[:-1] + [(series[-1][0], 80.0, 81.0, 79.0, 80.0)]
    assert tb.advance({"day": series[39][0]}, gapped)[-1]["exit"] == 80.0


def test_a_day_is_played_once_and_day_by_day_equals_all_at_once():
    series = bars(FLAT + [110, 120, 130, 90, 91, 92, 140, 150, 160, 90])
    whole, steps = {"day": series[39][0]}, {"day": series[39][0]}
    all_events = tb.advance(whole, series)
    one_by_one = [e for end in range(41, len(series) + 1) for e in tb.advance(steps, series[:end])]
    assert all_events == one_by_one and whole == steps
    assert tb.advance(whole, series) == []


def test_no_future_bar_changes_a_decision():
    series = bars(FLAT + [110, 120])
    decided = tb.advance({"day": series[39][0]}, series[:41])
    changed = series[:41] + [(series[41][0], 1.0, 2.0, 0.5, 1.0)]
    assert tb.advance({"day": series[39][0]}, changed)[:1] == decided


def test_the_record_starts_with_the_first_run_and_ignores_older_breakouts():
    series = bars(FLAT + [110, 120])
    state: dict = {}
    assert tb.update(state, {"BTC": series, "ETH": []}, now=1042 * 86400.0) == []
    assert state["coins"] == {"BTC": {"day": 1041}} and state["closed"] == []
    assert "No trade has closed yet" in tb.book_text(state)
    tb.update(state, {"BTC": bars(FLAT + [110, 120, 130])}, now=1043 * 86400.0)
    assert "🟢 BTC near 130.00" in tb.book_text(state)
    tb.update(state, {"BTC": bars(FLAT + [110, 120, 130, 140, 60])}, now=1045 * 86400.0)
    text = tb.book_text(state)
    assert len(state["closed"]) == 1 and "1 trade closed, 0 won" in text


def test_the_text_is_honest():
    text = tb.book_text({})
    for said in ("paper", "Only 29% won", "Losing year", "not proven", "can lose money", "No real orders"):
        assert said in text


def test_fetch_refuses_stale_or_broken_history(monkeypatch):
    import ml.strategy_discovery as discovery

    today = int(tb.time.time() // tb.DAY)

    def frame(days):
        return discovery._frame([(d * tb.DAY * 1000, 1.0, 2.0, 0.5, 1.5, 1.0) for d in days])

    monkeypatch.setattr(discovery, "fetch_binance", lambda *a: frame([]))
    for days, good in ((range(today - 60, today + 1), True), (range(today - 60, today - 2), False),
                       ([d for d in range(today - 60, today) if d != today - 9], False)):
        monkeypatch.setattr(discovery, "fetch_okx", lambda *a, days=days: frame(days))
        found = tb.fetch_bars("BTC", None)
        assert bool(found) is good
    monkeypatch.setattr(discovery, "fetch_okx", lambda *a: frame(range(today - 60, today + 1)))
    assert tb.fetch_bars("BTC", None)[-1][0] == today - 1  # today's unfinished bar is never used


def test_a_pass_is_saved_and_the_owner_hears_only_about_events(monkeypatch):
    saved: dict = {}
    today = int(tb.time.time() // tb.DAY)

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def execute(self, _sql, params):
            if "value" in params:
                saved["value"] = params["value"]
            return SimpleNamespace(scalar=lambda: saved.get("value"))

        async def commit(self):
            return None

        rollback = commit

    messages = []

    async def post(chat, text):
        messages.append((chat, text))
        return True

    monkeypatch.setattr(tb, "_session", lambda *_: Session())
    monkeypatch.setattr(tb, "COINS", ("BTC",))
    monkeypatch.setattr(tb, "SLOW", ())
    monkeypatch.setattr("services.daily_pick_preview.recipient", lambda: 7)
    monkeypatch.setattr(tb, "fetch_bars", lambda *_: bars(FLAT, start=today - 41))
    assert asyncio.run(tb.run_once(post=post)) == [] and messages == []
    monkeypatch.setattr(tb, "fetch_bars", lambda *_: bars(FLAT + [110], start=today - 41))
    assert [e["type"] for e in asyncio.run(tb.run_once(post=post))] == ["entering"]
    assert messages[0][0] == 7 and "BTC: new 20-day high" in messages[0][1]
    assert asyncio.run(tb.run_once(post=post)) == [] and len(messages) == 1
    assert "BTC near 110.00" in asyncio.run(tb.load_text())


def test_nothing_here_can_reach_a_broker_or_the_signal_pipeline():
    import ast
    from pathlib import Path

    names = {alias.name if isinstance(node, ast.Import) else node.module
             for node in ast.walk(ast.parse(Path(tb.__file__).read_text(encoding="utf-8")))
             if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names}
    assert not [n for n in names if n and any(w in n for w in ("broker", "mt5", "bybit", "execution", "engine"))]


@pytest.mark.parametrize("asset,strategy,allowed", [
    ("BTCUSDT", "MACD Momentum", False),  # loses over 198,000 trades
    ("BTCUSDT", "EMA Trend", True),  # unproven, not losing
    ("US500", "MACD Momentum", True),  # not covered by the study
])
def test_the_optional_veto_refuses_a_setup_that_loses_over_years(monkeypatch, asset, strategy, allowed):
    from engine import core
    from services import segment_evidence

    snapshot = {"computed_at": tb.time.time(), "segments": {f"{strategy.lower()}|1h|short": {"n": 5000, "wins": 4500}}}
    monkeypatch.setattr("db.session.is_db_configured", lambda: True)
    monkeypatch.setitem(core._SEGMENT_SNAPSHOT_CACHE, "snapshot", snapshot)
    monkeypatch.setitem(core._SEGMENT_SNAPSHOT_CACHE, "at", tb.time.monotonic())
    signal = {"asset": asset, "strategy_name": strategy, "timeframe": "1h", "direction": "short", "entry": 100.0,
              "stop_loss": 101.0, "take_profit": [98.0]}
    assert segment_evidence.evaluate(signal, snapshot["segments"]).allowed
    monkeypatch.delenv("LONG_RUN_VETO_ENABLED", raising=False)
    assert asyncio.run(core._segment_quarantine_gate(signal))[0] is True  # off until the owner chooses it
    monkeypatch.setenv("LONG_RUN_VETO_ENABLED", "1")
    ok, reason = asyncio.run(core._segment_quarantine_gate(signal))
    assert ok is allowed and ("long_run_record" in reason) is (not allowed)


def test_cards_say_how_proven_a_setup_is(monkeypatch):
    from signalrank_telegram.tier_signal_formatter import _proof_line

    assert "loses money" in _proof_line({"asset": "BTCUSDT", "strategy_name": "MACD Momentum", "timeframe": "1h"})
    assert "not proven" in _proof_line({"asset": "BTCUSDT", "strategy_name": "EMA Trend", "timeframe": "4h"})
    assert "none yet" in _proof_line({"asset": "GER40", "strategy_name": "MACD Momentum", "timeframe": "15m"})
    monkeypatch.setenv("SIGNAL_PROOF_LINE_ENABLED", "0")
    assert _proof_line({"asset": "BTCUSDT", "strategy_name": "EMA Trend", "timeframe": "4h"}) == ""


def _regime_at(monkeypatch, moment, events, *, fallback=False):
    from engine import regime
    from services import economic_calendar as calendar

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment

    async def fetched(*_, **__):
        return events

    monkeypatch.setattr(regime, "datetime", Clock)
    monkeypatch.setattr(calendar, "datetime", Clock)
    monkeypatch.setattr(calendar, "fetch_economic_events", fetched)
    monkeypatch.setattr(calendar, "_EVENTS_CACHE", events)
    monkeypatch.setattr(calendar, "_CACHE_IS_FALLBACK", fallback)
    return regime.RegimeDetector()


WEDNESDAY = datetime(2026, 12, 30, 20, 30, tzinfo=timezone.utc)
FED = {"title": "FOMC", "currency": "USD", "impact": "high", "event_time": WEDNESDAY - timedelta(minutes=90)}
LATER = {**FED, "event_time": WEDNESDAY + timedelta(days=2)}


@pytest.mark.parametrize("asset", ["EURUSD", "BTCUSDT", "AAPL", "WTI"])
def test_the_wednesday_pause_needs_a_real_release(monkeypatch, asset):
    assert _regime_at(monkeypatch, WEDNESDAY, [FED])._check_news_regime(asset) is True
    assert _regime_at(monkeypatch, WEDNESDAY, [LATER])._check_news_regime(asset) is False


def test_without_real_calendar_times_the_old_pause_stays(monkeypatch):
    assert _regime_at(monkeypatch, WEDNESDAY, [])._check_news_regime("BTCUSDT") is True
    assert _regime_at(monkeypatch, WEDNESDAY, [{**FED, "event_time": None}], fallback=True)._check_news_regime("AAPL") is True


def test_outside_the_usual_hours_nothing_changed(monkeypatch):
    noon = WEDNESDAY.replace(hour=12)
    assert _regime_at(monkeypatch, noon, [{**FED, "event_time": noon}])._check_news_regime("BTCUSDT") is False


def test_state_is_plain_json():
    state: dict = {}
    tb.update(state, {"BTC": bars(FLAT)}, now=1040 * 86400.0)
    tb.update(state, {"BTC": bars(FLAT + [110, 120, 80])}, now=1043 * 86400.0)
    assert json.loads(json.dumps(state)) == state and state["closed"][0]["coin"] == "BTC"


def test_metals_and_indices_use_the_slower_rule():
    assert tb.rule("XAUUSD") == tb.rule("US500") == (55, 20, 0.0008) and tb.rule("BTC") == (20, 10, 0.0015)
    assert not set(tb.SLOW) & {"EURUSD", "WTI", "NATGAS"}
    series = bars([100.0] * 30 + [120.0] + [100.0] * 30 + [110.0, 125.0])  # 110 beats 20 days but not 55
    coin = {"day": series[59][0]}
    events = tb.advance(coin, series, plan=tb.rule("XAUUSD"))
    assert [(e["type"], e["price"]) for e in events] == [("entering", 125.0)]


def test_index_days_follow_the_home_calendar_and_skip_sunday_stubs(monkeypatch):
    from zoneinfo import ZoneInfo

    import data.connectors as connectors

    today = datetime.now(timezone.utc).date()

    def rows(zone, count=120, last=1):
        days = [today - timedelta(days=n) for n in range(count, last - 1, -1)]
        return [{"timestamp": datetime(d.year, d.month, d.day, tzinfo=ZoneInfo(zone)).timestamp() * 1000, "open": 1.0,
                 "high": 2.0, "low": 0.5, "close": 1.5} for d in days if d.weekday() != 5]

    monkeypatch.setattr(connectors, "yfinance_get_candles", lambda *_: rows("Asia/Tokyo"))
    found = tb.fetch_slow_bars("JP225")
    dates = [datetime(1970, 1, 1).date() + timedelta(days=b[0]) for b in found]
    assert dates and all(d.weekday() < 5 for d in dates) and dates[-1] < today
    monkeypatch.setattr(connectors, "yfinance_get_candles", lambda *_: rows("Asia/Tokyo", last=12))
    assert tb.fetch_slow_bars("JP225") == []  # stale


def test_a_postponed_pass_runs_again_within_minutes(monkeypatch):
    waits, stop = [], asyncio.Event()

    async def busy():
        raise RuntimeError("database busy")

    async def wait_for(waiter, timeout):
        waiter.close()
        waits.append(timeout)
        stop.set()

    monkeypatch.setattr(tb, "run_once", busy)
    monkeypatch.setattr(tb.time, "time", lambda: 20817 * 86400.0 + 7200)
    monkeypatch.setattr(tb.asyncio, "wait_for", wait_for)
    asyncio.run(tb.trend_book_loop(stop))
    assert waits == [120.0]
