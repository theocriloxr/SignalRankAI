"""Chart-structure setups from the owner's strategy deck (8 Nov 2026).

The owner supplied 466 annotated chart photos (TradingView, XAUUSD and Deriv
synthetic indices on 5m/15m, with MT5 position lists). The recurring setups:

1. **Zone flip retest.** Price breaks a supply (or demand) zone with an
   impulse, comes back to the broken zone and holds it; entry on the retest,
   stop just beyond the zone, targets at the swing made after the break and
   the next swings beyond it.
2. **Trendline break and retest.** A trendline through the last two swing lows
   (or highs) breaks; price retests the line from the other side; entry on the
   retest, stop above the retest swing, targets at the last swing and beyond.
3. **Channel / triangle break.** Lines through the last two swing highs and
   two swing lows contain price; a close outside with a real body is the
   entry, the stop sits back inside the channel, targets are measured moves
   of the channel height.

4. **SMC order block** (owner checklist, 15 Nov 2026): swing high/low, break of
   structure, inducement, POI (order block), confirmation close, entry. See
   ``smc_order_block``.
5. **ICC** (owner's ICC desk, 14 Dec 2026): indication (close through a
   10-bar swing), correction (back to within 0.5 ATR of the broken level),
   continuation (close through the pullback's 3-bar swing). Rules ported
   unchanged in ``strategies/icc.py``; see ``icc_continuation``.
6. **Candle Range Sweep** (owner's saved trading videos, 16 Dec 2026): the last
   completed higher-timeframe candle sweeps the previous one's high or low and
   closes back inside its range; entry on the first lower-timeframe close through
   the minor swing after the sweep, stop beyond the sweep, target the far side of
   the range (at least 1.5R). Rules in ``strategies/candle_range.py``. Backtest on
   OKX crypto and Yahoo FX/gold showed no edge (about break-even before costs), so
   it is recorded in shadow like every other setup here until its own record pays.
7. **IBS Reversion** (owner's saved trading videos, 20 Dec 2026): a US index
   whose daily candle closes in the bottom fifth of its range; long, stop 2 ATR,
   target 1 ATR (``1d`` bars only). It tested positive
   on SPY/QQQ/IWM/DIA including a 30% hold-out, but its 0.5R target sits under
   the engine's minimum reward-to-risk, which stays as it is, so in practice it
   is measured in shadow only. Its record answers whether a gate change would
   ever be worth proposing.

8. **Monthly Trend Hold** (30 Dec 2026): a stock index, gold, silver or oil whose
   first daily close of the month is above its 200-day average; long, stop 2 ATR,
   target 4 ATR (2R), at most 60 sessions. One rule, fixed before it was tested.
   After costs: indices +0.15R (before 2005), +0.12R (2005-19), +0.35R (2020-26);
   metals and oil +0.34R, +0.08R, +0.28R. Most of it is these markets' long-run
   rise, not timing. Forex lost, so it is excluded.

Everything here is additive and does not change any existing strategy. The
family runs in ``STRUCTURE_SETUPS_MODE=auto`` by default: every setup is
recorded for the shadow outcome tracker (the same path as discovered
strategies) and also offered as a candidate, which the engine's
setup-evidence filter refuses until that setup's own measured record beats its
break-even, so nothing reaches a user on an untested setup. ``shadow`` records
only; ``live`` returns candidates only; ``off`` disables them. Levels come from the chart: no target
is invented, and a setup whose structure does not offer at least 1R to TP1
is skipped.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Mapping, Sequence

logger = logging.getLogger(__name__)

GROUP = "structure_setups"
TIMEFRAMES = {"5m", "15m", "30m", "1h", "4h"}
PIVOT_SPAN = 3
LOOKBACK = 150

_seen: dict[str, float] = {}
_seen_lock = threading.Lock()


def mode() -> str:
    """``auto`` (default since 8 Nov 2026): always recorded in shadow; also offered as a candidate,
    which reaches users only once its own setup record beats break-even (engine segment-evidence
    filter). ``shadow``: recorded only. ``live``: candidate only. ``off``: nothing."""
    value = str(os.getenv("STRUCTURE_SETUPS_MODE", "auto") or "auto").strip().lower()
    return value if value in {"off", "shadow", "auto", "live"} else "auto"


def _evidence_filter_on() -> bool:
    raw = os.getenv("SEGMENT_QUARANTINE_ENABLED")
    return raw is None or str(raw).strip().lower() in {"1", "true", "yes", "on"}


# ---------------------------------------------------------------------------
# candle helpers
# ---------------------------------------------------------------------------

def _bars(candles: Sequence[Mapping[str, Any]]) -> list[tuple[float, float, float, float]]:
    out: list[tuple[float, float, float, float]] = []
    for c in candles or []:
        try:
            o, h, l, cl = (float(c.get(k) if isinstance(c, Mapping) else c[i])
                           for i, k in enumerate(("open", "high", "low", "close")))
        except (TypeError, ValueError, KeyError, IndexError):
            continue
        if min(o, h, l, cl) > 0 and h >= max(o, cl) and l <= min(o, cl):
            out.append((o, h, l, cl))
    return out


def _atr(bars: list[tuple[float, float, float, float]], end: int, period: int = 14) -> float:
    start = max(1, end - period + 1)
    trs = [max(bars[i][1] - bars[i][2], abs(bars[i][1] - bars[i - 1][3]), abs(bars[i][2] - bars[i - 1][3]))
           for i in range(start, end + 1)]
    return sum(trs) / len(trs) if trs else 0.0


def _pivots(bars, lo: int, hi: int, span: int = PIVOT_SPAN) -> tuple[list[int], list[int]]:
    highs, lows = [], []
    for i in range(max(lo, span), min(hi, len(bars) - span)):
        left, right = bars[i - span:i], bars[i + 1:i + span + 1]
        # Strictly beyond the bars before, at least level with the bars after: a
        # bar opening at the previous close often shares the peak's high.
        if bars[i][1] > max(b[1] for b in left) and bars[i][1] >= max(b[1] for b in right):
            highs.append(i)
        if bars[i][2] < min(b[2] for b in left) and bars[i][2] <= min(b[2] for b in right):
            lows.append(i)
    return highs, lows


def _ladder(entry: float, risk: float, levels: list[float], is_long: bool) -> list[float]:
    """Ordered, de-duplicated chart levels at least 1R beyond entry (closer ones are skipped)."""
    sign = 1.0 if is_long else -1.0
    clean: list[float] = []
    for level in sorted({round(v, 10) for v in levels if v > 0}, reverse=not is_long):
        if sign * (level - entry) < risk:
            continue
        if clean and abs(level - clean[-1]) < 0.25 * risk:
            continue
        clean.append(level)
    if not clean or sign * (clean[0] - entry) < risk:
        return []
    return clean[:3]


def _setup(name: str, direction: str, entry: float, stop: float, targets: list[float], reason: str,
           **extra: Any) -> dict[str, Any]:
    risk = abs(entry - stop)
    return {
        "strategy_name": name, "strategy_group": GROUP, "direction": direction.upper(), "entry": entry,
        "stop": stop, "stop_loss": stop, "take_profit": targets, "targets": targets,
        "confidence": 0.6, "rr_ratio": abs(targets[0] - entry) / risk if risk > 0 else None,
        "reasoning": reason, "target_model": "chart_structure", **extra,
    }


# ---------------------------------------------------------------------------
# 1. zone flip retest
# ---------------------------------------------------------------------------

def zone_flip_retest(bars, s: int, atr: float) -> dict[str, Any] | None:
    lo = max(0, s - LOOKBACK)
    highs, lows = _pivots(bars, lo, s - 2)
    for is_long in (True, False):
        pivots = highs if is_long else lows  # a broken supply (swing high) becomes demand, and vice versa
        for p in reversed(pivots[-6:]):
            o, h, l, c = bars[p]
            z_lo, z_hi = (max(o, c), h) if is_long else (l, min(o, c))
            if z_hi - z_lo < 0.15 * atr:
                mid = (z_hi + z_lo) / 2
                z_lo, z_hi = mid - 0.15 * atr, mid + 0.15 * atr
            # The break: first close beyond the zone after the pivot, with an impulse body.
            b = next((i for i in range(p + 1, s) if (bars[i][3] > z_hi if is_long else bars[i][3] < z_lo)), None)
            if b is None or s - b > 40 or s - b < 2:
                continue
            if abs(bars[b][3] - bars[b][0]) < 0.6 * atr:
                continue
            # Held: no close back through the far side of the zone since the break.
            if any((bars[i][3] < z_lo if is_long else bars[i][3] > z_hi) for i in range(b + 1, s + 1)):
                continue
            o, h, l, c = bars[s]
            touched = (l <= z_hi + 0.1 * atr) if is_long else (h >= z_lo - 0.1 * atr)
            held = (c > z_hi) if is_long else (c < z_lo)
            if not (touched and held):
                continue
            entry = c
            stop = (z_lo - 0.25 * atr) if is_long else (z_hi + 0.25 * atr)
            risk = abs(entry - stop)
            if risk < 0.3 * atr:
                continue
            after = range(b, s)
            swing = max(bars[i][1] for i in after) if is_long else min(bars[i][2] for i in after)
            beyond = [bars[i][1] for i in highs if bars[i][1] > swing] if is_long else \
                     [bars[i][2] for i in lows if bars[i][2] < swing]
            impulse = abs(bars[b][3] - (z_lo if is_long else z_hi))
            measured = entry + (1 if is_long else -1) * max(impulse, 2 * risk)
            targets = _ladder(entry, risk, [swing, *beyond, measured], is_long)
            if not targets:
                continue
            side = "demand" if is_long else "supply"
            return _setup("Zone Flip Retest", "long" if is_long else "short", entry, stop, targets,
                          f"Broken {'supply' if is_long else 'demand'} zone {z_lo:.6g}-{z_hi:.6g} retested as {side}; "
                          f"stop beyond the zone, targets at the post-break swing and beyond.",
                          zone_low=z_lo, zone_high=z_hi)
    return None


# ---------------------------------------------------------------------------
# 2. trendline break and retest
# ---------------------------------------------------------------------------

def trendline_break_retest(bars, s: int, atr: float) -> dict[str, Any] | None:
    lo = max(0, s - LOOKBACK)
    highs, lows = _pivots(bars, lo, s - 2)
    # Rising line through two higher lows breaks down -> short; falling line through lower highs breaks up -> long.
    for is_long, pts, price_of in ((False, lows, lambda i: bars[i][2]), (True, highs, lambda i: bars[i][1])):
        # The line runs through two consecutive swings made before the break (the
        # break itself usually prints a newer swing), so try recent pairs.
        found = None
        for k in range(len(pts) - 1, max(0, len(pts) - 4), -1):
            a, b = pts[k - 1], pts[k]
            pa, pb = price_of(a), price_of(b)
            slope = (pb - pa) / (b - a)
            if (not is_long and slope <= 0) or (is_long and slope >= 0):
                continue
            line = lambda i, pb=pb, b=b, slope=slope: pb + slope * (i - b)  # noqa: E731
            brk = next((i for i in range(b + 1, s) if (bars[i][3] > line(i) if is_long else bars[i][3] < line(i))),
                       None)
            if brk is not None and 2 <= s - brk <= 30:
                found = (a, b, slope, line, brk)
                break
        if found is None:
            continue
        a, b, slope, line, brk = found
        o, h, l, c = bars[s]
        touched = (l <= line(s) + 0.15 * atr) if is_long else (h >= line(s) - 0.15 * atr)
        held = (c > line(s)) if is_long else (c < line(s))
        if not (touched and held):
            continue
        entry = c
        extreme = min(bars[i][2] for i in range(brk, s + 1)) if is_long else max(bars[i][1] for i in range(brk, s + 1))
        stop = extreme - 0.25 * atr if is_long else extreme + 0.25 * atr
        risk = abs(entry - stop)
        if risk < 0.3 * atr:
            continue
        # Targets: the swing the line was drawn from and the swings beyond it.
        if is_long:
            prior = [bars[i][1] for i in highs if i < brk and bars[i][1] > entry]
            levels = sorted(prior)[:3]
            depth = max(bars[i][1] for i in range(a, brk + 1)) - min(bars[i][2] for i in range(a, brk + 1))
        else:
            prior = [bars[i][2] for i in lows if i < brk and bars[i][2] < entry]
            levels = sorted(prior, reverse=True)[:3]
            depth = max(bars[i][1] for i in range(a, brk + 1)) - min(bars[i][2] for i in range(a, brk + 1))
        measured = entry + (1 if is_long else -1) * depth
        targets = _ladder(entry, risk, [*levels, measured], is_long)
        if not targets:
            continue
        return _setup("Trendline Break Retest", "long" if is_long else "short", entry, stop, targets,
                      f"{'Falling' if is_long else 'Rising'} trendline through swings at bars {a},{b} broke and was "
                      f"retested; stop beyond the retest swing, targets at prior swings and the measured move.",
                      trendline_slope=slope)
    return None


# ---------------------------------------------------------------------------
# 3. channel / triangle break
# ---------------------------------------------------------------------------

def channel_break(bars, s: int, atr: float) -> dict[str, Any] | None:
    lo = max(0, s - LOOKBACK)
    highs, lows = _pivots(bars, lo, s - 2)
    if len(highs) < 2 or len(lows) < 2:
        return None
    h1, h2, l1, l2 = highs[-2], highs[-1], lows[-2], lows[-1]
    up_slope = (bars[h2][1] - bars[h1][1]) / (h2 - h1)
    dn_slope = (bars[l2][2] - bars[l1][2]) / (l2 - l1)
    upper = lambda i: bars[h2][1] + up_slope * (i - h2)  # noqa: E731
    lower = lambda i: bars[l2][2] + dn_slope * (i - l2)  # noqa: E731
    start = min(h1, l1)
    height = upper(start) - lower(start)
    if height <= 2 * atr or upper(s) <= lower(s):
        return None
    # Price stayed inside the channel from its first pivot to the bar before the break.
    if any(bars[i][3] > upper(i) + 0.1 * atr or bars[i][3] < lower(i) - 0.1 * atr for i in range(start, s)):
        return None
    o, h, l, c = bars[s]
    if abs(c - o) < 0.5 * atr:
        return None
    for is_long in (True, False):
        edge = upper(s) if is_long else lower(s)
        if not ((c > edge + 0.05 * atr) if is_long else (c < edge - 0.05 * atr)):
            continue
        entry = c
        # Stop back inside the channel, a quarter of its height from the broken line.
        stop = edge - 0.25 * height if is_long else edge + 0.25 * height
        risk = abs(entry - stop)
        if risk < 0.3 * atr:
            continue
        sign = 1 if is_long else -1
        targets = _ladder(entry, risk, [edge + sign * 0.5 * height, edge + sign * height, edge + sign * 1.618 * height],
                          is_long)
        if not targets:
            continue
        shape = "triangle" if up_slope < 0 < dn_slope else "channel"
        return _setup("Channel Break", "long" if is_long else "short", entry, stop, targets,
                      f"Close {'above' if is_long else 'below'} a {shape} (height {height:.6g}); stop back inside, "
                      f"targets at 0.5, 1 and 1.618 of the height.", channel_height=height, channel_shape=shape)
    return None


# ---------------------------------------------------------------------------
# 4. SMC: break of structure, order block retest (owner checklist, 15 Nov 2026)
# ---------------------------------------------------------------------------

def smc_order_block(bars, s: int, atr: float) -> dict[str, Any] | None:
    """The owner's checklist: swing high/low -> break of structure -> inducement -> POI
    (order block) -> confirmation -> entry. Red-news checks stay with the engine's news window.

    * BOS: a close beyond the latest swing high (long) or low (short), at most 40 bars ago;
    * POI: the order block, i.e. the last opposite-colour candle before the leg that broke,
      no wider than 3 ATR, and first touch only (not mitigated since the break);
    * inducement: a minor swing formed after the BOS, between price and the POI, that the
      pullback has taken out (recorded as ``inducement_swept``; not required);
    * confirmation: the last closed bar tapped the block and closed back out of it in the
      trade direction; entry at that close, stop beyond the block, targets at the BOS swing
      and the swings beyond it (at least 1R to TP1).
    """
    lo = max(0, s - LOOKBACK)
    highs, lows = _pivots(bars, lo, s - 2)
    for is_long in (True, False):
        swings = highs if is_long else lows
        for p in reversed(swings[-5:]):
            level = bars[p][1] if is_long else bars[p][2]
            b = next((i for i in range(p + 1, s) if (bars[i][3] > level if is_long else bars[i][3] < level)), None)
            if b is None or not 2 <= s - b <= 40:
                continue
            leg = range(p, b + 1)
            start = min(leg, key=lambda i: bars[i][2]) if is_long else max(leg, key=lambda i: bars[i][1])
            ob = next((i for i in range(start, max(lo, start - 6) - 1, -1)
                       if (bars[i][3] < bars[i][0] if is_long else bars[i][3] > bars[i][0])), None)
            if ob is None:
                continue
            z_lo, z_hi = bars[ob][2], bars[ob][1]
            if not 0 < z_hi - z_lo <= 3 * atr:
                continue
            if abs(bars[b][3] - (z_hi if is_long else z_lo)) < 1.0 * atr:  # the break needs displacement
                continue
            if any((bars[i][2] <= z_hi if is_long else bars[i][1] >= z_lo) for i in range(b + 1, s)):
                continue  # already mitigated: only the first return to the block counts
            o, h, l, c = bars[s]
            tapped = (l <= z_hi) if is_long else (h >= z_lo)
            confirmed = (c > o and c > z_hi) if is_long else (c < o and c < z_lo)
            if not (tapped and confirmed):
                continue
            entry = c
            stop = (z_lo - 0.25 * atr) if is_long else (z_hi + 0.25 * atr)
            risk = abs(entry - stop)
            if risk < 0.3 * atr:
                continue
            after = range(b, s)
            swing = max(bars[i][1] for i in after) if is_long else min(bars[i][2] for i in after)
            beyond = [bars[i][1] for i in highs if bars[i][1] > swing] if is_long else \
                     [bars[i][2] for i in lows if bars[i][2] < swing]
            measured = entry + (1 if is_long else -1) * 2 * risk
            targets = _ladder(entry, risk, [swing, *beyond, measured], is_long)
            if not targets:
                continue
            minor_h, minor_l = _pivots(bars, b, s, span=2)
            minor = minor_l if is_long else minor_h
            induced = any((bars[i][2] > z_hi and l < bars[i][2]) if is_long else (bars[i][1] < z_lo and h > bars[i][1])
                          for i in minor)
            return _setup("SMC Order Block", "long" if is_long else "short", entry, stop, targets,
                          f"Break of structure through the swing {'high' if is_long else 'low'} {level:.6g}; first "
                          f"retest of the {'bullish' if is_long else 'bearish'} order block {z_lo:.6g}-{z_hi:.6g}"
                          f"{' after an inducement sweep' if induced else ''}, confirmed by the close; stop beyond the "
                          f"block, targets at the BOS swing and beyond.",
                          zone_low=z_lo, zone_high=z_hi, bos_level=level, inducement_swept=bool(induced))
    return None


# ---------------------------------------------------------------------------
# 5. ICC: indication, correction, continuation (owner's ICC desk, 14 Dec 2026)
# ---------------------------------------------------------------------------

def icc_continuation(bars, s: int, atr: float) -> dict[str, Any] | None:
    """The owner's ICC desk rules (``strategies/icc.py``), firing on the last closed bar.

    Exactly as the desk trades it: entry at the continuation close, stop 0.2 ATR beyond
    the pullback's extreme, one take profit at 2R. Which side may be offered is decided by
    the desk's daily call in ``structure_setup_candidates``.
    """
    from strategies.icc import run_icc

    window = bars[max(0, s - 2 * LOOKBACK):s + 1]
    offset = s + 1 - len(window)
    fired = [x for x in run_icc(window) if x["bar"] + offset == s]
    if not fired:
        return None
    sig = fired[-1]
    is_long = sig["side"] == "long"
    entry, stop = float(sig["price"]), float(sig["stop"])
    risk = abs(entry - stop)
    if risk < 0.3 * atr:
        return None
    leg = float(sig["leg"])
    target = float(sig["target"])  # the desk's exit: 2R, the same every time
    level, corr, trig = float(sig["level"]), float(sig["corr"]), float(sig["trigger"])
    return _setup("ICC Continuation", "long" if is_long else "short", entry, stop, [target],
                  f"Indication: close through the swing {'high' if is_long else 'low'} {level:.6g}; correction "
                  f"back to the broken level (extreme {corr:.6g}); continuation: close through the pullback swing "
                  f"{trig:.6g}. Stop beyond the pullback's extreme, take profit at 2R.",
                  indication_level=level, indication_extreme=leg, correction_extreme=corr,
                  continuation_trigger=trig)


# ---------------------------------------------------------------------------
# 6. Candle Range Sweep (owner's saved videos, 16 Dec 2026)
# ---------------------------------------------------------------------------

def candle_range_setup(candles: Sequence[Mapping[str, Any]], timeframe: str) -> dict[str, Any] | None:
    """Higher-timeframe candle sweep, lower-timeframe shift (``strategies/candle_range.py``).

    Needs candle timestamps to build the higher-timeframe candles, so it runs on the
    candles rather than the bare bars the other detectors use.
    """
    from strategies import candle_range

    try:
        sig = candle_range.detect(candles, timeframe)
    except (ValueError, ZeroDivisionError, IndexError, TypeError):
        return None
    if not sig:
        return None
    is_long = sig["side"] == "long"
    htf = {60: "1h", 240: "4h", 1440: "1d"}.get(int(sig["htf_minutes"]), f"{sig['htf_minutes']}m")
    setup = _setup(
        candle_range.NAME, sig["side"], sig["entry"], sig["stop"], [sig["target"]],
        f"The last {htf} candle swept the previous {htf} candle's {'low' if is_long else 'high'} and closed back "
        f"inside its range {sig['range_low']:.6g}-{sig['range_high']:.6g}; price then closed through the minor "
        f"swing {sig['shift_level']:.6g}. Stop beyond the sweep {sig['sweep_extreme']:.6g}, target the range "
        f"{'high' if is_long else 'low'}.",
        range_high=sig["range_high"], range_low=sig["range_low"], sweep_extreme=sig["sweep_extreme"],
        shift_level=sig["shift_level"], higher_timeframe=htf,
    )
    setup["atr"] = sig["atr"]
    return setup


# ---------------------------------------------------------------------------
# 7. Internal Bar Strength reversion (owner's saved videos, 20 Dec 2026)
# ---------------------------------------------------------------------------

IBS_NAME = "IBS Reversion"
IBS_THRESHOLD = 0.2
# Only the markets the backtest covered (SPY, QQQ, IWM, DIA daily 2000-2026, 30%
# held out): the US index ETFs and the CFD names for the same indices.
IBS_ASSETS = frozenset({"SPY", "QQQ", "IWM", "DIA", "US500", "SPX500", "SPX", "US30", "DJI",
                        "NAS100", "NDX", "US100", "RUSSELL2000", "RUT", "US2000"})


def ibs_reversion_setup(candles: Sequence[Mapping[str, Any]], asset: str) -> dict[str, Any] | None:
    """Daily close in the bottom fifth of its range on a US index: buy for the bounce.

    Video rule: IBS = (close - low) / (high - low); below 0.20 buy, exit on a later
    close above 0.5, no stop. SignalRank never sends a trade without a stop, so the
    tracked version is the one variant tested with exits: stop 2 ATR(14) below,
    target 1 ATR above (backtest: positive in all eight in-sample and hold-out
    segments, +0.02 to +0.08R above the same exits taken on non-IBS days).
    """
    if str(asset or "").upper() not in IBS_ASSETS:
        return None
    bars = _bars(candles)
    if len(bars) < 20:
        return None
    s = len(bars) - 2  # last closed daily bar
    _, h, l, c = bars[s]
    if h <= l:
        return None
    ibs = (c - l) / (h - l)
    if ibs >= IBS_THRESHOLD:
        return None
    atr = _atr(bars, s)
    if atr <= 0:
        return None
    setup = _setup(
        IBS_NAME, "long", c, c - 2 * atr, [c + atr],
        f"The daily candle closed at {ibs:.2f} of its range (below {IBS_THRESHOLD}), the weak close US index "
        f"markets have tended to recover from within days. Stop 2 ATR below, target 1 ATR above; hold at most "
        f"ten sessions.",
        internal_bar_strength=round(ibs, 4), max_hold_bars=10,
    )
    setup["atr"] = atr
    return setup


TREND_HOLD_NAME = "Monthly Trend Hold"
# Only the markets the test covered, and other names for the same ones.
TREND_HOLD_ASSETS = frozenset({"US500", "SPX500", "SPX", "SPY", "NAS100", "NDX", "US100", "QQQ", "US30", "DJI", "DIA",
                               "GER40", "DE40", "DAX", "JP225", "NI225",
                               "XAUUSD", "XAGUSD", "WTI", "USOIL"})


def monthly_trend_hold_setup(candles: Sequence[Mapping[str, Any]], asset: str) -> dict[str, Any] | None:
    """First daily close of a month above the 200-day average: buy and let the trend work."""
    if str(asset or "").upper() not in TREND_HOLD_ASSETS:
        return None
    from datetime import datetime, timezone

    from ml.alt_data import _candle_day

    bars = _bars(candles)
    # The engine fetches 200 daily candles and the last may be forming, so the average uses
    # 190 to 200 closes.
    if len(bars) != len(candles or []) or len(bars) < 191:
        return None
    s = len(bars) - 2  # last closed daily bar
    this_day, previous_day = _candle_day(candles[s]), _candle_day(candles[s - 1])
    if this_day is None or previous_day is None:
        return None
    month, before = (datetime.fromtimestamp(d * 86400, tz=timezone.utc).month for d in (this_day, previous_day))
    if month == before:
        return None
    closes = [b[3] for b in bars[max(0, s - 199):s + 1]]
    close, average = closes[-1], sum(closes) / len(closes)
    atr = _atr(bars, s)
    if atr <= 0 or close <= average:
        return None
    setup = _setup(
        TREND_HOLD_NAME, "long", close, close - 2 * atr, [close + 4 * atr],
        "The first daily close of the month is above the 200-day average, so the long-term trend is up. "
        "Stop 2 ATR below, target 4 ATR above; hold at most sixty sessions.",
        max_hold_bars=60,
    )
    setup["atr"] = atr
    return setup


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

DETECTORS = (zone_flip_retest, trendline_break_retest, channel_break, smc_order_block, icc_continuation)


def detect_setups(candles: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Setups on the last closed bar (the last candle may still be forming)."""
    bars = _bars(candles)
    if len(bars) < 60:
        return []
    s = len(bars) - 2
    atr = _atr(bars, s)
    if atr <= 0:
        return []
    out = []
    for detector in DETECTORS:
        try:
            found = detector(bars, s, atr)
        except (ValueError, ZeroDivisionError, IndexError):
            found = None
        if found:
            found["atr"] = atr
            out.append(found)
    return out


