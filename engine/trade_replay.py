"""Trade replay ("time machine"): the odds of a plan from the market's own recent bars.

Given an entry, a stop and a target, the rest of the trade is rebuilt many times
by drawing past bars from the same time of day (plus or minus ``window`` bars),
each scaled to the current price. Each replay checks the stop before the target,
so a bar that touches both counts as the stop. It reports how often the target
came first, the stop came first, or neither by the end of the horizon, and one
verdict line weighed against the plan's break-even rate 1 / (1 + R).

It also runs a real record: the same stop and target distances, applied from
every past bar at the same time of day, walked forward through the bars that
actually followed. That is history, not a simulation.

Read only and informational: it never gates, sizes or places anything. Only bars
that closed before ``start_ms`` are used, so the replay cannot see the future.
Same bars, plan and seed give the same numbers on any machine.

Idea adapted from the MIT-licensed trader-timemachine skill (Jake Schincariol,
2026), generalised from 5-minute US stock sessions to any stored timeframe and to
24-hour crypto and FX markets.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

DEFAULT_REPLAYS = 10_000
MAX_REPLAYS = 20_000
DEFAULT_SEED = 19
DEFAULT_WINDOW = 2
MAX_HORIZON_BARS = 300
MIN_POOL_BARS = 200
MIN_HISTORY_TRIALS = 20
_DAY_MS = 86_400_000


class ReplayRefused(ValueError):
    """The plan or the data cannot support an honest replay; the message says why."""


@dataclass(frozen=True)
class Bar:
    t: int
    o: float
    h: float
    l: float  # noqa: E741 - OHLC naming
    c: float


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def normalise_bars(rows: Iterable[Any]) -> list[Bar]:
    """Accept dicts with t/o/h/l/c (or open_time_ms/open/...) or 5-tuples; drop bad rows; sort; de-duplicate."""
    out: dict[int, Bar] = {}
    for row in rows:
        if isinstance(row, Mapping):
            values = (
                next((row[k] for k in ("t", "open_time_ms", "timestamp", "open_time", "time") if row.get(k) is not None), None),
                row.get("o", row.get("open")),
                row.get("h", row.get("high")),
                row.get("l", row.get("low")),
                row.get("c", row.get("close")),
            )
        else:
            values = tuple(row)[:5]
        t, o, h, low, c = (_finite(v) for v in values)
        if t is not None and 0 < t < 100_000_000_000:  # seconds, not milliseconds
            t *= 1000
        if t is None or o is None or h is None or low is None or c is None:
            continue
        if min(o, h, low, c) <= 0 or h < max(o, c, low) or low > min(o, c, h):
            continue
        out[int(t)] = Bar(int(t), o, h, low, c)
    return [out[k] for k in sorted(out)]


def _percentile(sorted_values: Sequence[float], q: float) -> float:
    if not sorted_values:
        return float("nan")
    position = (len(sorted_values) - 1) * q
    lo = int(math.floor(position))
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (position - lo)


def break_even_rate(target_r: float) -> float:
    """Share of decided trades the target must win to break even: 1 / (1 + R)."""
    return 1.0 / (1.0 + target_r)


def verdict_lines(target_first: float, stop_first: float, neither: float, average_r: float, target_r: float) -> list[str]:
    """One verdict line (plus the notes that apply), from fractions in 0..1."""
    decided = target_first + stop_first
    if decided <= 0:
        return ["No replay reached the target or the stop: the price at the end decides everything."]
    share = target_first / decided
    need = break_even_rate(target_r)
    gap = (share - need) * 100.0
    numbers = f"target first {target_first * 100:.1f} % vs stop first {stop_first * 100:.1f} %"
    if abs(gap) < 5.0:
        head = "Close to a coin flip" if abs(target_r - 1.0) < 1e-9 else "Close to break-even"
        lines = [f"{head}: {numbers} (needs {need * 100:.0f} % of decided replays, got {share * 100:.0f} %)."]
    else:
        strength = "Leans toward" if abs(gap) < 15.0 else "Strongly toward"
        side = "the target" if gap > 0 else "the stop"
        lines = [f"{strength} {side}: {numbers} (needs {need * 100:.0f} % of decided replays, got {share * 100:.0f} %)."]
    if neither > 0.40:
        lines.append(f"{neither * 100:.1f} % of the replays hit neither by the end; the price then decides those.")
    if abs(gap) >= 5.0 and (average_r > 0) != (gap > 0) and average_r != 0:
        lines.append(f"Average R is {average_r:+.3f}, against the lean, because of the replays that hit neither.")
    return lines


def _slot(t: int, bar_ms: int, slots: int) -> int:
    return (t // bar_ms) % slots if slots > 1 else 0


def _validate_plan(direction: str, entry: float, stop: float, target: float) -> tuple[int, float, float]:
    side = str(direction or "").strip().upper()
    if side in {"BUY", "LONG"}:
        sign = 1
    elif side in {"SELL", "SHORT"}:
        sign = -1
    else:
        raise ReplayRefused("direction must be LONG or SHORT")
    for name, value in (("entry", entry), ("stop", stop), ("target", target)):
        if _finite(value) is None or value <= 0:
            raise ReplayRefused(f"{name} must be a positive number")
    risk = (entry - stop) * sign
    reward = (target - entry) * sign
    if risk <= 0:
        raise ReplayRefused("the stop must be on the losing side of the entry")
    if reward <= 0:
        raise ReplayRefused("the target must be on the winning side of the entry")
    return sign, risk, reward


def replay_trade(
    bars: Iterable[Any],
    *,
    bar_ms: int,
    direction: str,
    entry: float,
    stop: float,
    target: float,
    start_ms: int,
    horizon_bars: int,
    replays: int = DEFAULT_REPLAYS,
    seed: int = DEFAULT_SEED,
    window: int = DEFAULT_WINDOW,
    min_pool: int = MIN_POOL_BARS,
) -> dict[str, Any]:
    """Run the replays and the real record. Raises ReplayRefused with a plain reason."""
    sign, risk, reward = _validate_plan(direction, float(entry), float(stop), float(target))
    if bar_ms <= 0:
        raise ReplayRefused("unsupported timeframe")
    horizon = int(horizon_bars)
    if horizon < 1:
        raise ReplayRefused("the horizon must be at least one bar")
    horizon = min(horizon, MAX_HORIZON_BARS)
    replays = max(100, min(int(replays), MAX_REPLAYS))
    window = max(0, min(int(window), 6))
    target_r = reward / risk

    history = [b for b in normalise_bars(bars) if b.t + bar_ms <= int(start_ms)]
    slots = max(1, _DAY_MS // bar_ms) if bar_ms < _DAY_MS else 1

    # The pool: each bar as four ratios to the previous close, contiguous bars only.
    pool: dict[int, list[tuple[float, float, float, float]]] = {}
    pool_size = 0
    for prev, cur in zip(history, history[1:]):
        if cur.t - prev.t != bar_ms:
            continue
        pc = prev.c
        pool.setdefault(_slot(cur.t, bar_ms, slots), []).append((cur.o / pc, cur.h / pc, cur.l / pc, cur.c / pc))
        pool_size += 1
    min_pool = max(100, int(min_pool))
    if pool_size < min_pool:
        raise ReplayRefused(f"only {pool_size} usable past bars; at least {min_pool} are needed for a fair replay")

    first_slot = _slot(int(start_ms) // bar_ms * bar_ms, bar_ms, slots)
    choices: list[list[tuple[float, float, float, float]]] = []
    for k in range(horizon):
        slot = (first_slot + k) % slots
        bucket: list[tuple[float, float, float, float]] = []
        for offset in range(-window, window + 1):
            bucket.extend(pool.get((slot + offset) % slots, ()))
        if not bucket:
            raise ReplayRefused("no past bars at this time of day")
        choices.append(bucket)

    rng = random.Random(int(seed))
    hits_target = hits_stop = green = 0
    r_values: list[float] = []
    end_prices: list[float] = []
    for _ in range(replays):
        price = float(entry)
        outcome = 0
        for bucket in choices:
            o, h, low, c = bucket[rng.randrange(len(bucket))]
            hi, lo = price * h, price * low
            if sign > 0:
                if lo <= stop:
                    outcome = -1
                    break
                if hi >= target:
                    outcome = 1
                    break
            else:
                if hi >= stop:
                    outcome = -1
                    break
                if lo <= target:
                    outcome = 1
                    break
            price = price * c
        if outcome > 0:
            hits_target += 1
            green += 1
            r_values.append(target_r)
            end_prices.append(float(target))
        elif outcome < 0:
            hits_stop += 1
            r_values.append(-1.0)  # a gap through the stop still counts as -1R; a real fill can be worse
            end_prices.append(float(stop))
        else:
            r = (price - entry) * sign / risk
            green += 1 if r > 0 else 0
            r_values.append(r)
            end_prices.append(price)

    n = float(replays)
    target_first, stop_first = hits_target / n, hits_stop / n
    neither = 1.0 - target_first - stop_first
    average_r = sum(r_values) / n
    end_sorted = sorted(end_prices)

    # The real record: the same distances from every past bar at this time of day.
    risk_frac, reward_frac = risk / float(entry), reward / float(entry)
    real = {"trials": 0, "target": 0, "stop": 0, "neither": 0, "average_r": None}
    total_r = 0.0
    for i, bar in enumerate(history):
        if _slot(bar.t, bar_ms, slots) != first_slot:
            continue
        last = i + horizon
        if last >= len(history) or history[last].t - bar.t != horizon * bar_ms:
            continue  # needs the full horizon of contiguous bars, all before start_ms
        e = bar.c
        s_level = e * (1 - sign * risk_frac)
        t_level = e * (1 + sign * reward_frac)
        result = 0
        close = e
        for step in history[i + 1:last + 1]:
            if sign > 0:
                if step.l <= s_level:
                    result = -1
                    break
                if step.h >= t_level:
                    result = 1
                    break
            else:
                if step.h >= s_level:
                    result = -1
                    break
                if step.l <= t_level:
                    result = 1
                    break
            close = step.c
        real["trials"] += 1
        if result > 0:
            real["target"] += 1
            total_r += target_r
        elif result < 0:
            real["stop"] += 1
            total_r -= 1.0
        else:
            real["neither"] += 1
            total_r += (close - e) * sign / (e * risk_frac)
    if real["trials"]:
        real["average_r"] = round(total_r / real["trials"], 3)
    real["enough"] = real["trials"] >= MIN_HISTORY_TRIALS

    return {
        "replays": replays,
        "seed": int(seed),
        "window_bars": window,
        "horizon_bars": horizon,
        "bar_ms": bar_ms,
        "pool_bars": pool_size,
        "pool_from_ms": history[0].t if history else None,
        "pool_to_ms": history[-1].t if history else None,
        "plan": {
            "direction": "LONG" if sign > 0 else "SHORT",
            "entry": float(entry),
            "stop": float(stop),
            "target": float(target),
            "target_r": round(target_r, 3),
            "break_even_rate": round(break_even_rate(target_r), 4),
        },
        "odds": {
            "target_first": round(target_first, 4),
            "stop_first": round(stop_first, 4),
            "neither": round(neither, 4),
            "green": round(green / n, 4),
        },
        "end_price": {
            "median": _percentile(end_sorted, 0.5),
            "p05": _percentile(end_sorted, 0.05),
            "p95": _percentile(end_sorted, 0.95),
        },
        "average_r": round(average_r, 3),
        "history": real,
        "verdict": verdict_lines(target_first, stop_first, neither, average_r, target_r),
        "note": "Built from this market's own past bars; a simulation, not a prediction. "
        "News, halts and events can do what those bars never did.",
    }
