"""Run the VOTE committee on SignalRank candidates (all asset classes) without changing the pipeline.

``COMMITTEE_MODE`` (default ``shadow``):

* ``off``     – not evaluated;
* ``shadow``  – evaluated on every candidate that reaches final scoring; the votes are attached to
                the signal (``sig["committee"]``) and counted per role, nothing is blocked;
* ``enforce`` – a candidate the committee rejects is skipped like any other gate (and still
                tracked to its outcome). Switch only after the shadow record shows it helps.

Only evidence SignalRank actually has is passed in. Seats without data (second price source,
order-book depth, positioning flow) ABSTAIN, which never counts as an approval: the shadow record
shows exactly which data sources the committee is missing for each asset class.
"""
from __future__ import annotations

import logging
import os
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

from committee.aggregate import evaluate
from committee.models import Candidate, Decision, Vote, finite

logger = logging.getLogger(__name__)
_STATS: dict[str, Counter] = {"decisions": Counter(), "abstain_by_role": Counter(), "reject_by_role": Counter()}
_LOCK = threading.Lock()
_CLASS = {"forex": "forex", "fx": "forex", "crypto": "crypto", "commodity": "commodity", "metal": "commodity",
          "index": "index", "indices": "index", "stock": "stock", "equity": "stock"}


def mode() -> str:
    value = str(os.getenv("COMMITTEE_MODE", "shadow") or "shadow").strip().lower()
    return value if value in {"off", "shadow", "enforce"} else "shadow"


def _asset_class(asset: str) -> str:
    try:
        from services.asset_mapper import classify_asset

        return _CLASS.get(str(classify_asset(asset) or "").lower(), "stock")
    except Exception:
        return "crypto" if str(asset).upper().endswith("USDT") else "stock"


def _first(value: Any) -> float | None:
    if isinstance(value, (list, tuple)):
        value = value[0] if value else None
    return finite(value)


def candidate_from_signal(sig: dict[str, Any], asset: str, market_data: dict[str, Any] | None = None,
                          *, now: datetime | None = None) -> Candidate:
    now = now or datetime.now(timezone.utc)
    md = market_data or {}
    cls = _asset_class(asset)
    price = finite(sig.get("entry")) or finite(sig.get("close_price"))
    age = finite(sig.get("data_age_seconds"))
    price_time = now - timedelta(seconds=age) if age is not None and age >= 0 else None
    tf_data = md.get(str(sig.get("timeframe") or "")) if isinstance(md, dict) else None
    candles = (tf_data or {}).get("candles") if isinstance(tf_data, dict) else None
    volume = None
    if isinstance(candles, list) and candles and price:
        try:
            vols = [float(c.get("volume") or 0) for c in candles[-24:] if isinstance(c, dict)]
            volume = sum(vols) * price if sum(vols) > 0 else None
        except (TypeError, ValueError):
            volume = None
    until = finite(sig.get("minutes_until_high_impact_news"))
    since = finite(sig.get("minutes_since_high_impact_news"))
    nearest = [m for m in (until, since) if m is not None and m > 0]
    event_minutes = min(nearest) if nearest else (9_999.0 if (until is not None or since is not None) else None)
    if isinstance(sig.get("news_window"), dict):
        event_minutes = abs(finite(sig["news_window"].get("minutes_from_event")) or 0.0)
    try:
        from core.broker_universe import is_broker_asset

        listed = bool(is_broker_asset(asset))
    except Exception:
        listed = None
    direction = str(sig.get("direction") or "").lower()
    return Candidate(
        identifier=f"{str(asset).upper()}:{str(sig.get('timeframe') or '')}"[:64],
        asset_class=cls, decision_time=now, side="short" if direction in {"short", "sell"} else "long",
        price=price, price_time=price_time, liquidity_usd=None, volume_24h_usd=volume,
        high_impact_event_minutes=event_minutes, market_open=True, instrument_listed=listed,
        stop_loss=finite(sig.get("stop_loss")), target=_first(sig.get("take_profit")),
        engine_score=finite(sig.get("score")), sentiment_score=finite(md.get("news_sentiment")) if isinstance(md, dict) else None,
        data_integrity_ok=True if candles else None, synthetic=False,
    )


def review(sig: dict[str, Any], asset: str, market_data: dict[str, Any] | None = None) -> Decision | None:
    """Evaluate and record; never raises. Returns None when the committee is off or fails."""
    if mode() == "off":
        return None
    try:
        decision = evaluate(candidate_from_signal(sig, asset, market_data))
    except Exception as exc:
        logger.debug("[committee] review failed asset=%s error=%s", asset, type(exc).__name__)
        return None
    sig["committee"] = {"mode": mode(), "approved": decision.approved, "approvals": decision.approvals,
                        "abstentions": decision.abstentions, "veto_reason": decision.veto_reason,
                        "config_hash": decision.config_hash,
                        "votes": {v.role: v.vote.value for v in decision.votes}}
    with _LOCK:
        _STATS["decisions"]["approved" if decision.approved else "rejected"] += 1
        for v in decision.votes:
            if v.vote is Vote.ABSTAIN:
                _STATS["abstain_by_role"][v.role] += 1
            elif v.vote is Vote.REJECT:
                _STATS["reject_by_role"][v.role] += 1
        total = sum(_STATS["decisions"].values())
        if total % 50 == 0:
            logger.info("[committee] mode=%s decisions=%s abstain_by_role=%s reject_by_role=%s", mode(),
                        dict(_STATS["decisions"]), dict(_STATS["abstain_by_role"]), dict(_STATS["reject_by_role"]))
    return decision


def blocks(decision: Decision | None) -> bool:
    """True only in enforce mode for a rejected candidate."""
    return mode() == "enforce" and decision is not None and not decision.approved


def stats() -> dict[str, dict[str, int]]:
    with _LOCK:
        return {k: dict(v) for k, v in _STATS.items()}
