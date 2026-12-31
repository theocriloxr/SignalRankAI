"""Shadow trade replays on every tracked candidate setup, and the evidence of whether they predict.

Owner request (25 Dec 2026): record trade-replay odds on every candidate signal in
shadow mode, so we can test whether they predict outcomes before they are ever
used for scoring.

How it works:

* The analytics process sweeps ``decision_log`` rows that already carry a tracked
  outcome (``meta.outcome_tracked_at``) and a plan (entry, stop, first target):
  ML-refused setups, candidate-model forward observations and the other shadow
  layers. Rows younger than ``REPLAY_SHADOW_LAG_HOURS`` are left for a later pass
  so their outcome has time to be tracked.
* Rows logged since ``REPLAY_SHADOW_FORWARD_SINCE`` are replayed first: they are the
  forward evidence the daily pick waits for. The older backfill uses the time left
  over (29 Dec 2026: working oldest first, it was 19 days behind).
* For each one it runs :func:`engine.trade_replay.replay_trade` on stored
  ``market_candles`` that closed **before the row was created**: exactly what a
  live replay would have seen then, so the backfill is point in time.
* The result is stored as an ``ml_shadow_predictions`` row
  (``model_name='trade_replay_shadow'``, ``signal_id`` empty so no other reader
  mistakes it for a model prediction). ``probability`` is the share of decided
  replays where the target came first.
* :func:`evidence` compares those odds with the tracked outcomes: AUC of the
  replay, AUC of the ML probability on the same rows, the replay's AUC inside
  ML-probability quintiles (does it add anything the model does not already
  know?), calibration buckets with Wilson bounds, and a per-class view.

Nothing here gates, scores, sizes or delivers a signal. Whether to use it is the
owner's decision once the evidence is in.
"""
from __future__ import annotations

import asyncio
import bisect
import json
import logging
import math
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from sqlalchemy import text

logger = logging.getLogger(__name__)

MODEL_NAME = "trade_replay_shadow"
MODEL_VERSION = "v1"
TF_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "1h": 3_600_000,
         "4h": 14_400_000, "1d": 86_400_000}
HORIZON = {"1m": 120, "5m": 78, "15m": 64, "30m": 48, "1h": 48, "4h": 42, "1d": 20}
POOL_BARS = 2_000
CURSOR_KEY = "replay_shadow:cursors"
_cursors: dict[str, int] = {}


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(str(os.getenv(name) or default).strip())
    except ValueError:
        value = default
    return max(lo, min(hi, value))


def _forward_since() -> datetime:
    try:
        return datetime.fromisoformat(str(os.getenv("REPLAY_SHADOW_FORWARD_SINCE") or "2026-12-28").strip()[:10])
    except ValueError:
        return datetime(2026, 12, 28)


def config() -> dict[str, Any]:
    return {
        "enabled": str(os.getenv("REPLAY_SHADOW_ENABLED", "1")).strip().lower() in {"1", "true", "yes", "on"},
        "interval_seconds": _env_int("REPLAY_SHADOW_INTERVAL_SECONDS", 300, 30, 86_400),
        "pass_seconds": _env_int("REPLAY_SHADOW_PASS_SECONDS", 30, 5, 1_800),
        "window_ids": _env_int("REPLAY_SHADOW_WINDOW_IDS", 500, 50, 100_000),
        "replays": _env_int("REPLAY_SHADOW_REPLAYS", 1_000, 200, 10_000),
        "lag_hours": _env_int("REPLAY_SHADOW_LAG_HOURS", 72, 1, 720),
        "backfill_days": _env_int("REPLAY_SHADOW_BACKFILL_DAYS", 30, 1, 365),
        "forward_since": _forward_since(),
    }


def _first_target(raw: Any) -> float | None:
    value = raw
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = [part for part in value.replace("[", "").replace("]", "").split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    if isinstance(value, dict):
        value = value.get("price") or value.get("level")
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _norm_tf(tf: Any) -> str:
    tf = str(tf or "").lower()
    return {"24h": "1d", "1day": "1d", "60m": "1h"}.get(tf, tf)


def _decided(outcome: Any) -> int | None:
    label = str(outcome or "").lower()
    if label.startswith("tp"):
        return 1
    if label == "sl":
        return 0
    return None


_STATEMENT_TIMEOUT_MS = "5000"


def _session(label: str):
    from db.priority import DBPriority
    from db.session import get_session

    # Background work: it must never take a critical or interactive slot.
    # Critical work is admitted ahead of it, so it may queue: giving up at once threw away
    # finished replays whenever the write found the database busy.
    return get_session(priority=DBPriority.ANALYTICS, label=label, timeout_seconds=15.0, drop_if_busy=False)


async def _limit(session: Any) -> None:
    await session.execute(text("SELECT set_config('statement_timeout', :ms, true)"), {"ms": _STATEMENT_TIMEOUT_MS})


async def _start_cursor(session: Any, cfg: dict[str, Any]) -> int:
    # Newest replay row first via the primary key: no scan of the whole table.
    done = (await session.execute(text(
        "SELECT meta->>'decision_log_id' FROM ml_shadow_predictions WHERE model_name=:m ORDER BY id DESC LIMIT 1"
    ), {"m": MODEL_NAME})).scalar()
    if done:
        return int(done) + 1
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=int(cfg["backfill_days"]))
    first = (await session.execute(text(
        "SELECT id FROM decision_log WHERE created_at >= :s ORDER BY created_at LIMIT 1"
    ), {"s": since})).scalar()
    return int(first or 0)