def _claim(key: str) -> bool:
    with _seen_lock:
        if key in _seen:
            return False
        _seen[key] = time.monotonic()
        while len(_seen) > 8192:
            _seen.pop(next(iter(_seen)))
    return True


def _record_shadow(candidate: dict[str, Any]) -> None:
    try:
        from engine.signal_deduplicator import get_ml_rejection_tracker
        from utils.async_runner import submit_background_coro

        features = {
            "rejection_type": "structure_setup_shadow",
            "strategy_name": candidate["strategy_name"],
            "strategy_group": GROUP,
            "rr_ratio": candidate.get("rr_ratio"),
            "source": "structure_setup_shadow",
            "desk_call": candidate.get("desk_call"),
            "desk_gate": candidate.get("desk_gate"),
        }
        coro = get_ml_rejection_tracker().persist_rejection(
            asset=candidate["asset"], timeframe=candidate["timeframe"], direction=candidate["direction"].lower(),
            entry_price=candidate["entry"], stop_loss=candidate["stop"], take_profit_levels=list(candidate["targets"]),
            ml_probability=None, rejection_reason="structure_setup_shadow", features=features,
            rejection_type="structure_setup_shadow",
        )
        submit_background_coro(coro, label="structure_setup_shadow")
    except Exception:
        logger.debug("[structure_setups] shadow record failed", exc_info=True)


