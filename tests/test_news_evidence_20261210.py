"""News-window learning (core/news_evidence.py, 10 Dec 2026)."""
from __future__ import annotations

import asyncio
import json
import os
import random
from pathlib import Path

import pytest

from core import news_evidence as ne

ROOT = Path(__file__).resolve().parents[1]


def test_phase_and_cell_key():
    assert ne.phase(-20) == "pre"
    assert ne.phase(0) == "post"
    assert ne.phase(15) == "post"
    assert ne.phase(None) == "post"
    assert ne.cell_key("forex", "15M", -5) == "fx|15m|pre"
    assert ne.cell_key("commodities", "1h", 30) == "commodity|1h|post"


def test_small_samples_are_never_approved():
    rows = [("fx", "15m", -10, 2.0)] * 39
    assert ne.evaluate_cells(rows)["fx|15m|pre"]["verdict"] == "insufficient"


def test_clear_edge_is_approved_and_clear_loss_is_negative():
    win = [("crypto", "1h", 20, 1.5)] * 70 + [("crypto", "1h", 20, -1.0)] * 30
    lose = [("fx", "5m", -5, 1.0)] * 20 + [("fx", "5m", -5, -1.0)] * 80
    cells = ne.evaluate_cells(win + lose)
    assert cells["crypto|1h|post"]["verdict"] == "approved"
    assert cells["fx|5m|pre"]["verdict"] == "negative"


def test_coin_flip_noise_is_not_approved():
    """Multiple-testing guard: 60 cells of pure noise (fair 1R:1R coin) approve none."""
    rng = random.Random(7)
    rows = []
    for c in range(60):
        rows += [("fx", f"tf{c}", 10, 1.0 if rng.random() < 0.5 else -1.0) for _ in range(80)]
    cells = ne.evaluate_cells(rows)
    assert not [k for k, v in cells.items() if v["verdict"] == "approved"]


def test_nan_and_bad_values_are_ignored():
    cells = ne.evaluate_cells([("fx", "1h", 5, float("nan")), ("fx", "1h", 5, "x"), ("fx", "1h", 5, 1.0)])
    assert cells["fx|1h|post"]["n"] == 1


def test_first_in_window_logs_once_per_setup_and_release():
    ne._SEEN.clear()
    sig = {"asset": "EURUSD", "timeframe": "15m", "direction": "long", "strategy_name": "s"}
    ev = {"title": "CPI", "event_time": "2026-12-10T13:30:00+00:00"}
    assert ne.first_in_window(sig, ev, now=1000.0)
    assert not ne.first_in_window(sig, ev, now=1060.0)
    assert ne.first_in_window({**sig, "direction": "short"}, ev, now=1060.0)
    assert ne.first_in_window(sig, ev, now=1000.0 + 3 * 3600 + 1)


def test_approval_follows_mode(monkeypatch):
    monkeypatch.setattr(ne, "snapshot", lambda: {"cells": {"crypto|1h|post": {"verdict": "approved"}}})
    monkeypatch.setenv("NEWS_LEARNING_MODE", "live")
    assert ne.approved("crypto", "1h", 12)
    assert not ne.approved("crypto", "1h", -12)
    assert not ne.approved("fx", "1h", 12)
    monkeypatch.setenv("NEWS_LEARNING_MODE", "shadow")
    assert not ne.approved("crypto", "1h", 12)
    monkeypatch.setenv("NEWS_LEARNING_MODE", "bogus")
    assert ne.mode() == "live"


def test_engine_logs_news_rows_as_tracked_layer_and_trades_approved_cells():
    src = (ROOT / "engine" / "core.py").read_text()
    block = src[src.index('_nw = market_data.get("_news_window")'):src.index("# News confirmation gate")]
    assert '_log_decision("rejected"' in block
    assert '"layer": _news_ev.LAYER' in block
    assert "_news_ev.approved(" in block
    assert '_log_decision("skipped"' not in block


def test_news_tracker_is_started_everywhere():
    from engine.shadow_outcome_worker import news_shadow_worker

    assert news_shadow_worker._layer == "news"
    assert "news_shadow_worker" in (ROOT / "runtime" / "analytics.py").read_text()
    assert "_news_evidence_loop" in (ROOT / "runtime" / "analytics.py").read_text()
    assert "news_shadow_worker" in (ROOT / "worker" / "worker.py").read_text()


@pytest.mark.skipif(not str(os.getenv("DATABASE_URL", "")).startswith("postgresql"), reason="needs Postgres")
def test_refresh_reads_tracked_news_rows_from_postgres(monkeypatch):
    from sqlalchemy import text

    from core.redis_state import state
    from db.session import get_session

    stored = {}
    monkeypatch.setattr(state, "set_sync", lambda k, v, ex=None: stored.__setitem__(k, v))

    async def run():
        async with get_session() as s:
            await s.execute(text("DELETE FROM decision_log WHERE meta->>'layer' = 'news'"))
            for i in range(45):
                r = 1.5 if i % 10 < 8 else -1.0
                await s.execute(text(
                    "INSERT INTO decision_log (asset, timeframe, decision, reason, meta, created_at) VALUES "
                    "('BTCUSDT', '1h', 'rejected', 'news_window CPI', CAST(:m AS JSONB), NOW() AT TIME ZONE 'utc')"),
                    {"m": '{"layer":"news","news_window_minutes":15,"shadow_r":%s}' % r})
            await s.execute(text(
                "INSERT INTO decision_log (asset, timeframe, decision, reason, meta, created_at) VALUES "
                "('BTCUSDT', '1h', 'rejected', 'x', CAST(:m AS JSONB), NOW() AT TIME ZONE 'utc')"),
                {"m": '{"layer":"expectancy","shadow_r":5}'})
            await s.commit()
        try:
            return await ne.refresh()
        finally:
            async with get_session() as s:
                await s.execute(text("DELETE FROM decision_log WHERE meta->>'layer' IN ('news','expectancy') "
                                     "AND asset = 'BTCUSDT'"))
                await s.commit()

    payload = asyncio.run(run())
    assert payload["rows"] == 45
    cell = payload["cells"]["crypto|1h|post"]
    assert cell["n"] == 45 and cell["verdict"] in {"approved", "undecided"}
    assert ne.REDIS_KEY in stored


