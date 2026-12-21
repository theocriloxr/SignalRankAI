"""Signals past their time limit are followed to outcome; late shadow rows use coarser bars (21 Dec 2026)."""
import asyncio
from datetime import datetime, timedelta

from engine import beyond_limit
from engine import shadow_outcome_worker as sow


def test_build_row_for_each_ending():
    sig = {"signal_id": "abc", "asset": "eurusd", "timeframe": "15m", "direction": "BUY", "entry": 1.1,
           "stop_loss": 1.09, "take_profit": [1.12, 1.13], "strategy_name": "ICC"}
    for ending in ("expired", "missed_entry", "time_stop"):
        row = beyond_limit.build_row(sig, ending, 1.105)
        assert row["reason"] == f"beyond_limit_{ending}" and row["decision"] == "rejected"
        assert row["meta"]["layer"] == "beyond_limit" and row["meta"]["direction"] == "long"
        assert row["asset"] == "EURUSD" and row["meta"]["take_profit"] == [1.12, 1.13]
    assert beyond_limit.build_row(sig, "sl") is None
    assert beyond_limit.build_row({**sig, "stop_loss": None}, "expired") is None
    assert beyond_limit.build_row({**sig, "direction": "flat"}, "expired") is None


def test_switch_off(monkeypatch):
    monkeypatch.setenv("BEYOND_LIMIT_TRACKING_ENABLED", "0")
    assert asyncio.run(beyond_limit.record({"asset": "X"}, "expired")) == 0


def _bars(start, n, step, path):
    return [{"timestamp": (start + i * step).timestamp() * 1000, "open": p, "high": p + 0.5, "low": p - 0.5,
             "close": p} for i, p in enumerate(path[:n])]


def test_unverifiable_row_is_judged_on_coarser_bars(monkeypatch):
    created = datetime(2026, 12, 18, 10, 0)
    row = {"id": 1, "asset": "BTCUSDT", "timeframe": "5m", "direction": "long", "entry": 100.0,
           "stop_loss": 95.0, "take_profit": [105.0], "created_at": created}
    late_5m = _bars(created + timedelta(days=2), 50, timedelta(minutes=5), [100.0] * 50)  # starts after the row
    coarse_1h = _bars(created - timedelta(hours=2), 30, timedelta(hours=1), [100, 100, 101, 103, 106] + [106] * 25)

    async def fake(asset, tf):
        return late_5m if tf == "5m" else coarse_1h

    monkeypatch.setattr("data.fetcher.async_get_candles", fake)
    out = asyncio.run(sow.ShadowOutcomeWorker(layer="beyond_limit")._evaluate_rows([row]))
    assert out and out[0][1] == "tp3" and out[0][0]["_label_source"] == sow.LABEL_SOURCE_COARSE_CANDLES
    assert sow.label_from_candles(row, late_5m) == sow.UNVERIFIABLE_OUTCOME


def test_funnel_groups_beyond_limit_endings():
    from observability.signal_funnel import gate_outcomes
    rows = [("EURUSD", "beyond_limit_expired", "tp1", "long", str(1.1 + i / 1e4), "1.09", "[1.12]", "2.0")
            for i in range(25)]
    cell = gate_outcomes(rows)["fx"]
    assert "beyond_limit_expired" in cell