async def _start_cursors(session: Any, cfg: dict[str, Any]) -> dict[str, int]:
    """Resume both sweeps; ``floor`` is the first forward row, where the backfill ends."""
    from db.models import RuntimeState

    row = await session.get(RuntimeState, CURSOR_KEY)
    saved = row.value if row is not None and isinstance(row.value, dict) else {}
    since = cfg["forward_since"].date().isoformat()
    if saved.get("since") == since and saved.get("floor") and all(isinstance(saved.get(k), int) for k in ("floor", "forward", "backfill")):
        return {k: int(saved[k]) for k in ("floor", "forward", "backfill")}
    floor = (await session.execute(text(
        "SELECT id FROM decision_log WHERE created_at >= :s ORDER BY created_at LIMIT 1"
    ), {"s": cfg["forward_since"]})).scalar()
    backfill = await _start_cursor(session, cfg)
    if not floor:  # nothing logged since the forward date yet
        return {"floor": 0, "forward": 0, "backfill": backfill}
    return {"floor": int(floor), "forward": max(int(floor), backfill), "backfill": backfill}


async def _save_cursors(session: Any, cfg: dict[str, Any], cursors: dict[str, int]) -> None:
    value = {"since": cfg["forward_since"].date().isoformat(), **cursors}
    await session.execute(text(
        "INSERT INTO runtime_state(key, value, expires_at, updated_at) VALUES (:k, CAST(:v AS JSONB), NULL, NOW()) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()"
    ), {"k": CURSOR_KEY, "v": json.dumps(value)})


async def run_once(*, now: datetime | None = None) -> dict[str, int]:
    """One bounded pass. Each step uses its own short background session."""
    from engine.trade_replay import ReplayRefused, replay_trade

    cfg = config()
    stats = {"scanned": 0, "stored": 0, "refused": 0, "windows": 0}
    if not cfg["enabled"]:
        return stats
    loop = asyncio.get_running_loop()
    deadline = loop.time() + float(cfg["pass_seconds"])
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    cutoff = now - timedelta(hours=int(cfg["lag_hours"]))
    async with _session("replay_shadow.bounds") as session:
        await _limit(session)
        if not _cursors:
            started = await _start_cursors(session, cfg)
            if started["floor"]:
                _cursors.update(started)
        cursors = _cursors or started
        # Stop just before the first row that is still too young to have a settled outcome.
        young = (await session.execute(text(
            "SELECT id FROM decision_log WHERE created_at >= :c ORDER BY created_at LIMIT 1"), {"c": cutoff}
        )).scalar()
        top = int(young) - 1 if young else int((await session.execute(text(
            "SELECT id FROM decision_log ORDER BY id DESC LIMIT 1"))).scalar() or 0)
        await session.rollback()
    # Forward rows first; the backfill stops where they begin, so no row is replayed twice.
    sweeps = [("forward", top)] if cursors["floor"] else []
    sweeps.append(("backfill", min(top, cursors["floor"] - 1) if cursors["floor"] else top))
    for name, last in sweeps:
        while cursors[name] <= last and loop.time() < deadline:
            lo, hi = cursors[name], min(cursors[name] + int(cfg["window_ids"]), last + 1)
            # Read, then let the connection go: the replays are CPU work and need no database.
            async with _session("replay_shadow.read") as session:
                await _limit(session)
                rows = (await session.execute(text(
                    "SELECT id, asset, timeframe, created_at, meta FROM decision_log "
                    "WHERE id >= :lo AND id < :hi AND meta->>'outcome_tracked_at' IS NOT NULL ORDER BY id"
                ), {"lo": lo, "hi": hi})).mappings().all()
                series = _plan_rows(rows)
                bars = await _load_bars(session, series)
                await session.rollback()
            stats["windows"] += 1
            stats["scanned"] += len(rows)
            new = await _compute(series, bars, cfg, replay_trade, ReplayRefused, stats)
            # Results and position commit together: a restart neither repeats nor skips a window.
            async with _session("replay_shadow.write") as session:
                await _limit(session)
                session.add_all(new)
                await _save_cursors(session, cfg, {**cursors, name: hi})
                await session.commit()
            cursors[name] = hi
    if stats["stored"] or stats["windows"]:
        logger.info("[replay_shadow] scanned=%s stored=%s refused=%s windows=%s forward=%s backfill=%s",
                    stats["scanned"], stats["stored"], stats["refused"], stats["windows"], cursors["forward"],
                    cursors["backfill"])
    return stats