def test_event_family_and_currency_relation():
    assert ne.event_family("CPI m/m (Flash)") == ne.event_family("CPI y/y") == "cpi"
    assert ne.currency_relation("EURUSD", "USD", "long") == "short_ccy"
    assert ne.currency_relation("EURUSD", "EUR", "long") == "long_ccy"
    assert ne.currency_relation("XAUUSD", "USD", "short") == "long_ccy"
    assert ne.currency_relation("NAS100", "USD", "long") is None


def test_by_release_groups_by_family_surprise_and_side(monkeypatch):
    async def fake(days):
        return {("CPI y/y", "USD", "2026-12-10T13:30"): "above"}

    monkeypatch.setattr(ne, "_released_surprises", fake)
    rows = [("EURUSD", "15m", -10, 1.0, "CPI y/y", "USD", "2026-12-10T13:30:00+00:00", "short")] * 3
    rows += [("EURUSD", "15m", 5, -1.0, "CPI y/y", "USD", "2026-12-10T13:30:00+00:00", "long")] * 2
    rows += [("NAS100", "15m", 5, 1.0, "CPI y/y", "USD", "2026-12-10T13:30:00+00:00", "long")]
    out = asyncio.run(ne._by_release(rows, 30))
    assert out["cpi|above|long_ccy"]["n"] == 3
    assert out["cpi|above|short_ccy"]["n"] == 2
    assert all(v["verdict"] == "insufficient" for v in out.values())


def test_readyz_reports_news_learning():
    src = (ROOT / "railway_main.py").read_text()
    assert 'checks["news_learning"]' in src


def _candles(n=60, last=None, vol=100.0):
    rows = [{"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": vol} for _ in range(n)]
    if last:
        rows[-1] = {**rows[-1], **last}
    return rows


def test_market_context_reads_sweeps_volatility_and_liquidity():
    swept_low = _candles(last={"low": 97.0, "high": 100.5, "close": 100.2, "volume": 300.0})
    ctx = ne.market_context(swept_low, "long")
    assert ctx["sweep"] == "with" and ctx["liquidity"] == "heavy" and ctx["volatility"] in {"normal", "expanding"}
    assert ne.market_context(swept_low, "short")["sweep"] == "against"
    quiet = ne.market_context(_candles(last={"volume": 20.0}), "long")
    assert quiet["sweep"] == "none" and quiet["liquidity"] == "thin" and quiet["momentum"] == "flat"
    assert ne.market_context(_candles(vol=0.0), "long")["liquidity"] == "unknown"
    assert ne.market_context(_candles(n=10), "long") == {}
    assert ne.market_context([{"close": "x"}] * 60, "long") == {}


def test_by_context_groups_each_condition_separately():
    ctx = {"volatility": "expanding", "liquidity": "thin", "sweep": "with", "momentum": "with"}
    rows = [("EURUSD", "15m", 10, 1.0, "CPI", "USD", "t", "long", ctx)] * 3
    rows += [("EURUSD", "15m", -10, -1.0, "CPI", "USD", "t", "long", json.dumps({"sweep": "against"}))]
    out = ne.by_context(rows)
    assert out["fx|post|sweep=with"]["n"] == 3
    assert out["fx|post|liquidity=thin"]["n"] == 3
    assert out["fx|pre|sweep=against"]["n"] == 1


def test_engine_records_price_action_context_on_news_rows():
    src = (ROOT / "engine" / "core.py").read_text()
    assert '"news_context": _news_ev.market_context(' in src


def test_refresh_is_incremental_and_never_scans_below_the_layer_start(monkeypatch):
    from core.redis_state import state

    store, scans = {}, []
    monkeypatch.setattr(state, "set_sync", lambda k, v, ex=None: store.__setitem__(k, v))
    monkeypatch.setattr(state, "get_sync", lambda k: store.get(k))

    async def fake_read(sql, params):
        return [(1000,)]

    async def fake_id_at(when, params):
        return 100 if "since" in params else 600  # layer start id, settle horizon id

    async def fake_scan(low, high):
        scans.append((low, high))
        return [("EURUSD", "15m", 5, 1.0, "CPI", "USD", "t", "long", None)] if low < high else []

    async def no_release(rows, days):
        return {}

    monkeypatch.setattr(ne, "_read", fake_read)
    monkeypatch.setattr(ne, "_id_at", fake_id_at)
    monkeypatch.setattr(ne, "_scan", fake_scan)
    monkeypatch.setattr(ne, "_by_release", no_release)
    first = asyncio.run(ne.refresh())
    assert scans == [(100, 600), (600, 1000)] and first["rows"] == 2
    scans.clear()
    second = asyncio.run(ne.refresh())
    assert scans == [(600, 1000)] and second["rows"] == 2  # settled rows reused, not re-read
