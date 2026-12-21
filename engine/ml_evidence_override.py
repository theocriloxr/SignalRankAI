"""Evidence-based ML override per asset class (owner decision, 21 Dec 2026).

The serving ML model is stale (trained 29 Sep 2026) and its retrain overfits, while the setups it
refused in stocks and indices kept winning above break-even when tracked to stop or target
(observability.signal_funnel ``refused_setup_outcomes``). Owner: "if the stock and index evidence
still holds after the fix, let those proven setups past the ML filter". Crypto added on the owner's
decision the same evening ("Add all that you suggest to the override"): its ML-refused setups were
``blocking_winners`` over 12 days (48,141 de-duplicated setups, +0.13R mean, 99 % lower win bound
0.285 vs break-even 0.257). FX and commodities stay out: their refused setups were losing.

This lets an ML-refused candidate through only while the de-duplicated refused-setup evidence for
its class still shows a clear edge, read fresh from the funnel snapshot:

* verdict ``blocking_winners`` (99 % lower win bound above break-even + 2 pts, total R > 0),
* at least ``ML_EVIDENCE_OVERRIDE_MIN_DAYS`` (10) distinct market days and
  ``ML_EVIDENCE_OVERRIDE_MIN_SETUPS`` (100) distinct setups,
* mean R above zero and a snapshot younger than ``ML_EVIDENCE_OVERRIDE_MAX_AGE_SECONDS`` (6 h).

Anything else (missing, stale or weakening evidence) keeps the ML veto: it fails closed and
switches itself off without an operator. Every other gate still applies (Ultra, score floor, R:R,
news, risk), the refusal is still logged as ``ml_filter`` so the evidence keeps accumulating, and
the signal is PAPER ONLY for execution (``ml_recovery_mode`` is persisted and refused by
execution.service).
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Mapping

logger = logging.getLogger(__name__)

REASON = "segment_evidence_override"
REDIS_KEY = "signalrankai:funnel:ml_filter_evidence"
_LOCAL: dict[str, Any] = {}
_LOCAL_AT = 0.0


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def enabled() -> bool:
    return str(os.getenv("ML_EVIDENCE_OVERRIDE_ENABLED", "1")).strip().lower() in {"1", "true", "yes", "on"}


def classes() -> set[str]:
    raw = os.getenv("ML_EVIDENCE_OVERRIDE_CLASSES", "crypto,stocks,indices")
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def publish(outcomes: Mapping[str, Any]) -> dict[str, Any]:
    """Store the ml_filter cells of a fresh funnel outcome computation for every process."""
    by_class = (outcomes or {}).get("by_class") or {}
    cells = {klass: dict(reasons["ml_filter"]) for klass, reasons in by_class.items()
             if isinstance(reasons, Mapping) and isinstance(reasons.get("ml_filter"), Mapping)}
    payload = {"computed_at": float((outcomes or {}).get("computed_at") or time.time()), "cells": cells}
    try:
        from core.redis_state import state

        state.set_sync(REDIS_KEY, json.dumps(payload), ex=24 * 3600)
    except Exception:
        logger.debug("[ml_evidence_override] publish failed", exc_info=True)
    return payload


def _snapshot() -> dict[str, Any]:
    global _LOCAL, _LOCAL_AT
    if time.monotonic() - _LOCAL_AT < 60 and _LOCAL:
        return _LOCAL
    payload: dict[str, Any] = {}
    try:
        from core.redis_state import state

        payload = json.loads(state.get_sync(REDIS_KEY) or "{}")
    except Exception:
        payload = {}
    _LOCAL, _LOCAL_AT = payload, time.monotonic()
    return payload


def evaluate(cell: Mapping[str, Any] | None, computed_at: float | None, now: float | None = None) -> tuple[bool, str]:
    """Pure. Whether one class's ml_filter evidence supports overriding the veto."""
    if not cell:
        return False, "no_evidence"
    now = time.time() if now is None else now
    if not computed_at or now - float(computed_at) > _env_float("ML_EVIDENCE_OVERRIDE_MAX_AGE_SECONDS", 6 * 3600):
        return False, "evidence_stale"
    if cell.get("verdict") != "blocking_winners":
        return False, f"verdict_{cell.get('verdict') or 'missing'}"
    try:
        days = int(cell.get("distinct_days") or 0)
        n = int(cell.get("n") or 0)
        mean_r = float(cell.get("mean_r") or 0.0)
        lower = float(cell.get("win_lower_99") or 0.0)
        breakeven = float(cell.get("breakeven") or 1.0)
    except (TypeError, ValueError):
        return False, "evidence_malformed"
    if days < int(_env_float("ML_EVIDENCE_OVERRIDE_MIN_DAYS", 10)):
        return False, "too_few_days"
    if n < int(_env_float("ML_EVIDENCE_OVERRIDE_MIN_SETUPS", 100)):
        return False, "too_few_setups"
    if mean_r <= 0 or lower <= breakeven:
        return False, "no_edge"
    return True, f"n={n} days={days} win_lo99={lower:.3f}>be={breakeven:.3f} mean_r={mean_r:+.2f}"


def decide(asset: str, now: float | None = None) -> tuple[bool, str]:
    """Whether an ML-refused candidate for ``asset`` may pass on its class's evidence."""
    if not enabled():
        return False, "disabled"
    try:
        from observability.signal_funnel import asset_class

        klass = asset_class(asset)
    except Exception:
        return False, "class_unknown"
    if klass not in classes():
        return False, f"class_{klass}_not_enabled"
    snap = _snapshot()
    return evaluate((snap.get("cells") or {}).get(klass), snap.get("computed_at"), now)


def status(outcomes: Mapping[str, Any] | None, now: float | None = None) -> dict[str, Any]:
    """Per class: whether the override is on right now and why, for readyz and the owner report.

    21 Dec 2026: the owner asked repeatedly whether signals were flowing; readyz showed the
    evidence but not the verdict the engine draws from it. Same ``evaluate`` the engine uses.
    """
    outcomes = outcomes or {}
    computed_at = outcomes.get("computed_at")
    out: dict[str, Any] = {}
    for klass, reasons in sorted((outcomes.get("by_class") or {}).items()):
        cell = reasons.get("ml_filter") if isinstance(reasons, Mapping) else None
        if not enabled():
            on, why = False, "disabled"
        elif klass not in classes():
            on, why = False, f"class_{klass}_not_enabled"
        else:
            on, why = evaluate(cell, computed_at, now)
        out[klass] = {"on": on, "why": why}
    return out


__all__ = ["REASON", "REDIS_KEY", "classes", "decide", "enabled", "evaluate", "publish", "status"]
