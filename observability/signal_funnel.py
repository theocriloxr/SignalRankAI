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
    provider_errors = await step("provider_errors", (
        "SELECT asset, timeframe, CAST(meta->'provider_errors' AS TEXT), COUNT(*) FROM decision_log "
        "WHERE id > :f AND reason = 'no_usable_candles' AND meta->'provider_errors' IS NOT NULL "
        "AND jsonb_typeof(meta->'provider_errors') = 'array' GROUP BY 1, 2, 3 ORDER BY 4 DESC LIMIT 25"),
        {"f": floor})
    candle_counts = await step("candle_counts", (
        "SELECT asset, timeframe, MIN(CAST(meta->>'candle_count' AS INTEGER)), "
        "MAX(CAST(meta->>'candle_count' AS INTEGER)), COUNT(*) FROM decision_log "
        "WHERE id > :f AND decision = 'observed' AND meta->>'candle_count' ~ '^[0-9]+$' "
        "GROUP BY 1, 2"), {"f": floor})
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
        "no_candles_provider_errors": [{"asset": a, "timeframe": tf, "errors": str(e)[:300], "n": int(n)}
                                       for a, tf, e, n in provider_errors],
        "discovered_strategies": discovered_state(),
        "candles_by_class_tf": candles_by_class(candle_counts),
        "step_errors": errors,
    }


def gate_outcomes(rows: list[tuple], *, min_n: int = 20) -> dict[str, Any]:
    """Pure. ``rows``: (asset, reason, outcome, direction, entry, stop, take_profit, shadow_r[, strategy, day]).

    How setups refused by each gate actually turned out (tracked to stop or target). A gate whose
    refused setups win clearly above break-even is blocking winners; one below is protecting.
    Grouped per class and normalised reason; cells under ``min_n`` are omitted.

    21 Dec 2026: a setup refused on many cycles is logged once per cycle with the same levels and
    the same outcome. Counting each copy made n look up to hundreds of times larger than the
    evidence and the 99% bounds far too tight. Each distinct setup (asset, direction, entry, stop)
    now counts once; ``n_logged`` keeps the raw count and ``distinct_days`` shows how many market
    days the evidence spans (outcomes on one day move together, so few days is weak evidence).
    """
    from engine.expectancy_shadow import realized_r
    from services.strategy_scorecard import wilson_interval

    grouped: dict[tuple[str, str], dict[tuple, float]] = defaultdict(dict)
    logged: dict[tuple[str, str], int] = defaultdict(int)
    days: dict[tuple[str, str], set] = defaultdict(set)
    for row in rows:
        asset, reason, outcome, direction, entry, stop, take_profit, shadow_r = row[:8]
        day = row[9] if len(row) > 9 else None
        try:
            r = float(shadow_r) if shadow_r not in (None, "") else realized_r(direction, entry, stop, take_profit,
                                                                              str(outcome or ""))
        except Exception:
            r = None
        if r is None or r != r:
            continue
        cell = (asset_class(asset), normalise_reason(reason).split(":")[0][:40])
        try:
            setup = (str(asset).upper(), str(direction or "").lower(), round(float(entry), 8), round(float(stop), 8))
        except (TypeError, ValueError):
            setup = (str(asset).upper(), str(direction or "").lower(), str(entry), str(stop))
        logged[cell] += 1
        grouped[cell].setdefault(setup, float(r))
        if day is not None:
            days[cell].add(str(day))
    out: dict[str, Any] = defaultdict(dict)
    for (klass, reason), setups in grouped.items():
        values = list(setups.values())
        n = len(values)
        if n < min_n:
            continue
        wins = [v for v in values if v > 0]
        avg_win = sum(wins) / len(wins) if wins else 0.0
        lower, upper = wilson_interval(len(wins), n, 2.576)
        breakeven = 1.0 / (1.0 + avg_win) if avg_win > 0 else 1.0
        n_days = len(days[(klass, reason)])
        enough_days = n_days == 0 or n_days >= int(os.getenv("SIGNAL_FUNNEL_MIN_DAYS", "10") or 10)
        verdict = ("blocking_winners" if lower > breakeven + 0.02 and sum(values) > 0 and enough_days else
                   "protecting" if upper < breakeven - 0.02 and sum(values) < 0 and enough_days else "undecided")
        out[klass][reason] = {"n": n, "n_logged": logged[(klass, reason)], "distinct_days": n_days,
                              "win_rate": round(len(wins) / n, 4), "mean_r": round(sum(values) / n, 4),
                              "breakeven": round(breakeven, 4), "win_lower_99": round(lower, 4),
                              "win_upper_99": round(upper, 4), "verdict": verdict}
    return dict(out)


