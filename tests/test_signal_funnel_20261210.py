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
                        "no_usable_candles_by_asset", "no_candles_provider_errors", "discovered_strategies",
                        "candles_by_class_tf"}
    assert out["step_errors"] == {}


def test_gate_outcomes_flags_gates_that_block_winners_or_protect():
    # distinct setups (each refused setup counts once, 21 Dec 2026)
    win = [("EURUSD", "ml_filter", "tp3", "long", 1.0 + i / 1e4, 0.99, "1.02", None) for i in range(70)]
    loss = [("EURUSD", "ml_filter", "sl", "long", 1.1 + i / 1e4, 0.99, "1.02", None) for i in range(30)]
    bad = [("NAS100", "ultra:Score 70 < 80", "sl", "long", 100 + i / 10, 99, "102", None) for i in range(80)]
    bad += [("NAS100", "ultra:Score 70 < 80", "tp3", "long", 200 + i / 10, 99, "102", None) for i in range(10)]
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


def test_format_report_explains_each_market_in_plain_words():
    snap = {"decision_rows": 100, "decision_window_since": "2026-12-14T00:00:00",
            "by_class": {"fx": {"candidates": 90, "issued": 0, "deliveries_ok_24h": 0,
                                "top_rejections": [{"reason": "ml_filter", "n": 50}]}},
            "refused_setup_outcomes": {"tracked_rows": 500, "by_class": {"fx": {
                "ml_filter": {"n": 400, "win_rate": 0.196, "breakeven": 0.266, "mean_r": -0.26, "verdict": "protecting"},
                "discovered_strategy_shadow": {"n": 155, "win_rate": 0.70, "breakeven": 0.49, "mean_r": 0.43,
                                               "verdict": "blocking_winners"}}}},
            "discovered_strategies": {"mode": "shadow", "states": {"shadow": 3}}}
    text = "\n".join(sf.format_report(snap))
    assert "fx: 90 decisions, 0 issued" in text
    assert "protecting you" in text and "refusing WINNERS" in text
    assert "blocked winners" in text and "mode shadow" in text
    assert "Still computing" in "\n".join(sf.format_report({"detail": "warming"}))


def test_funnel_command_is_owner_only_and_registered():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    src = (root / "signalrank_telegram" / "owner_commands.py").read_text()
    body = src[src.index("async def funnel_command"):src.index("async def ml_status_command")]
    assert "_is_strict_owner" in body
    bot = (root / "signalrank_telegram" / "bot.py").read_text()
    assert 'CommandHandler("funnel"' in bot and 'CommandHandler("why_no_signals"' in bot


def test_candles_by_class_flags_assets_below_the_discovered_minimum():
    out = sf.candles_by_class([("AAPL", "1h", 120, 150, 10), ("MSFT", "1h", 200, 200, 5), ("BTCUSDT", "1h", 200, 200, 7)])
    assert out["stocks"]["1h"]["assets_below_200"] == ["AAPL"] and out["stocks"]["1h"]["scans"] == 15
    assert out["crypto"]["1h"]["assets_below_200"] == []


def test_gate_outcomes_counts_each_refused_setup_once_and_needs_days():
    from observability.signal_funnel import gate_outcomes
    # one winning setup re-refused on 50 cycles must not count as 50 wins
    same = [("AAPL", "ml_filter", "tp1", "long", "100", "99", "[102]", "2.0", "s", "2026-12-18")] * 50
    losers = [("AAPL", "ml_filter", "sl", "long", str(110 + i), str(109 + i), "[112]", "-1.0", "s", "2026-12-18")
              for i in range(25)]
    cell = gate_outcomes(same + losers)["stocks"]["ml_filter"]
    assert cell["n"] == 26 and cell["n_logged"] == 75 and cell["distinct_days"] == 1
    assert cell["mean_r"] < 0
    # clear winners on a single day stay "undecided": one day is one market move
    wins = [("AAPL", "ml_filter", "tp1", "long", str(100 + i), str(99 + i), "[102]", "2.0", "s", "2026-12-18")
            for i in range(60)]
    assert gate_outcomes(wins)["stocks"]["ml_filter"]["verdict"] == "undecided"
    spread = [("AAPL", "ml_filter", "tp1", "long", str(100 + i), str(99 + i), "[102]", "2.0", "s", f"2026-11-{i % 20 + 1:02d}")
              for i in range(60)]
    assert gate_outcomes(spread)["stocks"]["ml_filter"]["verdict"] == "blocking_winners"


