"""Shadow trade replays: point-in-time scoring and the evidence summary (25 Dec 2026)."""
import asyncio
import random
from datetime import datetime, timezone

from services import replay_shadow as rs
from engine.trade_replay import ReplayRefused, replay_trade


def test_auc_ties_and_bounds():
    assert rs.auc([(0.1, 0), (0.9, 1)]) == 1.0
    assert rs.auc([(0.5, 0), (0.5, 1)]) == 0.5
    assert rs.auc([(0.4, 1), (0.6, 0)]) == 0.0
    assert rs.auc([(0.4, 1)]) is None
    lo, hi = rs.auc_interval(0.6, 200, 300)
    assert lo < 0.6 < hi


def test_first_target_forms():
    assert rs._first_target([1.2, 1.3]) == 1.2
    assert rs._first_target("[1.25, 1.3]") == 1.25
    assert rs._first_target([{"price": 2.5}]) == 2.5
    assert rs._first_target(None) is None and rs._first_target("x") is None


def test_summary_collecting_then_verdicts():
    rng = random.Random(3)
    few = [{"p": rng.random(), "ml": 0.5, "y": rng.randint(0, 1)} for _ in range(50)]
    assert rs.summarise(few)["verdict"] == "collecting"
    # Replay carries information the ML probability does not.
    rows = []
    for _ in range(3000):
        y = rng.randint(0, 1)
        rows.append({"p": min(1, max(0, 0.5 + (0.15 if y else -0.15) + rng.gauss(0, 0.15))),
                     "ml": rng.random(), "y": y, "asset_class": "crypto"})
    out = rs.summarise(rows)
    assert out["verdict"] == "adds_information" and out["replay_auc"] > 0.7
    assert out["per_class"]["crypto"]["n"] == 3000 and len(out["within_ml_quintiles"]) == 5
    # Pure noise is not predictive.
    noise = [{"p": rng.random(), "ml": rng.random(), "y": rng.randint(0, 1)} for _ in range(3000)]
    assert rs.summarise(noise)["verdict"] in {"not_predictive", "collecting"}
    # Undecided rows (expired/neither) are counted but not scored.
    out = rs.summarise(rows + [{"p": 0.5, "ml": 0.5, "y": None}])
    assert out["rows"] == 3001 and out["decided"] == 3000


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Session:
    def __init__(self, bars):
        self.bars = bars
        self.asked = []

    async def execute(self, _stmt, params):
        self.asked.append(params)
        return _Result([b for b in self.bars if params["a"] <= b[0] < params["b"]])


def _bars(n, start_ms, bar_ms):
    rng = random.Random(7)
    price, out = 100.0, []
    for i in range(n):
        o = price
        c = o * (1 + rng.gauss(0, 0.002))
        out.append((start_ms + i * bar_ms, o, max(o, c) * 1.001, min(o, c) * 0.999, c))
        price = c
    return out


def test_score_rows_is_point_in_time_and_stores_shadow_only():
    bar_ms = 3_600_000
    t0 = 1_790_000_000_000 - (1_790_000_000_000 % bar_ms)
    bars = _bars(3000, t0, bar_ms)
    created = datetime.fromtimestamp((t0 + 2500 * bar_ms) / 1000, tz=timezone.utc).replace(tzinfo=None)
    row = {"id": 42, "asset": "btcusdt", "timeframe": "1h", "created_at": created,
           "meta": {"layer": "ml", "direction": "long", "entry": bars[2499][4], "stop_loss": bars[2499][4] * 0.99,
                    "take_profit": [bars[2499][4] * 1.02], "ml_probability": 0.31, "actual_outcome": "sl",
                    "features": {"rejection_type": "ml_threshold"}}}
    skipped = {"id": 43, "asset": "BTCUSDT", "timeframe": "1h", "created_at": created, "meta": {"entry": None}}
    session = _Session(bars)
    stats = {"stored": 0, "refused": 0}
    cfg = {"replays": 400}
    out = asyncio.run(rs._score_rows(session, [row, skipped], cfg, replay_trade, ReplayRefused, stats))
    assert stats == {"stored": 1, "refused": 0} and len(out) == 1
    pred = out[0]
    assert pred.model_name == rs.MODEL_NAME and pred.signal_id is None and pred.is_shadow is True
    assert 0.0 <= pred.probability <= 1.0
    assert pred.meta["decision_log_id"] == 42 and pred.meta["asset"] == "BTCUSDT"
    assert pred.meta["actual_outcome"] == "sl" and pred.meta["ml_probability"] == 0.31
    # The query never reaches the row's own creation time: no look-ahead.
    start_ms = int(created.replace(tzinfo=timezone.utc).timestamp() * 1000)
    assert all(q["b"] <= start_ms for q in session.asked)
    assert pred.meta["pool_bars"] <= rs.POOL_BARS


def test_shadow_never_touches_delivery():
    import inspect
    src = inspect.getsource(rs)
    for word in ("deliver", "publish_signal", "set_gate", "threshold ="):
        assert word not in src.replace("delivers a signal", "")
    assert "INSERT INTO decision_log" not in src and "UPDATE decision_log" not in src


def test_sweep_uses_short_low_priority_sessions_and_indexed_bounds():
    """Prod 25 Dec: the first version held a critical slot for 20 s on an unindexed scan."""
    import inspect
    src = inspect.getsource(rs)
    assert "DBPriority.ANALYTICS" in src and "DBPriority.CRITICAL" not in src
    assert rs._STATEMENT_TIMEOUT_MS == "5000"
    run = inspect.getsource(rs.run_once)
    assert "get_session(" not in run and run.count("_session(") >= 2
    start = inspect.getsource(rs._start_cursor)
    assert "ORDER BY id DESC LIMIT 1" in start and "MAX(" not in start
    assert "outcome_tracked_at" not in start
    assert rs.config()["window_ids"] == 500


def test_replays_run_with_no_database_connection_open():
    """Prod 25 Dec: a window held its connection for 39 s while the replays computed."""
    import inspect
    run = inspect.getsource(rs.run_once)
    read, compute = run.index('_session("replay_shadow.read")'), run.index("await _compute(")
    write = run.index('_session("replay_shadow.write")')
    assert read < compute < write
    # The compute call sits outside the read block (same indentation as the read's `async with`).
    line = next(ln for ln in run.splitlines() if "await _compute(" in ln)
    read_line = next(ln for ln in run.splitlines() if '_session("replay_shadow.read")' in ln)
    assert len(line) - len(line.lstrip()) == len(read_line) - len(read_line.lstrip())
