"""ICC + desk call (owner's ICC Signal Desk, 14 Dec 2026).

The desk picks the side (daily call: long / short / none), ICC on the 5-minute
chart picks the moment, every trade risks 1 to make 2.
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest

from strategies import icc_desk_calls as desk
from strategies import structure_setups as ss
from strategies.icc import ICCParams, run_icc

_REAL_WEEKEND_BLOCK = desk.weekend_block


def _walk(seed: int, n: int = 280):
    rng = random.Random(seed)
    price, out = 100.0, []
    drift = 0.0
    for i in range(n):
        if i % 40 == 0:
            drift = rng.choice((-0.08, 0.08))
        o = price
        c = max(1.0, o + drift + rng.gauss(0, 0.35))
        h = max(o, c) + abs(rng.gauss(0, 0.15))
        l = min(o, c) - abs(rng.gauss(0, 0.15))
        out.append({"open": o, "high": h, "low": l, "close": c})
        price = c
    return out


def _chart_ending_on_signal(side: str | None = None):
    """A seeded random walk cut so its last closed bar is an ICC continuation."""
    for seed in range(400):
        candles = _walk(seed)
        bars = ss._bars(candles)
        for sig in run_icc(bars):
            if sig["bar"] >= 120 and (side is None or sig["side"] == side):
                cut = candles[: sig["bar"] + 1] + [dict(candles[sig["bar"]])]  # + forming bar
                return cut, sig
    raise AssertionError("no ICC signal found in seeded walks")


def _icc(candles):
    return [x for x in ss.detect_setups(candles) if x["strategy_name"] == ss.ICC_NAME]


@pytest.fixture(autouse=True)
def _weekday(monkeypatch):
    monkeypatch.setattr(desk, "weekend_block", lambda now=None: False)


def test_port_follows_the_desk_rules_on_a_long():
    candles, sig = _chart_ending_on_signal("long")
    found = _icc(candles)
    assert found and found[0]["direction"] == "LONG"
    s = found[0]
    assert s["entry"] == pytest.approx(sig["price"])
    assert s["stop"] < s["correction_extreme"] < s["entry"]
    risk = s["entry"] - s["stop"]
    assert s["targets"] == [pytest.approx(s["entry"] + 2 * risk)]  # one take profit at 2R
    assert s["continuation_trigger"] < s["entry"]


def test_port_follows_the_desk_rules_on_a_short():
    candles, _sig = _chart_ending_on_signal("short")
    s = _icc(candles)[0]
    assert s["direction"] == "SHORT"
    risk = s["stop"] - s["entry"]
    assert risk > 0 and s["targets"] == [pytest.approx(s["entry"] - 2 * risk)]


def test_icc_correction_must_come_back_to_the_broken_level():
    # Retest tolerance 0 and a pullback that never reaches the level: no signal.
    candles, sig = _chart_ending_on_signal("long")
    strict = run_icc(ss._bars(candles), ICCParams(retest_tol=-50.0))
    assert not [x for x in strict if x["bar"] == sig["bar"]]


def _offer(monkeypatch, side: str, bias: str | None, tf: str = "5m"):
    monkeypatch.setenv("STRUCTURE_SETUPS_MODE", "auto")
    monkeypatch.delenv("SEGMENT_QUARANTINE_ENABLED", raising=False)
    shadow = []
    monkeypatch.setattr(ss, "_record_shadow", lambda c: shadow.append(c))
    ss._seen.clear()
    calls = {}
    if bias:
        calls["GC"] = {"bias": bias, "score": -2.0, "updated_utc": datetime.now(timezone.utc)}
    desk._set_calls_for_tests(calls)
    candles, _sig = _chart_ending_on_signal(side)
    offered = [c for c in ss.structure_setup_candidates("XAUUSD", tf, {"candles": candles})
               if c["strategy_name"].startswith("ICC")]
    shadowed = [c for c in shadow if c["strategy_name"].startswith("ICC")]
    return offered, shadowed


def test_desk_call_agreeing_offers_the_setup_under_its_own_segment(monkeypatch):
    offered, shadowed = _offer(monkeypatch, "short", "short")
    assert offered and offered[0]["strategy_name"] == ss.ICC_DESK_NAME
    assert offered[0]["desk_call"] == "short" and offered[0]["desk_gate"] == "agrees"
    assert "SELL ONLY" in offered[0]["reasoning"]
    assert shadowed  # still measured


@pytest.mark.parametrize("bias", ["long", "none", None])
def test_against_or_without_a_call_stays_in_shadow(monkeypatch, bias):
    offered, shadowed = _offer(monkeypatch, "short", bias)
    assert offered == []
    assert shadowed and shadowed[0]["strategy_name"] == ss.ICC_NAME


def test_icc_runs_on_the_5_minute_chart_only(monkeypatch):
    offered, shadowed = _offer(monkeypatch, "short", "short", tf="15m")
    assert offered == [] and shadowed == []


def test_weekend_window_keeps_icc_in_shadow(monkeypatch):
    monkeypatch.setattr(desk, "weekend_block", lambda now=None: True)
    offered, shadowed = _offer(monkeypatch, "short", "short")
    assert offered == [] and shadowed and shadowed[0]["desk_gate"] == "weekend"


def test_parse_calls_and_symbol_mapping():
    text = ("# Nano gas desk: each market's daily call.\ncode,bias,score,updated_utc\n"
            "GC,short,-2,2026-12-14T16:10:25Z\nEURUSD,none,-1,2026-12-14T16:10:25Z\n"
            "BAD,maybe,0,2026-12-14T16:10:25Z\nNQ,long,2,not-a-date\n")
    calls = desk.parse_calls(text)
    assert set(calls) == {"GC", "EURUSD"}
    assert calls["GC"]["bias"] == "short" and calls["GC"]["score"] == -2
    assert desk.desk_code("XAUUSD") == "GC" and desk.desk_code("NAS100") == "NQ"
    assert desk.desk_code("BTCUSDT") == "BTC" and desk.desk_code("EURUSD") == "EURUSD"


def test_stale_calls_are_ignored(monkeypatch):
    old = datetime.now(timezone.utc) - timedelta(hours=31)
    desk._set_calls_for_tests({"GC": {"bias": "short", "score": -2.0, "updated_utc": old}})
    assert desk.desk_call("XAUUSD")["bias"] == "stale"
    desk._set_calls_for_tests({})
    assert desk.desk_call("XAUUSD")["bias"] == "missing"


def test_weekend_window_matches_the_desk():
    weekend_block = _REAL_WEEKEND_BLOCK
    fri_18 = datetime(2026, 12, 18, 18, 59, tzinfo=timezone.utc)
    assert weekend_block(fri_18) is False
    assert weekend_block(fri_18 + timedelta(minutes=1)) is True
    assert weekend_block(datetime(2026, 12, 19, 12, tzinfo=timezone.utc)) is True
    assert weekend_block(datetime(2026, 12, 20, 22, 59, tzinfo=timezone.utc)) is True
    assert weekend_block(datetime(2026, 12, 20, 23, 0, tzinfo=timezone.utc)) is False


def test_ml_status_reports_the_serving_models_overfit_line_not_the_last_specialist():
    from ml.lifecycle_status import _dataset_summary

    run = {"lines": [
        "[ml_dataset] rows=12046 required=100",
        "[ml_quality_overfit] train_auc=0.6120 validation_auc=0.5810 gap=0.0310 trees=88",
        "[ml_quality_overfit] train_auc=0.5000 validation_auc=0.5000 gap=0.0000 trees=all",
    ]}
    assert _dataset_summary(run)["overfit"].startswith("train_auc=0.6120")