ICC_NAME = "ICC Continuation"
ICC_DESK_NAME = "ICC + Desk Call"  # its own evidence segment: only setups the desk's call agreed with
ICC_TIMEFRAMES = {"5m"}  # the desk runs ICC on the 5-minute chart


def _icc_desk_gate(setup: dict[str, Any]) -> bool:
    """The owner's rule: the desk picks the side, ICC picks the moment.

    An ICC setup may be offered only when the desk's call for the market is the
    setup's direction (``long`` -> buys only, ``short`` -> sells only), the call is
    fresh, and it is not the desk's weekend window. Stand-down, missing or stale
    calls keep the setup in shadow. ``ICC_REQUIRE_DESK_CALL=0`` drops the call
    requirement (the setup is still filtered by its own measured record).
    """
    from strategies.icc_desk_calls import desk_call, weekend_block

    call = desk_call(setup["asset"])
    setup["desk_call"] = call.get("bias")
    setup["desk_code"] = call.get("code")
    if call.get("score") is not None:
        setup["desk_score"] = call.get("score")
    if weekend_block():
        setup["desk_gate"] = "weekend"
        return False
    if str(os.getenv("ICC_REQUIRE_DESK_CALL", "1")).strip().lower() in {"0", "false", "no", "off"}:
        setup["desk_gate"] = "call_not_required"
        return True
    agrees = call.get("bias") == setup["direction"].lower()
    setup["desk_gate"] = "agrees" if agrees else f"desk_{call.get('bias')}"
    if agrees:
        setup["strategy_name"] = ICC_DESK_NAME
        setup["reasoning"] = f"{setup['reasoning']} The desk's daily call for {call.get('code')} is " \
                             f"{'BUY ONLY' if setup['direction'] == 'LONG' else 'SELL ONLY'}."
    return agrees