def _fake(calls, fail=lambda lo, hi: False, top=1_000_000):
    async def fake_query(label, sql, params=None):
        if label == "outcomes_window":
            return [(top,)]
        calls.append((label, sql, params["lo"], params["hi"]))
        if fail(params["lo"], params["hi"]):
            raise TimeoutError("slot")
        out = []
        for rid in (params["lo"] + 1, params["hi"]):
            out.append(("AAPL", "ml_filter", "tp1", "long", 100.0, 99.0, "102", None, "x", "2026-12-15", rid))
            if "NOT LIKE '%USDT'" not in sql:
                out.append(("BTCUSDT", "ml_filter", "tp1", "long", 100.0, 99.0, "102", None, "x", "2026-12-15", rid))
        return out
    return fake_query


@pytest.fixture(autouse=False)
def fresh_cache(monkeypatch):
    monkeypatch.setattr(sf, "_BLOCK_CACHE", {})
    monkeypatch.setenv("SIGNAL_FUNNEL_OUTCOME_IDS", "300000")
    monkeypatch.setenv("SIGNAL_FUNNEL_NONCRYPTO_OUTCOME_IDS", "500000")
    monkeypatch.setenv("SIGNAL_FUNNEL_FRESH_IDS", "100000")


def test_outcomes_read_older_non_crypto_rows(monkeypatch, fresh_cache):
    """21 Dec 2026: stocks need ten market days, more than the newest 600k ids hold."""
    calls = []
    monkeypatch.setattr(sf, "_query", _fake(calls))
    out = asyncio.run(sf._compute_outcomes())
    older = [c for c in calls if c[0] == "outcomes_noncrypto"]
    assert len(older) == 4 and all("NOT LIKE '%USDT'" in c[1] for c in older)
    assert min(c[2] for c in calls) == 500_000 and out["noncrypto_ids_scanned"] == 500_000
    # 10 blocks x 2 ids; crypto only from the newest 300k ids (6 blocks x 2 ids)
    assert out["tracked_rows"] == 20 + 12  # crypto ids above the 700k window line only


def test_settled_blocks_are_reused_and_failures_fall_back(monkeypatch, fresh_cache):
    """21 Dec 2026: 17 of 26 chunks timed out in production; old blocks are now kept."""
    calls = []
    monkeypatch.setattr(sf, "_query", _fake(calls))
    first = asyncio.run(sf._compute_outcomes())
    calls.clear()
    monkeypatch.setattr(sf, "_query", _fake(calls, fail=lambda lo, hi: lo >= 900_000))
    second = asyncio.run(sf._compute_outcomes())
    assert {c[2] for c in calls} >= {900_000, 950_000}  # the fresh blocks are always re-read
    assert all(c[2] >= 900_000 for c in calls)  # settled blocks came from the cache
    assert second["reused_blocks"] == 8 and second["stale_blocks"] == 2 and second["failed_chunks"] == 0
    assert second["tracked_rows"] == first["tracked_rows"]


def test_failed_block_without_a_copy_is_counted(monkeypatch, fresh_cache):
    calls = []
    monkeypatch.setattr(sf, "_query", _fake(calls, fail=lambda lo, hi: lo >= 950_000))
    out = asyncio.run(sf._compute_outcomes())
    assert out["failed_chunks"] == 1 and out["failed_reasons"] == {"TimeoutError/TimeoutError": 1}
    assert (sf._BLOCK_CACHE.get(("outcomes", 950_000))) is None


def test_desk_call_forward_compares_agreement_and_icc_strategies():
    """22 Dec 2026: the one-week desk-call review needs agree vs against and ICC vs ICC + Desk Call."""
    rows = []
    for i in range(12):  # 12 agreeing setups: 8 wins at +2R
        rows.append(("EURUSD", "ml_filter", "tp1", "long", 1.1 + i / 1000, 1.09, "1.12",
                     2.0 if i < 8 else -1.0, "ICC + Desk Call", f"2026-12-{10 + i % 5}", "agree"))
    for i in range(12):  # 12 against: 2 wins
        rows.append(("EURUSD", "ml_filter", "sl", "short", 1.2 + i / 1000, 1.21, "1.18",
                     2.0 if i < 2 else -1.0, "ICC Continuation", "2026-12-15", "against"))
    rows.append(rows[0])  # the same setup logged again must not count twice
    rows.append(("BTCUSDT", "ml_filter", "tp1", "long", 1, 0.9, "1.2", 2.0, "Trend", "2026-12-15", None))
    out = sf.desk_call_forward(rows)
    assert out["agreement:agree"]["n"] == 12 and out["agreement:agree"]["win_rate"] == round(8 / 12, 4)
    assert out["agreement:against"]["mean_r"] == round((2 * 2 - 10) / 12, 4)
    assert out["agreement:agree|fx"]["n"] == 12
    assert out["strategy:ICC + Desk Call"]["distinct_days"] == 5
    assert out["strategy:ICC Continuation"]["n"] == 12
    assert not any(k.startswith("agreement:None") for k in out)
    assert out["agreement:agree"]["win_lower_95"] < out["agreement:agree"]["win_rate"] < out["agreement:agree"]["win_upper_95"]
