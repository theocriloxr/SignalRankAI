"""Follow signals past their monitoring time limit (owner request, 21 Dec 2026).

"It should also keep track of setups and signals that went outside the monitoring time
limit, to better improve itself."

A delivered signal ends without a result in three ways:

* ``expired``: its entry window closed before the entry price was reached;
* ``missed_entry``: the force-close age arrived while still waiting for the entry;
* ``time_stop``: the trade was open but reached its holding-time limit.

Until now the tracker stopped there, so nobody knew whether those time limits cut
off winners or saved losers. Each such ending is now logged once as a ``decision_log``
row with ``layer = "beyond_limit"`` and followed to its stop or final target by
``ShadowOutcomeWorker(layer="beyond_limit")`` on the candles after the time limit.
The funnel reports the result per class and ending (reason ``beyond_limit_<ending>``).

This is observation only: it never changes a delivered signal, a user's record or a
gate. The label answers "after the time limit, which did price reach first, the
signal's stop or its target", which is what a longer window would have produced
(for ``expired``/``missed_entry`` it assumes the entry would have filled).
``BEYOND_LIMIT_TRACKING_ENABLED=0`` turns it off.
"""
from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

LAYER = "beyond_limit"
ENDINGS = frozenset({"expired", "missed_entry", "time_stop"})


def enabled() -> bool:
    return str(os.getenv("BEYOND_LIMIT_TRACKING_ENABLED", "1")).strip().lower() not in {"0", "false", "no", "off"}


def build_row(signal: Any, ending: str, price: float | None = None) -> dict[str, Any] | None:
    """Pure. The decision_log row for one signal ending, or None when it cannot be tracked."""
    ending = str(ending or "").strip().lower()
    if ending not in ENDINGS or signal is None:
        return None

    def get(name: str) -> Any:
        return signal.get(name) if isinstance(signal, dict) else getattr(signal, name, None)

    try:
        entry = float(get("entry") or get("entry_price") or 0)
        stop = float(get("stop_loss") or 0)
    except (TypeError, ValueError):
        return None
    targets = get("take_profit") or get("take_profit_levels") or get("targets")
    if isinstance(targets, (int, float)):
        targets = [targets]
    if entry <= 0 or stop <= 0 or not targets:
        return None
    direction = str(get("direction") or "").lower()
    if direction in {"buy", "bullish"}:
        direction = "long"
    elif direction in {"sell", "bearish"}:
        direction = "short"
    if direction not in {"long", "short"}:
        return None
    signal_id = get("signal_id") or get("id")
    return {
        "signal_id": str(signal_id) if signal_id is not None else None,
        "asset": str(get("asset") or get("symbol") or "").upper() or None,
        "timeframe": str(get("timeframe") or "") or None,
        "decision": "rejected",
        "reason": f"{LAYER}_{ending}",
        "meta": {
            "layer": LAYER,
            "ending": ending,
            "direction": direction,
            "entry": entry,
            "stop_loss": stop,
            "take_profit": list(targets) if isinstance(targets, (list, tuple)) else targets,
            "strategy_name": get("strategy_name") or get("strategy"),
            "price_at_limit": float(price) if price else None,
        },
    }


async def record(signal: Any, ending: str, price: float | None = None) -> int:
    """Log one ending for the beyond-limit tracker. Never raises; returns the row id or 0."""
    if not enabled():
        return 0
    row = build_row(signal, ending, price)
    if row is None or not row["asset"]:
        return 0
    try:
        from db.repository import persist_decision_log

        return int(await persist_decision_log(row["signal_id"], row["asset"], row["timeframe"], row["decision"],
                                              reason=row["reason"], meta=row["meta"]) or 0)
    except Exception as exc:  # observation only: a failed log never affects the signal
        logger.info("[beyond_limit] not recorded signal=%s ending=%s err=%s", row.get("signal_id"), ending,
                    type(exc).__name__)
        return 0


__all__ = ["LAYER", "ENDINGS", "enabled", "build_row", "record"]
