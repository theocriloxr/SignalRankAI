"""Hold the serving model's probability to what its setups really did (30 Dec 2026).

Measured live over ten days: setups the serving model rated 3 % won 23 % of the time and setups
it rated 65 % won 17 %. A calibration curve fitted at training time cannot notice that, so
analytics refits a two-number curve (logistic, slope never negative) every day from the model's
own finished setups, and scoring reads it.

* It only ever lowers a probability. A gate can therefore become stricter, never looser.
* It is fitted on the *raw* model output, which the correction does not change, so it cannot
  learn from its own effect.
* It belongs to one model: rows carry the model's training time, and a newly promoted model
  starts uncorrected until it has its own record.
* It needs ``MIN_SETUPS`` different setups on ``MIN_DAYS`` different days.

``ML_LIVE_RELIABILITY=0`` turns it off.
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
from datetime import timedelta
from typing import Any, Iterable, Mapping

logger = logging.getLogger(__name__)

STATE_KEY = "signalrankai:ml:live_reliability:v1"
MIN_SETUPS = 300
MIN_DAYS = 5
LOOKBACK_DAYS = 14
WINDOWS = 14
WINDOW_ROWS = 2000
_GRID = [i / 20.0 for i in range(21)]
_cache: dict[str, Any] = {"at": 0.0, "curve": None}


def enabled() -> bool:
    return str(os.getenv("ML_LIVE_RELIABILITY", "1")).strip().lower() in {"1", "true", "yes", "on"}


def _logit(p: float) -> float:
    p = min(0.99, max(0.01, float(p)))
    return math.log(p / (1.0 - p))


def _sigmoid(z: float) -> float:
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, z))))


def fit_curve(pairs: Iterable[tuple[float, int]]) -> tuple[float, float]:
    """(a, b) of win = sigmoid(a + b * logit(raw)), with 0 <= b <= 1.5."""
    import numpy as np

    data = list(pairs)
    x = np.array([_logit(p) for p, _ in data])
    y = np.array([float(w) for _, w in data])
    base = _logit(float(y.mean()))
    a, b = base, 0.0
    for fixed in (None, "clip"):
        if fixed == "clip":
            clipped = min(1.5, max(0.0, b))
            if clipped == b:
                break
            a, b = base, clipped
        for _ in range(50):
            p = 1.0 / (1.0 + np.exp(-np.clip(a + b * x, -30, 30)))
            w = np.maximum(p * (1 - p), 1e-6)
            if fixed == "clip":
                step_a, step_b = float((y - p).sum() / w.sum()), 0.0
            else:
                h = np.array([[w.sum(), (w * x).sum()], [(w * x).sum(), (w * x * x).sum() + 1.0]])
                g = np.array([(y - p).sum(), ((y - p) * x).sum() - b])
                step_a, step_b = (float(v) for v in np.linalg.solve(h, g))
            a, b = a + max(-2.0, min(2.0, step_a)), b + max(-2.0, min(2.0, step_b))
            if abs(step_a) + abs(step_b) < 1e-8:
                break
    return a, b


def build(rows: Iterable[Mapping[str, Any]], model_key: str) -> dict[str, Any]:
    """Curve for ``model_key`` from finished setups; ``ready`` is False when there are too few."""
    seen: set[tuple] = set()
    pairs: list[tuple[float, int]] = []
    days: set[Any] = set()
    for row in rows:
        outcome = str(row.get("outcome") or "").lower()
        won = 1 if outcome.startswith("tp") or outcome == "win" else 0 if outcome in {"sl", "loss"} else None
        created = row.get("created_at")
        if won is None or created is None or not model_key or str(row.get("model_key") or "") != model_key:
            continue
        try:
            raw = float(row["raw"])
        except (KeyError, TypeError, ValueError):
            continue
        if not 0.0 <= raw <= 1.0:
            continue
        # One setup logged on every scan is one observation, not hundreds.
        key = (row.get("asset"), row.get("timeframe"), str(row.get("direction") or "").lower(),
               row.get("strategy"), created.replace(minute=0, second=0, microsecond=0))
        if key in seen:
            continue
        seen.add(key)
        pairs.append((raw, won))
        days.add(created.date())
    out: dict[str, Any] = {"model_key": model_key, "setups": len(pairs), "days": len(days), "ready": False}
    if pairs:
        out["stated"] = round(sum(p for p, _ in pairs) / len(pairs), 4)
        out["won"] = round(sum(w for _, w in pairs) / len(pairs), 4)
    if len(pairs) < MIN_SETUPS or len(days) < MIN_DAYS or not 0 < sum(w for _, w in pairs) < len(pairs):
        return out
    a, b = fit_curve(pairs)
    return {**out, "ready": True, "a": round(a, 6), "b": round(b, 6),
            "x": _GRID, "y": [round(_sigmoid(a + b * _logit(p)), 6) for p in _GRID]}


_IDS_SQL = ("SELECT id FROM decision_log WHERE meta->>'outcome_tracked_at' IS NOT NULL AND id < :before "
            "ORDER BY id DESC LIMIT :window")
_ROWS_SQL = """
SELECT asset, timeframe, created_at, meta->>'direction' AS direction, meta->>'actual_outcome' AS outcome,
       meta->'features'->>'strategy_name' AS strategy,
       COALESCE(meta->'features'->>'champion_model_key', meta->'features'->>'ml_model_key') AS model_key,
       COALESCE(meta->'features'->>'champion_probability', meta->'features'->>'ml_raw_probability') AS raw
