"""Risk-based position sizing for one trade: fixed fractional, ATR-based or half Kelly.

Pure arithmetic with no side effects: it never places, changes or approves an
order, and it never raises the risk a user chose. Principles:

* survival first: risk per trade is capped (``MAX_RISK_PCT``) and above 2 % a
  warning is returned;
* floor, never round up: whole units by default, or fractional units floored
  to the requested precision, so no budget is exceeded;
* the strictest cap wins and is named (``binding_constraint``);
* half Kelly, never full Kelly; no edge means a zero budget;
* portfolio heat: total open risk above 6 % (and above 8 %) is flagged.

Works for longs and shorts. ``value_per_point`` is the money one unit makes for a
1.0 move in price (1 for spot crypto and shares; a contract's multiplier, or
the pip value scaled to 1.0, for futures and FX lots).

Methodology adapted from the MIT-licensed position-sizer skill (TraderMonty, 2026).
"""
from __future__ import annotations

import math
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Any

MAX_RISK_PCT = 5.0
WARN_RISK_PCT = 2.0
HEAT_WARN_PCT = 6.0
HEAT_LIMIT_PCT = 8.0


class SizingError(ValueError):
    """Inputs that cannot be sized; the message says which and why."""


def _num(name: str, value: Any, *, positive: bool = True, allow_none: bool = False) -> float | None:
    if value is None or value == "":
        if allow_none:
            return None
        raise SizingError(f"{name} is required")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise SizingError(f"{name} must be a number") from exc
    if not math.isfinite(number):
        raise SizingError(f"{name} must be finite")
    if positive and number <= 0:
        raise SizingError(f"{name} must be greater than zero")
    return number


def _floor(units: float, precision: int) -> float:
    if units <= 0:
        return 0.0
    quantum = Decimal(1).scaleb(-precision)
    return float(Decimal(repr(units)).quantize(quantum, rounding=ROUND_DOWN))


