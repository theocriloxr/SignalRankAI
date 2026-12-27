"""Gate scorecard (27 Dec 2026): shadow outcomes of setups each gate turned away."""
from __future__ import annotations

import ast
from pathlib import Path

from services import gate_scorecard as gs

ROOT = Path(__file__).resolve().parents[1]


def test_classify_matches_production_reasons():
    assert gs.classify("issued", "stored_for_delivery", None) == "delivered"
    assert gs.classify("skipped", "ultra:Score 73.1 < 80.0", None) == "ultra_score_70_79"
    assert gs.classify("skipped", "ultra:Score 69.9 < 80.0", None) == "ultra_score_below_70"
    assert gs.classify("skipped", "ultra:Score 0.0 (confluence 25% < 35%)", None) == "ultra_confluence"
    assert gs.classify("skipped", "ultra:Regime not trending (regime=TRENDING, ADX 18)", None) == "ultra_regime"
    assert gs.classify("skipped", "Weak trend (ADX 16) | Low directional efficiency", None) == "weak_trend"
    assert gs.classify("skipped", "quality_fx_mtf_1d_mismatch -1", None) == "fx_mtf"
    assert gs.classify("skipped", "Low liquidity for this pair in Asia session", None) == "low_liquidity"
    assert gs.classify("skipped", "validation:Poor RR ratio: 1.00 (minimum 1.5)", None) == "poor_rr"
    assert gs.classify("skipped", "Price 3.1 ATR from EMA50", None) == "stretched"
    # ML rows are logged twice (with and without the layer); only the ML-layer copy counts.
    assert gs.classify("rejected", "ml_filter", "ml") == "ml_filter"
    assert gs.classify("rejected", "ml_filter", None) is None
    assert gs.classify("rejected", "candidate_shadow_observation", "ml") is None
    assert gs.classify("skipped", "no_usable_candles", None) is None


def test_plan_requires_coherent_levels():
    assert gs.plan_of({"direction": "BUY", "entry": 100, "stop_loss": 99, "take_profit": [102, 104]}) == ("long", 100.0, 99.0, 102.0)
    assert gs.plan_of({"direction": "short", "entry": 100, "stop_loss": 101, "take_profit": "[98.5]"}) == ("short", 100.0, 101.0, 98.5)
    assert gs.plan_of({"direction": "long", "entry": 100, "stop_loss": 101, "take_profit": [102]}) is None
    assert gs.plan_of({"direction": "long", "entry": 100, "stop_loss": 99}) is None


def _bars(path):
    return [(i, 0, h, low, 0) for i, (h, low) in enumerate(path)]


def test_label_path_target_stop_and_same_bar_counts_as_stop():
    flat = [(100.2, 99.8)] * 11
    win = gs.label_path(_bars([(101.1, 99.9)] + [(102.1, 100.5)] + flat), "long", 100, 99, 102)
    assert win["own"] == "target" and win["r1"] == "target" and win["r2"] == "target" and win["rr"] == 2.0
    both = gs.label_path(_bars([(102.5, 98.5)] + flat), "long", 100, 99, 102)
    assert both["own"] == "stop" and both["r1"] == "stop"
    short = gs.label_path(_bars([(100.1, 98.9)] + [(101.2, 99.5)] + flat), "short", 100, 101, 98)
    assert short["r1"] == "target" and short["own"] == "stop"
    assert gs.label_path(_bars(flat[:5]), "long", 100, 99, 102) is None
    none = gs.label_path(_bars(flat + flat), "long", 100, 99, 102)
    assert none["own"] == "neither"


def test_summarise_verdicts():
    lose = [{"rr": 2.0, "own": "stop", "r1": "stop", "r1.5": "stop", "r2": "stop"}] * 90 + \
        [{"rr": 2.0, "own": "target", "r1": "target", "r1.5": "target", "r2": "target"}] * 10
    win = [{"rr": 1.0, "own": "target", "r1": "target", "r1.5": "target", "r2": "stop"}] * 80 + \
        [{"rr": 1.0, "own": "stop", "r1": "stop", "r1.5": "stop", "r2": "stop"}] * 20
    out = {g["gate"]: g for g in gs.summarise({"weak_trend": lose, "poor_rr": win, "ml_filter": lose[:20]})}
    assert out["weak_trend"]["verdict"] == "blocks_losers"
    assert out["weak_trend"]["avg_r"] == round((10 * 2 - 90) / 100, 4)
    assert out["poor_rr"]["verdict"] == "blocks_winners"
    assert out["ml_filter"]["verdict"] == "too_few"
    summary = gs.public_summary({"generated_at": "x", "window": {"from_days_ago": 9, "to_days_ago": 2},
                                 "gates": list(out.values())})
    assert summary["checked"] == 220 and summary["gates"] == 3 and "asset" not in str(summary)


def test_scorecard_is_shadow_only_and_low_priority():
    source = (ROOT / "services" / "gate_scorecard.py").read_text()
    tree = ast.parse(source)
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not any(m.startswith(("engine", "delivery", "services.delivery", "bot")) for m in imported)
    for verb in ("INSERT", "UPDATE", "DELETE"):
        assert verb not in source.upper().replace("UPDATED", "")
    assert "DBPriority.ANALYTICS" in source and "statement_timeout" in source
    assert "gate_scorecard_loop" in (ROOT / "runtime" / "analytics.py").read_text()


def test_endpoints_owner_only_and_public_aggregate():
    api = (ROOT / "web" / "platform_api.py").read_text()
    start = api.index('@router.get("/operator/gate-scorecard")')
    assert '{"OWNER", "ADMIN"}' in api[start:start + 600]
    start = api.index('@router.get("/public/filter-check")')
    assert "public_summary" in api[start:start + 600]
