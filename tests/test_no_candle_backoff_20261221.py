"""Crypto markets with no usable candles back off instead of being fetched every cycle (21 Dec 2026)."""
from engine import core


def test_backoff_starts_after_streak_and_doubles(monkeypatch):
    core._NO_CANDLE_BACKOFF.clear()
    for _ in range(4):
        core._note_no_candles("XMRUSDT", now=1000.0)
    assert not core._no_candle_backoff_active("XMRUSDT", now=1000.0)
    core._note_no_candles("XMRUSDT", now=1000.0)  # fifth in a row
    assert core._no_candle_backoff_active("XMRUSDT", now=1000.0 + 899)
    assert not core._no_candle_backoff_active("XMRUSDT", now=1000.0 + 901)
    core._note_no_candles("XMRUSDT", now=2000.0)
    assert core._no_candle_backoff_active("XMRUSDT", now=2000.0 + 1799)
    for _ in range(30):
        core._note_no_candles("XMRUSDT", now=3000.0)
    assert not core._no_candle_backoff_active("XMRUSDT", now=3000.0 + 21601)  # capped at 6 h


def test_success_clears_and_non_crypto_never_backs_off():
    core._NO_CANDLE_BACKOFF.clear()
    for _ in range(6):
        core._note_no_candles("TONUSDT", now=1000.0)
        core._note_no_candles("EURUSD", now=1000.0)
        core._note_no_candles("AAPL", now=1000.0)
    assert core._no_candle_backoff_active("TONUSDT", now=1001.0)
    assert not core._no_candle_backoff_active("EURUSD", now=1001.0)
    assert not core._no_candle_backoff_active("AAPL", now=1001.0)
    core._note_candles_ok("TONUSDT")
    assert not core._no_candle_backoff_active("TONUSDT", now=1001.0)


def test_switch_off(monkeypatch):
    core._NO_CANDLE_BACKOFF.clear()
    monkeypatch.setenv("NO_CANDLE_BACKOFF_ENABLED", "0")
    for _ in range(10):
        core._note_no_candles("XMRUSDT", now=1000.0)
    assert not core._no_candle_backoff_active("XMRUSDT", now=1001.0)
