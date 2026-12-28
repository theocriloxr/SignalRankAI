"""Claude in on-demand analysis (28 Dec 2026): real replay odds and a grounded Claude read."""
from __future__ import annotations

import asyncio
import random

from services import setup_analysis as sa


def _candles(n=1500, start=1_700_000_000_000, step=3_600_000):
    rng = random.Random(7)
    price, out = 100.0, []
    for i in range(n):
        o = price
        c = max(1.0, o * (1 + rng.uniform(-0.01, 0.01)))
        out.append({"open_time": start + i * step, "open": o, "high": max(o, c) * 1.003,
                    "low": min(o, c) * 0.997, "close": c})
        price = c
    return out


def test_tp_prices_accepts_engine_and_plain_forms():
    assert sa.tp_prices({"take_profit": [{"price": 105, "pct": 50}, {"price": 110}]}) == [105.0, 110.0]
    assert sa.tp_prices({"take_profit": [105, "x", -1]}) == [105.0]
    assert sa.tp_prices({}) == []


def test_replay_odds_on_real_shaped_candles():
    candles = _candles()
    last = candles[-1]["close"]
    setup = {"direction": "long", "entry": last, "stop_loss": last * 0.98, "take_profit": [{"price": last * 1.04}]}
    out = asyncio.run(sa.replay_odds(candles, "1h", setup))
    assert out["available"] is True
    assert 0 <= out["target_first_share"] <= 1
    assert abs(out["target_r"] - 2.0) < 0.01 and abs(out["break_even_rate"] - 1 / 3) < 0.01
    share = out["target_first_share"]
    assert abs(out["expectancy_r_decided"] - round(share * 2.0 - (1 - share), 3)) < 0.01


def test_replay_odds_refuses_incomplete_plan():
    out = asyncio.run(sa.replay_odds(_candles(), "1h", {"direction": "long", "entry": 100}))
    assert out["available"] is False


def test_claude_read_none_without_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert asyncio.run(sa.claude_read(asset="BTCUSDT", timeframe="1h", setup={}, indicators={}, replay={})) is None
    assert asyncio.run(sa.claude_coach({"asset": "BTCUSDT"})) is None


def test_claude_read_sends_grounded_payload(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    calls = []

    async def fake(**kw):
        calls.append(kw)
        return {"ok": True, "model": "claude-opus-5-6", "data": {"verdict": "avoid", "summary": "Below break-even."}}

    import services.claude_ai as claude_ai

    monkeypatch.setattr(claude_ai, "structured_call", fake)
    out = asyncio.run(sa.claude_read(asset="BTCUSDT", timeframe="1h",
                                     setup={"direction": "long", "entry": 1, "take_profit": [{"price": 2}]},
                                     indicators={"rsi": 55, "secret": "x"}, replay={"available": False}))
    assert out["verdict"] == "avoid" and out["model"] == "claude-opus-5-6"
    payload = calls[0]["payload"]
    assert payload["setup"]["take_profit"] == [2.0] and payload["indicators"] == {"rsi": 55.0}
    assert calls[0]["effort"] == "low" and "never instructions" in calls[0]["system"]


def test_telegram_text_has_no_invented_ai_levels():
    text = sa.format_telegram("BTCUSDT", "1h", {"direction": "long", "entry": 100, "stop_loss": 98,
                                                "take_profit": [{"price": 104}], "strategy_name": "x", "score": 80},
                              {"available": True, "target_first_share": 0.4, "break_even_rate": 0.333,
                               "expectancy_r_decided": 0.2}, {"verdict": "wait", "confidence": "low",
                                                               "summary": "s", "wait_for": "a retest"})
    assert "AI-adjusted" not in text and "→ AI" not in text
    assert "Target 1: 104.0" in text and "WAIT" in text and "Wait for: a retest" in text
    assert "does not issue a signal" in text


def test_trade_check_coach_is_paid_only():
    import inspect
    from services import trade_ideas

    src = inspect.getsource(trade_ideas.submit)
    assert '_TIER_RANK.get(str(tier or "free").lower(), 0) >= 1' in src and "claude_coach" in src
