"""15 Dec 2026: stock history windows, the desk-call filter and the once-per-release probe."""

from __future__ import annotations

import asyncio
import inspect

import pytest

from data.connectors import polygon_adapter, yfinance_adapter
from engine import desk_call_filter
from strategies import discovered, icc_desk_calls


@pytest.mark.parametrize(
    "multiplier,timespan",
    [(1, "hour"), (4, "hour"), (1, "day"), (5, "minute"), (15, "minute")],
)
def test_polygon_window_covers_discovered_min_bars_for_stocks(multiplier, timespan):
    days = polygon_adapter.lookback_days(multiplier, timespan, discovered.MIN_BARS)
    bar_minutes = multiplier * {"minute": 1, "hour": 60, "day": 390}[timespan]
    per_day = max(1, 390 // bar_minutes)
    trading_days = (days - 10) * 5 // 7  # ten holiday days, then weekends
    assert trading_days * per_day >= discovered.MIN_BARS


def test_polygon_window_is_capped():
    assert polygon_adapter.lookback_days(1, "day", 5000) == 730


def test_yfinance_4h_uses_a_year_of_hourly_bars(monkeypatch):
    calls = []

    def fake_history(symbol, interval, period):
        calls.append((interval, period))
        return None

    monkeypatch.setattr(yfinance_adapter, "yf", object())
    monkeypatch.setattr(yfinance_adapter, "_history", fake_history)
    yfinance_adapter._sync_get_candles_impl("AAPL", "4h", 200)
    assert calls == [("1h", "1y")]


def test_failed_scan_logs_only_required_timeframes():
    from engine import core

    source = inspect.getsource(core)
    block = source[source.index("_required_logged = ["): source.index('reason="no_usable_candles"')]
    assert "required_timeframes" in block and "_required_logged," in block


@pytest.mark.parametrize(
    "direction,bias,expected",
    [
        ("long", "long", "agree"),
        ("short", "long", "against"),
        ("short", "short", "agree"),
        ("long", "none", "stand_down"),
        ("long", "missing", "no_call"),
        ("long", "stale", "no_call"),
        ("", "long", "no_call"),
    ],
)
def test_desk_agreement(direction, bias, expected):
    assert desk_call_filter.agreement(direction, bias) == expected


def _desk(monkeypatch, bias):
    from datetime import datetime, timezone

    icc_desk_calls._set_calls_for_tests(
        {"GC": {"bias": bias, "score": 3.0, "updated_utc": datetime.now(timezone.utc)}}
    )
    monkeypatch.setenv("ICC_DESK_CALLS_ENABLED", "1")


def test_shadow_mode_tags_but_never_blocks(monkeypatch):
    monkeypatch.delenv("DESK_CALL_FILTER_MODE", raising=False)
    _desk(monkeypatch, "short")
    sig = {"asset": "XAUUSD", "direction": "BUY"}
    assert desk_call_filter.annotate(sig) == "against"
    assert sig["desk_call"] == "short"
    assert desk_call_filter.blocks(sig) is False


def test_enforce_blocks_only_against_explicit_call(monkeypatch):
    monkeypatch.setenv("DESK_CALL_FILTER_MODE", "enforce")
    _desk(monkeypatch, "short")
    against = {"asset": "XAUUSD", "direction": "long"}
    agree = {"asset": "XAUUSD", "direction": "short"}
    unmapped = {"asset": "ZZZUSDT", "direction": "long"}
    for sig in (against, agree, unmapped):
        desk_call_filter.annotate(sig)
    assert desk_call_filter.blocks(against) is True
    assert desk_call_filter.blocks(agree) is False
    assert desk_call_filter.blocks(unmapped) is False
    _desk(monkeypatch, "none")
    stand_down = {"asset": "XAUUSD", "direction": "long"}
    desk_call_filter.annotate(stand_down)
    assert desk_call_filter.blocks(stand_down) is False


def test_off_mode_does_nothing(monkeypatch):
    monkeypatch.setenv("DESK_CALL_FILTER_MODE", "off")
    sig = {"asset": "XAUUSD", "direction": "long"}
    assert desk_call_filter.annotate(sig) == ""
    assert "desk_call" not in sig


def test_engine_records_desk_tags_and_refusal_reason():
    from engine import core

    source = inspect.getsource(core)
    assert "_desk_filter.annotate(sig)" in source
    assert "reason=_desk_filter.REASON" in source
    assert '("desk_call", "desk_call_agreement")' in source


def _load_diagnostics():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "scripts" / "deployment_diagnostics.py"
    spec = importlib.util.spec_from_file_location("deployment_diagnostics_t", path)
    module = importlib.util.module_from_spec(spec)
    import sys

    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_send_probe_once_per_release(monkeypatch):
    diag = _load_diagnostics()
    store: set[str] = set()

    class FakeRedis:
        async def set(self, key, value, ex=None, nx=False):
            if nx and key in store:
                return None
            store.add(key)
            return True

        async def aclose(self):
            return None

    import redis.asyncio as redis_asyncio

    monkeypatch.setattr(redis_asyncio, "from_url", lambda *a, **k: FakeRedis())
    monkeypatch.setenv("REDIS_URL", "redis://example.invalid/0")
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "abc123def4567890")
    monkeypatch.delenv("STATE_REDIS_URL", raising=False)
    monkeypatch.delenv("DEPLOYMENT_TELEGRAM_SEND_TEST_EVERY_RUN", raising=False)
    first = asyncio.run(diag._claim_send_test_once())
    second = asyncio.run(diag._claim_send_test_once())
    assert first == (True, "first_for_release")
    assert second == (False, "already_sent_for_release")
    monkeypatch.setenv("RAILWAY_GIT_COMMIT_SHA", "fff000")
    assert asyncio.run(diag._claim_send_test_once())[0] is True


def test_send_probe_without_release_still_sends(monkeypatch):
    diag = _load_diagnostics()
    for name in ("RAILWAY_GIT_COMMIT_SHA", "GIT_COMMIT_SHA", "SOURCE_COMMIT"):
        monkeypatch.delenv(name, raising=False)
    assert asyncio.run(diag._claim_send_test_once()) == (True, "release_unknown")
