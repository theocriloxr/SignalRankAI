"""Analyse a trade a user plans to take, track how it ends, and learn from it (10 Nov 2026).

Owner request: "add a feature where users can input the details of a trade they
want to take (asset, entry, TP and SL with every other detail); the bot analyses
it and tells them its possibility, and it also learns from those signals."

Analysis (``analyse``), all from market data the platform already reads:

* plan geometry: stop and targets on the right side, reward/risk per target and
  the break-even win rate ``1 / (1 + RR)``; the order type and pip/risk
  breakdown from ``engine/order_plan``;
* market context from recent candles: stop size in ATR (noise stops and very
  wide stops), distance of the entry from the current price, trend alignment
  (EMA 20/50), RSI 14 and recent momentum;
* **historical hit rate**: on this instrument and timeframe, from every recent
  bar, did price move the target distance before the stop distance? This is a
  model-free, explainable "how often has a move like this worked lately" with a
  Wilson 95 % lower bound; same-bar touches of both count as a loss;
* the engine's own recent record on the instrument, and how other users' ideas
  on it have ended (the learning loop below).

The probability shown is the historical TP1 hit rate (shrunk toward 50 % when
few samples exist); the verdict compares its lower bound with the break-even
rate the plan needs. Nothing here is advice or a guarantee; it says so.

Learning: each idea is stored in ``user_trade_ideas`` (0063). ``track_once``
waits for the entry to be touched, then labels the idea bar by bar with the same
rules as the shadow tracker (TP1 then stop to entry). The idea's owner is told
how it ended on every channel they have connected: notification centre, Telegram, a
verified email and any registered app/browser device (a "transactional" event; the user
can opt out with preferences.transactional_email / transactional_push).
Resolved ideas feed the "ideas on this instrument" evidence shown to everyone
and join ML training as low-weight, fit-only rows (``ml/train_model``).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from uuid import uuid4

from sqlalchemy import text

logger = logging.getLogger(__name__)

TIMEFRAMES = ("5m", "15m", "30m", "1h", "4h", "1d")
_WIN = ("tp1", "tp2", "tp3")


class IdeaError(ValueError):
    """The submitted idea cannot be analysed; the message is shown to the user."""


@dataclass
class Idea:
    asset: str
    direction: str
    entry: float
    stop_loss: float
    take_profit: list[float]
    timeframe: str = "1h"
    notes: str = ""


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)) or default)
    except ValueError:
        return default


def _num(value: Any) -> Optional[float]:
    try:
        number = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def normalise(raw: dict[str, Any]) -> Idea:
    """Validate a submitted idea (web form, API or parsed Telegram text)."""
    from services.asset_registry import normalize_symbol

    asset = normalize_symbol(str(raw.get("asset") or "").strip().upper().replace(" ", ""))
    if not asset:
        raise IdeaError("Add the instrument, e.g. EURUSD, XAUUSD or BTCUSDT.")
    direction = str(raw.get("direction") or "").strip().lower()
    direction = {"buy": "long", "long": "long", "sell": "short", "short": "short"}.get(direction, "")
    if not direction:
        raise IdeaError("Say whether it is a buy or a sell.")
    entry, stop = _num(raw.get("entry")), _num(raw.get("stop_loss") if raw.get("stop_loss") is not None else raw.get("sl"))
    if entry is None or stop is None:
        raise IdeaError("Add an entry price and a stop loss.")
    raw_tp = raw.get("take_profit") if raw.get("take_profit") is not None else raw.get("tp")
    if isinstance(raw_tp, str):
        raw_tp = [p for p in raw_tp.replace(",", " ").split() if p]
    targets = [t for t in (_num(t) for t in (raw_tp if isinstance(raw_tp, (list, tuple)) else [raw_tp])) if t][:3]
    if not targets:
        raise IdeaError("Add at least one take-profit price.")
    long_side = direction == "long"
    if (stop >= entry) if long_side else (stop <= entry):
        raise IdeaError(f"For a {'buy' if long_side else 'sell'}, the stop loss must be "
                        f"{'below' if long_side else 'above'} the entry.")
    bad = [t for t in targets if ((t <= entry) if long_side else (t >= entry))]
    if bad:
        raise IdeaError(f"For a {'buy' if long_side else 'sell'}, every take profit must be "
                        f"{'above' if long_side else 'below'} the entry.")
    targets = sorted(targets, reverse=not long_side)
    timeframe = str(raw.get("timeframe") or "1h").strip().lower()
    if timeframe not in TIMEFRAMES:
        raise IdeaError(f"Timeframe must be one of {', '.join(TIMEFRAMES)}.")
    return Idea(asset=asset, direction=direction, entry=entry, stop_loss=stop, take_profit=targets,
                timeframe=timeframe, notes=str(raw.get("notes") or "")[:500])


def parse_command_text(args: list[str]) -> dict[str, Any]:
    """``/check_trade EURUSD buy 1.0850 sl 1.0820 tp 1.0900 1.0950 tf 1h`` (any order after the side).

    Also accepts ``entry 1.0850``, ``@1.0850``, ``stop``/``sl``, ``tp``/``target``.
    """
    if len(args) < 2:
        raise IdeaError("Usage: /check_trade EURUSD buy 1.0850 sl 1.0820 tp 1.0900 1.0950 tf 1h")
    out: dict[str, Any] = {"asset": args[0], "direction": args[1], "take_profit": []}
    key = "entry"
    for token in args[2:]:
        word = token.strip().lower().lstrip("@")
        if word in {"entry", "at", "e"}:
            key = "entry"
        elif word in {"sl", "stop", "stoploss", "stop_loss"}:
            key = "stop_loss"
        elif word in {"tp", "tps", "target", "targets", "takeprofit", "take_profit"}:
            key = "take_profit"
        elif word in {"tf", "timeframe"}:
            key = "timeframe"
        elif key == "timeframe":
            out["timeframe"] = word
            key = "take_profit"
        elif key == "take_profit":
            out["take_profit"].append(word)
        else:
            out[key] = word
            if key == "entry":
                key = "stop_loss" if "stop_loss" not in out else "take_profit"
            elif key == "stop_loss":
                key = "take_profit"
    return out


# --------------------------------------------------------------------------- market maths

def _ohlc(candles: list[Any]) -> tuple[list[float], list[float], list[float]]:
    from core.atr_levels import ohlc

    return ohlc(candles)


def _ema(values: list[float], period: int) -> Optional[float]:
    if len(values) < period:
        return None
    k = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
    return ema


def _rsi(closes: list[float], period: int = 14) -> Optional[float]:
    if len(closes) < period + 1:
        return None
    gains = losses = 0.0
    for i in range(len(closes) - period, len(closes)):
        change = closes[i] - closes[i - 1]
        gains += max(change, 0.0)
        losses += max(-change, 0.0)
    if losses == 0:
        return 100.0
    rs = gains / losses
    return 100.0 - 100.0 / (1.0 + rs)


def wilson_lower(wins: int, n: int, z: float = 1.96) -> Optional[float]:
    if n <= 0:
        return None
    p = wins / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (centre - margin) / denom)


def wilson_upper(wins: int, n: int, z: float = 1.96) -> Optional[float]:
    if n <= 0:
        return None
    p = wins / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return min(1.0, (centre + margin) / denom)


def historical_hit_rate(highs: list[float], lows: list[float], closes: list[float], *, direction: str,
                        target_pct: float, stop_pct: float, horizon: int, start_lo: int = 0,
                        start_hi: Optional[int] = None) -> dict[str, Any]:
    """From every past bar in [start_lo, start_hi): target move before stop move within ``horizon`` bars?

    Consecutive start bars share most of their price path, so their outcomes are not independent
    (8 Dec 2026). The confidence range uses an effective sample size: decided outcomes divided by the
    average bars to resolution (how many neighbouring starts share one move), so 400 overlapping
    windows that resolve in ~12 bars count as ~33 independent observations, not 400.
    """
    long_side = direction == "long"
    wins = losses = open_ = 0
    held = 0
    last_start = len(closes) - 2 if start_hi is None else min(len(closes) - 2, start_hi)
    for start in range(max(0, start_lo), max(0, last_start)):
        base = closes[start]
        if base <= 0:
            continue
        tp = base * (1 + target_pct) if long_side else base * (1 - target_pct)
        sl = base * (1 - stop_pct) if long_side else base * (1 + stop_pct)
        result = None
        for j in range(start + 1, min(len(closes), start + 1 + horizon)):
            hit_tp = highs[j] >= tp if long_side else lows[j] <= tp
            hit_sl = lows[j] <= sl if long_side else highs[j] >= sl
            if hit_sl:  # same-bar touches count as a loss (order inside the bar is unknown)
                result = "sl"
                break
            if hit_tp:
                result = "tp"
                break
        if result == "tp":
            wins += 1
            held += j - start
        elif result == "sl":
            losses += 1
            held += j - start
        else:
            open_ += 1
    decided = wins + losses
    mean_hold = (held / decided) if decided else 0.0
    n_eff = max(1, int(round(decided / max(1.0, mean_hold)))) if decided else 0
    wins_eff = int(round(wins / decided * n_eff)) if decided else 0
    return {"wins": wins, "losses": losses, "undecided": open_, "samples": decided,
            "effective_samples": n_eff, "mean_bars_to_resolution": round(mean_hold, 2),
            "rate": (wins / decided) if decided else None,
            "lower_95": wilson_lower(wins_eff, n_eff), "upper_95": wilson_upper(wins_eff, n_eff)}


# Typical round-trip trading cost (spread + commission/fees) as a % of price, by asset class
# (8 Dec 2026). An assumption, shown to the user; it turns into R through the stop distance.
ROUND_TRIP_COST_PCT = {"forex": 0.012, "fx": 0.012, "commodity": 0.04, "index": 0.03, "stock": 0.08, "crypto": 0.12}


def round_trip_cost_r(asset: str, entry: float, stop_distance: float) -> float:
    try:
        from services.asset_registry import classify_asset

        cls = str(classify_asset(asset) or "").lower()
    except Exception:
        cls = ""
    pct = ROUND_TRIP_COST_PCT.get(cls, ROUND_TRIP_COST_PCT["stock"])
    return (entry * pct / 100.0) / stop_distance if stop_distance > 0 else 0.0


def _expectancy(hit: dict[str, Any], reward_r: float, cost_r: float = 0.0) -> Optional[float]:
    """Expected R per trade from the cautious (95 % lower bound) hit rate; a loss costs 1R; costs in R."""
    lower = hit.get("lower_95")
    if lower is None or not hit.get("samples"):
        return None
    return lower * reward_r - (1.0 - lower) - cost_r


def suggest_adjustments(idea: Idea, highs: list[float], lows: list[float], closes: list[float], *,
                        atr_value: float, price: float, horizon: int, trend: int) -> dict[str, Any]:
    """Advice that changes the trade (owner request, 11 Nov 2026), not just a verdict.

    Every stop distance from 0.75 to 2 ATR (and the user's own) is tried against first targets from
    0.75R to 3R; each pair is scored by its expected R at the cautious 95 % lower bound of "target
    before stop", after typical trading costs. 8 Dec 2026, no in-sample optimism: the best pair (and
    the best pair on the other side) is chosen on the older 70 % of the history only, with a gap of
    one horizon so no window overlaps, and is suggested only when it still beats the user's plan on
    the newer 30 % it never saw. The figures shown are those out-of-sample figures. Entry and
    direction are the user's; a far entry or a counter-trend side is advice, not a change.
    """
    long_side = idea.direction == "long"
    risk = abs(idea.entry - idea.stop_loss)
    user_r = abs(idea.take_profit[0] - idea.entry) / risk if risk else 0.0
    min_samples = max(20, _env_int("IDEA_SUGGEST_MIN_SAMPLES", 40))
    min_test = max(10, _env_int("IDEA_SUGGEST_MIN_TEST_SAMPLES", 15))
    n_starts = max(0, len(closes) - 2)
    split = int(n_starts * 0.7)
    train = (0, max(0, split - horizon))
    test = (split, n_starts)
    grid_r = (0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0)

    def evaluate(stop_dist: float, reward_r: float, direction: str, window: tuple[int, int],
                 minimum: int) -> tuple[Optional[float], dict[str, Any]]:
        hit = historical_hit_rate(highs, lows, closes, direction=direction,
                                  target_pct=stop_dist * reward_r / idea.entry, stop_pct=stop_dist / idea.entry,
                                  horizon=horizon, start_lo=window[0], start_hi=window[1])
        if (hit.get("samples") or 0) < minimum:
            return None, hit
        return _expectancy(hit, reward_r, round_trip_cost_r(idea.asset, idea.entry, stop_dist)), hit

    stops = sorted({risk, *((atr_value * m) for m in (0.75, 1.0, 1.25, 1.5, 2.0) if atr_value)})

    def best_on_train(direction: str) -> dict[str, Any]:
        best: dict[str, Any] = {"exp": None}
        for stop_dist in stops:
            if stop_dist <= 0:
                continue
            for reward_r in grid_r:
                exp, hit = evaluate(stop_dist, reward_r, direction, train, min_samples)
                if exp is not None and (best["exp"] is None or exp > best["exp"]):
                    best = {"exp": exp, "stop": stop_dist, "r": reward_r, "hit": hit}
        return best

    user_test_exp, user_test_hit = evaluate(risk, user_r, idea.direction, test, min_test)
    best = best_on_train(idea.direction)
    best_test_exp, best_test_hit = (evaluate(best["stop"], best["r"], idea.direction, test, min_test)
                                    if best["exp"] is not None else (None, {}))
    digits = 6 if idea.entry < 10 else 5 if idea.entry < 1000 else 2

    # Direction check (owner, 11 Nov 2026): the same search on the other side, also confirmed out of sample.
    other = "short" if long_side else "long"
    flip = best_on_train(other)
    if flip["exp"] is not None:
        flip_test_exp, flip_test_hit = evaluate(flip["stop"], flip["r"], other, test, min_test)
        same_test = best_test_exp if best_test_exp is not None else (user_test_exp if user_test_exp is not None else -1.0)
        with_trend_other = (trend == 1 and other == "long") or (trend == -1 and other == "short")
        if (flip_test_exp is not None and flip_test_exp > 0 and flip_test_exp >= same_test + 0.10
                and trend != (1 if long_side else -1)):
            sign = 1 if other == "long" else -1
            step = flip["stop"] * flip["r"]
            return {
                "changed": True,
                "direction_change": True,
                "direction": other,
                "validated_out_of_sample": True,
                "advice": [
                    f"Consider the other direction: a {'BUY' if other == 'long' else 'SELL'} here has the better record. "
                    f"On the most recent history (not used to choose it): TP1 first "
                    f"{(flip_test_hit.get('rate') or 0) * 100:.0f}% of {flip_test_hit.get('samples')} times, expected "
                    f"{flip_test_exp:+.2f}R per trade after costs (cautious) vs "
                    f"{'n/a' if same_test < -0.99 else format(same_test, '+.2f') + 'R'} for the "
                    f"{'BUY' if long_side else 'SELL'}" + (", and it is with the trend." if with_trend_other else "."),
                ],
                "entry": idea.entry,
                "stop_loss": round(idea.entry - sign * flip["stop"], digits),
                "take_profit": [round(idea.entry + sign * step * k, digits) for k in (1.0, 1.6, 2.5)],
                "risk_reward_tp1": round(flip["r"], 2),
                "probability_tp1": None if flip_test_hit.get("rate") is None else round(flip_test_hit["rate"], 4),
                "probability_range": [flip_test_hit.get("lower_95"), flip_test_hit.get("upper_95")],
                "expected_r_suggested": round(flip_test_exp, 3),
                "expected_r_now": None if user_test_exp is None else round(user_test_exp, 3),
                "test_samples": flip_test_hit.get("samples"),
            }

    advice: list[str] = []
    different = best["exp"] is not None and (abs(best["stop"] - risk) > 1e-12 or abs(best["r"] - user_r) > 1e-9)
    changed = (different and best_test_exp is not None
               and (user_test_exp is None or best_test_exp >= user_test_exp + 0.05))
    entry_atr = abs(idea.entry - price) / atr_value if atr_value else None
    if entry_atr is not None and entry_atr > 3:
        advice.append(f"Your entry is {entry_atr:.1f} ATR from the price: use a limit order, or enter nearer "
                      f"{price:,.6g} if the setup is still valid there.")
    if (trend == -1 and long_side) or (trend == 1 and not long_side):
        advice.append("You are trading against the trend: wait for a break of structure in your direction, "
                      "or take a smaller size.")
    if different and best_test_exp is not None and not changed:
        advice.append("A different stop/target looked better on older history but did not hold up on the most "
                      "recent history, so your levels are kept (no curve-fitting).")
    if best["exp"] is not None and best["exp"] <= 0 and (best_test_exp is None or best_test_exp <= 0):
        advice.append("No stop/target combination had a positive expectancy after costs: "
                      "consider skipping this trade or waiting for a better price.")
    if not changed:
        if user_test_exp is not None and user_test_exp > 0:
            advice.append("Your stop and target hold up on the most recent history; no change suggested.")
        return {"changed": False, "advice": advice,
                "expected_r_now": None if user_test_exp is None else round(user_test_exp, 3)}

    stop = idea.entry - best["stop"] if long_side else idea.entry + best["stop"]
    step = best["stop"] * best["r"]
    sign = 1 if long_side else -1
    targets = [idea.entry + sign * step]
    # Later targets keep the user's ladder spacing (relative to TP1), or 1.6x / 2.5x TP1.
    ratios = [abs(t - idea.entry) / abs(idea.take_profit[0] - idea.entry) for t in idea.take_profit[1:]
              if abs(idea.take_profit[0] - idea.entry) > 0] or [1.6, 2.5]
    targets += [idea.entry + sign * step * max(1.05, r) for r in ratios[:2]]
    why = []
    if abs(best["stop"] - risk) > 1e-12:
        why.append(f"stop {best['stop'] / atr_value:.2f} ATR away instead of {risk / atr_value:.2f}" if atr_value
                   else "a different stop distance")
    if abs(best["r"] - user_r) > 1e-9:
        why.append(f"TP1 at {best['r']:.2f}R instead of {user_r:.2f}R")
    advice.insert(0, "Suggested change: " + " and ".join(why) + ". On the most recent history (not used to "
                  f"choose it): TP1 first {(best_test_hit.get('rate') or 0) * 100:.0f}% of "
                  f"{best_test_hit.get('samples')} times, expected {best_test_exp:+.2f}R per trade after costs "
                  f"(cautious) vs {'n/a' if user_test_exp is None else f'{user_test_exp:+.2f}R'} for your levels.")
    return {
        "changed": True,
        "validated_out_of_sample": True,
        "advice": advice,
        "entry": idea.entry,
        "stop_loss": round(stop, digits),
        "take_profit": [round(t, digits) for t in targets],
        "risk_reward_tp1": round(best["r"], 2),
        "probability_tp1": None if best_test_hit.get("rate") is None else round(best_test_hit["rate"], 4),
        "probability_range": [best_test_hit.get("lower_95"), best_test_hit.get("upper_95")],
        "expected_r_suggested": round(best_test_exp, 3),
        "expected_r_now": None if user_test_exp is None else round(user_test_exp, 3),
        "test_samples": best_test_hit.get("samples"),
    }


def _verdict(prob_lower: Optional[float], breakeven: float, warnings: list[str]) -> str:
    if prob_lower is None:
        return "unrated"
    edge = prob_lower - breakeven
    serious = sum(1 for w in warnings if w.startswith("!"))
    if edge >= 0.05 and serious == 0:
        return "favourable"
    if edge >= -0.05 and serious <= 1:
        return "marginal"
    return "unfavourable"


async def _lesson_warnings(idea: Idea, *, snapshot: Optional[dict[str, Any]] = None) -> list[str]:
    """Lessons from every resolved trade that this idea runs into (ml/trade_review.py, 24 Nov 2026)."""
    try:
        from ml.trade_review import LESSON_Q, _LABELS, _ADVICE, asset_class, factors, load_snapshot

        snap = snapshot if snapshot is not None else (await load_snapshot() or {})
        present = factors({"asset": idea.asset, "direction": idea.direction, "timeframe": idea.timeframe,
                           "entry": idea.entry, "stop_loss": idea.stop_loss, "take_profit": idea.take_profit[0],
                           "created_at": datetime.now(timezone.utc)})
        cls = asset_class(idea.asset)
        out = []
        for t in snap.get("lessons") or []:
            if t.get("asset_class") != cls or float(t.get("edge_r", 0)) >= 0 or float(t.get("q", 1)) > LESSON_Q:
                continue
            if present.get(t.get("factor")) != t.get("value"):
                continue
            label = _LABELS.get(t["factor"], t["factor"])
            text = (f"Lesson: {cls} trades with {label} {str(t['value']).replace('_', ' ')} averaged "
                    f"{float(t['mean_r']):+.2f}R over {t['trades']} trades")
            advice = _ADVICE.get((t["factor"], t["value"]))
            out.append(text + (f"; {advice}." if advice else "."))
        return out[:3]
    except Exception:
        return []


_TF_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "1h": 3_600_000,
          "4h": 14_400_000, "1d": 86_400_000}


async def _replay(idea: Idea, candles: list[Any], horizon: int) -> dict[str, Any]:
    """Seeded time-of-day replays of this plan (engine.trade_replay). Advisory: never changes the verdict."""
    from engine.trade_replay import ReplayRefused, normalise_bars, replay_trade

    bar_ms = _TF_MS.get(str(idea.timeframe or "").lower())
    bars = normalise_bars(candles)
    if not bar_ms or len(bars) < 2:
        return {"available": False, "reason": "no timestamped bars for this timeframe"}
    try:
        result = await asyncio.to_thread(
            replay_trade, bars, bar_ms=bar_ms, direction=idea.direction, entry=idea.entry,
            stop=idea.stop_loss, target=idea.take_profit[0], start_ms=bars[-1].t,  # the last bar may still be forming
            horizon_bars=horizon, replays=_env_int("IDEA_REPLAYS", 5000), min_pool=150,
        )
    except ReplayRefused as exc:
        return {"available": False, "reason": str(exc)}
    except Exception as exc:  # advice must never break the analysis
        logger.info("[trade_ideas] replay unavailable asset=%s error=%s", idea.asset, type(exc).__name__)
        return {"available": False, "reason": "replay unavailable"}
    return {"available": True, **result}


async def analyse(idea: Idea, *, candles: Optional[list[Any]] = None, session: Any = None) -> dict[str, Any]:
    """Everything the user is shown. ``candles`` may be injected (tests)."""
    from engine.order_plan import build_order_plan
    from services.asset_registry import classify_asset

    if candles is None:
        from data.fetcher import async_get_candles

        try:
            candles = await asyncio.wait_for(async_get_candles(idea.asset, idea.timeframe), timeout=20.0)
        except Exception:
            candles = []
    highs, lows, closes = _ohlc(list(candles or []))
    if len(closes) < 60:
        raise IdeaError(f"Not enough recent {idea.timeframe} price data for {idea.asset} to analyse it. "
                        "Check the symbol, or try another timeframe.")
    from core.atr_levels import atr

    price = closes[-1]
    atr_value = atr(highs, lows, closes) or 0.0
    risk = abs(idea.entry - idea.stop_loss)
    long_side = idea.direction == "long"
    rr = [abs(t - idea.entry) / risk for t in idea.take_profit]
    breakeven = 1.0 / (1.0 + rr[0])
    warnings: list[str] = []
    notes: list[str] = []

    stop_atr = risk / atr_value if atr_value else None
    if stop_atr is not None:
        if stop_atr < 0.5:
            warnings.append(f"! Stop is only {stop_atr:.2f} ATR away: normal {idea.timeframe} noise can hit it.")
        elif stop_atr > 4:
            warnings.append(f"Stop is {stop_atr:.1f} ATR away: very wide for {idea.timeframe}; size down.")
        else:
            notes.append(f"Stop is {stop_atr:.2f} ATR away.")
    entry_atr = abs(idea.entry - price) / atr_value if atr_value else None
    if entry_atr is not None and entry_atr > 3:
        warnings.append(f"Entry is {entry_atr:.1f} ATR from the current price: it may not fill soon.")
    if rr[0] < 1:
        warnings.append(f"! TP1 pays {rr[0]:.2f}R: you need to win more than {breakeven:.0%} of the time.")
    if (long_side and price <= idea.stop_loss) or (not long_side and price >= idea.stop_loss):
        warnings.append("! Price is already beyond your stop loss.")

    ema20, ema50 = _ema(closes, 20), _ema(closes, 50)
    trend = 0
    if ema20 and ema50:
        trend = 1 if (price > ema20 > ema50) else -1 if (price < ema20 < ema50) else 0
    aligned = (trend == 1 and long_side) or (trend == -1 and not long_side)
    against = (trend == -1 and long_side) or (trend == 1 and not long_side)
    if aligned:
        notes.append(f"With the {idea.timeframe} trend (price and EMA20 above/below EMA50).")
    elif against:
        warnings.append(f"! Against the {idea.timeframe} trend (EMA20/EMA50).")
    else:
        notes.append(f"No clear {idea.timeframe} trend.")
    rsi = _rsi(closes)
    if rsi is not None:
        if long_side and rsi >= 75:
            warnings.append(f"RSI {rsi:.0f}: stretched for a buy.")
        elif not long_side and rsi <= 25:
            warnings.append(f"RSI {rsi:.0f}: stretched for a sell.")
    momentum = (closes[-1] / closes[-11] - 1.0) if len(closes) > 11 and closes[-11] > 0 else 0.0

    horizon = max(10, _env_int("IDEA_HIT_RATE_HORIZON_BARS", 48))
    stop_pct = risk / idea.entry
    hit = [historical_hit_rate(highs, lows, closes, direction=idea.direction,
                               target_pct=abs(t - idea.entry) / idea.entry, stop_pct=stop_pct, horizon=horizon)
           for t in idea.take_profit]
    tp1 = hit[0]
    probability = None
    if tp1["rate"] is not None:
        n = tp1["samples"]
        prior_n = 20.0  # shrink toward 50 % when the sample is small
        probability = (tp1["wins"] + 0.5 * prior_n) / (n + prior_n)
    replay = await _replay(idea, list(candles or []), horizon)
    cost_r = round_trip_cost_r(idea.asset, idea.entry, risk)
    if cost_r >= 0.1:
        warnings.append(f"Typical costs (spread + fees) take {cost_r:.2f}R of this trade: widen the stop or skip it.")
    breakeven_after_costs = (1.0 + cost_r) / (1.0 + rr[0]) if rr[0] > 0 else 1.0
    warnings.extend(await _lesson_warnings(idea))  # advisory: never changes the verdict
    verdict = _verdict(tp1["lower_95"], breakeven_after_costs, warnings)

    evidence: dict[str, Any] = {}
    calibration: dict[str, Any] = {}
    if session is not None:
        try:
            evidence = await _evidence(session, idea.asset)
        except Exception as exc:
            logger.info("[trade_ideas] evidence unavailable asset=%s error=%s", idea.asset, type(exc).__name__)
        try:
            calibration = await calibration_report(session, probability)
        except Exception as exc:
            logger.info("[trade_ideas] calibration unavailable error=%s", type(exc).__name__)

    try:
        suggestion = await asyncio.to_thread(suggest_adjustments, idea, highs, lows, closes, atr_value=atr_value,
                                             price=price, horizon=horizon, trend=trend)
    except Exception as exc:  # advice must never break the analysis
        logger.info("[trade_ideas] suggestion unavailable asset=%s error=%s", idea.asset, type(exc).__name__)
        suggestion = {"changed": False, "advice": []}

    plan = build_order_plan({"asset": idea.asset, "direction": idea.direction, "entry": idea.entry,
                             "stop_loss": idea.stop_loss, "take_profit": idea.take_profit, "current_price": price})
    atr_rel = (atr_value / price) if price else 0.0
    features = {
        "atr_rel": round(atr_rel, 6), "rsi": None if rsi is None else round(rsi, 2), "trend": trend,
        "price_velocity_10": round(momentum, 6), "stop_atr": None if stop_atr is None else round(stop_atr, 4),
        "entry_atr": None if entry_atr is None else round(entry_atr, 4), "rr_ratio": round(rr[0], 4),
        "hist_tp1_rate": tp1["rate"], "hist_samples": tp1["samples"],
    }
    return {
        "asset": idea.asset,
        "asset_class": classify_asset(idea.asset),
        "direction": idea.direction,
        "timeframe": idea.timeframe,
        "entry": idea.entry,
        "stop_loss": idea.stop_loss,
        "take_profit": idea.take_profit,
        "current_price": price,
        "risk_reward": [round(r, 2) for r in rr],
        "breakeven_win_rate": round(breakeven, 4),
        "breakeven_win_rate_after_costs": round(min(1.0, breakeven_after_costs), 4),
        "cost_r": round(cost_r, 4),
        "probability_tp1": None if probability is None else round(probability, 4),
        "probability_range": [None if tp1.get("lower_95") is None else round(tp1["lower_95"], 4),
                              None if tp1.get("upper_95") is None else round(tp1["upper_95"], 4)],
        "independent_cases": tp1.get("effective_samples"),
        "expected_r_after_costs": (None if tp1.get("lower_95") is None else
                                   round(_expectancy(tp1, rr[0], cost_r), 3)),
        "calibration": calibration,
        "historical": [{"target": i + 1, **{k: (round(v, 4) if isinstance(v, float) else v) for k, v in h.items()}}
                       for i, h in enumerate(hit)],
        "horizon_bars": horizon,
        "replay": replay,
        "verdict": verdict,
        "warnings": [w.lstrip("! ") for w in warnings],
        "notes": notes,
        "order_plan": plan,
        "suggestion": suggestion,
        "evidence": evidence,
        "features": features,
        "disclaimer": "An estimate from recent price history, not advice or a guarantee. Markets change; size so a loss is affordable.",
    }


async def _evidence(session: Any, asset: str) -> dict[str, Any]:
    engine = (await session.execute(text(
        "SELECT COUNT(*) AS closed, COUNT(*) FILTER (WHERE lower(COALESCE(o.canonical_outcome,o.status,'')) "
        "IN ('tp','tp1','tp2','tp3','partial_tp','win','partial_win')) AS hit_tp1, AVG(o.r_multiple) AS avg_r "
        "FROM outcomes o JOIN signals s ON s.signal_id=o.signal_id WHERE s.asset=:a "
        "AND o.closed_at >= (NOW() AT TIME ZONE 'utc') - INTERVAL '60 days' AND o.r_multiple IS NOT NULL"),
        {"a": asset})).mappings().one()
    ideas = (await session.execute(text(
        "SELECT COUNT(*) AS resolved, COUNT(*) FILTER (WHERE outcome IN ('tp1','tp2','tp3')) AS hit_tp1 "
        "FROM user_trade_ideas WHERE asset=:a AND resolved_at >= (NOW() AT TIME ZONE 'utc') - INTERVAL '90 days' "
        "AND outcome IN ('tp1','tp2','tp3','sl')"), {"a": asset})).mappings().one()
    return {
        "engine_closed_60d": int(engine["closed"] or 0),
        "engine_tp1_rate_60d": (int(engine["hit_tp1"] or 0) / int(engine["closed"])) if engine["closed"] else None,
        "engine_avg_r_60d": None if engine["avg_r"] is None else round(float(engine["avg_r"]), 3),
        "ideas_resolved_90d": int(ideas["resolved"] or 0),
        "ideas_tp1_rate_90d": (int(ideas["hit_tp1"] or 0) / int(ideas["resolved"])) if ideas["resolved"] else None,
    }


# --------------------------------------------------------------------------- storage

_TIER_RANK = {"free": 0, "premium": 1, "vip": 2, "professional": 3, "institutional": 4, "admin": 9, "owner": 9}


_CAL_BUCKETS = ((0.0, 0.3), (0.3, 0.4), (0.4, 0.5), (0.5, 0.6), (0.6, 1.01))


async def calibration_report(session: Any, probability: Optional[float] = None) -> dict[str, Any]:
    """How accurate past "chance of TP1" estimates were (8 Dec 2026): for every resolved idea, the
    chance we showed versus whether TP1 came first, by bucket, with a Brier score. Shown only where
    a bucket has at least 20 resolved ideas, so the claim is never made on a handful."""
    rows = (await session.execute(text(
        "SELECT probability, outcome FROM user_trade_ideas WHERE probability IS NOT NULL "
        "AND outcome IN ('tp1','tp2','tp3','sl') ORDER BY resolved_at DESC LIMIT 5000"))).all()
    pairs = [(float(p), 1 if o in _WIN else 0) for p, o in rows if p is not None]
    if not pairs:
        return {"resolved": 0}
    buckets = []
    for lo, hi in _CAL_BUCKETS:
        inside = [(p, y) for p, y in pairs if lo <= p < hi]
        if len(inside) >= 20:
            wins = sum(y for _p, y in inside)
            buckets.append({"from": lo, "to": min(hi, 1.0), "ideas": len(inside),
                            "predicted": round(sum(p for p, _y in inside) / len(inside), 4),
                            "actual": round(wins / len(inside), 4),
                            "actual_range": [round(wilson_lower(wins, len(inside)) or 0, 4),
                                             round(wilson_upper(wins, len(inside)) or 0, 4)]})
    brier = sum((p - y) ** 2 for p, y in pairs) / len(pairs)
    mine = next((b for b in buckets if probability is not None and b["from"] <= probability < b["to"]), None)
    return {"resolved": len(pairs), "brier": round(brier, 4), "buckets": buckets, "this_bucket": mine}


def tier_view(result: dict[str, Any], tier: str) -> dict[str, Any]:
    """What each plan sees of a check (owner, 11 Nov 2026), so the checker cannot be used to
    get paid signals for free. Free: verdict, probability, warnings and notes. Premium adds
    the advice text. VIP and above add the exact suggested levels and SignalRank's own record
    on the asset. The full analysis is still stored and tracked for learning."""
    rank = _TIER_RANK.get(str(tier or "free").lower(), 0)
    view = dict(result)
    suggestion = dict(view.get("suggestion") or {})
    if rank < 2:
        for key in ("stop_loss", "take_profit", "entry", "risk_reward_tp1", "probability_tp1", "expected_r_suggested",
                    "direction"):
            suggestion.pop(key, None)
        if suggestion.get("changed"):
            suggestion["locked_levels"] = "vip"
        view["evidence"] = {}
    if rank < 1:
        suggestion["advice"] = [a for a in suggestion.get("advice") or []
                                if not a.startswith(("Suggested change", "Consider the other direction"))]
        if result.get("suggestion", {}).get("changed"):
            suggestion["locked_advice"] = "premium"
    view["suggestion"] = suggestion
    view["plan_tier"] = str(tier or "free").lower()
    return view


def daily_limit(tier: str) -> int:
    defaults = {"free": 1, "premium": 10, "vip": 50, "professional": 100, "institutional": 500,
                "admin": 1000, "owner": 1000}
    tier = str(tier or "free").lower()
    return max(0, _env_int(f"IDEA_DAILY_LIMIT_{tier.upper()}", defaults.get(tier, 3)))


async def used_today(session: Any, user_id: int) -> int:
    return int((await session.execute(text(
        "SELECT COUNT(*) FROM user_trade_ideas WHERE user_id=:u "
        "AND created_at >= date_trunc('day', NOW() AT TIME ZONE 'utc')"), {"u": int(user_id)})).scalar() or 0)


async def submit(session: Any, *, user_id: int, tier: str, raw: dict[str, Any], source: str,
                 candles: Optional[list[Any]] = None) -> dict[str, Any]:
    """Validate, enforce the tier's daily limit, analyse, store; returns the analysis with ``idea_id``."""
    idea = normalise(raw)
    limit = daily_limit(tier)
    if await used_today(session, user_id) >= limit:
        raise IdeaError(f"You have used today's {limit} trade analyses on your plan. /upgrade for more.")
    result = await analyse(idea, candles=candles, session=session)
    if _TIER_RANK.get(str(tier or "free").lower(), 0) >= 1 and _env_int("TRADE_CHECK_CLAUDE_ENABLED", 1):
        # Claude's plain-language read (28 Dec 2026): paid plans; the numeric verdict stays authoritative.
        try:
            from services.setup_analysis import claude_coach

            coach = await claude_coach(result, user_id=int(user_id))
            if coach:
                result["claude"] = coach
        except Exception as exc:
            logger.info("[trade_ideas] claude read unavailable error=%s", type(exc).__name__)
    idea_id = str(uuid4())
    await session.execute(text(
        "INSERT INTO user_trade_ideas(idea_id,user_id,asset,asset_class,timeframe,direction,order_type,entry,stop_loss,"
        "take_profit,price_at_submit,probability,verdict,analysis,features,source,notes) VALUES "
        "(:i,:u,:a,:c,:tf,:d,:ot,:e,:sl,CAST(:tp AS JSONB),:p,:prob,:v,CAST(:an AS JSONB),CAST(:f AS JSONB),:src,:n)"),
        {"i": idea_id, "u": int(user_id), "a": idea.asset, "c": str(result.get("asset_class") or "")[:16],
         "tf": idea.timeframe, "d": idea.direction,
         "ot": str(((result.get("order_plan") or {}).get("order") or {}).get("type") or "")[:32],
         "e": idea.entry, "sl": idea.stop_loss, "tp": json.dumps(idea.take_profit), "p": result["current_price"],
         "prob": result.get("probability_tp1"), "v": result["verdict"],
         "an": json.dumps({k: v for k, v in result.items() if k != "features"}, default=str),
         "f": json.dumps(result["features"], default=str), "src": str(source)[:16], "n": idea.notes or None})
    return {**tier_view(result, tier), "idea_id": idea_id, "used_today": await used_today(session, user_id),
            "daily_limit": limit}


