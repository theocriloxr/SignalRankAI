"""Strategy discovery tightened against selection bias and repeated looks (10 Dec 2026)."""
from __future__ import annotations

import numpy as np

from ml.strategy_discovery import Rules
from services.strategy_scorecard import adjustment_for_cell, wilson_interval


def test_default_rules_require_out_of_sample_t(monkeypatch):
    monkeypatch.delenv("DISCOVERY_MIN_OOS_T", raising=False)
    assert Rules.from_env().min_oos_t == 1.5
    monkeypatch.setenv("DISCOVERY_MIN_OOS_T", "2.0")
    assert Rules.from_env().min_oos_t == 2.0


def test_explicit_z_makes_the_forward_approval_stricter():
    cell = {"n": 120, "wins": 66, "avg_r": 0.3, "breakeven_win_rate": 0.4}
    assert adjustment_for_cell(cell)[1] == "supported_edge"  # z 2.576
    assert adjustment_for_cell(cell, z=3.09)[1] != "supported_edge"
    lower, _ = wilson_interval(66, 120, 3.09)
    assert lower < 0.42


def test_repeated_weekly_looks_rarely_approve_a_null_spec_at_z_3_09():
    rng = np.random.default_rng(3)
    be, approved = 1 / 2.5, 0
    for _ in range(1500):
        r = np.where(rng.random(312) < be, 1.5, -1.0)
        for w in range(1, 53):
            x = r[: w * 6]
            cell = {"n": len(x), "wins": int((x > 0).sum()), "avg_r": float(x.mean()), "breakeven_win_rate": be}
            if adjustment_for_cell(cell, z=3.09)[1] == "supported_edge":
                approved += 1
                break
    assert approved / 1500 < 0.006