async def _score_rows(session: Any, rows: Iterable[Any], cfg: dict[str, Any], replay_trade, refused_exc,
                      stats: dict[str, int]) -> list[Any]:
    series = _plan_rows(rows)
    return await _compute(series, await _load_bars(session, series), cfg, replay_trade, refused_exc, stats)


def _plan_rows(rows: Iterable[Any]) -> dict[tuple[str, str], list[Any]]:
    plans = []
    for row in rows:
        meta = row["meta"] if isinstance(row["meta"], dict) else json.loads(row["meta"] or "{}")
        tf = _norm_tf(row["timeframe"])
        target = _first_target(meta.get("take_profit"))
        try:
            entry, stop = float(meta.get("entry")), float(meta.get("stop_loss"))
        except (TypeError, ValueError):
            continue
        if tf not in TF_MS or target is None or not row["created_at"]:
            continue
        start = int(row["created_at"].replace(tzinfo=timezone.utc).timestamp() * 1000)
        plans.append((row, meta, tf, entry, stop, target, start))
    by_series: dict[tuple[str, str], list[Any]] = defaultdict(list)
    for plan in plans:
        by_series[(str(plan[0]["asset"] or "").upper(), plan[2])].append(plan)
    return by_series


async def _load_bars(session: Any, by_series: dict[tuple[str, str], list[Any]]) -> dict[tuple[str, str], list[tuple]]:
    out = {}
    for (asset, tf), group in by_series.items():
        bar_ms = TF_MS[tf]
        starts = [p[6] for p in group]
        bars = (await session.execute(text(
            "SELECT open_time_ms,open,high,low,close FROM market_candles WHERE symbol=:s AND timeframe=:tf "
            "AND open_time_ms >= :a AND open_time_ms < :b ORDER BY open_time_ms"
        ), {"s": asset, "tf": tf, "a": min(starts) - POOL_BARS * bar_ms, "b": max(starts)})).all()
        out[(asset, tf)] = [tuple(float(v) if i else int(v) for i, v in enumerate(b)) for b in bars]
    return out


async def _compute(by_series: dict[tuple[str, str], list[Any]], all_bars: dict[tuple[str, str], list[tuple]],
                   cfg: dict[str, Any], replay_trade, refused_exc, stats: dict[str, int]) -> list[Any]:
    from db.models import MLShadowPrediction

    out = []
    for (asset, tf), group in by_series.items():
        bar_ms = TF_MS[tf]
        bars = all_bars.get((asset, tf), [])
        times = [int(b[0]) for b in bars]
        for plan in group:
            row, meta, _tf, entry, stop, target, start = plan
            end = bisect.bisect_left(times, start)
            window = bars[max(0, end - POOL_BARS):end]
            try:
                result = await asyncio.to_thread(
                    replay_trade, window, bar_ms=bar_ms, direction=str(meta.get("direction") or ""), entry=entry,
                    stop=stop, target=target, start_ms=start, horizon_bars=HORIZON.get(tf, 48),
                    replays=int(cfg["replays"]), min_pool=150,
                )
            except refused_exc as exc:
                stats["refused"] += 1
                logger.debug("[replay_shadow] row %s refused: %s", row["id"], str(exc)[:120])
                continue
            except Exception as exc:  # one bad row must not stop the sweep
                logger.debug("[replay_shadow] row %s failed: %s", row["id"], type(exc).__name__)
                stats["refused"] += 1
                continue
            odds = result["odds"]
            decided = odds["target_first"] + odds["stop_first"]
            share = odds["target_first"] / decided if decided > 0 else 0.5
            features = meta.get("features") if isinstance(meta.get("features"), dict) else {}
            out.append(MLShadowPrediction(
                signal_id=None,
                model_name=MODEL_NAME,
                model_version=MODEL_VERSION,
                probability=round(share, 6),
                is_shadow=True,
                feature_schema_ok=True,
                meta={
                    "decision_log_id": int(row["id"]),
                    "asset": asset,
                    "timeframe": tf,
                    "layer": meta.get("layer"),
                    "reason": str(features.get("rejection_type") or "")[:40] or None,
                    "direction": meta.get("direction"),
                    "decision_created_at": row["created_at"].isoformat(),
                    "ml_probability": meta.get("ml_probability"),
                    "actual_outcome": meta.get("actual_outcome"),
                    "shadow_r": meta.get("shadow_r"),
                    "odds": odds,
                    "average_r": result["average_r"],
                    "target_r": result["plan"]["target_r"],
                    "break_even_rate": result["plan"]["break_even_rate"],
                    "history": {k: result["history"].get(k) for k in ("trials", "target", "stop", "neither", "average_r")},
                    "replays": result["replays"],
                    "seed": result["seed"],
                    "horizon_bars": result["horizon_bars"],
                    "pool_bars": result["pool_bars"],
                },
            ))
            stats["stored"] += 1
    return out