def _cents(value: float) -> float:
    return float(Decimal(repr(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def kelly_fraction(win_rate: float, avg_win: float, avg_loss: float) -> float:
    """Full Kelly f* = W - (1 - W) / (avg_win / avg_loss); may be negative (no edge)."""
    payoff = avg_win / avg_loss
    return win_rate - (1.0 - win_rate) / payoff


def size_position(
    *,
    account_size: Any,
    entry: Any = None,
    stop: Any = None,
    risk_pct: Any = None,
    atr: Any = None,
    atr_multiplier: Any = 2.0,
    direction: str | None = None,
    win_rate: Any = None,
    avg_win: Any = None,
    avg_loss: Any = None,
    fractional: bool = False,
    precision: int = 4,
    value_per_point: Any = 1.0,
    max_position_pct: Any = None,
    max_class_pct: Any = None,
    current_class_exposure_pct: Any = 0.0,
    open_risk_pct: Any = 0.0,
) -> dict[str, Any]:
    """Size one trade. Raises SizingError for inputs that cannot be sized."""
    equity = _num("account_size", account_size)
    entry_price = _num("entry", entry, allow_none=True)
    stop_price = _num("stop", stop, allow_none=True)
    point_value = _num("value_per_point", value_per_point)
    atr_value = _num("atr", atr, allow_none=True)
    multiplier = _num("atr_multiplier", atr_multiplier)
    kelly_inputs = [win_rate, avg_win, avg_loss]
    use_kelly = any(v not in (None, "") for v in kelly_inputs)
    precision = int(precision) if fractional else 0
    if not 0 <= precision <= 8:
        raise SizingError("precision must be between 0 and 8")

    side = str(direction or "").strip().upper()
    if side in {"BUY", "LONG"}:
        sign = 1
    elif side in {"SELL", "SHORT"}:
        sign = -1
    elif entry_price is not None and stop_price is not None:
        sign = 1 if stop_price < entry_price else -1
    else:
        sign = 1

    warnings: list[str] = []
    method: str
    if atr_value is not None and not use_kelly:
        if entry_price is None:
            raise SizingError("entry is required for ATR sizing")
        stop_price = _cents(entry_price - sign * atr_value * multiplier)
        if stop_price <= 0:
            raise SizingError("the ATR stop falls at or below zero; use a smaller multiplier")
        method = "atr"

    if use_kelly:
        w = _num("win_rate", win_rate)
        if not 0 < w < 1:
            raise SizingError("win_rate must be strictly between 0 and 1")
        win = _num("avg_win", avg_win)
        loss = _num("avg_loss", avg_loss)
        full = kelly_fraction(w, win, loss)
        half = max(0.0, full / 2.0)
        risk_percent = half * 100.0
        method = "half_kelly"
        if full <= 0:
            warnings.append("No edge: with this win rate and payoff the Kelly fraction is zero or negative.")
        if risk_percent > MAX_RISK_PCT:
            warnings.append(f"Half Kelly is {risk_percent:.2f} %; capped at {MAX_RISK_PCT:.0f} % per trade.")
            risk_percent = MAX_RISK_PCT
        kelly = {"full_kelly_pct": round(full * 100, 4), "half_kelly_pct": round(half * 100, 4)}
    else:
        risk_percent = _num("risk_pct", risk_pct)
        if risk_percent > MAX_RISK_PCT:
            raise SizingError(f"risk_pct above {MAX_RISK_PCT:.0f} % per trade is refused")
        if atr_value is None:
            method = "fixed_fractional"
        kelly = None
    if risk_percent > WARN_RISK_PCT:
        warnings.append(f"{risk_percent:.2f} % per trade is above the usual 1–2 %; losing streaks compound fast.")

    budget = equity * risk_percent / 100.0
    result: dict[str, Any] = {
        "method": method,
        "direction": "LONG" if sign > 0 else "SHORT",
        "account_size": equity,
        "risk_pct": round(risk_percent, 4),
        "risk_budget": _cents(budget),
        "kelly": kelly,
        "entry": entry_price,
        "stop": stop_price,
        "value_per_point": point_value,
        "units": None,
        "position_value": None,
        "final_risk": None,
        "final_risk_pct": None,
        "binding_constraint": None,
        "constraints": [],
        "warnings": warnings,
    }
    if entry_price is None:
        result["mode"] = "budget"
        return result
    result["mode"] = "units"

    if stop_price is not None:
        per_unit = (entry_price - stop_price) * sign * point_value
        if per_unit <= 0:
            raise SizingError("the stop must be on the losing side of the entry")
        units = budget / per_unit
        result["risk_per_unit"] = round(per_unit, 8)
    else:
        # Kelly without a stop: the budget is the most that can be lost, i.e. the whole position.
        per_unit = entry_price * point_value
        units = budget / per_unit
        warnings.append("No stop given: the budget is treated as the full position value.")

    candidates: list[tuple[str, float]] = [("risk_budget", units)]
    unit_notional = entry_price * point_value
    cap = _num("max_position_pct", max_position_pct, allow_none=True)
    if cap is not None:
        candidates.append(("max_position_pct", equity * cap / 100.0 / unit_notional))
        result["constraints"].append({"name": "max_position_pct", "limit_pct": cap})
    class_cap = _num("max_class_pct", max_class_pct, allow_none=True)
    if class_cap is not None:
        used = _num("current_class_exposure_pct", current_class_exposure_pct or 0.0, positive=False) or 0.0
        room = max(0.0, class_cap - max(0.0, used))
        candidates.append(("max_class_pct", equity * room / 100.0 / unit_notional))
        result["constraints"].append({"name": "max_class_pct", "limit_pct": class_cap, "used_pct": used})
    name, units = min(candidates, key=lambda item: item[1])
    if name != "risk_budget":
        result["binding_constraint"] = name
    units = _floor(units, precision)
    result["units"] = units
    result["position_value"] = _cents(units * unit_notional)
    if stop_price is not None:
        final_risk = units * per_unit
        result["final_risk"] = _cents(final_risk)
        result["final_risk_pct"] = float(Decimal(repr(final_risk / equity * 100)).quantize(Decimal("0.01"), ROUND_HALF_UP))
        heat = max(0.0, _num("open_risk_pct", open_risk_pct or 0.0, positive=False) or 0.0) + final_risk / equity * 100
        result["portfolio_heat_pct"] = round(heat, 2)
        if heat > HEAT_LIMIT_PCT:
            warnings.append(f"Total open risk would be {heat:.1f} %, above the {HEAT_LIMIT_PCT:.0f} % ceiling.")
        elif heat > HEAT_WARN_PCT:
            warnings.append(f"Total open risk would be {heat:.1f} %, above {HEAT_WARN_PCT:.0f} %.")
    if units == 0:
        warnings.append("The budget does not cover one unit at this precision; the size is zero.")
    return result
