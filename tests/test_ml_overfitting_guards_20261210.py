"""Overfitting / leakage guards found from the 9 Dec 2026 production run (train AUC 0.61 < validation
AUC 0.70 with 12,144 of 18,216 rows from public-history replay). Synthetic data only."""
from __future__ import annotations

import numpy as np
import pandas as pd

from ml import external_replay as er
from ml.train_model import _availability_times, train_model


def _walk(n=3000, seed=3):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC")
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.008, n)))
    op = np.r_[close[0], close[:-1]]
    hi = np.maximum(op, close) * (1 + np.abs(rng.normal(0, 0.003, n)))
    lo = np.minimum(op, close) * (1 - np.abs(rng.normal(0, 0.003, n)))
    return pd.DataFrame({"open": op, "high": hi, "low": lo, "close": close, "volume": rng.uniform(100, 200, n)},
                        index=idx)


def test_replay_rows_record_when_their_label_became_known():
    df = _walk()
    cutoff = pd.Timestamp("2024-03-15", tz="UTC")
    rows = er.replay_frame("BTCUSDT", "crypto", "1h", df, {"1h": df}, before=cutoff, max_rows=500)
    assert rows
    hold = er._HOLD["1h"]
    for r in rows:
        lag = r["label_end_at"] - r["created_at"]
        # resolved after the entry bar, no later than the time stop, and never past the cutoff
        assert pd.Timedelta(hours=1) < lag <= pd.Timedelta(hours=hold + 2)
        assert r["label_end_at"] <= cutoff.tz_convert(None).to_pydatetime()


def test_availability_time_is_label_end_for_fit_only_rows_only():
    X = pd.DataFrame({
        "created_at": pd.to_datetime(["2026-01-01", "2026-01-01", "2026-01-01"]),
        "label_end_at": pd.to_datetime(["2026-01-20", "2026-01-20", None]),
        "source_type": ["external_replay", "live_delivery", "external_replay"],
    })
    out = _availability_times(X)
    assert list(out) == [pd.Timestamp("2026-01-20"), pd.Timestamp("2026-01-01"), pd.Timestamp("2026-01-01")]
    assert list(_availability_times(X.drop(columns=["label_end_at"]))) == list(X["created_at"])


def _data(n_int=600, n_ext=600, *, ext_start="2024-01-01", seed=1):
    rng = np.random.default_rng(seed)
    cols = ["a", "b"]
    X = pd.DataFrame(rng.normal(size=(n_int + n_ext, 2)), columns=cols).astype(np.float32)
    y = pd.Series((X["a"] + rng.normal(0, 1, n_int + n_ext) > 0).astype(np.int32))
    ts = pd.Series(list(pd.date_range("2026-08-01", periods=n_int, freq="h"))
                   + list(pd.date_range(ext_start, periods=n_ext, freq="h")))
    mask = np.r_[np.zeros(n_int, bool), np.ones(n_ext, bool)]
    return X, y, cols, ts, mask


def test_fit_only_rows_resolving_inside_held_out_windows_are_purged():
    # Replay rows whose labels became known during the bot's calibration/validation period
    # (the newest ~30 % of its rows) must not train the model.
    X, y, cols, ts, mask = _data(ext_start="2026-08-15")
    _m, _c, _x, _y, metrics = train_model(X, y, cols, pd.Series(np.ones(len(X))), ts, mask)
    assert metrics["fit_only_purged_for_leakage"] > 0
    assert metrics["fit_only_rows_used"] + metrics["fit_only_purged_for_leakage"] == int(mask.sum())

    X, y, cols, ts, mask = _data(ext_start="2024-01-01")   # all long before: nothing purged
    _m, _c, _x, _y, metrics = train_model(X, y, cols, pd.Series(np.ones(len(X))), ts, mask)
    assert metrics["fit_only_purged_for_leakage"] == 0 and metrics["fit_only_rows_used"] == int(mask.sum())


def test_overfit_gap_compares_like_with_like():
    # Replay rows with pure-noise labels make the mixed in-sample AUC look low; the gap must be
    # measured on the bot's own fit rows, the same population as validation.
    X, y, cols, ts, mask = _data(n_int=600, n_ext=1200)
    rng = np.random.default_rng(9)
    y = y.copy()
    y[mask] = rng.integers(0, 2, int(mask.sum())).astype(np.int32)
    _m, _c, _x, _y, metrics = train_model(X, y, cols, pd.Series(np.ones(len(X))), ts, mask)
    assert metrics["train_auc_basis"] == "own_fit_rows"
    assert metrics["train_auc"] > metrics["train_auc_with_fit_only"]
    assert abs(metrics["overfit_gap"] - (metrics["train_auc"] - metrics["auc"])) < 1e-9