async def history(session: Any, user_id: int, limit: int = 30) -> dict[str, Any]:
    rows = (await session.execute(text(
        "SELECT idea_id, asset, timeframe, direction, entry, stop_loss, take_profit, probability, verdict, status, "
        "outcome, outcome_r, created_at, resolved_at, source FROM user_trade_ideas WHERE user_id=:u "
        "ORDER BY created_at DESC LIMIT :n"), {"u": int(user_id), "n": int(limit)})).mappings().all()
    items = [{k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in dict(r).items()} for r in rows]
    resolved = [i for i in items if i["outcome"] in ("tp1", "tp2", "tp3", "sl")]
    wins = sum(1 for i in resolved if i["outcome"] in _WIN)
    return {"ideas": items, "resolved": len(resolved), "tp1_or_better": wins,
            "hit_rate": (wins / len(resolved)) if resolved else None}


# --------------------------------------------------------------------------- tracking + notifying

def label_idea(row: dict[str, Any], candles: list[Any], *, expiry_bars: int) -> tuple[Optional[str], Optional[datetime]]:
    """(outcome, entry_touched_at). Waits for the entry, then labels like the shadow tracker."""
    from engine.shadow_outcome_worker import _candle_time, _candle_value, _timeframe_seconds, label_from_candles

    created = row["created_at"]
    if isinstance(created, datetime) and created.tzinfo is not None:
        created = created.astimezone(timezone.utc).replace(tzinfo=None)
    long_side = str(row["direction"]) == "long"
    entry = float(row["entry"])
    price0 = float(row.get("price_at_submit") or entry)
    band = abs(entry - float(row["stop_loss"])) * 0.1
    touched = row.get("entry_touched_at")
    after = [c for c in candles if (_candle_time(c) or datetime.min) >= created]
    if touched is None:
        if abs(price0 - entry) <= band:
            touched = created
        else:
            for c in after:
                hi, lo = _candle_value(c, "high", "h"), _candle_value(c, "low", "l")
                if hi is not None and lo is not None and lo <= entry <= hi:
                    touched = _candle_time(c)
                    break
    if touched is None:
        bar = timedelta(seconds=_timeframe_seconds(row.get("timeframe")))
        if datetime.now(timezone.utc).replace(tzinfo=None) - created > bar * expiry_bars:
            return "missed_entry", None
        return None, None
    tps = row["take_profit"] if isinstance(row["take_profit"], list) else json.loads(row["take_profit"] or "[]")
    outcome = label_from_candles({"direction": "long" if long_side else "short", "entry": entry,
                                  "stop_loss": row["stop_loss"], "take_profit": tps, "created_at": touched,
                                  "timeframe": row.get("timeframe")}, candles)
    if outcome is None:
        bar = timedelta(seconds=_timeframe_seconds(row.get("timeframe")))
        if datetime.now(timezone.utc).replace(tzinfo=None) - touched > bar * expiry_bars * 2:
            # Out of time with no stop: credit the highest target reached (the plan banked it).
            reached = 0
            for c in candles:
                if (_candle_time(c) or datetime.min) < touched:
                    continue
                hi, lo = _candle_value(c, "high", "h"), _candle_value(c, "low", "l")
                for index, target in enumerate(float(t) for t in tps):
                    if (hi is not None and hi >= target) if long_side else (lo is not None and lo <= target):
                        reached = max(reached, index + 1)
            return (f"tp{reached}" if reached else "expired"), touched
        return None, touched
    return outcome, touched  # tp1/tp2/tp3/sl, or "ambiguous" (target and stop in one bar: final, no result)


