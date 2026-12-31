"""Candle Range Sweep: a higher-timeframe candle sweep, entered on a lower-timeframe shift.

Learnt from the owner's saved trading videos (15-16 Dec 2026): "Candle sweep",
"3 important candles: 1D, 4H, 15M", "Timeframes the right way: 4H direction,
15M entry", previous-day-low sweep with a 4H rejection and a 15M entry.

The rules, made exact:

1. Range candle (C1) and sweep candle (C2) are the last two *completed*
   higher-timeframe (HTF) candles, built from the lower-timeframe bars.
2. Bullish sweep: C2 trades below C1's low and closes back inside C1's range
   (above C1's low, below C1's high). The sellers could not hold below the low.
   Bearish is the mirror: above C1's high, close back inside.
3. Entry, during the next HTF candle (C3) only: the first lower-timeframe close
   through the most recent minor swing formed after the sweep's extreme
   (a market-structure shift), while the sweep extreme still holds.
4. Stop 0.1 ATR beyond the sweep extreme. Target: the opposite end of C1's range,
   the liquidity the sweep points to. At least 1.5R or no trade.

Pure functions only; ``strategies.structure_setups`` turns a signal into a setup
that is tracked in shadow until its own record beats break-even.
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

NAME = "Candle Range Sweep"
# lower timeframe -> higher timeframe (minutes)
HTF_FOR = {"5m": 60, "15m": 240, "1h": 1440}
_TF_MIN = {"5m": 5, "15m": 15, "1h": 60}
MIN_RR = 1.5
STOP_BUFFER_ATR = 0.1
SWING_SPAN = 2


def _ts_ms(candle: Mapping[str, Any]) -> int | None:
    for key in ("timestamp", "t", "time", "open_time"):
        raw = candle.get(key) if isinstance(candle, Mapping) else None
        if raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            try:
                from datetime import datetime

                return int(datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp() * 1000)
            except ValueError:
                continue
        return int(value if value > 1e11 else value * 1000)
    return None


def _rows(candles: Sequence[Mapping[str, Any]]) -> list[tuple[int, float, float, float, float]]:
    out = []
    for c in candles or []:
        ts = _ts_ms(c)
        try:
            o, h, l, cl = (float(c[k]) for k in ("open", "high", "low", "close"))
        except (TypeError, ValueError, KeyError):
            continue
        if ts is None or min(o, h, l, cl) <= 0 or h < max(o, cl) or l > min(o, cl):
            continue
        out.append((ts, o, h, l, cl))
    return out


def _atr(rows, end: int, period: int = 14) -> float:
    start = max(1, end - period + 1)
    trs = [max(rows[i][2] - rows[i][3], abs(rows[i][2] - rows[i - 1][4]), abs(rows[i][3] - rows[i - 1][4]))
           for i in range(start, end + 1)]
    return sum(trs) / len(trs) if trs else 0.0


def _htf_candle(rows, idx: list[int]) -> tuple[float, float, float, float] | None:
    if not idx:
        return None
    return (rows[idx[0]][1], max(rows[i][2] for i in idx), min(rows[i][3] for i in idx), rows[idx[-1]][4])


def signal_at(rows, s: int, ltf: str) -> dict[str, Any] | None:
    """A Candle Range Sweep entry on bar ``s`` of ``rows`` ((ts_ms, o, h, l, c) tuples), or None."""
    htf_min, ltf_min = HTF_FOR.get(ltf), _TF_MIN.get(ltf)
    if not htf_min or s < 30 or s >= len(rows):
        return None
    span = htf_min * 60_000
    per = htf_min // ltf_min
    bucket = rows[s][0] // span
    # bars of the two completed HTF candles before the current one, and of the current one so far
    c1_idx, c2_idx, c3_idx = [], [], []
    for i in range(s, -1, -1):
        b = rows[i][0] // span
        if b == bucket:
            c3_idx.append(i)
        elif b == bucket - 1:
            c2_idx.append(i)
        elif b == bucket - 2:
            c1_idx.append(i)
        elif b < bucket - 2:
            break
    # A candle with most of its bars missing (gap, weekend) is not a real range.
    if len(c1_idx) < 0.75 * per or len(c2_idx) < 0.75 * per:
        return None
    c1_idx.reverse(), c2_idx.reverse(), c3_idx.reverse()
    _, c1_h, c1_l, _ = _htf_candle(rows, c1_idx)
    _, c2_h, c2_l, c2_c = _htf_candle(rows, c2_idx)
    atr = _atr(rows, s)
    if atr <= 0:
        return None
    o, h, l, c = rows[s][1:]
    for is_long in (True, False):
        if is_long:
            swept = c2_l < c1_l and c1_l < c2_c < c1_h
        else:
            swept = c2_h > c1_h and c1_l < c2_c < c1_h
        if not swept:
            continue
        extreme = c2_l if is_long else c2_h
        ext_i = min(c2_idx, key=lambda i: rows[i][3]) if is_long else max(c2_idx, key=lambda i: rows[i][2])
        after = [i for i in range(ext_i + 1, s)]
        # the sweep extreme must still hold through the entry bar
        if any((rows[i][3] < extreme) if is_long else (rows[i][2] > extreme) for i in after + [s]):
            continue
        # most recent minor swing after the extreme (pivot span 2), confirmed before s
        swing = None
        for i in range(s - SWING_SPAN - 1, ext_i, -1):
            lo, hi = i - SWING_SPAN, i + SWING_SPAN
            if lo <= ext_i - 1 or hi >= s:
                continue
            if is_long and rows[i][2] == max(rows[j][2] for j in range(lo, hi + 1)):
                swing = rows[i][2]
                break
            if not is_long and rows[i][3] == min(rows[j][3] for j in range(lo, hi + 1)):
                swing = rows[i][3]
                break
        if swing is None:
            continue
        prev_c = rows[s - 1][4]
        broke = (c > swing and prev_c <= swing) if is_long else (c < swing and prev_c >= swing)
        if not broke or s not in c3_idx:
            continue
        # only the first shift of this candle: no earlier C3 bar already closed through a swing high/low
        entry = c
        stop = extreme - STOP_BUFFER_ATR * atr if is_long else extreme + STOP_BUFFER_ATR * atr
        target = c1_h if is_long else c1_l
        risk = abs(entry - stop)
        if risk <= 0 or risk < 0.3 * atr:
            continue
        reward = (target - entry) if is_long else (entry - target)
        if reward / risk < MIN_RR:
            continue
        return {
            "side": "long" if is_long else "short",
            "entry": entry,
            "stop": stop,
            "target": target,
            "range_high": c1_h,
            "range_low": c1_l,
            "sweep_extreme": extreme,
            "shift_level": swing,
            "htf_minutes": htf_min,
            "rr": reward / risk,
            "atr": atr,
        }
    return None


def detect(candles: Sequence[Mapping[str, Any]], timeframe: str) -> dict[str, Any] | None:
    """The signal on the last closed candle (the final candle may still be forming)."""
    rows = _rows(candles)
    if len(rows) < 40:
        return None
    return signal_at(rows, len(rows) - 2, str(timeframe or "").lower())


__all__ = ["NAME", "HTF_FOR", "detect", "signal_at"]
