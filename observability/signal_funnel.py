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


async def _compute() -> dict[str, Any]:
    from sqlalchemy import text

    from db.session import get_session

    window = int(os.getenv("SIGNAL_FUNNEL_DECISION_ROWS", "30000") or 30000)
    async with get_session(priority="background", label="signal_funnel", timeout_seconds=10.0,
                           drop_if_busy=True) as session:
        newest = (await session.execute(text("SELECT MAX(id) FROM decision_log"))).scalar() or 0
        floor = max(0, int(newest) - window)
        oldest_at = (await session.execute(text("SELECT MIN(created_at) FROM decision_log WHERE id > :f"),
                                           {"f": floor})).scalar()
        decisions = (await session.execute(text(
            "SELECT COALESCE(asset,''), decision, "
            "LEFT(REGEXP_REPLACE(COALESCE(reason, decision), '[0-9]+([.][0-9]+)?', 'N', 'g'), 90), COUNT(*) "
            "FROM decision_log WHERE id > :f GROUP BY 1, 2, 3"), {"f": floor})).all()
        signals = (await session.execute(text(
            "SELECT asset, COUNT(*) FROM signals "
            "WHERE created_at >= (NOW() AT TIME ZONE 'utc') - INTERVAL '24 hours' GROUP BY 1"))).all()
        deliveries = (await session.execute(text(
            "SELECT s.asset, SUM(CASE WHEN d.sent_ok THEN 1 ELSE 0 END), SUM(CASE WHEN d.sent_ok THEN 0 ELSE 1 END) "
            "FROM signal_deliveries d JOIN signals s ON s.signal_id = d.signal_id "
            "WHERE d.delivered_at >= (NOW() AT TIME ZONE 'utc') - INTERVAL '24 hours' GROUP BY 1"))).all()
        await session.rollback()
    return {
        "decision_rows": int(sum(int(r[3]) for r in decisions)),
        "decision_window_since": oldest_at.isoformat() if oldest_at is not None else None,
        "by_class": summarise([tuple(r) for r in decisions], [tuple(r) for r in signals],
                              [tuple(r) for r in deliveries]),
    }


async def _refresh() -> None:
    global _CACHE, _CACHED_AT
    try:
        _CACHE = {**(await _compute()), "computed_at": time.time()}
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