async def replay_shadow_loop(stop: asyncio.Event | None = None) -> None:
    cfg = config()
    if not cfg["enabled"]:
        logger.info("[replay_shadow] disabled")
        return
    logger.info("[replay_shadow] enabled interval=%ss replays=%s lag=%sh backfill=%sd", cfg["interval_seconds"],
                cfg["replays"], cfg["lag_hours"], cfg["backfill_days"])
    await asyncio.sleep(_env_int("REPLAY_SHADOW_STARTUP_DELAY_SECONDS", 420, 0, 3600))
    while stop is None or not stop.is_set():
        busy = False
        try:
            stats = await run_once()
            busy = stats["windows"] > 0 and stats["scanned"] > 0
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if "deferred" in str(exc):  # the database is busy with user work: wait our turn
                logger.info("[replay_shadow] pass deferred: %s", str(exc)[:200])
            else:
                logger.warning("[replay_shadow] pass failed: %s", str(exc)[:300])
        await asyncio.sleep(_env_int("REPLAY_SHADOW_BUSY_SLEEP_SECONDS", 60, 5, 3600) if busy else int(cfg["interval_seconds"]))


# ---------------------------------------------------------------- evidence

def auc(pairs: list[tuple[float, int]]) -> float | None:
    """Mann-Whitney AUC with tie handling; None without both classes."""
    pos = sum(1 for _, y in pairs if y == 1)
    neg = len(pairs) - pos
    if pos == 0 or neg == 0:
        return None
    ranked = sorted(pairs, key=lambda item: item[0])
    rank_sum, i = 0.0, 0
    while i < len(ranked):
        j = i
        while j + 1 < len(ranked) and ranked[j + 1][0] == ranked[i][0]:
            j += 1
        mean_rank = (i + j) / 2.0 + 1.0
        rank_sum += mean_rank * sum(1 for k in range(i, j + 1) if ranked[k][1] == 1)
        i = j + 1
    return (rank_sum - pos * (pos + 1) / 2.0) / (pos * neg)


def auc_interval(value: float | None, pos: int, neg: int) -> list[float] | None:
    """Hanley-McNeil 95 % interval."""
    if value is None or pos == 0 or neg == 0:
        return None
    q1, q2 = value / (2 - value), 2 * value * value / (1 + value)
    var = (value * (1 - value) + (pos - 1) * (q1 - value * value) + (neg - 1) * (q2 - value * value)) / (pos * neg)
    se = math.sqrt(max(var, 0.0))
    return [round(max(0.0, value - 1.96 * se), 4), round(min(1.0, value + 1.96 * se), 4)]


def _wilson(wins: int, n: int) -> list[float] | None:
    if n == 0:
        return None
    z, p = 1.96, wins / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return [round(centre - half, 4), round(centre + half, 4)]


