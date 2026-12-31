"""Learn from news: when trading through a high-impact release has worked (10 Dec 2026).

Owner request: "learn from the impact of news to create better signals ... during news not stop
signals but use news to better predict". Setups inside a release window (60 min either side)
are refused by default. Until now they were logged as ``skipped`` without a shadow layer, so no
tracker ever labelled them and nothing could be learnt. They are now logged once per setup and
event as ``rejected`` with ``layer = "news"`` (event, currency, minutes from the release, and
the release surprise when the feed has the actual figure) and followed to stop/target by
``ShadowOutcomeWorker(layer="news")``.

This module turns those tracked outcomes into per-cell verdicts: (asset class, timeframe,
phase) where phase is ``pre`` (before the release) or ``post`` (after it). A cell is approved
only with decisive evidence, the same bar a discovered strategy needs to go live:

* at least ``NEWS_LEARNING_MIN_SAMPLES`` (40) resolved setups,
* the 99 % Wilson lower bound of the win rate above break-even (from the cell's own average
  winning R against a 1R loss) plus ``NEWS_LEARNING_EDGE_MARGIN`` (0.02), and
* a positive mean realised R.

In an approved cell the news window no longer refuses the setup (every other gate still
applies). ``NEWS_LEARNING_MODE``: ``live`` (default) applies approvals, ``shadow`` only
records them, ``off`` disables the learner. Verdicts are recomputed hourly by the analytics
service and shared through Redis; the engine reads a cached copy and never waits on it.
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections import defaultdict
from typing import Any, Iterable

logger = logging.getLogger(__name__)

LAYER = "news"
REDIS_KEY = "news_evidence:v1"
_SEEN: dict[tuple, float] = {}
_CACHE: dict[str, Any] = {}
_CACHE_AT = 0.0


def mode() -> str:
    value = str(os.getenv("NEWS_LEARNING_MODE", "live") or "live").strip().lower()
    return value if value in {"live", "shadow", "off"} else "live"


def phase(minutes_from_event: Any) -> str:
    try:
        return "pre" if float(minutes_from_event) < 0 else "post"
    except (TypeError, ValueError):
        return "post"


def _norm_class(value: str) -> str:
    value = str(value or "").lower()
    return {"forex": "fx", "cryptocurrency": "crypto", "commodities": "commodity", "indices": "index",
            "stocks": "stock", "equity": "stock"}.get(value, value)


def cell_key(asset_class: str, timeframe: str, minutes_from_event: Any) -> str:
    return f"{_norm_class(asset_class)}|{str(timeframe or '').strip().lower()}|{phase(minutes_from_event)}"


def event_family(title: Any) -> str:
    """'CPI m/m (Flash)' and 'CPI y/y' both map to 'cpi': one family, more samples per cell."""
    import re

    text = re.sub(r"\(.*?\)", " ", str(title or "").lower())
    text = re.sub(r"\b(m/m|y/y|q/q|flash|prelim(inary)?|final|revised|sa|nsa)\b", " ", text)
    return re.sub(r"\s+", " ", text).strip()[:48] or "unknown"


def currency_relation(asset: str, currency: Any, direction: Any) -> str | None:
    """``long_ccy``/``short_ccy`` when the trade is long or short the released currency (pairs only)."""
    asset = str(asset or "").upper().replace("/", "")
    currency = str(currency or "").upper()
    long_side = str(direction or "").lower() in {"long", "buy", "bullish"}
    if len(asset) != 6 or not currency:
        return None
    if asset[:3] == currency:
        return "long_ccy" if long_side else "short_ccy"
    if asset[3:] == currency:
        return "short_ccy" if long_side else "long_ccy"
    return None


def market_context(candles: Any, direction: Any) -> dict[str, Any]:
    """Price action and liquidity at the setup, from its own timeframe's closed candles.

    * ``volatility``: ATR(14)/ATR(50) -> ``expanding`` (>1.3), ``quiet`` (<0.8) or ``normal``;
    * ``liquidity``: last volume / 20-bar mean -> ``thin`` (<0.7), ``heavy`` (>1.5) or ``normal``
      (``unknown`` where the feed has no volume, e.g. most FX);
    * ``sweep``: the last bar took the prior 20-bar low (high) and closed back inside:
      ``with`` when that stop run favours the setup (low swept for a long), ``against`` otherwise,
      ``none`` when no level was taken;
    * ``momentum``: 5-bar return in the setup's direction (``with``/``against``/``flat``).
    Pure; returns {} when there are too few candles.
    """
    rows = [c for c in (candles or []) if isinstance(c, dict)]
    try:
        highs = [float(c["high"]) for c in rows]
        lows = [float(c["low"]) for c in rows]
        closes = [float(c["close"]) for c in rows]
    except (KeyError, TypeError, ValueError):
        return {}
    if len(closes) < 52:
        return {}
    long_side = str(direction or "").lower() in {"long", "buy", "bullish"}
    trs = [max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
           for i in range(1, len(closes))]
    atr14, atr50 = sum(trs[-14:]) / 14.0, sum(trs[-50:]) / 50.0
    ratio = atr14 / atr50 if atr50 > 0 else 1.0
    out: dict[str, Any] = {"atr_ratio": round(ratio, 3),
                           "volatility": "expanding" if ratio > 1.3 else "quiet" if ratio < 0.8 else "normal"}
    vols = [float(c.get("volume") or 0.0) for c in rows]
    mean_vol = sum(vols[-21:-1]) / 20.0
    if mean_vol > 0:
        rel = vols[-1] / mean_vol
        out["relative_volume"] = round(rel, 3)
        out["liquidity"] = "thin" if rel < 0.7 else "heavy" if rel > 1.5 else "normal"
    else:
        out["liquidity"] = "unknown"
    prior_high, prior_low = max(highs[-21:-1]), min(lows[-21:-1])
    took_low = lows[-1] < prior_low and closes[-1] > prior_low
    took_high = highs[-1] > prior_high and closes[-1] < prior_high
    if took_low or took_high:
        out["sweep"] = "with" if (took_low and long_side) or (took_high and not long_side) else "against"
    else:
        out["sweep"] = "none"
    move = (closes[-1] - closes[-6]) / closes[-6] if closes[-6] else 0.0
    if abs(move) < 0.25 * (atr14 / closes[-1] if closes[-1] else 0.0):
        out["momentum"] = "flat"
    else:
        out["momentum"] = "with" if (move > 0) == long_side else "against"
    return out


CONTEXT_DIMENSIONS = ("volatility", "liquidity", "sweep", "momentum")


def first_in_window(sig: dict[str, Any], event: dict[str, Any], *, now: float | None = None) -> bool:
    """True once per (setup, event): the engine re-scans every minute, one tracked row is enough."""
    now = time.time() if now is None else now
    key = (str(sig.get("asset") or "").upper(), str(sig.get("timeframe") or "").lower(),
           str(sig.get("direction") or "").lower(), str(sig.get("strategy_name") or "").lower(),
           str(event.get("title") or ""), str(event.get("event_time") or ""))
    if len(_SEEN) > 20000:
        for old in [k for k, expires in _SEEN.items() if expires < now]:
            _SEEN.pop(old, None)
    if _SEEN.get(key, 0.0) > now:
        return False
    _SEEN[key] = now + 3 * 3600
    return True


def _wilson(wins: int, n: int, z: float) -> tuple[float, float]:
    from services.strategy_scorecard import wilson_interval

    return wilson_interval(wins, n, z=z)


def evaluate_cells(rows: Iterable[tuple[str, str, Any, float]], *, min_samples: int | None = None,
                   z: float | None = None, margin: float | None = None) -> dict[str, dict[str, Any]]:
    """``rows``: (asset_class, timeframe, minutes_from_event, realised_r). Pure function."""
    min_samples = int(os.getenv("NEWS_LEARNING_MIN_SAMPLES", "40") or 40) if min_samples is None else min_samples
    z = float(os.getenv("NEWS_LEARNING_DECISION_Z", "2.576") or 2.576) if z is None else z
    margin = float(os.getenv("NEWS_LEARNING_EDGE_MARGIN", "0.02") or 0.02) if margin is None else margin
    grouped: dict[str, list[float]] = defaultdict(list)
    for klass, timeframe, minutes, r in rows:
        try:
            value = float(r)
        except (TypeError, ValueError):
            continue
        if value != value:  # NaN
            continue
        grouped[cell_key(klass, timeframe, minutes)].append(value)
    out: dict[str, dict[str, Any]] = {}
    for key, values in sorted(grouped.items()):
        n = len(values)
        wins = [v for v in values if v > 0]
        mean_r = sum(values) / n
        avg_win = (sum(wins) / len(wins)) if wins else 0.0
        breakeven = 1.0 / (1.0 + avg_win) if avg_win > 0 else 1.0
        lower, upper = _wilson(len(wins), n, z)
        if n < min_samples:
            verdict = "insufficient"
        elif lower > breakeven + margin and mean_r > 0:
            verdict = "approved"
        elif upper < breakeven - margin and mean_r < 0:
            verdict = "negative"
        else:
            verdict = "undecided"
        out[key] = {"n": n, "wins": len(wins), "win_rate": round(len(wins) / n, 4), "mean_r": round(mean_r, 4),
                    "breakeven": round(breakeven, 4), "win_lower": round(lower, 4), "win_upper": round(upper, 4),
                    "verdict": verdict}
    return out


# News-layer rows exist only from the 10 Dec 2026 deploy; nothing older is ever scanned.
LAYER_SINCE = "2026-12-10T12:00:00"
ROWS_KEY = "news_evidence:settled_rows:v1"
CURSOR_KEY = "news_evidence:settled_cursor:v1"
_COLUMNS = ("SELECT asset, timeframe, meta->>'news_window_minutes', meta->>'shadow_r', "
            "meta->'news_window'->>'title', meta->>'news_currency', meta->'news_window'->>'event_time', "
            "meta->>'direction', meta->'news_context' FROM decision_log ")


async def _read(sql: str, params: dict) -> list:
    from sqlalchemy import text

    from db.session import get_session

    async with get_session(priority="analytics", label="news_evidence", timeout_seconds=30.0,
                           drop_if_busy=False) as session:
        rows = (await session.execute(text(sql), params)).all()
        await session.rollback()
    return [tuple(r) for r in rows]


async def _id_at(when_sql: str, params: dict) -> int:
    rows = await _read("SELECT id FROM decision_log WHERE created_at <= " + when_sql +
                       " ORDER BY created_at DESC LIMIT 1", params)
    return int(rows[0][0]) if rows else 0


async def _scan(low: int, high: int) -> list:
    """Tracked news rows with low < id <= high, read in primary-key chunks (never a table scan)."""
    chunk = max(10_000, int(os.getenv("NEWS_LEARNING_SCAN_CHUNK_IDS", "50000") or 50000))
    out: list = []
    cursor = low
    while cursor < high:
        top = min(high, cursor + chunk)
        out += await _read(_COLUMNS + "WHERE id > :lo AND id <= :hi AND decision = 'rejected' "
                           "AND meta->>'layer' = :layer AND meta->>'shadow_r' IS NOT NULL",
                           {"lo": cursor, "hi": top, "layer": LAYER})
        cursor = top
    return out


def _jsonable(row: tuple) -> list:
    return [v if isinstance(v, (str, int, float, dict, list, type(None))) else str(v) for v in row]


async def refresh() -> dict[str, Any]:
    """Recompute verdicts from tracked news-layer outcomes and share them (analytics service).

    Incremental: rows older than the settle horizon (``NEWS_LEARNING_SETTLE_DAYS``, 7; the
    trackers label well within it) are read once and kept in Redis; only the recent window is
    re-read each hour, so the cost stays flat as decision_log grows.
    """
    from core.gate_evidence import asset_class_of
    from core.redis_state import state

    days = int(os.getenv("NEWS_LEARNING_LOOKBACK_DAYS", "180") or 180)
    settle_days = int(os.getenv("NEWS_LEARNING_SETTLE_DAYS", "7") or 7)
    head = await _read("SELECT MAX(id) FROM decision_log", {})
    max_id = int((head[0][0] if head else 0) or 0)
    from datetime import datetime

    floor = await _id_at(":since", {"since": datetime.fromisoformat(LAYER_SINCE)})
    settle_id = max(floor, await _id_at("(NOW() AT TIME ZONE 'utc') - make_interval(days => :d)", {"d": settle_days}))
    try:
        settled = json.loads(state.get_sync(ROWS_KEY) or "[]")
        cursor = int(state.get_sync(CURSOR_KEY) or floor)
    except Exception:
        settled, cursor = [], floor
    cursor = max(cursor, floor)
    if settle_id > cursor:
        settled += [_jsonable(r) for r in await _scan(cursor, settle_id)]
        cursor = settle_id
        cap = int(os.getenv("NEWS_LEARNING_MAX_ROWS", "100000") or 100000)
        settled = settled[-cap:]
        state.set_sync(ROWS_KEY, json.dumps(settled, separators=(",", ":")), ex=400 * 86400)
        state.set_sync(CURSOR_KEY, str(cursor), ex=400 * 86400)
    recent = await _scan(cursor, max_id)
    rows = [tuple(r) for r in settled] + recent
    cells = evaluate_cells((asset_class_of(r[0]), r[1], r[2], r[3]) for r in rows)
    payload = {"computed_at": time.time(), "rows": len(rows), "mode": mode(), "cells": cells,
               "by_release": await _by_release(rows, days), "by_context": by_context(rows),
               "scanned_to_id": max_id}
    state.set_sync(REDIS_KEY, json.dumps(payload, separators=(",", ":")), ex=6 * 3600)
    approved = [k for k, v in cells.items() if v["verdict"] == "approved"]
    logger.info("[news_evidence] rows=%s cells=%s approved=%s", len(rows), len(cells), approved)
    return payload


def by_context(rows: list) -> dict[str, dict[str, Any]]:
    """Report only: outcome by asset class, phase and each price-action/liquidity condition
    (``fx|post|sweep=with``). One dimension at a time keeps samples per cell usable."""
    from core.gate_evidence import asset_class_of

    grouped: list[tuple[str, str, Any, float]] = []
    for row in rows:
        if len(row) < 9 or not row[8]:
            continue
        context = row[8]
        if isinstance(context, str):
            try:
                context = json.loads(context)
            except ValueError:
                continue
        if not isinstance(context, dict):
            continue
        klass = _norm_class(asset_class_of(row[0]))
        for dim in CONTEXT_DIMENSIONS:
            if context.get(dim):
                grouped.append((klass, f"{dim}={context[dim]}", row[2], row[3]))
    cells = evaluate_cells(grouped)
    # evaluate_cells keys are class|<dim=value>|phase; reorder to class|phase|dim=value.
    out = {}
    for key, value in cells.items():
        klass, dim, ph = key.split("|", 2)
        out[f"{klass}|{ph}|{dim}"] = value
    return out


async def _released_surprises(days: int) -> dict[tuple[str, str, str], str]:
    """(title, currency, minute) -> above/below/inline from released figures (migration 0064)."""
    from sqlalchemy import text

    from db.session import get_session
    from services.economic_calendar import _surprise

    out: dict[tuple[str, str, str], str] = {}
    try:
        async with get_session(priority="analytics", label="news_evidence_events", timeout_seconds=30.0,
                               drop_if_busy=False) as session:
            events = (await session.execute(text(
                "SELECT title, currency, event_date, forecast, actual FROM economic_events "
                "WHERE actual IS NOT NULL AND forecast IS NOT NULL "
                "AND event_date >= (NOW() AT TIME ZONE 'utc') - make_interval(days => :days)"),
                {"days": days + 1})).all()
            await session.rollback()
    except Exception:
        logger.debug("[news_evidence] released figures unavailable", exc_info=True)
        return out
    for title, currency, when, forecast, actual in events:
        verdict = _surprise({"forecast": forecast, "actual": actual})
        if verdict and when is not None:
            out[(str(title), str(currency).upper(), when.strftime("%Y-%m-%dT%H:%M"))] = verdict
    return out


async def _by_release(rows: list, days: int) -> dict[str, dict[str, Any]]:
    """Report only (not used to approve trades yet): outcome by event family, released surprise
    (known after the fact, also for setups taken before the release) and whether the setup was
    long or short the released currency. Shows what a surprise does to which side, per family."""
    surprises = await _released_surprises(days)
    grouped: list[tuple[str, str, Any, float]] = []
    for row in rows:
        if len(row) < 8:
            continue
        asset, _tf, _minutes, r, title, currency, event_time, direction = row[:8]
        relation = currency_relation(asset, currency, direction)
        if relation is None or not event_time:
            continue
        minute = str(event_time).replace(" ", "T")[:16]
        surprise = surprises.get((str(title), str(currency or "").upper(), minute))
        if surprise is None:
            continue
        grouped.append((f"{event_family(title)}|{surprise}", relation, 1, r))
    # Reuse the cell statistics: key "<family>|<surprise>", timeframe slot holds the relation.
    cells = evaluate_cells(grouped)
    return {key.rsplit("|", 1)[0]: value for key, value in cells.items()}


def snapshot() -> dict[str, Any]:
    """Shared verdicts (cached 60 s in process). Empty when unavailable."""
    global _CACHE, _CACHE_AT
    if time.monotonic() - _CACHE_AT < 60 and _CACHE:
        return _CACHE
    try:
        from core.redis_state import state

        raw = state.get_sync(REDIS_KEY)
        _CACHE = json.loads(raw) if raw else {}
    except Exception:
        _CACHE = {}
    _CACHE_AT = time.monotonic()
    return _CACHE


def approved(asset_class: str, timeframe: str, minutes_from_event: Any) -> bool:
    """True when live mode is on and the cell has decisive positive tracked evidence."""
    if mode() != "live":
        return False
    cell = (snapshot().get("cells") or {}).get(cell_key(asset_class, timeframe, minutes_from_event))
    return bool(cell and cell.get("verdict") == "approved")