def structure_setup_candidates(asset: str, timeframe: str, data: Mapping[str, Any]) -> list[dict[str, Any]]:
    current = mode()
    tf = str(timeframe or "").lower()
    if tf in {"24h", "d", "1day"}:
        tf = "1d"
    if current == "off" or (tf not in TIMEFRAMES and tf != "1d"):
        return []
    candles = (data or {}).get("candles") or []
    out = []
    if tf == "1d":  # daily bars carry only the two daily setups
        daily = (ibs_reversion_setup(candles, asset), monthly_trend_hold_setup(candles, asset))
        found = [setup for setup in daily if setup]
    else:
        found = detect_setups(candles)
        crt = candle_range_setup(candles, tf)
        if crt:
            found.append(crt)
    for setup in found:
        setup.update(asset=str(asset).upper(), symbol=str(asset).upper(), timeframe=tf, strength=0.6)
        if setup["strategy_name"] == ICC_NAME:
            if tf not in ICC_TIMEFRAMES:
                continue
            allowed = _icc_desk_gate(setup)
            if not allowed:
                key = f"{asset}|{tf}|{ICC_NAME}|{setup['direction']}|{len(candles)}|{setup['entry']:.10g}"
                if _claim(key) and current != "live":
                    _record_shadow(setup)  # measured either way: the desk-filtered vs every-signal record
                continue
        key = f"{asset}|{tf}|{setup['strategy_name']}|{setup['direction']}|{len(candles)}|{setup['entry']:.10g}"
        if not _claim(key):
            continue
        if current == "live":
            out.append(setup)
            continue
        _record_shadow(setup)
        # auto: the owner's rule (8 Nov 2026) "live only once the record is good",
        # per setup: the engine's segment-evidence filter refuses a setup whose
        # measured TP1 rate does not beat its break-even. Without that filter,
        # stay shadow-only.
        if current == "auto" and _evidence_filter_on():
            out.append(dict(setup))
    return out


__all__ = ["GROUP", "detect_setups", "structure_setup_candidates", "zone_flip_retest", "trendline_break_retest",
           "channel_break", "smc_order_block", "icc_continuation", "candle_range_setup", "ibs_reversion_setup", "mode"]