#: (label, block start) -> (monotonic fetch time, rows with id as the last column).
_BLOCK_CACHE: dict[tuple[str, int], tuple[float, list[tuple]]] = {}
_BLOCK = 50_000


async def _compute_outcomes() -> dict[str, Any]:
    """Tracked outcomes of refused setups over the newest ``SIGNAL_FUNNEL_OUTCOME_IDS`` ids.

    21 Dec 2026: re-reading 2M ids every cycle failed in production (17 of 26 chunks timed out
    waiting for the busy analytics lane, even split in halves). Ids are now read in fixed
    50k blocks and each block's rows are kept: blocks older than the newest
    ``SIGNAL_FUNNEL_FRESH_IDS`` are re-read only every ``SIGNAL_FUNNEL_BLOCK_REUSE_SECONDS``, and
    a block that still fails falls back to its last good copy (``stale_blocks``).
    """
    span = int(os.getenv("SIGNAL_FUNNEL_OUTCOME_IDS", "600000") or 600000)
    extended = int(os.getenv("SIGNAL_FUNNEL_NONCRYPTO_OUTCOME_IDS", "2000000") or 0)
    fresh_ids = int(os.getenv("SIGNAL_FUNNEL_FRESH_IDS", "200000") or 200000)
    reuse = float(os.getenv("SIGNAL_FUNNEL_BLOCK_REUSE_SECONDS", "21600") or 21600)
    head = await _query("outcomes_window", "SELECT MAX(id) FROM decision_log")
    top = int((head[0][0] if head else 0) or 0)
    low = max(0, top - span)
    # 21 Dec 2026: 600k ids is about nine calendar days, so stocks and indices (five sessions a
    # week) could never show the ten market days a verdict needs. Older rows are read for
    # non-crypto assets only (crypto is most of the volume), back to SIGNAL_FUNNEL_NONCRYPTO_OUTCOME_IDS.
    floor = min(low, max(0, top - extended))
    failed_chunks = 0
    stale_blocks = 0
    reused_blocks = 0
    failed_reasons: dict[str, int] = defaultdict(int)
    select = ("SELECT asset, reason, meta->>'actual_outcome', meta->>'direction', meta->>'entry', "
              "meta->>'stop_loss', meta->>'take_profit', meta->>'shadow_r', meta->>'strategy_name', "
              "CAST(created_at AS DATE), meta->>'desk_call_agreement', id FROM decision_log "
              "WHERE id > :lo AND id <= :hi "
              "AND meta->>'actual_outcome' IS NOT NULL ")
    noncrypto = "AND asset NOT LIKE '%USDT' AND asset NOT LIKE '%USDC' "

    async def fetch(label: str, where: str, lo: int, hi: int) -> list[tuple]:
        """One block; on failure retried once as two halves. Raises if a half still fails."""
        try:
            return await _query(label, select + where, {"lo": lo, "hi": hi})
        except Exception as exc:
            first = type(exc).__name__
        got: list[tuple] = []
        mid = (lo + hi) // 2
        for a, b in ((lo, mid), (mid, hi)):
            try:
                got += await _query(label, select + where, {"lo": a, "hi": b})
            except Exception as exc:
                raise RuntimeError(f"{first}/{type(exc).__name__}") from exc
        return got

    rows: list[tuple] = []
    now = time.monotonic()
    start = (floor // _BLOCK) * _BLOCK
    for block in range(start, top, _BLOCK):
        crypto_too = block + _BLOCK > low  # this block reaches into the all-asset window
        label = "outcomes" if crypto_too else "outcomes_noncrypto"
        key = (label, block)
        cached = _BLOCK_CACHE.get(key)
        settled = block + _BLOCK <= top - fresh_ids
        if cached and settled and now - cached[0] < reuse:
            got = cached[1]
            reused_blocks += 1
        else:
            try:
                got = await fetch(label, "" if crypto_too else noncrypto, block, block + _BLOCK)
                _BLOCK_CACHE[key] = (time.monotonic(), got)
            except Exception as exc:
                if cached:
                    got = cached[1]
                    stale_blocks += 1
                else:
                    got = []
                    failed_chunks += 1
                    failed_reasons[str(exc) or type(exc).__name__] += 1
        for r in got:
            rid = int(r[-1] or 0)
            if rid <= floor or rid > top:
                continue
            if rid <= low and str(r[0] or "").upper().endswith(("USDT", "USDC")):
                continue  # crypto only from the newest window, as before
            rows.append(tuple(r[:-1]))
    for key in [k for k in _BLOCK_CACHE if k[1] + _BLOCK <= floor]:
        _BLOCK_CACHE.pop(key, None)
    return {"tracked_rows": len(rows), "ids_scanned": span, "noncrypto_ids_scanned": max(0, top - floor),
            "failed_chunks": failed_chunks, "failed_reasons": dict(failed_reasons),
            "reused_blocks": reused_blocks, "stale_blocks": stale_blocks, "by_class": gate_outcomes(rows),
            "discovered": discovered_forward(rows), "desk_call": desk_call_forward(rows)}


ICC_STRATEGIES = ("ICC Continuation", "ICC + Desk Call")


def desk_call_forward(rows: list[tuple], *, min_n: int = 10) -> dict[str, Any]:
    """Pure. Tracked results by desk-call agreement and for the two ICC strategies (22 Dec 2026).

    Answers the one-week review asked for on 15 Dec: does trading with the desk's daily call
    (``desk_call_agreement`` agree) beat trading against it, across every strategy, and does
    "ICC + Desk Call" beat plain "ICC Continuation"? Rows as gate_outcomes, with the desk tag
    at index 10. Setups are de-duplicated as in gate_outcomes; 95 % Wilson bounds on win rate.
    """
    from engine.expectancy_shadow import realized_r
    from services.strategy_scorecard import wilson_interval

    grouped: dict[str, dict[tuple, float]] = defaultdict(dict)
    days: dict[str, set] = defaultdict(set)
    for row in rows:
        asset, _reason, outcome, direction, entry, stop, take_profit, shadow_r = row[:8]
        strategy = str(row[8] or "") if len(row) > 8 else ""
        day = row[9] if len(row) > 9 else None
        desk = str(row[10] or "") if len(row) > 10 else ""
        if not desk and strategy not in ICC_STRATEGIES:
            continue
        try:
            r = float(shadow_r) if shadow_r not in (None, "") else realized_r(direction, entry, stop, take_profit,
                                                                              str(outcome or ""))
        except Exception:
            r = None
        if r is None or r != r:
            continue
        try:
            setup = (str(asset).upper(), str(direction or "").lower(), round(float(entry), 8), round(float(stop), 8),
                     strategy)
        except (TypeError, ValueError):
            setup = (str(asset).upper(), str(direction or "").lower(), str(entry), str(stop), strategy)
        cells = []
        if desk:
            cells += [f"agreement:{desk}", f"agreement:{desk}|{asset_class(asset)}"]
        if strategy in ICC_STRATEGIES:
            cells.append(f"strategy:{strategy}")
        for cell in cells:
            grouped[cell].setdefault(setup, float(r))
            if day is not None:
                days[cell].add(str(day))
    out: dict[str, Any] = {}
    for cell, setups in sorted(grouped.items()):
        values = list(setups.values())
        n = len(values)
        if n < min_n:
            continue
        wins = [v for v in values if v > 0]
        avg_win = sum(wins) / len(wins) if wins else 0.0
        lower, upper = wilson_interval(len(wins), n, 1.96)
        out[cell] = {"n": n, "distinct_days": len(days[cell]), "win_rate": round(len(wins) / n, 4),
                     "win_lower_95": round(lower, 4), "win_upper_95": round(upper, 4),
                     "mean_r": round(sum(values) / n, 4),
                     "breakeven": round(1.0 / (1.0 + avg_win), 4) if avg_win > 0 else 1.0}
    return out


def discovered_forward(rows: list[tuple]) -> dict[str, Any]:
    """Pure. Forward record of each discovered strategy still in shadow, from its tracked rows.

    ``distinct_days`` matters: a rule that fires on consecutive bars logs overlapping trades
    with near-identical outcomes, so n alone overstates the evidence.
    """
    from engine.expectancy_shadow import realized_r
    from services.strategy_scorecard import wilson_interval

    per: dict[str, dict[str, Any]] = {}
    for row in rows:
        if len(row) < 10 or not str(row[1] or "").startswith("discovered_strategy_shadow"):
            continue
        asset, _reason, outcome, direction, entry, stop, take_profit, shadow_r, strategy, day = row[:10]
        try:
            r = float(shadow_r) if shadow_r not in (None, "") else realized_r(direction, entry, stop, take_profit,
                                                                              str(outcome or ""))
        except Exception:
            r = None
        if r is None or r != r:
            continue
        cell = per.setdefault(f"{str(asset).upper()}|{strategy}", {"class": asset_class(asset), "r": [], "days": set()})
        cell["r"].append(float(r))
        cell["days"].add(str(day))
    out: dict[str, Any] = {}
    for key, cell in per.items():
        values = cell["r"]
        n, wins = len(values), [v for v in values if v > 0]
        avg_win = sum(wins) / len(wins) if wins else 0.0
        breakeven = 1.0 / (1.0 + avg_win) if avg_win > 0 else 1.0
        lower, _ = wilson_interval(len(wins), n, 3.09)
        out[key] = {"class": cell["class"], "n": n, "distinct_days": len(cell["days"]),
                    "win_rate": round(len(wins) / n, 4), "mean_r": round(sum(values) / n, 4),
                    "breakeven": round(breakeven, 4), "win_lower_z309": round(lower, 4)}
    return dict(sorted(out.items(), key=lambda kv: -kv[1]["n"])[:40])


def candles_by_class(rows: list[tuple]) -> dict[str, Any]:
    """Pure. Candles the engine received per class and timeframe (observed scans): discovered
    strategies need 200 (strategies/discovered.py MIN_BARS) and stay silent below that."""
    out: dict[str, dict[str, Any]] = defaultdict(dict)
    for asset, timeframe, low, high, n in rows:
        cell = out[asset_class(asset)].setdefault(str(timeframe), {"min": None, "max": None, "scans": 0,
                                                                     "assets_below_200": []})
        cell["min"] = low if cell["min"] is None else min(cell["min"], low)
        cell["max"] = high if cell["max"] is None else max(cell["max"], high)
        cell["scans"] += int(n)
        if high is not None and int(high) < 200:
            cell["assets_below_200"].append(str(asset))
    return {k: dict(v) for k, v in out.items()}


def discovered_state() -> dict[str, Any]:
    """Mode and spec states of discovered strategies (Redis), for the funnel."""
    try:
        import json as _json

        from core.redis_state import state
        from strategies.discovered import REDIS_KEY, mode

        payload = _json.loads(state.get_sync(REDIS_KEY) or "{}")
        specs = payload.get("specs") or []
        states: Counter = Counter()
        by_class: dict[str, Counter] = defaultdict(Counter)
        for spec in specs:
            states[str(spec.get("state"))] += 1
            by_class[asset_class(str(spec.get("asset") or ""))][str(spec.get("state"))] += 1
        return {"mode": mode(), "states": dict(states), "by_class": {k: dict(v) for k, v in by_class.items()}}
    except Exception as exc:
        return {"error": type(exc).__name__}




_OUTCOMES: dict[str, Any] = {}
_OUTCOMES_AT = 0.0

_VERDICT_TEXT = {"blocking_winners": "refusing WINNERS", "protecting": "protecting you (refused setups lose)",
                 "undecided": "no clear edge either way"}


def format_report(snapshot: dict[str, Any], *, per_class: int = 3) -> list[str]:
    """Plain-language 'why no signals' report for the owner (Telegram /funnel and daily pulse)."""
    lines = ["Why signals are or are not sent, per market"]
    if not snapshot or snapshot.get("detail") == "warming":
        return lines + ["Still computing; try again in a few minutes."]
    since = str(snapshot.get("decision_window_since") or "")[:16].replace("T", " ")
    lines.append(f"Recent window: {snapshot.get('decision_rows', 0)} engine decisions since {since} UTC")
    for klass, row in sorted((snapshot.get("by_class") or {}).items()):
        top = ", ".join(f"{r['reason'][:32]} {r['n']}" for r in (row.get("top_rejections") or [])[:3])
        lines.append(f"- {klass}: {row.get('candidates', 0)} decisions, {row.get('issued', 0)} issued, "
                     f"{row.get('deliveries_ok_24h', 0)} delivered 24h. Top refusals: {top or 'none'}")
    outcomes = snapshot.get("refused_setup_outcomes") or {}
    by_class = outcomes.get("by_class") or {}
    if by_class:
        lines.append("")
        lines.append(f"How refused setups actually turned out ({outcomes.get('tracked_rows', 0)} tracked to stop/target):")
        for klass, gates in sorted(by_class.items()):
            ranked = sorted(gates.items(), key=lambda kv: -int(kv[1].get("n") or 0))[:per_class]
            for gate, cell in ranked:
                lines.append(f"- {klass} / {gate[:34]}: {cell['n']} setups, win {cell['win_rate'] * 100:.1f}% "
                             f"(break-even {cell['breakeven'] * 100:.1f}%), {cell['mean_r']:+.2f}R each: "
                             f"{_VERDICT_TEXT.get(cell.get('verdict'), cell.get('verdict'))}")
        winners = [(k, g, c) for k, gates in by_class.items() for g, c in gates.items()
                   if c.get("verdict") == "blocking_winners"]
        if winners:
            lines.append("")
            lines.append("Refusals that blocked winners (candidates to change, with your approval):")
            for klass, gate, cell in sorted(winners, key=lambda w: -w[2]["mean_r"])[:6]:
                lines.append(f"- {klass} / {gate[:40]}: {cell['n']} setups, {cell['mean_r']:+.2f}R each")
    override = snapshot.get("ml_evidence_override") or {}
    if override:
        lines.append("")
        lines.append("ML evidence override (lets ML-refused setups through, paper only):")
        for klass, row in sorted(override.items()):
            lines.append(f"- {klass}: {'ON' if row.get('on') else 'off'} ({row.get('why')})")
    desk = outcomes.get("desk_call") or {}
    main = {k: v for k, v in desk.items() if "|" not in k}
    if main:
        lines.append("")
        lines.append("Desk call check (shadow): tracked results with vs against the desk's daily call:")
        for key, cell in sorted(main.items()):
            lines.append(f"- {key.split(':', 1)[1]}: {cell['n']} setups over {cell['distinct_days']} days, "
                         f"win {cell['win_rate'] * 100:.1f}% (95% {cell['win_lower_95'] * 100:.0f}-"
                         f"{cell['win_upper_95'] * 100:.0f}%), {cell['mean_r']:+.2f}R each")
    disc = snapshot.get("discovered_strategies") or {}
    if disc.get("mode"):
        lines.append("")
        lines.append(f"Discovered strategies: mode {disc['mode']}, states {disc.get('states') or {}}")
    return lines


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
                try:
                    from engine.ml_evidence_override import publish as _publish_ml_evidence

                    _publish_ml_evidence(_OUTCOMES)
                except Exception:
                    logger.debug("[signal_funnel] ml evidence publish failed", exc_info=True)
            except Exception as exc:
                _OUTCOMES = {**_OUTCOMES, "error": type(exc).__name__}
        _CACHE["refused_setup_outcomes"] = _OUTCOMES
        try:
            from engine.ml_evidence_override import status as _override_status

            _CACHE["ml_evidence_override"] = _override_status(_OUTCOMES)
        except Exception:
            logger.debug("[signal_funnel] ml evidence status failed", exc_info=True)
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


async def fresh_snapshot(timeout: float = 90.0) -> dict[str, Any]:
    """Refresh now (bounded) and return the snapshot; for the daily pulse in any process."""
    try:
        await asyncio.wait_for(_refresh(), timeout=timeout)
    except Exception:
        pass
    return cached_snapshot()
