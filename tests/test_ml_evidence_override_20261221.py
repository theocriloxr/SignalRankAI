"""Class-evidence ML override (owner decision, 21 Dec 2026)."""
from __future__ import annotations

import time

from engine import ml_evidence_override as mlo

GOOD = {"n": 400, "distinct_days": 14, "win_rate": 0.33, "mean_r": 0.25, "breakeven": 0.254,
        "win_lower_99": 0.29, "win_upper_99": 0.37, "verdict": "blocking_winners"}


def test_evaluate_needs_fresh_clear_multi_day_edge():
    now = time.time()
    assert mlo.evaluate(GOOD, now - 60, now)[0] is True
    assert mlo.evaluate(None, now, now) == (False, "no_evidence")
    assert mlo.evaluate(GOOD, now - 7 * 3600, now) == (False, "evidence_stale")
    assert mlo.evaluate({**GOOD, "verdict": "undecided"}, now, now)[0] is False
    assert mlo.evaluate({**GOOD, "distinct_days": 3}, now, now) == (False, "too_few_days")
    assert mlo.evaluate({**GOOD, "distinct_days": 0}, now, now) == (False, "too_few_days")
    assert mlo.evaluate({**GOOD, "n": 40}, now, now) == (False, "too_few_setups")
    assert mlo.evaluate({**GOOD, "mean_r": -0.01}, now, now) == (False, "no_edge")


def test_decide_only_for_enabled_classes_and_switch(monkeypatch):
    payload = {"computed_at": time.time(), "cells": {"stocks": GOOD, "fx": GOOD}}
    monkeypatch.setattr(mlo, "_snapshot", lambda: payload)
    monkeypatch.setattr("observability.signal_funnel.asset_class",
                        lambda a: {"AAPL": "stocks", "EURUSD": "fx", "SPX500": "indices"}[a])
    assert mlo.decide("AAPL")[0] is True
    assert mlo.decide("EURUSD") == (False, "class_fx_not_enabled")
    assert mlo.classes() == {"crypto", "stocks", "indices"}  # owner decision, 21 Dec 2026
    assert mlo.decide("SPX500") == (False, "no_evidence")
    monkeypatch.setenv("ML_EVIDENCE_OVERRIDE_ENABLED", "0")
    assert mlo.decide("AAPL") == (False, "disabled")


def test_publish_keeps_only_ml_filter_cells(monkeypatch):
    stored = {}

    class _State:
        def set_sync(self, key, value, ex=None):
            stored[key] = value

    import core.redis_state as rs

    monkeypatch.setattr(rs, "state", _State())
    out = mlo.publish({"computed_at": 5.0, "by_class": {"stocks": {"ml_filter": GOOD, "ultra": GOOD},
                                                        "fx": {"ultra": GOOD}}})
    assert out == {"computed_at": 5.0, "cells": {"stocks": GOOD}}
    assert mlo.REDIS_KEY in stored


def test_override_signal_is_paper_only_and_reaches_every_tier():
    from signalrank_telegram.tier_delivery import recovery_delivery_allowed
    from signalrank_telegram.tier_signal_formatter import _execution_status_line

    sig = {"ml_recovery_mode": True, "ml_recovery_reason": mlo.REASON}
    assert recovery_delivery_allowed(sig, "FREE") is True
    assert "PAPER ONLY" in _execution_status_line(sig)


def test_specialist_summary_names_the_calibration_limit_missed():
    from ml.specialists import calibration_failures, summary

    cal = {"validation_rows": 500, "minimum_validation_rows": 100, "calibrated_brier": 0.21, "maximum_brier": 0.25,
           "calibrated_ece": 0.14, "maximum_ece": 0.10, "raw_ece": 0.2, "positive_validation_rows": 120,
           "negative_validation_rows": 380}
    assert calibration_failures(cal) == ["ece 0.140>0.10 (raw 0.200)"]
    out = summary({"c": {"name": "crypto", "rows": 10, "passed": False, "reason": "calibration",
                         "metrics": {"auc": 0.62, "calibration": cal}}})
    assert out["crypto"]["calibration_failed_on"] == ["ece 0.140>0.10 (raw 0.200)"]


def test_status_reports_each_class_verdict(monkeypatch):
    now = time.time()
    outcomes = {"computed_at": now, "by_class": {
        "stocks": {"ml_filter": GOOD}, "fx": {"ml_filter": GOOD},
        "crypto": {"ml_filter": {**GOOD, "verdict": "undecided"}}}}
    out = mlo.status(outcomes, now)
    assert out["stocks"]["on"] is True
    assert out["fx"] == {"on": False, "why": "class_fx_not_enabled"}
    assert out["crypto"] == {"on": False, "why": "verdict_undecided"}
    monkeypatch.setenv("ML_EVIDENCE_OVERRIDE_ENABLED", "0")
    assert mlo.status(outcomes, now)["stocks"] == {"on": False, "why": "disabled"}