def summarise(rows: list[dict[str, Any]], *, min_rows: int = 500) -> dict[str, Any]:
    """Evidence from stored shadow rows (``probability``, ``ml_probability``, ``outcome``, ``asset_class``)."""
    decided = [r for r in rows if r.get("y") is not None]
    pairs = [(float(r["p"]), int(r["y"])) for r in decided]
    pos = sum(y for _, y in pairs)
    neg = len(pairs) - pos
    replay_auc = auc(pairs)
    ml_rows = [(float(r["ml"]), int(r["y"])) for r in decided if r.get("ml") is not None]
    ml_auc = auc(ml_rows)
    # Inside ML-probability quintiles: does the replay separate winners the model scored alike?
    within: list[dict[str, Any]] = []
    with_ml = sorted([r for r in decided if r.get("ml") is not None], key=lambda r: float(r["ml"]))
    if len(with_ml) >= 50:
        size = len(with_ml) // 5
        for q in range(5):
            chunk = with_ml[q * size:(q + 1) * size if q < 4 else len(with_ml)]
            value = auc([(float(r["p"]), int(r["y"])) for r in chunk])
            within.append({"quintile": q + 1, "n": len(chunk), "auc": None if value is None else round(value, 4)})
    weighted = [(w["auc"], w["n"]) for w in within if w["auc"] is not None]
    within_auc = (sum(a * n for a, n in weighted) / sum(n for _, n in weighted)) if weighted else None
    buckets = []
    for lo in (0.0, 0.3, 0.4, 0.5, 0.6, 0.7):
        hi = {0.0: 0.3, 0.3: 0.4, 0.4: 0.5, 0.5: 0.6, 0.6: 0.7, 0.7: 1.01}[lo]
        inside = [y for p, y in pairs if lo <= p < hi]
        if inside:
            buckets.append({"from": lo, "to": min(hi, 1.0), "n": len(inside),
                            "actual": round(sum(inside) / len(inside), 4), "range_95": _wilson(sum(inside), len(inside))})
    classes: dict[str, list[tuple[float, int]]] = defaultdict(list)
    for r in decided:
        classes[str(r.get("asset_class") or "other")].append((float(r["p"]), int(r["y"])))
    per_class = {
        name: {"n": len(items), "auc": None if auc(items) is None else round(auc(items), 4)}
        for name, items in sorted(classes.items()) if len(items) >= 50
    }
    interval = auc_interval(replay_auc, pos, neg)
    within_n = sum(w["n"] for w in within)
    within_interval = auc_interval(within_auc, max(1, int(within_n * pos / max(1, len(pairs)))),
                                   max(1, within_n - int(within_n * pos / max(1, len(pairs))))) if within_auc else None
    if len(pairs) < min_rows:
        verdict = "collecting"
        line = f"{len(pairs)} decided setups so far; at least {min_rows} are needed before any conclusion."
    elif interval and interval[0] > 0.5 and within_interval and within_interval[0] > 0.5:
        verdict = "adds_information"
        line = ("The replay separates winners from losers, including among setups the ML model scored alike. "
                "Worth testing as a model feature (owner decision).")
    elif interval and interval[0] > 0.5:
        verdict = "predictive_but_redundant"
        line = "The replay predicts outcomes, but not beyond what the ML probability already captures."
    else:
        verdict = "not_predictive"
        line = "No reliable relationship between the replay odds and tracked outcomes yet."
    return {
        "rows": len(rows),
        "decided": len(pairs),
        "base_rate": round(pos / len(pairs), 4) if pairs else None,
        "replay_auc": None if replay_auc is None else round(replay_auc, 4),
        "replay_auc_95": interval,
        "ml_auc_same_rows": None if ml_auc is None else round(ml_auc, 4),
        "replay_auc_within_ml_quintiles": None if within_auc is None else round(within_auc, 4),
        "replay_auc_within_ml_quintiles_95": within_interval,
        "within_ml_quintiles": within,
        "calibration": buckets,
        "per_class": per_class,
        "verdict": verdict,
        "line": line,
    }


async def evidence(session: Any, *, days: int = 30) -> dict[str, Any]:
    """Join the stored replay odds to the current tracked outcome of their decision rows."""
    from services.asset_registry import classify_asset

    started = time.monotonic()
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=max(1, min(int(days), 365)))
    result = await session.execute(text(
        "SELECT p.probability, p.meta->>'ml_probability' AS ml, p.meta->>'asset' AS asset, "
        "COALESCE(d.meta->>'actual_outcome', p.meta->>'actual_outcome') AS outcome "
        "FROM ml_shadow_predictions p LEFT JOIN decision_log d ON d.id = CAST(p.meta->>'decision_log_id' AS BIGINT) "
        "WHERE p.model_name=:m AND p.created_at >= :s LIMIT 200000"
    ), {"m": MODEL_NAME, "s": since})
    rows = []
    for prob, ml, asset, outcome in result.all():
        try:
            ml_value = float(ml) if ml not in (None, "", "None") else None
        except ValueError:
            ml_value = None
        rows.append({"p": float(prob), "ml": ml_value, "y": _decided(outcome),
                     "asset_class": classify_asset(asset or "") if asset else "other"})
    summary = summarise(rows)
    summary.update({"days": days, "model_name": MODEL_NAME, "seconds": round(time.monotonic() - started, 2),
                    "note": "Shadow only: replay odds do not affect any signal. Using them is the owner's decision."})
    return summary
