"""Gate scorecard: how the setups each gate turned away actually turned out (27 Dec 2026).

The rule gates (score bar, trend strength, sessions, quality filters) log their
rejections as ``decision='skipped'`` and nothing followed those setups to an
outcome, so nobody could tell whether a gate was blocking winners or losers.
This job closes that loop, in shadow:

* Every ``GATE_SCORECARD_INTERVAL_SECONDS`` (12 h) the analytics process reads
  random primary-key windows of ``decision_log`` from setups created between
  ``GATE_SCORECARD_FROM_DAYS`` (9) and ``GATE_SCORECARD_TO_DAYS`` (2) days ago,
  so each one has had time to play out.
* Each row is put in a gate family by its reason. Up to ``GATE_SCORECARD_PER_GATE``
  (300) per family are labelled from stored ``market_candles``: did price reach
  the setup's own first target before its stop within 48 bars, and would a
  1R, 1.5R or 2R target have been reached first. A bar touching both counts as
  the stop (conservative). Delivered signals are scored the same way as a baseline.
* The result (per gate: counts, hit rate with a 95 % Wilson range, the hit rate
  needed to break even, average R) goes to Redis for the owner page and a
  short public summary. Nothing gates, scores, sizes or delivers a signal from it;
  changing a gate stays the owner's decision.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import random
import re
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from sqlalchemy import text

logger = logging.getLogger(__name__)

REDIS_KEY = "gate_scorecard:latest"
HISTORY_KEY = "gate_scorecard:history"
TF_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "1h": 3_600_000,
         "4h": 14_400_000, "1d": 86_400_000}
HORIZON_BARS = 48
MIN_BARS = 12
ALT_TARGETS = (1.0, 1.5, 2.0)
_STATEMENT_TIMEOUT_MS = "5000"

# (key, label, test on (decision, reason, layer)). First match wins; order matters.
_SCORE = re.compile(r"^ultra:Score (\d+(?:\.\d+)?) < 80")
GATES: tuple[tuple[str, str], ...] = (
    ("delivered", "Delivered signals"),
    ("ultra_score_70_79", "Ultra score 70-79 (needs 80)"),
    ("ultra_score_below_70", "Ultra score below 70"),
    ("ultra_confluence", "Ultra confluence below 35%"),
    ("ultra_regime", "Ultra regime not trending"),
    ("ultra_session", "Ultra session not allowed"),
    ("weak_trend", "Weak trend (low ADX)"),
    ("fx_mtf", "FX higher-timeframe mismatch"),
    ("quality_rr", "Reward/risk too high"),
    ("low_liquidity", "Low liquidity session"),
    ("stretched", "Price stretched from EMA50"),
    ("risk_volatility", "Risk/volatility"),
    ("poor_rr", "Reward/risk below minimum"),
    ("ml_filter", "ML filter"),
)
LABELS = dict(GATES)


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(str(os.getenv(name) or default).strip())
    except ValueError:
        value = default
    return max(lo, min(hi, value))


def config() -> dict[str, Any]:
    return {
        "enabled": str(os.getenv("GATE_SCORECARD_ENABLED", "1")).strip().lower() in {"1", "true", "yes", "on"},
        "interval_seconds": _env_int("GATE_SCORECARD_INTERVAL_SECONDS", 43_200, 600, 604_800),
        "from_days": _env_int("GATE_SCORECARD_FROM_DAYS", 9, 3, 60),
        "to_days": _env_int("GATE_SCORECARD_TO_DAYS", 2, 1, 30),
        "per_gate": _env_int("GATE_SCORECARD_PER_GATE", 300, 30, 2_000),
        "windows": _env_int("GATE_SCORECARD_WINDOWS", 80, 5, 1_000),
        "window_ids": _env_int("GATE_SCORECARD_WINDOW_IDS", 400, 50, 5_000),
        "pass_seconds": _env_int("GATE_SCORECARD_PASS_SECONDS", 300, 30, 3_600),
    }


def classify(decision: str, reason: str, layer: str | None) -> str | None:
    """Map one decision row to a gate family, or None when it is not a gate rejection."""
    decision = (decision or "").lower()
    reason = reason or ""
    if decision == "issued":
        return "delivered"
    if decision == "rejected" and reason == "ml_filter" and (layer or "") == "ml":
        return "ml_filter"
    if decision != "skipped":
        return None
    match = _SCORE.match(reason)
    if match:
        score = float(match.group(1))
        if score == 0.0:
            return None  # "Score 0.0" rows carry the confluence reason instead
        return "ultra_score_70_79" if score >= 70 else "ultra_score_below_70"
    if reason.startswith("ultra:Score 0.0"):
        return "ultra_confluence"
    if reason.startswith("ultra:Regime"):
        return "ultra_regime"
    if reason.startswith("ultra:Session"):
        return "ultra_session"
    if reason.startswith("Weak trend"):
        return "weak_trend"
    if reason.startswith("quality_fx_mtf"):
        return "fx_mtf"
    if reason.startswith("quality_rr"):
        return "quality_rr"
    if reason.startswith("Low liquidity"):
        return "low_liquidity"
    if reason.startswith("Price") and "EMA50" in reason:
        return "stretched"
    if reason == "risk/volatility":
        return "risk_volatility"
    if reason.startswith("validation:Poor RR"):
        return "poor_rr"
    return None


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
        value = value.get("price") or value.get("level")
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def plan_of(meta: dict[str, Any]) -> tuple[str, float, float, float] | None:
    """(direction, entry, stop, first target) when the row carries a coherent plan."""
    direction = str(meta.get("direction") or "").lower()
    direction = {"buy": "long", "sell": "short"}.get(direction, direction)
    try:
        entry, stop = float(meta.get("entry")), float(meta.get("stop_loss"))
    except (TypeError, ValueError):
        return None
    target = _first_target(meta.get("take_profit"))
    if direction not in {"long", "short"} or target is None or entry <= 0 or stop <= 0:
        return None
    if direction == "long" and not (stop < entry < target):
        return None
    if direction == "short" and not (target < entry < stop):
        return None
    return direction, entry, stop, target


def label_path(bars: Iterable[tuple], direction: str, entry: float, stop: float, target: float) -> dict[str, Any] | None:
    """Which level price reached first after the setup. ``bars`` are (t, o, h, l, c) in time order.

    A bar that touches both the stop and a target counts as the stop.
    Returns None with fewer than MIN_BARS bars.
    """
    bars = list(bars)[:HORIZON_BARS]
    if len(bars) < MIN_BARS:
        return None
    risk = abs(entry - stop)
    levels = {"own": target, **{f"r{k:g}": (entry + k * risk if direction == "long" else entry - k * risk) for k in ALT_TARGETS}}
    first: dict[str, str] = {}
    for _t, _o, high, low, _c in bars:
        stopped = low <= stop if direction == "long" else high >= stop
        for name, level in levels.items():
            if name in first:
                continue
            reached = high >= level if direction == "long" else low <= level
            if stopped:
                first[name] = "stop"
            elif reached:
                first[name] = "target"
        if len(first) == len(levels):
            break
    reward_r = abs(target - entry) / risk
    out = {"rr": reward_r}
    for name in levels:
        out[name] = first.get(name, "neither")
    return out


def _wilson(wins: int, n: int) -> list[float] | None:
    if n <= 0:
        return None
    z, p = 1.96, wins / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return [round(centre - half, 4), round(centre + half, 4)]


def summarise(labelled: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Per-gate rows for the owner card, in GATES order."""
    out = []
    for key, label in GATES:
        items = labelled.get(key) or []
        if not items:
            continue
        target = sum(1 for x in items if x["own"] == "target")
        stop = sum(1 for x in items if x["own"] == "stop")
        decided = target + stop
        avg_rr = sum(x["rr"] for x in items) / len(items)
        avg_r = sum(x["rr"] if x["own"] == "target" else -1.0 if x["own"] == "stop" else 0.0 for x in items) / len(items)
        break_even = 1.0 / (1.0 + avg_rr)
        rng = _wilson(target, decided)
        alt = {}
        for k in ALT_TARGETS:
            name = f"r{k:g}"
            alt[f"{k:g}R"] = round(sum(k if x[name] == "target" else -1.0 if x[name] == "stop" else 0.0 for x in items) / len(items), 4)
        if decided < 40 or rng is None:
            verdict = "too_few"
        elif rng[1] < break_even:
            verdict = "blocks_losers"
        elif rng[0] > break_even:
            verdict = "blocks_winners"
        else:
            verdict = "near_break_even"
        out.append({
            "gate": key, "label": label, "sampled": len(items), "target_first": target, "stop_first": stop,
            "neither": len(items) - decided, "hit_rate": round(target / decided, 4) if decided else None,
            "hit_rate_95": rng, "break_even": round(break_even, 4), "avg_rr": round(avg_rr, 3),
            "avg_r": round(avg_r, 4), "avg_r_at": alt, "verdict": verdict,
        })
    return out


