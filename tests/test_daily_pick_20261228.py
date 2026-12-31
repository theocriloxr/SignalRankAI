"""Daily pick (28 Dec 2026): measured win rate, any R, hard refusals respected, shadow until proven."""
from __future__ import annotations

import ast
import random
from pathlib import Path

from services import daily_pick as dp

ROOT = Path(__file__).resolve().parents[1]


def _bars(n=1200, start=1_700_000_000_000, step=3_600_000, drift=0.0):
    rng = random.Random(3)
    price, out = 100.0, []
    for i in range(n):
        o = price
        c = max(1.0, o * (1 + drift + rng.uniform(-0.006, 0.006)))
        out.append((start + i * step, o, max(o, c) * 1.002, min(o, c) * 0.998, c))
        price = c
    return out


def test_hard_refusals_are_never_picked_but_soft_gates_are():
    for reason in ("stale_market_data", "market_hours: closed", "duplicate_active_trade", "portfolio_exposure_limit",
                   "beyond_limit_missed_entry", "invalid geometry", "low_liquidity"):
        assert dp.is_hard_refusal(reason), reason
    for reason in ("score_below_threshold", "risk_reward_low", "ml_probability_low", "ultra:Score 73 < 80",
                   "quality_gate:rr", "confluence 6/15"):
        assert not dp.is_hard_refusal(reason), reason


def test_any_risk_reward_is_allowed_when_win_rate_and_expectancy_clear():
    cfg = dp.config()
    low_rr_high_win = {"win": 0.80, "target_r": 0.5, "expectancy_r": 0.80 * 0.5 - 0.20}
    assert dp.qualifies(low_rr_high_win, cfg)
    high_rr_low_win = {"win": 0.30, "target_r": 3.0, "expectancy_r": 0.2}
    assert not dp.qualifies(high_rr_low_win, cfg)
    high_win_negative = {"win": 0.60, "target_r": 0.5, "expectancy_r": -0.1}
    assert not dp.qualifies(high_win_negative, cfg)


def test_assess_rejects_entries_price_already_left():
    cfg = dp.config()
    bars = _bars()
    price = bars[-1][4]
    near = {"direction": "long", "entry": price, "stop_loss": price * 0.99, "target": price * 1.005, "timeframe": "1h"}
    scored = dp.assess(near, bars, cfg)
    assert scored and 0 <= scored["win"] <= 1 and abs(scored["target_r"] - 0.5) < 0.01
    gone = dict(near, entry=price * 0.99, stop_loss=price * 0.98)  # price already +1R above entry
    assert dp.assess(gone, bars, cfg) is None


def test_label_outcome_same_bar_counts_as_stop():
    pick = {"direction": "long", "stop_loss": 99.0, "target": 101.0, "timeframe": "1h"}
    assert dp.label_outcome(pick, [(10, 100, 101.5, 100, 101)], 0) == "tp1"
    assert dp.label_outcome(pick, [(10, 100, 101.5, 98.5, 100)], 0) == "sl"
    assert dp.label_outcome(pick, [(10, 100, 100.5, 99.5, 100)], 0) is None
    flat = [(i, 100, 100.5, 99.5, 100) for i in range(48)]
    assert dp.label_outcome(pick, flat, 0) == "neither"


def test_ready_for_live_needs_a_cautious_positive_edge():
    coin_flip = [(1, 1.0)] * 150 + [(0, 1.0)] * 150
    judged = dp.judge_population(coin_flip)
    assert judged["realised_r_per_trade"] == 0.0 and judged["cautious_expectancy_r"] < 0
    strong = [(1, 1.0)] * 240 + [(0, 1.0)] * 160
    assert dp.judge_population(strong)["cautious_expectancy_r"] > 0


def test_shadow_only_never_delivers():
    source = (ROOT / "services" / "daily_pick.py").read_text()
    tree = ast.parse(source)
    names = {n.attr if isinstance(n, ast.Attribute) else getattr(n, "id", "") for n in ast.walk(tree)
             if isinstance(n, (ast.Attribute, ast.Name))}
    assert not names & {"store_signal_compat", "deliver_signal", "send_message", "dispatch_signal"}
    assert "INSERT" not in source.upper().replace("INSERTED", "")
    assert dp.summary()["mode"] == "shadow"


def test_wired_owner_only():
    assert "daily_pick_loop" in (ROOT / "runtime" / "analytics.py").read_text()
    api = (ROOT / "web" / "platform_api.py").read_text()
    start = api.index('@router.get("/operator/daily-pick")')
    assert '{"OWNER", "ADMIN"}' in api[start:start + 400]
