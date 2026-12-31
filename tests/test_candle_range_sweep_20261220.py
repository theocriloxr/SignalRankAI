"""20 Dec 2026: Candle Range Sweep (owner's saved trading videos) and the 0.01-lot risk line."""

from __future__ import annotations

from strategies import candle_range, structure_setups
from signalrank_telegram.tier_signal_formatter import _suggested_size_text

H = 3_600_000
M15 = 900_000


def _c(t, o, h, l, c):
    return {"timestamp": t, "open": o, "high": h, "low": l, "close": c}


def _bullish_chart():
    """15m bars: an earlier flat range, C1 4h range 100-120, C2 sweeps to 97 and closes 103,
    then in C3 price makes a minor swing high at 104.5 and closes through it."""
    t0 = 1_800_000_000_000 - (1_800_000_000_000 % (4 * H)) - 3 * 4 * H  # aligned to 4h, 3 buckets back
    bars = []
    # 16 bars of filler before C1 (one 4h bucket earlier)
    for i in range(16):
        bars.append(_c(t0 - (16 - i) * M15, 104, 105, 103, 104))
    # C1: range 100..110
    for i in range(16):
        lo, hi = (100, 103) if i == 3 else ((117, 120) if i == 9 else (103, 106))
        bars.append(_c(t0 + i * M15, (lo + hi) / 2, hi, lo, (lo + hi) / 2))
    # C2: sweeps to 97 at bar 6, closes 103
    t1 = t0 + 4 * H
    for i in range(16):
        if i == 6:
            bars.append(_c(t1 + i * M15, 101, 101.5, 97, 100.5))
        else:
            bars.append(_c(t1 + i * M15, 102, 103.5, 101, 103 if i == 15 else 102))
    # C3: minor swing high 104.5 then a close through it
    t2 = t1 + 4 * H
    seq = [(102.5, 103.5, 102, 103), (103, 104.5, 102.8, 104), (104, 104.2, 103, 103.2),
           (103.2, 103.6, 102.6, 103), (103, 103.4, 102.5, 102.9), (102.9, 105.2, 102.8, 105)]
    for i, (o, h, l, c) in enumerate(seq):
        bars.append(_c(t2 + i * M15, o, h, l, c))
    bars.append(_c(t2 + len(seq) * M15, 105, 105.3, 104.8, 105.1))  # forming candle
    return bars


def test_bullish_sweep_entry_on_the_shift():
    sig = candle_range.detect(_bullish_chart(), "15m")
    assert sig is not None
    assert sig["side"] == "long"
    assert sig["range_low"] == 100 and sig["range_high"] == 120
    assert sig["sweep_extreme"] == 97
    assert sig["stop"] < 97 and sig["target"] == 120
    assert sig["rr"] >= candle_range.MIN_RR


def test_no_signal_when_sweep_closes_outside_the_range():
    bars = _bullish_chart()
    # make C2 close below C1's low: a breakdown, not a sweep
    for b in bars:
        if b["close"] == 103 and b["open"] == 102:
            b["close"], b["low"] = 99, 98
    assert candle_range.detect(bars, "15m") is None


def test_no_signal_on_unsupported_timeframe():
    assert candle_range.detect(_bullish_chart(), "4h") is None


def test_structure_family_offers_it_as_a_tracked_setup(monkeypatch):
    monkeypatch.setenv("STRUCTURE_SETUPS_MODE", "live")
    setup = structure_setups.candle_range_setup(_bullish_chart(), "15m")
    assert setup and setup["strategy_name"] == "Candle Range Sweep"
    assert setup["direction"] == "LONG" and setup["higher_timeframe"] == "4h"
    assert setup["take_profit"] == [120]


def test_gold_card_states_micro_lot_risk():
    text = _suggested_size_text({"asset": "XAUUSD", "entry": 3720.28, "stop_loss": 3732.0})
    assert "0.01 lot risks about $11.72" in text and "$586" in text


def test_crypto_card_has_no_lot_line():
    # 21 Dec 2026: crypto cards size for a $10 account instead of quoting MT5 lots.
    text = _suggested_size_text({"asset": "BTCUSDT", "entry": 100.0, "stop_loss": 99.0})
    assert "lot" not in text and "Small account" in text