async def _bounds(session: Any, cfg: dict[str, Any], now: datetime) -> tuple[int, int]:
    async def first_id_after(when: datetime) -> int | None:
        return (await session.execute(text(
            "SELECT id FROM decision_log WHERE created_at >= :w ORDER BY created_at LIMIT 1"), {"w": when})).scalar()

    lo = await first_id_after(now - timedelta(days=int(cfg["from_days"])))
    hi = await first_id_after(now - timedelta(days=int(cfg["to_days"])))
    return int(lo or 0), int(hi or 0)


def _session(label: str):
    from db.priority import DBPriority
    from db.session import get_session

    return get_session(priority=DBPriority.ANALYTICS, label=label, timeout_seconds=15.0, drop_if_busy=False)


async def _limit(session: Any) -> None:
    await session.execute(text("SELECT set_config('statement_timeout', :ms, true)"), {"ms": _STATEMENT_TIMEOUT_MS})


async def run_once(*, now: datetime | None = None, rng: random.Random | None = None) -> dict[str, Any] | None:
    cfg = config()
    if not cfg["enabled"]:
        return None
    rng = rng or random.Random()
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + float(cfg["pass_seconds"])
    async with _session("gate_scorecard.bounds") as session:
        await _limit(session)
        lo, hi = await _bounds(session, cfg, now)
        await session.rollback()
    if not lo or hi <= lo:
        return None
    per_gate, picked = int(cfg["per_gate"]), defaultdict(list)
    width = int(cfg["window_ids"])
    starts = sorted(rng.sample(range(lo, max(lo + 1, hi - width)), min(int(cfg["windows"]), max(1, hi - width - lo))))
    scanned = 0
    for start in starts:
        if loop.time() >= deadline:
            break
        async with _session("gate_scorecard.read") as session:
            await _limit(session)
            rows = (await session.execute(text(
                "SELECT id, decision, reason, asset, timeframe, created_at, meta FROM decision_log "
                "WHERE id >= :a AND id < :b AND decision IN ('skipped', 'rejected')"
            ), {"a": start, "b": start + width})).mappings().all()
            await session.rollback()
        scanned += len(rows)
        for row in rows:
            meta = row["meta"] if isinstance(row["meta"], dict) else json.loads(row["meta"] or "{}")
            gate = classify(row["decision"], row["reason"], meta.get("layer"))
            if gate and len(picked[gate]) < per_gate:
                plan = plan_of(meta)
                tf = str(row["timeframe"] or "").lower()
                if plan and tf in TF_MS:
                    picked[gate].append((row, tf, plan))
    # Delivered signals: too few for random windows, so take them all in the period.
    async with _session("gate_scorecard.delivered") as session:
        await _limit(session)
        issued = (await session.execute(text(
            "SELECT id, decision, reason, asset, timeframe, created_at, meta FROM decision_log "
            "WHERE id >= :a AND id < :b AND decision = 'issued'"
        ), {"a": lo, "b": hi})).mappings().all()
        await session.rollback()
    for row in issued:
        meta = row["meta"] if isinstance(row["meta"], dict) else json.loads(row["meta"] or "{}")
        plan, tf = plan_of(meta), str(row["timeframe"] or "").lower()
        if plan and tf in TF_MS:
            picked["delivered"].append((row, tf, plan))

    labelled: dict[str, list[dict[str, Any]]] = defaultdict(list)
    jobs = [(gate, item) for gate, items in picked.items() for item in items]
    for offset in range(0, len(jobs), 40):
        if loop.time() >= deadline + 300:
            break
        fetched = []
        async with _session("gate_scorecard.candles") as session:
            await _limit(session)
            for gate, (row, tf, plan) in jobs[offset:offset + 40]:
                t0 = int(row["created_at"].replace(tzinfo=timezone.utc).timestamp() * 1000)
                bars = (await session.execute(text(
                    "SELECT open_time_ms, open, high, low, close FROM market_candles WHERE symbol = :s "
                    "AND timeframe = :tf AND open_time_ms >= :a AND open_time_ms < :b ORDER BY open_time_ms"
                ), {"s": str(row["asset"] or "").upper(), "tf": tf, "a": t0,
                    "b": t0 + HORIZON_BARS * TF_MS[tf]})).all()
                fetched.append((gate, plan, [tuple(float(v) for v in b) for b in bars]))
            await session.rollback()
        for gate, (direction, entry, stop, target), bars in fetched:
            result = label_path(bars, direction, entry, stop, target)
            if result:
                labelled[gate].append(result)
    gates = summarise(labelled)
    document = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window": {"from_days_ago": cfg["from_days"], "to_days_ago": cfg["to_days"], "first_id": lo, "last_id": hi},
        "scanned_rows": scanned,
        "horizon_bars": HORIZON_BARS,
        "gates": gates,
        "method": ("Random setups each gate turned away, checked against later prices: did the first target or the "
                   "stop come first within 48 bars. A bar touching both counts as the stop. Before fees and slippage."),
    }
    _store(document)
    logger.info("[gate_scorecard] gates=%s labelled=%s scanned=%s", len(gates),
                sum(len(v) for v in labelled.values()), scanned)
    return document