def outcome_r(row: dict[str, Any], outcome: str) -> Optional[float]:
    """R of the published plan: 50 % at TP1, 25 % at TP2, rest at TP3; stop to entry after TP1."""
    if outcome == "sl":
        return -1.0
    tps = row["take_profit"] if isinstance(row["take_profit"], list) else json.loads(row["take_profit"] or "[]")
    risk = abs(float(row["entry"]) - float(row["stop_loss"]))
    if not risk or outcome not in _WIN:
        return None  # missed entry, expired or ambiguous: no trade result
    rr = [abs(float(t) - float(row["entry"])) / risk for t in tps]
    level = int(outcome[-1])
    if len(rr) == 1:
        return round(rr[0], 3)
    weights = [0.5, 0.25, 0.25][: len(rr)]
    total = sum(weights[i] * rr[i] for i in range(min(level, len(rr))))
    return round(total, 3)  # the rest closed at entry (0R)


async def track_once(*, candle_fetch=None) -> dict[str, int]:
    from db.session import get_session

    expiry_bars = max(6, _env_int("IDEA_ENTRY_EXPIRY_BARS", 48))
    async with get_session(priority="analytics", label="trade_ideas.track", timeout_seconds=15.0, drop_if_busy=False) as session:
        rows = [dict(r) for r in (await session.execute(text(
            "SELECT id, idea_id, user_id, asset, timeframe, direction, entry, stop_loss, take_profit, price_at_submit, "
            "entry_touched_at, created_at FROM user_trade_ideas WHERE status='tracking' ORDER BY id LIMIT 200"
        ))).mappings().all()]
        await session.rollback()
    if not rows:
        return {"checked": 0, "resolved": 0}
    fetch = candle_fetch
    if fetch is None:
        from data.fetcher import async_get_candles

        fetch = async_get_candles
    series: dict[tuple[str, str], list[Any]] = {}
    for key in {(r["asset"], r["timeframe"]) for r in rows}:
        try:
            series[key] = list(await asyncio.wait_for(fetch(*key), timeout=20.0) or [])
        except Exception:
            series[key] = []
    resolved = 0
    async with get_session(priority="analytics", label="trade_ideas.track_write", timeout_seconds=15.0, drop_if_busy=False) as session:
        for row in rows:
            candles = series.get((row["asset"], row["timeframe"])) or []
            if not candles:
                continue
            outcome, touched = label_idea(row, candles, expiry_bars=expiry_bars)
            if touched and not row.get("entry_touched_at"):
                await session.execute(text("UPDATE user_trade_ideas SET entry_touched_at=:t, updated_at=NOW() "
                                           "WHERE id=:id"), {"t": touched, "id": row["id"]})
            if outcome:
                await session.execute(text(
                    "UPDATE user_trade_ideas SET status='resolved', outcome=:o, outcome_r=:r, "
                    "resolved_at=(NOW() AT TIME ZONE 'utc'), updated_at=NOW() WHERE id=:id AND status='tracking'"),
                    {"o": outcome, "r": outcome_r(row, outcome), "id": row["id"]})
                resolved += 1
        await session.commit()
    return {"checked": len(rows), "resolved": resolved}


