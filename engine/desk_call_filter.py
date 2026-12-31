"""The desk's daily call as a direction check for every strategy (15 Dec 2026).

The owner's desk publishes one call per market each day: BUY ONLY, SELL ONLY or
STAND DOWN (``strategies/icc_desk_calls``). ICC already trades only with that call.
This module applies the same check to every other strategy's candidates.

Modes (``DESK_CALL_FILTER_MODE``):

* ``shadow`` (default): every candidate is tagged ``desk_call`` and
  ``desk_call_agreement`` (agree, against, stand_down, no_call), and nothing is
  blocked. The tags reach decision_log and ml_rejected_signals, so the tracked
  results can show whether trading against the desk loses before anyone enforces it.
* ``enforce``: candidates against an explicit BUY ONLY / SELL ONLY call are refused
  with reason ``desk_call_against`` and still tracked in shadow. STAND DOWN and
  markets without a fresh call are never blocked.
* ``off``: no tags, no blocking.

Evidence so far covers ICC only (desk paper ledgers 9-14 Dec: filtered +0.167R over
51 trades, unfiltered -0.017R over 214), which is why the default is shadow.
"""

from __future__ import annotations

import os
from typing import Any

REASON = "desk_call_against"
LAYER = "desk_call"
_MODES = {"shadow", "enforce", "off"}


def mode() -> str:
    raw = str(os.getenv("DESK_CALL_FILTER_MODE", "shadow") or "shadow").strip().lower()
    return raw if raw in _MODES else "shadow"


def _direction(sig: dict[str, Any]) -> str:
    raw = str(sig.get("direction") or sig.get("side") or "").strip().lower()
    if raw in {"long", "buy", "bull", "bullish"}:
        return "long"
    if raw in {"short", "sell", "bear", "bearish"}:
        return "short"
    return ""


def agreement(direction: str, bias: str) -> str:
    """Pure: how a candidate's direction relates to the desk's bias."""
    if bias not in {"long", "short", "none"}:
        return "no_call"
    if bias == "none":
        return "stand_down"
    if not direction:
        return "no_call"
    return "agree" if direction == bias else "against"


def annotate(sig: dict[str, Any]) -> str:
    """Tag ``sig`` with the desk call; returns the agreement ('' when the filter is off)."""
    if mode() == "off":
        return ""
    if sig.get("desk_call_agreement"):
        return str(sig["desk_call_agreement"])
    try:
        from strategies.icc_desk_calls import desk_call

        call = desk_call(str(sig.get("asset") or sig.get("symbol") or ""))
    except Exception:
        call = {"bias": "missing"}
    bias = str(call.get("bias") or "missing")
    result = agreement(_direction(sig), bias)
    sig["desk_call"] = bias
    sig["desk_call_agreement"] = result
    return result


def blocks(sig: dict[str, Any]) -> bool:
    """True only in enforce mode for a candidate against an explicit call."""
    return mode() == "enforce" and sig.get("desk_call_agreement") == "against"


__all__ = ["REASON", "LAYER", "mode", "agreement", "annotate", "blocks"]