def _store(document: dict[str, Any]) -> None:
    try:
        from core.redis_state import state

        state.set_sync(REDIS_KEY, json.dumps(document), ex=7 * 86_400)
        raw = state.get_sync(HISTORY_KEY)
        history = json.loads(raw) if raw else []
        compact = {"generated_at": document["generated_at"],
                   "gates": {g["gate"]: [g["sampled"], g["hit_rate"], g["break_even"], g["avg_r"]] for g in document["gates"]}}
        history = (history + [compact])[-60:]
        state.set_sync(HISTORY_KEY, json.dumps(history), ex=90 * 86_400)
    except Exception:
        logger.warning("[gate_scorecard] could not store the scorecard", exc_info=True)


def latest() -> dict[str, Any] | None:
    try:
        from core.redis_state import state

        raw = state.get_sync(REDIS_KEY)
        document = json.loads(raw) if raw else None
        if document:
            hist = state.get_sync(HISTORY_KEY)
            document["history"] = json.loads(hist) if hist else []
        return document
    except Exception:
        logger.debug("[gate_scorecard] read failed", exc_info=True)
        return None


def public_summary(document: dict[str, Any] | None) -> dict[str, Any] | None:
    """Aggregate only, no levels or symbols: what the filters turned away, and how it did."""
    if not document:
        return None
    blocked = [g for g in document.get("gates") or [] if g["gate"] != "delivered"]
    n = sum(g["sampled"] for g in blocked)
    if n < 200:
        return None
    avg_r = sum(g["avg_r"] * g["sampled"] for g in blocked) / n
    target = sum(g["target_first"] for g in blocked)
    stop = sum(g["stop_first"] for g in blocked)
    return {
        "generated_at": document.get("generated_at"),
        "from_days_ago": document["window"]["from_days_ago"],
        "to_days_ago": document["window"]["to_days_ago"],
        "checked": n,
        "target_first": target,
        "stop_first": stop,
        "avg_r": round(avg_r, 3),
        "gates_blocking_losers": sum(1 for g in blocked if g["verdict"] == "blocks_losers"),
        "gates": len(blocked),
    }


async def gate_scorecard_loop(stop: asyncio.Event | None = None) -> None:
    cfg = config()
    if not cfg["enabled"]:
        logger.info("[gate_scorecard] disabled")
        return
    logger.info("[gate_scorecard] enabled interval=%ss window=%s-%s days per_gate=%s",
                cfg["interval_seconds"], cfg["from_days"], cfg["to_days"], cfg["per_gate"])
    await asyncio.sleep(_env_int("GATE_SCORECARD_STARTUP_DELAY_SECONDS", 900, 0, 7_200))
    while stop is None or not stop.is_set():
        started = time.monotonic()
        try:
            await run_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if "deferred" in str(exc):
                logger.info("[gate_scorecard] deferred: %s", str(exc)[:200])
                await asyncio.sleep(600)
                continue
            logger.warning("[gate_scorecard] pass failed: %s", str(exc)[:300])
        await asyncio.sleep(max(60, int(cfg["interval_seconds"]) - int(time.monotonic() - started)))
