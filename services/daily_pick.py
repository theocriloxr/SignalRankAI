"""Daily pick: one best setup a day, judged by measured win rate, in shadow until it earns live (28 Dec 2026).

Owner request: a signal every day, whatever the risk/reward, as long as it is a quality
setup with a high win rate, instead of weeks of silence and then a loser.

How it works (analytics process, hourly by default):

* Candidates are the last ``DAILY_PICK_LOOKBACK_MINUTES`` of setups the engine turned away
  for *soft* reasons (score bar, risk/reward floor, confluence, model gate). Setups refused
  for hard reasons (stale data, market closed, duplicate or exposure limits, bad geometry,
  missed entry) are never considered.
* Each candidate's exact plan (entry, stop, first target) is replayed on this market's own
  past bars up to now (:mod:`engine.trade_replay`). Any risk/reward is allowed; what counts
  is the win rate (target before stop, among decided replays) and the expectancy it implies.
* The first candidate of the UTC day that clears ``DAILY_PICK_MIN_WIN`` and
  ``DAILY_PICK_MIN_EXPECTANCY_R`` and whose price is still near its entry becomes the day's
  pick. With Claude configured, Claude reviews it and can veto it.
* Every pick is labelled from real candles once its horizon has passed (target first, stop
  first, or neither), and the rule as a whole is also scored on the stored shadow replays of
  every candidate (``trade_replay_shadow``) over the last 14 days.
* ``ready_for_live`` is true only when the realised win rate's 95% lower bound, at the
  qualifying setups' average reward, gives at least ``DAILY_PICK_MIN_CAUTIOUS_R`` (0.05R)
  expectancy on at least 300 independent setups (one per asset/timeframe/direction per 6 h),
  counting only setups from ``DAILY_PICK_EVIDENCE_SINCE`` (28 Dec 2026) on: the thresholds
  were chosen on earlier data, so only later data can confirm them. Nothing here delivers a signal; going live is a separate, explicit step.
* The main owner alone gets a private, clearly marked test message (:mod:`services.daily_pick_preview`).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text

logger = logging.getLogger(__name__)

LATEST_KEY = "daily_pick:latest"
HISTORY_KEY = "daily_pick:history"
EVIDENCE_KEY = "daily_pick:evidence"
NO_PICK_KEY = "daily_pick:no_pick_note"
TF_MS = {"5m": 300_000, "15m": 900_000, "30m": 1_800_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}
HORIZON = {"5m": 78, "15m": 64, "30m": 48, "1h": 48, "4h": 42, "1d": 20}
POOL_BARS = 2_000

# Hard refusals: a daily pick must never override these.
HARD_REASON_PARTS = (
    "stale", "market_hours", "closed", "duplicate", "exposure", "geometry", "missed_entry", "beyond_limit",
    "no_usable", "invalid", "unavailable", "cooldown", "blackout", "halt", "kill", "circuit", "spread",
    "liquidity", "too_old", "expired", "error", "timeout", "news_event", "correlat", "max_open", "budget",
)


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        value = float(str(os.getenv(name) or default).strip())
    except ValueError:
        value = default
    return max(lo, min(hi, value))


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    return int(_env_float(name, default, lo, hi))


def _since(value: str) -> datetime:
    try:
        return datetime.fromisoformat(str(value).strip()[:19]).replace(tzinfo=None)
    except ValueError:
        return datetime(2026, 12, 28)


def config() -> dict[str, Any]:
    return {
        "enabled": str(os.getenv("DAILY_PICK_ENABLED", "1")).strip().lower() in {"1", "true", "yes", "on"},
        "min_win": _env_float("DAILY_PICK_MIN_WIN", 0.55, 0.40, 0.95),
        "min_expectancy_r": _env_float("DAILY_PICK_MIN_EXPECTANCY_R", 0.10, 0.0, 2.0),
        "min_target_r": _env_float("DAILY_PICK_MIN_TARGET_R", 0.40, 0.10, 5.0),
        "lookback_minutes": _env_int("DAILY_PICK_LOOKBACK_MINUTES", 90, 15, 720),
        "max_candidates": _env_int("DAILY_PICK_MAX_CANDIDATES", 60, 5, 300),
        "interval_seconds": _env_int("DAILY_PICK_INTERVAL_SECONDS", 3600, 600, 86400),
        "evidence_days": _env_int("DAILY_PICK_EVIDENCE_DAYS", 14, 3, 60),
        "min_independent": _env_int("DAILY_PICK_MIN_INDEPENDENT", 300, 50, 100000),
        # Forward evidence only: the rule's thresholds were chosen on data up to 27 Dec 2026.
        "evidence_since": _since(os.getenv("DAILY_PICK_EVIDENCE_SINCE") or "2026-12-28"),
        "min_cautious_r": _env_float("DAILY_PICK_MIN_CAUTIOUS_R", 0.05, 0.0, 1.0),
    }


def is_hard_refusal(reason: str) -> bool:
    low = str(reason or "").lower()
    return any(part in low for part in HARD_REASON_PARTS)


def wilson(wins: int, n: int, z: float = 1.96) -> tuple[float, float] | None:
    if n <= 0:
        return None
    p = wins / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)


def judge_population(rows: list[tuple[int, float]]) -> dict[str, Any]:
    """rows: (won 0/1, target_r) per independent qualifying setup. Ready only on a cautious positive edge."""
    n = len(rows)
    wins = sum(w for w, _ in rows)
    avg_r = (sum(r for _, r in rows) / n) if n else None
    bounds = wilson(wins, n)
    realised = (sum(r if w else -1.0 for w, r in rows) / n) if n else None
    cautious = None if not bounds or avg_r is None else round(bounds[0] * avg_r - (1 - bounds[0]), 3)
    return {"independent_setups": n, "win_rate": round(wins / n, 4) if n else None, "win_rate_95": bounds,
            "average_target_r": None if avg_r is None else round(avg_r, 3),
            "realised_r_per_trade": None if realised is None else round(realised, 3),
            "cautious_expectancy_r": cautious}


def _first_target(raw: Any) -> float | None:
    value = raw
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    if isinstance(value, dict):
        value = value.get("price")
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out > 0 else None


def _session(label: str, timeout: float = 15.0):
    from db.priority import DBPriority
    from db.session import get_session

    # Wait for a turn within the timeout; by default analytics work is refused when busy.
    return get_session(priority=DBPriority.ANALYTICS, label=label, timeout_seconds=timeout, drop_if_busy=False)


async def _limit(session: Any, ms: int = 8000) -> None:
    await session.execute(text("SELECT set_config('statement_timeout', :ms, true)"), {"ms": str(int(ms))})


def _redis_get(key: str) -> Any:
    try:
        from core.redis_state import state

        raw = state.get_sync(key)
        return json.loads(raw) if raw else None
    except Exception:
        return None


def _redis_set(key: str, value: Any, ex: int) -> None:
    try:
        from core.redis_state import state

        state.set_sync(key, json.dumps(value, default=str), ex=ex)
    except Exception:
        logger.debug("[daily_pick] redis write failed key=%s", key, exc_info=True)


async def _candidates(session: Any, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    await _limit(session)
    first = (await session.execute(text(
        "SELECT id FROM decision_log WHERE created_at >= now() - make_interval(mins => :m) ORDER BY created_at LIMIT 1"),
        {"m": int(cfg["lookback_minutes"])})).scalar()
    if not first:
        return []
    rows = (await session.execute(text(
        "SELECT id, asset, timeframe, reason, created_at, meta FROM decision_log WHERE id >= :a "
        "AND decision IN ('skipped', 'rejected') AND meta ? 'entry' AND meta ? 'stop_loss' "
        "ORDER BY id DESC LIMIT 4000"), {"a": int(first)})).mappings().all()
    seen: set[tuple[str, str, str]] = set()
    out = []
    for row in rows:
        meta = row["meta"] if isinstance(row["meta"], dict) else json.loads(row["meta"] or "{}")
        tf = str(row["timeframe"] or "").lower()
        direction = str(meta.get("direction") or "").lower()
        key = (str(row["asset"] or "").upper(), tf, direction)
        if tf not in TF_MS or key in seen or is_hard_refusal(row["reason"]):
            continue
        target = _first_target(meta.get("take_profit"))
        try:
            entry, stop = float(meta.get("entry")), float(meta.get("stop_loss"))
        except (TypeError, ValueError):
            continue
        if target is None or entry <= 0 or stop <= 0:
            continue
        seen.add(key)
        out.append({"decision_log_id": int(row["id"]), "asset": key[0], "timeframe": tf, "direction": direction,
                    "entry": entry, "stop_loss": stop, "target": target, "reason": str(row["reason"] or "")[:80],
                    "strategy": meta.get("strategy_name") or meta.get("strategy"), "score": meta.get("score"),
                    "created_at": row["created_at"].isoformat() if row["created_at"] else None})
        if len(out) >= int(cfg["max_candidates"]):
            break
    return out


async def _bars(session: Any, asset: str, tf: str, since_ms: int | None = None) -> list[tuple]:
    await _limit(session)
    if since_ms is None:
        rows = (await session.execute(text(
            "SELECT open_time_ms, open, high, low, close FROM market_candles WHERE symbol=:s AND timeframe=:tf "
            "ORDER BY open_time_ms DESC LIMIT :n"), {"s": asset, "tf": tf, "n": POOL_BARS})).all()
        rows = list(reversed(rows))
    else:
        rows = (await session.execute(text(
            "SELECT open_time_ms, open, high, low, close FROM market_candles WHERE symbol=:s AND timeframe=:tf "
            "AND open_time_ms >= :a ORDER BY open_time_ms LIMIT 400"), {"s": asset, "tf": tf, "a": int(since_ms)})).all()
    return [(int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in rows]


def assess(candidate: dict[str, Any], bars: list[tuple], cfg: dict[str, Any]) -> dict[str, Any] | None:
    """Replay the plan from now. Returns the scored candidate, or None when it cannot be judged."""
    from services.setup_analysis import _replay_sync

    if len(bars) < 200:
        return None
    side = 1 if candidate["direction"] in {"long", "buy"} else -1
    entry, stop = candidate["entry"], candidate["stop_loss"]
    risk = (entry - stop) * side
    if risk <= 0:
        return None
    price = bars[-1][4]
    drift = (price - entry) * side / risk  # how far price already moved, in R
    if drift > 0.25 or drift < -0.5:
        return None  # the entry is no longer a fair fill
    replay = _replay_sync(bars, candidate["timeframe"], candidate["direction"], entry, stop, candidate["target"])
    if not replay.get("available") or replay.get("target_first_share") is None:
        return None
    return {**candidate, "price_at_pick": price, "drift_r": round(drift, 3), "replay": replay,
            "win": replay["target_first_share"], "target_r": replay["target_r"],
            "expectancy_r": replay["expectancy_r_decided"]}


def qualifies(scored: dict[str, Any], cfg: dict[str, Any]) -> bool:
    return (scored["win"] >= cfg["min_win"] and scored["expectancy_r"] >= cfg["min_expectancy_r"]
            and scored["target_r"] >= cfg["min_target_r"])


def label_outcome(pick: dict[str, Any], bars: list[tuple], start_ms: int) -> str | None:
    """'tp1' / 'sl' / 'neither' once the horizon has passed; None while open. Same-bar touch counts as the stop."""
    side = 1 if pick["direction"] in {"long", "buy"} else -1
    horizon = HORIZON.get(pick["timeframe"], 48)
    after = [b for b in bars if b[0] >= start_ms][:horizon]
    for _t, _o, high, low, _c in after:
        hit_stop = low <= pick["stop_loss"] if side > 0 else high >= pick["stop_loss"]
        hit_target = high >= pick["target"] if side > 0 else low <= pick["target"]
        if hit_stop:
            return "sl"
        if hit_target:
            return "tp1"
    return "neither" if len(after) >= horizon else None


async def _review_with_claude(pick: dict[str, Any]) -> dict[str, Any] | None:
    from services.setup_analysis import claude_read

    setup = {"direction": pick["direction"], "entry": pick["entry"], "stop_loss": pick["stop_loss"],
             "take_profit": [pick["target"]], "strategy_name": pick.get("strategy"), "score": pick.get("score")}
    return await claude_read(asset=pick["asset"], timeframe=pick["timeframe"], setup=setup, indicators={},
                             replay=pick["replay"])


async def choose(cfg: dict[str, Any]) -> dict[str, Any] | None:
    async with _session("daily_pick.candidates") as session:
        candidates = await _candidates(session, cfg)
        await session.rollback()
    scored: list[dict[str, Any]] = []
    by_series: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for c in candidates:
        by_series[(c["asset"], c["timeframe"])].append(c)
    for (asset, tf), group in by_series.items():
        try:
            async with _session("daily_pick.bars") as session:
                bars = await _bars(session, asset, tf)
                await session.rollback()
        except Exception as exc:
            logger.debug("[daily_pick] bars failed %s %s: %s", asset, tf, type(exc).__name__)
            continue
        for c in group:
            result = await asyncio.to_thread(assess, c, bars, cfg)
            if result:
                scored.append(result)
    passing = sorted((s for s in scored if qualifies(s, cfg)), key=lambda s: s["expectancy_r"], reverse=True)
    for pick in passing[:3]:
        review = await _review_with_claude(pick)
        pick["claude"] = review
        if review and review.get("verdict") == "avoid":
            pick["claude_vetoed"] = True
            continue
        pick["candidates_scored"] = len(scored)
        pick["candidates_passing"] = len(passing)
        return pick
    return None


async def _label_history(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for item in history:
        if item.get("outcome") or not item.get("picked_at_ms"):
            continue
        try:
            async with _session("daily_pick.label") as session:
                bars = await _bars(session, item["asset"], item["timeframe"], since_ms=int(item["picked_at_ms"]))
                await session.rollback()
        except Exception:
            continue
        outcome = label_outcome(item, bars, int(item["picked_at_ms"]))
        if outcome:
            item["outcome"] = outcome
            item["outcome_r"] = item["target_r"] if outcome == "tp1" else (-1.0 if outcome == "sl" else 0.0)
    return history


async def population_evidence(cfg: dict[str, Any]) -> dict[str, Any]:
    """Score the rule on every stored candidate replay (trade_replay_shadow), one day at a time,
    one setup per asset/timeframe/direction per 6 hours (repeats of one setup are not independent)."""
    rows: list[tuple[int, float]] = []
    skipped: list[str] = []
    today = datetime.now(timezone.utc).replace(tzinfo=None, hour=0, minute=0, second=0, microsecond=0)
    for back in range(int(cfg["evidence_days"]), 0, -1):
        start = today - timedelta(days=back)
        if start + timedelta(days=1) <= cfg["evidence_since"]:
            continue  # before the forward-evidence start: nothing on this day can count
        try:
            async with _session("daily_pick.evidence", 20.0) as session:
                await _limit(session, 15000)
                result = await session.execute(text(
                    "SELECT DISTINCT ON (p.meta->>'asset', p.meta->>'timeframe', p.meta->>'direction', "
                    "floor(extract(epoch FROM d.created_at) / 21600)) "
                    "COALESCE(d.meta->>'actual_outcome', p.meta->>'actual_outcome') AS outcome, "
                    "(p.meta->>'target_r')::float AS r FROM ml_shadow_predictions p "
                    "JOIN decision_log d ON d.id = CAST(p.meta->>'decision_log_id' AS BIGINT) "
                    "WHERE p.model_name = 'trade_replay_shadow' AND p.created_at >= :a AND p.created_at < :b "
                    "AND d.created_at >= :since "
                    "AND p.probability >= :w AND (p.meta->>'target_r')::float >= :mr "
                    "AND p.probability * (p.meta->>'target_r')::float - (1 - p.probability) >= :me "
                    "AND COALESCE(d.meta->>'actual_outcome', p.meta->>'actual_outcome') IN ('sl','tp1','tp2','tp3') "
                    "ORDER BY p.meta->>'asset', p.meta->>'timeframe', p.meta->>'direction', "
                    "floor(extract(epoch FROM d.created_at) / 21600), p.created_at"),
                    {"a": start, "b": start + timedelta(days=1), "since": cfg["evidence_since"], "w": cfg["min_win"], "mr": cfg["min_target_r"],
                     "me": cfg["min_expectancy_r"]})
                rows.extend((1 if str(o).startswith("tp") else 0, float(r)) for o, r in result.all())
                await session.rollback()
        except Exception as exc:
            skipped.append(start.date().isoformat())
            logger.info("[daily_pick] evidence day %s skipped: %s", start.date(), type(exc).__name__)
    judged = judge_population(rows)
    judged["days_skipped"] = skipped
    judged["ready_for_live"] = bool(
        not skipped  # a day that could not be read may be the losing one
        and judged["independent_setups"] >= cfg["min_independent"]
        and judged["cautious_expectancy_r"] is not None and judged["cautious_expectancy_r"] >= cfg["min_cautious_r"]
    )
    judged["days"] = int(cfg["evidence_days"])
    judged["since"] = cfg["evidence_since"].date().isoformat()
    judged["generated_at"] = datetime.now(timezone.utc).isoformat()
    return judged


async def _owner_preview(history: list[dict[str, Any]]) -> None:
    from services import daily_pick_preview as preview

    await preview.notify(history, lambda: _redis_set(HISTORY_KEY, history, 120 * 86400))

    def claim(day: str) -> bool:
        if _redis_get(NO_PICK_KEY) == day:
            return False
        _redis_set(NO_PICK_KEY, day, 3 * 86400)
        return True

    await preview.notify_no_pick(history, claim)


async def run_once(*, with_evidence: bool = False) -> dict[str, Any]:
    cfg = config()
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    history = _redis_get(HISTORY_KEY) or []
    history = await _label_history(history)
    stats: dict[str, Any] = {"day": day, "picked": False}
    if not any(h.get("day") == day for h in history):
        pick = await choose(cfg)
        if pick:
            pick.update({"day": day, "picked_at": datetime.now(timezone.utc).isoformat(),
                         "picked_at_ms": int(time.time() * 1000), "mode": "shadow", "outcome": None})
            history.append(pick)
            stats["picked"] = True
            logger.info("[daily_pick] %s %s %s win=%.2f R=%.2f exp=%+.2f", pick["asset"], pick["timeframe"],
                        pick["direction"], pick["win"], pick["target_r"], pick["expectancy_r"])
    history = history[-90:]
    _redis_set(HISTORY_KEY, history, 120 * 86400)
    try:
        await _owner_preview(history)
    except Exception as exc:  # a message must never cost the pick or its evidence
        logger.warning("[daily_pick] owner preview failed: %s", type(exc).__name__)
    if with_evidence:
        _redis_set(EVIDENCE_KEY, await population_evidence(cfg), 7 * 86400)
    return stats


def summary() -> dict[str, Any]:
    cfg = config()
    history = _redis_get(HISTORY_KEY) or []
    decided = [(1 if h["outcome"] == "tp1" else 0, float(h.get("target_r") or 0)) for h in history
               if h.get("outcome") in {"tp1", "sl"}]
    keep = ("day", "asset", "timeframe", "direction", "entry", "stop_loss", "target", "win", "target_r",
            "expectancy_r", "reason", "outcome", "outcome_r", "mode", "picked_at", "candidates_passing")
    picks = [{k: h.get(k) for k in keep} | {"claude": (h.get("claude") or {}).get("verdict")}
             for h in reversed(history[-30:])]
    return {"rule": {k: cfg[k] for k in ("min_win", "min_expectancy_r", "min_target_r", "min_independent",
                                         "min_cautious_r")},
            "picks": picks, "picks_record": judge_population(decided),
            "rule_evidence": _redis_get(EVIDENCE_KEY), "mode": "shadow",
            "note": "Shadow only: picks are recorded and scored, never delivered to users. The main owner gets a "
                    "private test message. Live delivery is a separate step "
                    "once the rule's evidence is ready."}


async def daily_pick_loop(stop: asyncio.Event | None = None) -> None:
    cfg = config()
    if not cfg["enabled"]:
        logger.info("[daily_pick] disabled")
        return
    from services.daily_pick_preview import readiness

    logger.info("[daily_pick] enabled owner_preview=%s", readiness())
    await asyncio.sleep(_env_int("DAILY_PICK_STARTUP_DELAY_SECONDS", 600, 0, 7200))
    passes = 0
    while stop is None or not stop.is_set():
        started = time.monotonic()
        try:
            await run_once(with_evidence=(passes % 6 == 0))
            passes += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Retry soon and keep the evidence refresh pending, rather than lose the hour.
            logger.warning("[daily_pick] pass failed, retrying in 300s: %s", str(exc)[:300])
            await asyncio.sleep(300)
            continue
        await asyncio.sleep(max(300, cfg["interval_seconds"] - int(time.monotonic() - started)))
