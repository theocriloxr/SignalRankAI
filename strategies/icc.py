"""ICC: Indication, Correction, Continuation (owner request, 14 Dec 2026).

The rules are the owner's ICC Signal Desk (``scripts/icc.py`` and the
``ICC_Concept_Strategy.pine`` TradingView script), ported unchanged so a signal
here matches a signal there on the same candles:

1. **Indication**: a candle closes through the latest confirmed swing high
   (bullish) or swing low (bearish). Swings are ``swing``-bar pivots (10).
   The setup is invalidated by a close back through the opposite swing, or
   after ``max_bars`` (150) candles.
2. **Correction**: after the indication leg's extreme, price pulls back to
   within ``retest_tol`` ATR (0.5) of the broken level. No trade yet.
3. **Continuation**: a candle closes through the latest ``minor``-bar (3)
   swing formed inside the pullback. That close is the entry; the stop sits
   ``sl_buf`` ATR (0.2) beyond the correction's extreme.

The desk's own target is ``rr`` x risk (2R). Here targets come from the
chart as in the rest of the structure family: the indication leg's extreme,
then the 2R measured move, then the swings beyond, at least 1R from entry.

Evidence before this went in (owner's desk, nightly scan of 13 Dec 2026,
5m candles, 2R target): 26,530 backtested trades over 552 markets, average
-0.17R on stocks, -0.06R on forex, +0.02R on futures. Raw ICC has no edge
on its own, so it runs through the structure family's shadow-first path:
every setup is tracked, and a setup reaches users only once its own measured
record beats break-even (engine segment-evidence filter).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence


@dataclass(frozen=True)
class ICCParams:
    swing: int = 10
    minor: int = 3
    retest_tol: float = 0.5
    max_bars: int = 150
    sl_buf: float = 0.2
    rr: float = 2.0


DEFAULT_PARAMS = ICCParams()


def atr_series(bars: Sequence[tuple[float, float, float, float]], n: int = 14) -> list[float | None]:
    """Wilder ATR (Pine's ``ta.atr``), ``None`` until ``n`` true ranges exist."""
    out: list[float | None] = [None] * len(bars)
    prev_c: float | None = None
    rma: float | None = None
    trs: list[float] = []
    for i, (_o, h, l, c) in enumerate(bars):
        tr = h - l if prev_c is None else max(h - l, abs(h - prev_c), abs(l - prev_c))
        if rma is None:
            trs.append(tr)
            if len(trs) == n:
                rma = sum(trs) / n
        else:
            rma = (rma * (n - 1) + tr) / n
        out[i], prev_c = rma, c
    return out


def _is_ph(H: list[float], j: int, k: int) -> bool:
    return j - k >= 0 and j + k < len(H) and H[j] > max(H[j - k:j]) and H[j] >= max(H[j + 1:j + k + 1])


def _is_pl(L: list[float], j: int, k: int) -> bool:
    return j - k >= 0 and j + k < len(L) and L[j] < min(L[j - k:j]) and L[j] <= min(L[j + 1:j + k + 1])


def _fresh(**kw: Any) -> dict[str, Any]:
    state = {"state": 0, "level": None, "ind_bar": None, "inval": None, "leg": None, "leg_bar": None,
             "corr": None, "trig": None, "trig_bar": None}
    state.update(kw)
    return state


def run_icc(bars: Sequence[tuple[float, float, float, float]], p: ICCParams = DEFAULT_PARAMS) -> list[dict[str, Any]]:
    """Walk closed candles ``(open, high, low, close)`` once and return every continuation signal.

    Each signal has ``bar`` (index of the closing candle), ``side``, ``price`` (that close),
    ``stop``, ``target`` (``rr`` x risk), the broken ``level``, the correction extreme
    ``corr``, the ``trigger`` swing, the indication bar and the leg extreme.
    """
    H = [b[1] for b in bars]
    L = [b[2] for b in bars]
    C = [b[3] for b in bars]
    atr = atr_series(bars)
    swing_hi = swing_hi_bar = swing_lo = swing_lo_bar = None
    bear, bull = _fresh(), _fresh()
    signals: list[dict[str, Any]] = []
    for i in range(len(bars)):
        a = atr[i] or 0.0
        j = i - p.swing
        if j >= p.swing:
            if _is_ph(H, j, p.swing):
                swing_hi, swing_hi_bar = H[j], j
            if _is_pl(L, j, p.swing):
                swing_lo, swing_lo_bar = L[j], j
        jm = i - p.minor
        mph = H[jm] if jm >= p.minor and _is_ph(H, jm, p.minor) else None
        mpl = L[jm] if jm >= p.minor and _is_pl(L, jm, p.minor) else None
        lo_i = max(0, i - 2 * p.swing + 1)
        hi_back, lo_back = max(H[lo_i:i + 1]), min(L[lo_i:i + 1])

        if bear["state"] > 0:
            if C[i] > bear["inval"] or i - bear["ind_bar"] > p.max_bars:
                bear["state"] = 0
            elif bear["state"] == 2 and bear["trig"] is not None and C[i] < bear["trig"]:
                sl = bear["corr"] + p.sl_buf * a
                risk = sl - C[i]
                if risk > 0:
                    signals.append({"bar": i, "side": "short", "price": C[i], "stop": sl,
                                    "target": C[i] - p.rr * risk, "level": bear["level"], "corr": bear["corr"],
                                    "trigger": bear["trig"], "ind_bar": bear["ind_bar"], "leg": bear["leg"],
                                    "atr": a})
                bear["state"] = 0
            else:
                if L[i] < bear["leg"]:
                    bear.update(leg=L[i], leg_bar=i, corr=None, trig=None, state=1)
                else:
                    bear["corr"] = H[i] if bear["corr"] is None else max(bear["corr"], H[i])
                if mpl is not None and jm > bear["leg_bar"]:
                    bear["trig"], bear["trig_bar"] = mpl, jm
                if bear["state"] == 1 and bear["corr"] is not None and bear["corr"] >= bear["level"] - p.retest_tol * a:
                    bear["state"] = 2
        if bull["state"] > 0:
            if C[i] < bull["inval"] or i - bull["ind_bar"] > p.max_bars:
                bull["state"] = 0
            elif bull["state"] == 2 and bull["trig"] is not None and C[i] > bull["trig"]:
                sl = bull["corr"] - p.sl_buf * a
                risk = C[i] - sl
                if risk > 0:
                    signals.append({"bar": i, "side": "long", "price": C[i], "stop": sl,
                                    "target": C[i] + p.rr * risk, "level": bull["level"], "corr": bull["corr"],
                                    "trigger": bull["trig"], "ind_bar": bull["ind_bar"], "leg": bull["leg"],
                                    "atr": a})
                bull["state"] = 0
            else:
                if H[i] > bull["leg"]:
                    bull.update(leg=H[i], leg_bar=i, corr=None, trig=None, state=1)
                else:
                    bull["corr"] = L[i] if bull["corr"] is None else min(bull["corr"], L[i])
                if mph is not None and jm > bull["leg_bar"]:
                    bull["trig"], bull["trig_bar"] = mph, jm
                if bull["state"] == 1 and bull["corr"] is not None and bull["corr"] <= bull["level"] + p.retest_tol * a:
                    bull["state"] = 2

        if swing_lo is not None and C[i] < swing_lo:
            bear = _fresh(state=1, level=swing_lo, ind_bar=i, inval=swing_hi if swing_hi is not None else hi_back,
                          leg=L[i], leg_bar=i)
            swing_lo = None
        if swing_hi is not None and C[i] > swing_hi:
            bull = _fresh(state=1, level=swing_hi, ind_bar=i, inval=swing_lo if swing_lo is not None else lo_back,
                          leg=H[i], leg_bar=i)
            swing_hi = None
    return signals


__all__ = ["ICCParams", "DEFAULT_PARAMS", "atr_series", "run_icc"]
