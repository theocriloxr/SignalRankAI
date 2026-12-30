"""Defects found on the live models on 30 Dec 2026: a track record that saw unfinished trades, a
promotion score that let tiny folds outvote large ones, and weights tilted towards winners."""
from datetime import timedelta
from uuid import uuid4

import numpy as np
import pandas as pd
import pytest

from ml import candidate_forward as cf
from ml import edge_model as em
from ml.train_model import _cap_replay_weight, _label_neutral_weights
from tests.test_candidate_evidence_storage import decision, evidence_database  # noqa: F401
from utils.timeutils import now_utc_naive


def _frame(created, target):
    n = len(created)
    return pd.DataFrame({"created_at": created, "strategy_name": ["A"] * n, "asset_class_enc": [0] * n,
                         "timeframe": ["15m"] * n, "target": target, "price_range": [0.02] * n,
                         "risk_amount": [0.01] * n, "risk_reward_ratio": [2.0] * n})


def test_track_record_ignores_outcomes_that_were_not_known_yet():
    day = pd.Timestamp("2026-12-01")
    created = [day + pd.Timedelta(minutes=i) for i in range(20)] + [day + pd.Timedelta(hours=25)]
    prior, _ = em.point_in_time_prior(_frame(created, [1] * 21))
    assert set(prior[:20]) == {0.5}  # twenty setups open together say nothing about each other
    assert prior[20] > 0.6  # a day later their results count


def test_noise_with_shared_moves_has_no_track_record_edge():
    # Forty setups an hour share one coin-flip move. Counting unfinished trades "predicts" it.
    rng = np.random.default_rng(4)
    created, target = [], []
    for hour in range(0, 24 * 40, 6):
        move = int(rng.random() < 0.5)
        for i in range(40):
            created.append(pd.Timestamp("2026-10-01") + pd.Timedelta(hours=hour, minutes=i))
            target.append(move)
    prior, _ = em.point_in_time_prior(_frame(created, target))
    assert abs(np.corrcoef(prior, target)[0, 1]) < 0.05  # 0.083 before the fix


def test_track_record_uses_the_live_look_back(monkeypatch):
    monkeypatch.setenv("SEGMENT_EVIDENCE_LOOKBACK_DAYS", "60")
    created = list(pd.date_range("2026-01-01", periods=30, freq="h")) + [pd.Timestamp("2026-06-01")]
    prior, _ = em.point_in_time_prior(_frame(created, [1] * 31))
    assert prior[-1] == 0.5  # five months later the live snapshot has forgotten them too


def test_the_model_that_lost_money_per_trade_no_longer_passes():
    # Folds of the challenger trained 28 Dec 2026: mean of folds +0.12R, per trade -0.03R.
    folds = [(247, .3941), (303, -.4589), (448, -.5601), (456, .0988), (22, .2434), (86, .9333), (465, .2128)]
    stats = em._clustered([n * r for n, r in folds], [n for n, _ in folds])
    wf = {"folds": [{}] * 7, "mean_r": 0.1233, "positive_share": 0.714, **stats}
    assert stats["pooled_r"] == pytest.approx(-0.0311, abs=1e-3)
    assert em.edge_gate({"edge_walk_forward": wf}) == (False, "edge_pooled_r -0.0311")
    assert em.edge_gate({"edge_walk_forward": {**wf, "pooled_r": 0.3, "lower_r": -0.1}}) == (False, "edge_lower_r -0.1")
    assert not em.edge_gate({"edge_walk_forward": {k: v for k, v in wf.items() if k not in stats}})[0]


def test_one_lucky_day_is_not_proof():
    lucky = em.day_clustered_r([2.0] * 200 + [-1.0] * 20, ["d1"] * 200 + ["d2"] * 10 + ["d3"] * 10)
    steady = em.day_clustered_r([1.0, 1.0, -1.0] * 40, [f"d{i // 12}" for i in range(120)])
    assert lucky["pooled_r"] > 1 and lucky["days"] == 3 and lucky["lower_r"] is None
    assert steady["lower_r"] > 0.2
    assert em.day_clustered_r([1.0] * 50, ["d1"] * 25 + ["d2"] * 25)["lower_r"] is None


def test_test_windows_do_not_overlap_and_reach_the_newest_rows(monkeypatch):
    import xgboost as xgb

    seen = []
    real = xgb.XGBClassifier.predict_proba
    monkeypatch.setattr(xgb.XGBClassifier, "predict_proba",
                        lambda self, X, **k: (seen.append(list(X.index)), real(self, X, **k))[1])
    n = 1400
    rng = np.random.default_rng(1)
    X = pd.DataFrame({"segment_prior": np.full(n, 0.4), "noise": rng.normal(size=n)})
    y = pd.Series((rng.random(n) < 0.4).astype(int))
    em.walk_forward_edge(X, y, np.arange(n), pd.Series(pd.date_range("2026-08-01", periods=n, freq="2h")), trees=5,
                         params={"max_depth": 2, "objective": "binary:logistic", "eval_metric": "logloss"})
    tested = [i for rows in seen[::2] for i in rows]
    assert len(tested) == len(set(tested)) == n // 2 and max(tested) == n - 1


def test_weights_do_not_depend_on_the_result_or_let_replay_dominate():
    X = pd.DataFrame({"target": [1, 0, 0, 1, 0], "source_type": ["shadow_rejected"] * 3 + ["external_replay"] * 2})
    w = pd.Series([0.6, 0.54, 0.40, 5.0, 5.0], dtype=np.float32)
    out = _label_neutral_weights(X, w)
    assert out[0] == pytest.approx(out[1:3].mean()) and out[:3].sum() == pytest.approx(w[:3].sum())
    assert out[1] / out[2] == pytest.approx(0.54 / 0.40)
    capped = _cap_replay_weight(X, out)
    assert capped[3:].sum() == pytest.approx(out[:3].sum()) and list(capped[:3]) == list(out[:3])


def test_forward_proof_needs_days_and_a_margin():
    assert cf.forward_edge_proof([(100, 50.0), (100, 60.0)])[1] == "insufficient_forward_days"
    assert cf.forward_edge_proof([(100, 200.0), (100, -60.0), (100, -60.0)])[1] == "candidate_edge_not_proven"
    assert cf.forward_edge_proof([(100, 30.0), (100, 35.0), (100, 28.0)])[1] is None
    assert cf.forward_edge_proof(None)[1] == "forward_proof_unavailable"


@pytest.mark.asyncio
async def test_forward_proof_reads_every_day_once_per_setup(evidence_database):  # noqa: F811
    _, factory = evidence_database
    artifact = uuid4().hex
    rows = []
    for day in range(1, 4):
        at = now_utc_naive().replace(hour=1, minute=0) - timedelta(days=day)
        for minute in (0, 5, 10):  # one setup seen three times
            row = decision(artifact, 0, outcome="tp3")
            row.created_at = at + timedelta(minutes=minute)
            rows.append(row)
        rejected = decision(artifact, 1, outcome="sl")
        rejected.created_at = at
        rows.append(rejected)
    async with factory() as session:
        session.add_all(rows)
        await session.commit()
    got = await cf.evaluate_candidate_forward_evidence(
        {"artifact_hash_sha256": artifact, "trained_at": now_utc_naive() - timedelta(days=5)})
    assert got["forward_edge_proof"] == {"trades": 3, "days": 3, "pooled_r": 2.0, "lower_r": 2.0}
    assert "candidate_edge_not_proven" not in got["reasons"]
