"""Signal funnel per asset class on /readyz (10 Dec 2026)."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from observability import signal_funnel as sf

ROOT = Path(__file__).resolve().parents[1]


def test_summary_groups_by_class_and_ranks_rejections(monkeypatch):
    classes = {"EURUSD": "fx", "BTCUSDT": "crypto", "XAUUSD": "commodities", "US500": "indices", "AAPL": "stocks"}
    monkeypatch.setattr(sf, "asset_class", lambda a: classes.get(a, "other"))
    out = sf.summarise(
        [("EURUSD", "rejected", "ml probability N below N", 40), ("EURUSD", "rejected", "news blackout", 10),
         ("EURUSD", "issued", "", 2), ("XAUUSD", "rejected", "spread too wide", 5), ("US500", "skipped", None, 3)],
        [("EURUSD", 2), ("BTCUSDT", 1)], [("EURUSD", 9, 1), ("AAPL", 0, 4)])
    assert out["fx"]["candidates"] == 52 and out["fx"]["issued"] == 2 and out["fx"]["signals_24h"] == 2
    assert out["fx"]["top_rejections"][0] == {"reason": "ml probability N below N", "n": 40}
    assert out["fx"]["deliveries_ok_24h"] == 9 and out["fx"]["deliveries_failed_24h"] == 1
    assert out["indices"]["top_rejections"] == [{"reason": "skipped", "n": 3}]
    assert out["stocks"]["deliveries_failed_24h"] == 4 and out["crypto"]["candidates"] == 0
    assert sf.normalise_reason("score 61.5 < 70") == "score N < N"


def test_snapshot_never_blocks_and_warms_in_background(monkeypatch):
    calls = []

    async def fake_compute():
        calls.append(1)
        return {"decision_rows": 1, "by_class": {}}

    monkeypatch.setattr(sf, "_compute", fake_compute)
    monkeypatch.setattr(sf, "_CACHE", {})
    monkeypatch.setattr(sf, "_TASK", None)

    async def run():
        first = sf.cached_snapshot()
        await asyncio.sleep(0.01)
        return first, sf.cached_snapshot()

    first, second = asyncio.run(run())
    assert first == {"detail": "warming"} and second["decision_rows"] == 1 and calls == [1]
    assert sf.cached_snapshot()["decision_rows"] == 1  # outside a loop: cached copy, no error


def test_readyz_funnel_is_informational():
    source = (ROOT / "railway_main.py").read_text(encoding="utf-8")
    block = source[source.index("# Signal funnel per asset class"):source.index("# News learning (10 Dec 2026)")]
    assert block.count('"ok": True, "required": False') == 2


def test_compute_runs_on_real_postgres():
    if not os.getenv("DATABASE_URL", "").startswith("postgresql"):
        pytest.skip("requires a PostgreSQL test database")
    from db.session import dispose_engine_for_event_loop

    async def run():
        try:
            return await sf._compute()
        finally:
            await dispose_engine_for_event_loop()

    out = asyncio.run(run())
    assert set(out) == {"decision_rows", "decision_window_since", "by_class", "step_errors",
                        "no_usable_candles_by_asset", "no_candles_provider_errors", "discovered_strategies"}
    assert out["step_errors"] == {}


def test_gate_outcomes_flags_gates_that_block_winners_or_protect():
    win = [("EURUSD", "ml_filter", "tp3", "long", 1.0, 0.99, "1.02", None)] * 70
    loss = [("EURUSD", "ml_filter", "sl", "long", 1.0, 0.99, "1.02", None)] * 30
    bad = [("NAS100", "ultra:Score 70 < 80", "sl", "long", 100, 99, "102", None)] * 80
    bad += [("NAS100", "ultra:Score 70 < 80", "tp3", "long", 100, 99, "102", None)] * 10
    out = sf.gate_outcomes(win + loss + bad)
    assert out["fx"]["ml_filter"]["verdict"] == "blocking_winners"
    assert out["indices"]["ultra"]["verdict"] == "protecting"
    assert sf.gate_outcomes(win[:5]) == {}


def test_outcomes_and_no_candles_run_on_real_postgres():
    if not os.getenv("DATABASE_URL", "").startswith("postgresql"):
        pytest.skip("requires a PostgreSQL test database")
    from db.session import dispose_engine_for_event_loop

    async def run():
        try:
            return await sf._compute_outcomes(), await sf._compute()
        finally:
            await dispose_engine_for_event_loop()

    outcomes, funnel = asyncio.run(run())
    assert "by_class" in outcomes and funnel["step_errors"] == {}
    assert isinstance(funnel["no_usable_candles_by_asset"], dict)


def test_discovered_forward_counts_distinct_days_and_strategy():
    rows = [("EURUSD", "discovered_strategy_shadow", "tp1", "long", 1.0, 0.99, "1.02", "1.5", "disc_a", f"2026-12-0{d}")
            for d in (1, 1, 1, 2)]
    rows += [("EURUSD", "ml_filter", "sl", "long", 1.0, 0.99, "1.02", None, "x", "2026-12-01")]
    out = sf.discovered_forward(rows)
    assert list(out) == ["EURUSD|disc_a"]
    assert out["EURUSD|disc_a"]["n"] == 4 and out["EURUSD|disc_a"]["distinct_days"] == 2
    assert sf.discovered_state()["mode"] in {"off", "shadow", "live"} or "error" in sf.discovered_state()