def outcome_text(row: dict[str, Any]) -> tuple[str, str]:
    side = "BUY" if row["direction"] == "long" else "SELL"
    label = {"tp1": "reached TP1", "tp2": "reached TP2", "tp3": "reached the final target", "sl": "hit the stop loss",
             "missed_entry": "never reached your entry", "expired": "ran out of time without a result",
             "ambiguous": "touched a target and the stop in the same bar (no result)"}.get(str(row["outcome"]),
                                                                                         str(row["outcome"]))
    r = row.get("outcome_r")
    r_text = "" if r is None else f" ({float(r):+.2f}R by the 50/25/25 plan)"
    prob = row.get("probability")
    p_text = "" if prob is None else f" The analysis gave TP1 {float(prob) * 100:.0f}%."
    title = f"Your {row['asset']} idea {label}"
    body = (f"📒 Your {row['asset']} {side} idea ({row['timeframe']}) {label}{r_text}.{p_text} "
            "Every resolved idea improves the analysis for everyone. See all yours: /my_ideas")
    return title, body


async def notify_once(*, telegram_post=None) -> int:
    from db.session import get_session

    sent: list[tuple[Optional[int], str]] = []
    async with get_session(priority="analytics", label="trade_ideas.notify", timeout_seconds=15.0, drop_if_busy=False) as session:
        rows = [dict(r) for r in (await session.execute(text(
            "SELECT i.id, i.idea_id, i.user_id, i.asset, i.timeframe, i.direction, i.outcome, i.outcome_r, "
            "i.probability, u.telegram_user_id FROM user_trade_ideas i JOIN users u ON u.id=i.user_id "
            "WHERE i.status='resolved' AND i.notified_at IS NULL ORDER BY i.id LIMIT 100"))).mappings().all()]
        for row in rows:
            title, body = outcome_text(row)
            await session.execute(text(
                "INSERT INTO notification_events(notification_id,user_id,event_type,title,body,severity,channel_data,"
                "created_at) VALUES (:nid,:uid,'alert',:t,:b,'info',CAST(:d AS JSONB),NOW()) "
                "ON CONFLICT(notification_id) DO NOTHING"),
                {"nid": row["idea_id"], "uid": int(row["user_id"]), "t": title[:200], "b": body,
                 "d": json.dumps({"kind": "trade_idea_outcome", "idea_id": row["idea_id"], "url": "/app/analyze",
                                  "transactional": True})})
            await session.execute(text("UPDATE user_trade_ideas SET notified_at=(NOW() AT TIME ZONE 'utc') WHERE id=:id"),
                                  {"id": row["id"]})
            sent.append((row.get("telegram_user_id"), body))
        await session.commit()
    if sent and str(os.getenv("IDEA_TELEGRAM_DM", "1")).lower() in {"1", "true", "yes", "on"}:
        from services.weekly_scorecard import _telegram_post

        post = telegram_post or _telegram_post
        for chat, body in sent:
            if chat:
                try:
                    await post(int(chat), body)
                except Exception:
                    pass
                await asyncio.sleep(0.05)
    return len(sent)