FROM decision_log
WHERE id = ANY(:ids) AND decision = 'rejected' AND meta->>'layer' = 'ml' AND created_at >= :cutoff
"""


async def _read_rows(session_factory: Any) -> list[dict[str, Any]]:
    """Small id-bound reads spread over the look-back (the whole period is millions of rows)."""
    from sqlalchemy import text

    from utils.timeutils import now_utc_naive

    cutoff = now_utc_naive() - timedelta(days=LOOKBACK_DAYS)
    async with session_factory() as session:
        top = int((await session.execute(text("SELECT MAX(id) FROM decision_log"))).scalar() or 0)
        lo, hi = 1, max(1, top)
        while lo < hi:  # created_at grows with id
            mid = (lo + hi) // 2
            at = (await session.execute(text(
                "SELECT created_at FROM decision_log WHERE id >= :m ORDER BY id LIMIT 1"), {"m": mid})).scalar()
            if at is None or at >= cutoff:
                hi = mid
            else:
                lo = mid + 1
        await session.rollback()
    rows: dict[int, dict[str, Any]] = {}
    span = max(1, (top + 1 - lo) // WINDOWS)
    for k in range(WINDOWS):
        before = top + 1 - span * k
        if before <= lo:
            break
        async with session_factory() as session:
            ids = [int(r[0]) for r in (await session.execute(
                text(_IDS_SQL), {"before": before, "window": WINDOW_ROWS})).all()]
            for i, row in enumerate((await session.execute(
                    text(_ROWS_SQL), {"ids": ids, "cutoff": cutoff})).mappings().all() if ids else []):
                rows[(k + 1) * 1_000_000 + i] = dict(row)
            await session.rollback()
    return list(rows.values())


async def refresh(model_key: str, session_factory: Any) -> dict[str, Any]:
    """Analytics, daily: refit and publish. A model without enough evidence publishes no curve."""
    if not enabled() or not model_key:
        return {"ready": False, "reason": "disabled" if not enabled() else "no_model_key"}
    curve = build(await _read_rows(session_factory), model_key)
    from core.redis_state import state

    state.set_sync(STATE_KEY, json.dumps(curve), ex=7 * 86400)
    logger.info("[ml_live_reliability] model=%s setups=%s days=%s ready=%s stated=%s won=%s slope=%s",
                model_key, curve["setups"], curve["days"], curve["ready"], curve.get("stated"),
                curve.get("won"), curve.get("b"))
    return curve


def _current() -> dict[str, Any] | None:
    if time.monotonic() - float(_cache["at"]) < 300.0 and _cache["at"]:
        return _cache["curve"]
    curve = None
    try:
        from core.redis_state import state

        raw = state.get_sync(STATE_KEY)
        curve = json.loads(raw) if raw else None
    except Exception:
        logger.debug("[ml_live_reliability] read failed", exc_info=True)
    _cache.update(at=time.monotonic(), curve=curve if isinstance(curve, dict) else None)
    return _cache["curve"]


def correct(raw: float, probability: float, model_key: str) -> float:
    """``probability``, lowered to the rate this model's setups at ``raw`` really won. Never raised."""
    if not enabled() or not model_key:
        return float(probability)
    curve = _current()
    if not curve or not curve.get("ready") or curve.get("model_key") != model_key:
        return float(probability)
    try:
        import numpy as np

        return min(float(probability), float(np.interp(float(raw), curve["x"], curve["y"])))
    except (KeyError, TypeError, ValueError):
        return float(probability)
