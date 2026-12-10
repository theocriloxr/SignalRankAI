"""Signal funnel per asset class, for /readyz (10 Dec 2026). Read-only.

Owner report: "signals being generated aren't being delivered ... indices, commodities, fx,
crypto, stocks, I need to receive them all", while the daily pulse showed 1,743 candidates
and 0 deliveries and server logs were unreachable. This summarises, per asset class, how
many candidates the engine decided on in a recent window of ``decision_log``, how many were
issued, the top rejection reasons, and the signals and Telegram deliveries of the last 24 h.

Computed in the background at most every ``SIGNAL_FUNNEL_REFRESH_SECONDS`` (default 300) on
the background DB lane (drops when busy); /readyz only ever reads the cached copy, so the
admission check is never slowed or failed by it.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from collections import Counter, defaultdict
from typing import Any

logger = logging.getLogger(__name__)

_CACHE: dict[str, Any] = {}
_CACHED_AT = 0.0
_TASK: asyncio.Task | None = None
_CLASS = {"forex": "fx", "fx": "fx", "crypto": "crypto", "commodity": "commodities", "commodities": "commodities",
          "metal": "commodities", "index": "indices", "indices": "indices", "stock": "stocks", "stocks": "stocks",
          "equity": "stocks"}


def asset_class(asset: str) -> str:
    try:
        from services.asset_mapper import classify_asset

        return _CLASS.get(str(classify_asset(asset) or "").lower(), "other")
    except Exception:
        return "crypto" if str(asset or "").upper().endswith("USDT") else "other"


def normalise_reason(reason: Any) -> str:
    """Numbers become N so the same gate groups together; bounded length."""
    return re.sub(r"[0-9]+(\.[0-9]+)?", "N", str(reason or "unspecified"))[:90]


def summarise(decisions: list[tuple[str, str, str, int]], signals: list[tuple[str, int]],
              deliveries: list[tuple[str, int, int]], *, top: int = 5) -> dict[str, Any]:
    """Pure aggregation. ``decisions``: (asset, decision, reason, n); ``signals``: (asset, n);
    ``deliveries``: (asset, sent_ok, failed)."""
    out: dict[str, dict[str, Any]] = defaultdict(lambda: {"candidates": 0, "issued": 0, "signals_24h": 0,
                                                          "deliveries_ok_24h": 0, "deliveries_failed_24h": 0})
    reasons: dict[str, Counter] = defaultdict(Counter)
    for asset, decision, reason, n in decisions:
        klass = asset_class(asset)
        out[klass]["candidates"] += int(n)
        if str(decision) == "issued":
            out[klass]["issued"] += int(n)
        else:
            reasons[klass][normalise_reason(reason or decision)] += int(n)
    for asset, n in signals:
        out[asset_class(asset)]["signals_24h"] += int(n)
    for asset, ok, failed in deliveries:
        klass = asset_class(asset)
        out[klass]["deliveries_ok_24h"] += int(ok or 0)
        out[klass]["deliveries_failed_24h"] += int(failed or 0)
    for klass, counter in reasons.items():
        out[klass]["top_rejections"] = [{"reason": r, "n": n} for r, n in counter.most_common(top)]
    return dict(sorted(out.items()))


async def _query(label: str, sql: str, params: dict | None = None) -> list:
    """One read in its own short session, so a slow step cannot sink the others."""
    from sqlalchemy import text

    from db.session import get_session

    timeout = float(os.getenv("SIGNAL_FUNNEL_QUERY_TIMEOUT_SECONDS", "30") or 30)
    # Analytics priority waiting for a slot: in production the background slots are held by the
    # shadow trackers, so droppable background reads were always dropped (10 Dec 2026).
    async with get_session(priority="analytics", label=f"signal_funnel_{label}", timeout_seconds=timeout,
                           drop_if_busy=False) as session:
        rows = (await session.execute(text(sql), params or {})).all()
        await session.rollback()
    return [tuple(r) for r in rows]


async def _compute() -> dict[str, Any]:
    window = int(os.getenv("SIGNAL_FUNNEL_DECISION_ROWS", "30000") or 30000)
    errors: dict[str, str] = {}

    async def step(label: str, sql: str, params: dict | None = None) -> list:
        try:
            return await _query(label, sql, params)
        except Exception as exc:
            errors[label] = type(exc).__name__
            return []

    head = await step("window", "SELECT MAX(id) FROM decision_log")
    floor = max(0, int((head[0][0] if head else 0) or 0) - window)
    oldest = await step("window_start", "SELECT created_at FROM decision_log WHERE id > :f ORDER BY id LIMIT 1",
                        {"f": floor})
    oldest_at = oldest[0][0] if oldest else None
    no_candles = await step("no_candles", (
        "SELECT asset, COUNT(*) FROM decision_log WHERE id > :f AND reason LIKE :pat "
        "GROUP BY 1 ORDER BY 2 DESC LIMIT 20"), {"f": floor, "pat": "no_usable_candles%"})
    decisions = await step("decisions", (
        "SELECT COALESCE(asset,''), decision, "
        "LEFT(REGEXP_REPLACE(COALESCE(reason, decision), '[0-9]+([.][0-9]+)?', 'N', 'g'), 90), COUNT(*) "
        "FROM decision_log WHERE id > :f GROUP BY 1, 2, 3"), {"f": floor})
    signals = await step("signals", (
        "SELECT asset, COUNT(*) FROM signals "
        "WHERE created_at >= (NOW() AT TIME ZONE 'utc') - INTERVAL '24 hours' GROUP BY 1"))
    # Driven from signals.created_at (indexed); signal_deliveries.delivered_at has no index and a
    # scan of the whole table timed out in production (10 Dec 2026).
    deliveries = await step("deliveries", (
        "SELECT s.asset, SUM(CASE WHEN d.sent_ok THEN 1 ELSE 0 END), SUM(CASE WHEN d.sent_ok THEN 0 ELSE 1 END) "
        "FROM signals s JOIN signal_deliveries d ON d.signal_id = s.signal_id "
        "WHERE s.created_at >= (NOW() AT TIME ZONE 'utc') - INTERVAL '24 hours' GROUP BY 1"))
    return {
        "decision_rows": int(sum(int(r[3]) for r in decisions)),
        "decision_window_since": oldest_at.isoformat() if oldest_at is not None else None,
        "by_class": summarise(decisions, signals, deliveries),
        "no_usable_candles_by_asset": {str(a): int(n) for a, n in no_candles},
        "step_errors": errors,
    }


def gate_outcomes(rows: list[tuple], *, min_n: int = 20) -> dict[str, Any]:
    """Pure. ``rows``: (asset, reason, outcome, direction, entry, stop, take_profit, shadow_r).

    How setups refused by each gate actually turned out (tracked to stop or target). A gate whose
    refused setups win clearly above break-even is blocking winners; one below is protecting.
    Grouped per class and normalised reason; cells under ``min_n`` are omitted.
    """
    from engine.expectancy_shadow import realized_r
    from services.strategy_scorecard import wilson_interval

    grouped: dict[tuple[str, str], list[float]] = defaultdict(list)
    for asset, reason, outcome, direction, entry, stop, take_profit, shadow_r in rows:
        try:
            r = float(shadow_r) if shadow_r not in (None, "") else realized_r(direction, entry, stop, take_profit,
                                                                              str(outcome or ""))
        except Exception:
            r = None
        if r is None or r != r:
            continue
        grouped[(asset_class(asset), normalise_reason(reason).split(":")[0][:40])].append(float(r))
    out: dict[str, Any] = defaultdict(dict)
    for (klass, reason), values in grouped.items():
        n = len(values)
        if n < min_n:
            continue
        wins = [v for v in values if v > 0]
        avg_win = sum(wins) / len(wins) if wins else 0.0
        lower, upper = wilson_interval(len(wins), n, 2.576)
        breakeven = 1.0 / (1.0 + avg_win) if avg_win > 0 else 1.0
        verdict = ("blocking_winners" if lower > breakeven + 0.02 and sum(values) > 0 else
                   "protecting" if upper < breakeven - 0.02 and sum(values) < 0 else "undecided")
        out[klass][reason] = {"n": n, "win_rate": round(len(wins) / n, 4), "mean_r": round(sum(values) / n, 4),
                              "breakeven": round(breakeven, 4), "win_lower_99": round(lower, 4),
                              "win_upper_99": round(upper, 4), "verdict": verdict}
    return dict(out)


async def _compute_outcomes() -> dict[str, Any]:
    """Tracked outcomes of refused setups over the newest ``SIGNAL_FUNNEL_OUTCOME_IDS`` ids."""
    span = int(os.getenv("SIGNAL_FUNNEL_OUTCOME_IDS", "600000") or 600000)
    chunk = 50_000
    head = await _query("outcomes_window", "SELECT MAX(id) FROM decision_log")
    top = int((head[0][0] if head else 0) or 0)
    low = max(0, top - span)
    rows: list[tuple] = []
    while low < top:
        high = min(top, low + chunk)
        rows += await _query("outcomes", (
            "SELECT asset, reason, meta->>'actual_outcome', meta->>'direction', meta->>'entry', "
            "meta->>'stop_loss', meta->>'take_profit', meta->>'shadow_r' FROM decision_log "
            "WHERE id > :lo AND id <= :hi AND meta->>'actual_outcome' IS NOT NULL"), {"lo": low, "hi": high})
        low = high
    return {"tracked_rows": len(rows), "ids_scanned": span, "by_class": gate_outcomes(rows)}


_OUTCOMES: dict[str, Any] = {}
_OUTCOMES_AT = 0.0


async def _refresh() -> None:
    global _CACHE, _CACHED_AT
    try:
        _CACHE = {**(await _compute()), "computed_at": time.time()}
        _CACHE.pop("error", None)
        global _OUTCOMES, _OUTCOMES_AT
        if time.monotonic() - _OUTCOMES_AT > float(os.getenv("SIGNAL_FUNNEL_OUTCOME_REFRESH_SECONDS", "1800") or 1800):
            _OUTCOMES_AT = time.monotonic()
            try:
                _OUTCOMES = {**(await _compute_outcomes()), "computed_at": time.time()}
            except Exception as exc:
                _OUTCOMES = {**_OUTCOMES, "error": type(exc).__name__}
        _CACHE["refused_setup_outcomes"] = _OUTCOMES
    except Exception as exc:
        _CACHE = {**_CACHE, "error": type(exc).__name__}
        logger.info("[signal_funnel] refresh failed: %s", type(exc).__name__)
    finally:
        _CACHED_AT = time.monotonic()


def cached_snapshot() -> dict[str, Any]:
    """Latest summary; schedules a background refresh when stale. Never blocks or raises."""
    global _TASK
    refresh = max(60.0, float(os.getenv("SIGNAL_FUNNEL_REFRESH_SECONDS", "300") or 300))
    stale = not _CACHE or time.monotonic() - _CACHED_AT > refresh
    if stale and (_TASK is None or _TASK.done()):
        try:
            _TASK = asyncio.get_running_loop().create_task(_refresh())
        except RuntimeError:
            pass
    if not _CACHE:
        return {"detail": "warming"}
    age = time.time() - float(_CACHE.get("computed_at") or time.time())
    return {**_CACHE, "age_seconds": round(age, 1)}