async def trade_ideas_loop(stop: asyncio.Event) -> None:
    interval = max(30, _env_int("IDEA_TRACK_INTERVAL_SECONDS", 120))
    while not stop.is_set():
        try:
            await track_once()
            await notify_once()
        except Exception as exc:
            logger.warning("[trade_ideas] pass failed error=%s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            continue


# --------------------------------------------------------------------------- presentation

def telegram_text(result: dict[str, Any]) -> str:
    side = "BUY" if result["direction"] == "long" else "SELL"
    verdict = {"favourable": "🟢 Favourable", "marginal": "🟡 Marginal", "unfavourable": "🔴 Unfavourable",
               "unrated": "⚪ Not enough history"}.get(result["verdict"], result["verdict"])
    prob = result.get("probability_tp1")
    lines = [f"🔍 Trade analysis: {result['asset']} {side} ({result['timeframe']})", "",
             f"Verdict: {verdict}"]
    if prob is not None:
        rng = result.get("probability_range") or [None, None]
        extra = ""
        if rng[0] is not None and rng[1] is not None:
            extra = (f" (likely {rng[0] * 100:.0f}–{rng[1] * 100:.0f}%, from ~{result.get('independent_cases')} "
                     "independent past cases)")
        lines.append(f"Chance of TP1 before the stop (recent history): {prob * 100:.0f}%{extra}")
    lines.append(f"Break-even win rate for TP1 at {result['risk_reward'][0]:.2f}R: {result['breakeven_win_rate'] * 100:.0f}%")
    if result.get("cost_r") is not None:
        lines.append(f"After typical costs ({result['cost_r']:.2f}R): break-even "
                     f"{(result.get('breakeven_win_rate_after_costs') or 0) * 100:.0f}%"
                     + ("" if result.get("expected_r_after_costs") is None else
                        f", cautious expectancy {result['expected_r_after_costs']:+.2f}R per trade"))
    cal = (result.get("calibration") or {}).get("this_bucket")
    if cal:
        lines.append(f"Our track record: when we estimated {cal['from'] * 100:.0f}–{cal['to'] * 100:.0f}%, TP1 came first "
                     f"{cal['actual'] * 100:.0f}% of the time ({cal['ideas']} resolved checks).")
    for h in result["historical"]:
        if h.get("rate") is not None:
            lines.append(f"• TP{h['target']}: {h['rate'] * 100:.0f}% of {h['samples']} similar moves "
                         f"(worst case {(h.get('lower_95') or 0) * 100:.0f}%) within {result['horizon_bars']} bars")
    replay = result.get("replay") or {}
    if replay.get("available"):
        odds = replay["odds"]
        lines.append(f"🎲 {replay['replays']:,} replays of the next {replay['horizon_bars']} bars from this market's own "
                     f"past bars (seed {replay['seed']}): TP1 first {odds['target_first'] * 100:.1f}%, stop first "
                     f"{odds['stop_first'] * 100:.1f}%, neither {odds['neither'] * 100:.1f}%; average {replay['average_r']:+.2f}R")
        for line in replay.get("verdict") or []:
            lines.append(f"   {line}")
    lines.append(f"Price now: {result['current_price']:,.6g} • R/R " + " / ".join(f"{r:.2f}" for r in result["risk_reward"]))
    for w in result["warnings"]:
        lines.append(f"⚠️ {w}")
    for n in result["notes"]:
        lines.append(f"• {n}")
    suggestion = result.get("suggestion") or {}
    if suggestion.get("advice") or suggestion.get("locked_advice") or suggestion.get("locked_levels"):
        lines.append("")
        lines.append("💡 How to improve it")
        for item in suggestion["advice"]:
            lines.append(f"• {item}")
        if suggestion.get("locked_levels"):
            lines.append("🔒 The exact suggested stop and targets are on VIP. /upgrade")
        if suggestion.get("locked_advice"):
            lines.append("🔒 A better stop/target for this trade was found; advice is on Premium. /upgrade")
        if suggestion.get("changed") and suggestion.get("take_profit"):
            tps = " / ".join(f"{t:,.6g}" for t in suggestion.get("take_profit") or [])
            side = ""
            if suggestion.get("direction"):
                side = ("BUY" if suggestion["direction"] == "long" else "SELL") + " • "
            lines.append(f"Suggested levels: {side}entry {suggestion['entry']:,.6g} • stop {suggestion['stop_loss']:,.6g} "
                         f"• TP {tps}")
            lines.append("To check them: /check_trade with these levels.")
    ev = result.get("evidence") or {}
    if ev.get("engine_closed_60d"):
        lines.append(f"📊 SignalRank signals on {result['asset']}, 60 days: {ev['engine_closed_60d']} closed, "
                     f"TP1 {((ev.get('engine_tp1_rate_60d') or 0) * 100):.0f}%")
    if ev.get("ideas_resolved_90d"):
        lines.append(f"👥 Users' ideas on {result['asset']}, 90 days: {ev['ideas_resolved_90d']} resolved, "
                     f"TP1 {((ev.get('ideas_tp1_rate_90d') or 0) * 100):.0f}%")
    try:
        from engine.order_plan import order_plan_lines

        lines += order_plan_lines({"asset": result["asset"], "direction": result["direction"], "entry": result["entry"],
                                   "stop_loss": result["stop_loss"], "take_profit": result["take_profit"],
                                   "current_price": result["current_price"]})
    except Exception:
        pass
    if result.get("idea_id"):
        lines.append(f"\n📒 Saved and tracked: you will get a message when it ends. "
                     f"{result.get('used_today')}/{result.get('daily_limit')} analyses used today. /my_ideas")
    lines.append(f"\n{result['disclaimer']}")
    return "\n".join(lines)
