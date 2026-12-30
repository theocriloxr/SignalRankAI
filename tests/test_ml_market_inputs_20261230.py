"""Model inputs that were empty, repeated setups, and probabilities held to live results (30 Dec 2026)."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from ml import alt_data, live_reliability

DAY = 86400


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in ("_series", "_loaded_at", "_retry_at", "_wanted_crypto", "_btc_closes", "_corr_cache"):
        monkeypatch.setattr(alt_data, name, {})
    monkeypatch.setattr(live_reliability, "_cache", {"at": 0.0, "curve": None})
    monkeypatch.setenv("ML_ALT_DATA_ENABLED", "1")


@pytest.fixture
def shared(monkeypatch):
    store: dict[str, str] = {}
    from core.redis_state import state

    monkeypatch.setattr(state, "get_sync", lambda key: store.get(key))
    monkeypatch.setattr(state, "set_sync", lambda key, value, ex=None: store.__setitem__(key, value))
    return store


def closes(days: int, seed: int = 0, end: int | None = None) -> dict[int, float]:
    end = int(time.time() // DAY) - 1 if end is None else end
    path = 100 * np.exp(np.cumsum(np.random.default_rng(seed).normal(0, 0.01, days)))
    return {end - days + 1 + i: float(v) for i, v in enumerate(path)}


def test_macro_trend_matches_the_replay_definition_and_sees_no_future(monkeypatch):
    from ml.external_replay import macro_trend_at

    data = closes(400)
    monkeypatch.setattr(alt_data, "_daily_closes", lambda symbol: data)
    alt_data._load_trend("dxy_trend")
    series = pd.Series(list(data.values()), index=pd.to_datetime([d * DAY for d in data], unit="s", utc=True))
    for back in (0.0, 0.5, 40.25, 150.9):
        when = time.time() - back * DAY
        expected = macro_trend_at(series, pd.Timestamp(when, unit="s", tz="UTC"), 200)
        assert alt_data.context_at("EURUSD", when)["dxy_trend"] == pytest.approx(expected, abs=1e-6)
    last = max(data)
    before = alt_data.value_at("dxy_trend", (last + 1) * DAY - 1)
    data[last] *= 5
    alt_data._load_trend("dxy_trend")
    assert alt_data.value_at("dxy_trend", (last + 1) * DAY - 1) == before


def test_an_unknown_value_is_left_out():
    assert alt_data.context_at("BTCUSDT", time.time()) == {}


def test_live_features_use_the_same_context_as_training(monkeypatch):
    from ml.features import build_model_feature_values

    data = closes(300, 1)
    monkeypatch.setattr(alt_data, "_daily_closes", lambda symbol: data)
    for name in ("dxy_trend", "vix_trend", "us10y_trend", "spx_trend"):
        alt_data._load_trend(name)
    alt_data._load_btc()
    alt_data._store("funding_rate:ETHUSDT", [(0.0, 0.0002)])
    now = time.time()
    own = closes(120, 2)
    candles = [{"timestamp": d * DAY, "open": c, "high": c, "low": c, "close": c, "volume": 1} for d, c in own.items()]
    signal = {"asset": "ETHUSDT", "timeframe": "1h", "direction": "long", "entry": 100, "stop_loss": 99,
              "take_profit": 102, "dxy_trend": 0.0, "spx_trend": 0.0, "funding_rate": 0.0, "btc_corr": 0.0}
    live = build_model_feature_values(signal, {"1d": {"candles": candles}, "_macro": {"dxy_trend": 0.0}})
    monkeypatch.setattr(alt_data, "refresh", lambda **kwargs: {})
    frame = alt_data.fill_frame(pd.DataFrame({"asset": ["ETHUSDT"], "created_at": [pd.Timestamp(now, unit="s")],
                                              "dxy_trend": [0.0]}))
    for name in ("dxy_trend", "vix_trend", "us10y_trend", "spx_trend", "funding_rate"):
        assert live[name] == pytest.approx(frame[name].iloc[0]) and live[name] != 0.0
    assert live["btc_corr"] == pytest.approx(alt_data.btc_correlation_points(own)[-1][1]) and live["btc_corr"] != 0.0


def test_both_training_sources_get_the_same_definition(monkeypatch):
    monkeypatch.setattr(alt_data, "refresh", lambda **kwargs: {})
    alt_data._store("dxy_trend", [(0.0, 0.03)])
    stamp = pd.Timestamp("2026-12-01")
    frame = alt_data.fill_frame(pd.DataFrame({"asset": ["EURUSD"] * 2, "created_at": [stamp] * 2,
                                              "source_type": ["shadow", "external_replay"], "dxy_trend": [0.0, 0.5]}))
    assert frame["dxy_trend"].tolist() == [0.03, 0.03]


def test_bitcoin_correlation(monkeypatch):
    btc = closes(100, 3)
    alt_data._btc_closes.update(btc)
    assert alt_data.btc_correlation_points(btc)[-1][1] == pytest.approx(1.0)
    inverse = {d: 1 / c for d, c in btc.items()}
    points = alt_data.btc_correlation_points(inverse)
    assert points[-1][1] == pytest.approx(-1.0) and points[-1][0] == (max(btc) + 1) * DAY
    assert alt_data.btc_correlation_points(dict(list(btc.items())[:30])) == []


def test_news_timing():
    now = 1_800_000_000.0
    assert alt_data.news_values(now) == {}
    alt_data.set_high_impact_events([now - 600, now + 3 * DAY], known_from=now - DAY)
    values = alt_data.news_values(now)
    assert values["minutes_since_high_impact_news"] == 10 and values["minutes_until_high_impact_news"] == 0
    assert values["news_event_impact_score"] == pytest.approx(1 - 10 / 30)
    assert alt_data.news_values(now - 2 * DAY) == {}  # before recording began


def test_a_failed_series_waits_before_the_next_attempt():
    calls = []

    def loader():
        calls.append(1)
        raise TimeoutError

    assert alt_data._attempt("hy_credit_spread", loader) is True
    assert alt_data._attempt("hy_credit_spread", loader) is False
    assert len(calls) == 1


def test_daily_closes_are_shared_and_survive_a_refusal(shared, monkeypatch):
    import ml.strategy_discovery as discovery

    index = pd.to_datetime([d * DAY for d in closes(60)], unit="s", utc=True)
    answers = [pd.DataFrame({"close": list(closes(60).values())}, index=index), pd.DataFrame({"close": []})]
    calls = []
    monkeypatch.setattr(discovery, "fetch_yahoo", lambda *a: calls.append(1) or answers[min(len(calls), 2) - 1])
    first = alt_data._daily_closes("^GSPC")
    assert alt_data._daily_closes("^GSPC") == first and len(calls) == 1
    key = next(iter(shared))
    shared[key] = json.dumps({**json.loads(shared[key]), "at": 0})
    assert alt_data._daily_closes("^GSPC") == first and len(calls) == 2
    shared.clear()
    with pytest.raises(ValueError):
        alt_data._daily_closes("^GSPC")


def test_repeated_setups_share_one_weight():
    from ml.train_model import _share_repeated_setups

    at = pd.Timestamp("2026-12-01 10:01")
    X = pd.DataFrame({
        "asset": ["BTCUSDT"] * 5 + ["ETHUSDT"], "timeframe": ["1h"] * 6,
        "direction": ["long", "LONG", "long", "short", "long", "long"],
        "created_at": [at, at + pd.Timedelta(minutes=20), at + pd.Timedelta(minutes=50), at,
                       at + pd.Timedelta(hours=1), at],
        "source_type": ["shadow"] * 6, "target": [1, 0, 0, 1, 1, 0]})
    weights = _share_repeated_setups(X, pd.Series(np.ones(6, dtype=np.float32)))
    assert weights.tolist() == pytest.approx([1 / 3] * 3 + [1, 1, 1])


def rows(key: str, n: int, days: int, win: float, raw=lambda i: (i % 10) / 10):
    start, rng = datetime(2026, 12, 1), np.random.default_rng(4)
    return [{"asset": f"A{i}", "timeframe": "1h", "direction": "long", "strategy": "s", "model_key": key, "raw": raw(i),
             "created_at": start + timedelta(days=i % days), "outcome": "tp1" if rng.random() < win else "sl"}
            for i in range(n)]


def test_an_uninformative_model_is_held_to_its_real_win_rate(shared):
    curve = live_reliability.build(rows("m1", 3000, 10, 0.22), "m1")
    assert curve["ready"] and curve["y"][16] == pytest.approx(0.22, abs=0.05)
    shared[live_reliability.STATE_KEY] = json.dumps(curve)
    assert live_reliability.correct(0.8, 0.79, "m1") < 0.3
    assert live_reliability.correct(0.02, 0.03, "m1") == 0.03  # never raised
    assert live_reliability.correct(0.8, 0.79, "m2") == 0.79  # another model's record does not apply


def test_an_honest_model_is_left_nearly_alone():
    rng = np.random.default_rng(5)
    data = rows("m1", 6000, 10, 0.0, raw=lambda i: 0.1 + 0.8 * ((i * 7919) % 1000) / 1000)
    for row in data:
        row["outcome"] = "tp1" if rng.random() < row["raw"] else "sl"
    curve = live_reliability.build(data, "m1")
    assert curve["y"][16] == pytest.approx(0.8, abs=0.04) and curve["y"][4] == pytest.approx(0.2, abs=0.04)


def test_a_backwards_model_gets_a_flat_curve():
    data = rows("m1", 3000, 10, 0.0)
    rng = np.random.default_rng(6)
    for row in data:
        row["outcome"] = "tp1" if rng.random() < 0.6 - 0.5 * row["raw"] else "sl"
    curve = live_reliability.build(data, "m1")
    assert curve["b"] == 0 and len(set(curve["y"])) == 1


def test_too_little_evidence_changes_nothing(shared):
    for data in (rows("m1", 200, 10, 0.2), rows("m1", 3000, 3, 0.2), rows("old", 3000, 10, 0.2)):
        assert not live_reliability.build(data, "m1")["ready"]
    repeated = rows("m1", 1, 1, 0.2) * 5000
    assert live_reliability.build(repeated, "m1")["setups"] == 1


def daily(n=200, drift=0.002, end="2026-12-02"):
    days = pd.bdate_range(end=end, periods=n, tz="UTC")
    price = 100 * np.exp(np.arange(n) * drift)
    return [{"timestamp": int(d.timestamp()), "open": p, "high": p * 1.01, "low": p * 0.99, "close": p, "volume": 1}
            for d, p in zip(days, price)]


def test_monthly_trend_hold():
    from strategies.structure_setups import monthly_trend_hold_setup as setup

    found = setup(daily(), "US500")  # the last closed bar is 1 December, the bar after it is forming
    assert found and found["direction"] == "LONG" and found["rr_ratio"] == pytest.approx(2.0)
    assert found["entry"] - found["stop_loss"] == pytest.approx(2 * found["atr"])
    assert setup(daily(end="2026-12-03"), "US500") is None  # not the month's first close
    assert setup(daily(drift=-0.002), "US500") is None  # below the average
    assert setup(daily(), "EURUSD") is None  # forex lost in the test
    assert setup(daily(n=150), "US500") is None


def test_discovery_refuses_a_rule_that_only_rides_the_market():
    from ml.strategy_discovery import Rules, research_frame

    rng = np.random.default_rng(7)
    n = 4000
    close = 100 * np.exp(np.cumsum(rng.normal(0.0012, 0.01, n)))
    opened = np.r_[close[0], close[:-1]]
    frame = pd.DataFrame({"open": opened, "high": np.maximum(opened, close) * 1.003,
                          "low": np.minimum(opened, close) * 0.997, "close": close, "volume": 0.0},
                         index=pd.date_range("2010-01-01", periods=n, freq="1D", tz="UTC"))
    for found in research_frame("DRIFT", "stock", "1d", frame, Rules())["survivors"]:
        assert found["metrics"]["oos"]["expectancy_r"] > found["metrics"]["any_entry"]["expectancy_r"]


def test_the_news_recorder_survives_a_failed_first_sync(monkeypatch):
    from worker import news_sync_worker as worker

    async def broken():
        raise RuntimeError("down")

    async def stop(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(worker, "sync_economic_events_to_db", broken)
    monkeypatch.setattr(worker.asyncio, "sleep", stop)
    asyncio.run(worker.start_news_sync_worker())


def test_past_releases_are_loaded_for_training():
    released = datetime(2026, 12, 10, 13, 30)

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def execute(self, *_):
            class Result:
                @staticmethod
                def all():
                    return [(released, released - timedelta(days=3))]

            return Result()

        async def rollback(self):
            return None

    assert asyncio.run(alt_data.load_news_history(Session)) == 1
    at = released.replace(tzinfo=timezone.utc).timestamp()
    assert alt_data.context_at("EURUSD", at + 1200)["minutes_since_high_impact_news"] == 20


def test_one_refresh_covers_every_coin_within_its_time_limit(monkeypatch):
    clock = [0.0]
    loaded = []

    def load(asset):
        clock[0] += 1.0
        loaded.append(asset)
        alt_data._store(f"funding_rate:{asset}", [(1.0, 0.0001)])

    for name in ("_load_fear_greed", "_load_hy_spread", "_load_yield_spread", "_load_btc"):
        monkeypatch.setattr(alt_data, name, lambda: None)
    for name in ("_load_trend", "_load_cot"):
        monkeypatch.setattr(alt_data, name, lambda _n: None)
    monkeypatch.setattr(alt_data, "_load_crypto", load)
    monkeypatch.setattr(alt_data.time, "sleep", lambda _s: None)
    monkeypatch.setattr(alt_data.time, "monotonic", lambda: clock[0])
    for n in range(25):
        alt_data.live_context(f"C{n}USDT")
    alt_data.refresh()
    assert len(loaded) == 25
    for n in range(25, 90):
        alt_data.live_context(f"C{n}USDT")
    alt_data.refresh()
    assert len(loaded) == 25 + 31  # stops after 30 seconds
    alt_data.refresh()
    assert len(set(loaded)) == len(loaded) == 87  # and carries on with the rest next time
