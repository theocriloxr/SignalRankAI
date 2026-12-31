"""21 Dec 2026: down-scaled sample weights made class specialists flat (AUC exactly 0.5)."""
import numpy as np
import pytest

xgb = pytest.importorskip("xgboost")
from sklearn.metrics import roc_auc_score

from ml.train_model import unit_mean_weights


def _data(rng, n):
    X = rng.normal(size=(n, 20))
    p = 1 / (1 + np.exp(-(-1.1 + 0.35 * X[:, 0] + 0.25 * X[:, 1])))
    return X, (rng.random(n) < p).astype(int)


def _edge_model():
    return xgb.XGBClassifier(n_estimators=150, max_depth=2, learning_rate=0.05, min_child_weight=60,
                             gamma=0.5, reg_lambda=4.0, subsample=0.8, colsample_bytree=0.7, random_state=42)


def test_unit_mean_weights_keeps_ratios_and_sets_mean_one():
    w = np.array([0.25, 0.5, 0.35, 0.1])
    out = unit_mean_weights(w)
    assert out.mean() == pytest.approx(1.0, rel=1e-6)
    assert out[1] / out[0] == pytest.approx(2.0, rel=1e-6)
    assert unit_mean_weights(None) is None


def test_unit_mean_weights_can_be_disabled(monkeypatch):
    monkeypatch.setenv("ML_NORMALIZE_SAMPLE_WEIGHTS", "0")
    w = np.array([0.2, 0.4])
    assert unit_mean_weights(w) is w


def test_small_weights_no_longer_give_a_flat_model():
    rng = np.random.default_rng(0)
    X, y = _data(rng, 1500)
    Xt, yt = _data(rng, 3000)
    small = np.full(len(y), 0.35)
    flat = _edge_model().fit(X, y, sample_weight=small).predict_proba(Xt)[:, 1]
    assert len(np.unique(flat.round(6))) == 1  # the failure mode
    fixed = _edge_model().fit(X, y, sample_weight=unit_mean_weights(small)).predict_proba(Xt)[:, 1]
    assert roc_auc_score(yt, fixed) > 0.55
