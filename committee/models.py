"""Data shapes for the VOTE research committee (simulation only; never places orders)."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class Vote(str, Enum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"
    ABSTAIN = "ABSTAIN"


@dataclass(frozen=True)
class SocialPost:
    """A public post. Its text is untrusted data: it is measured, never followed."""

    source: str
    text: str
    timestamp: datetime
    url: str = ""


@dataclass
class Candidate:
    """Everything the committee may look at, as known at ``decision_time`` (point in time).

    ``synthetic`` must be True for every fixture that is not real market data; reports label
    such candidates and their results as synthetic.
    """

    identifier: str
    asset_class: str                       # memecoin | crypto | forex | commodity | index | stock
    decision_time: datetime
    side: str = "long"                     # long | short (spot memecoins: long only)
    price: float | None = None
    price_time: datetime | None = None
    second_source_price: float | None = None
    second_source_time: datetime | None = None
    bid: float | None = None
    ask: float | None = None
    liquidity_usd: float | None = None     # pool / book depth within +-2 %
    volume_24h_usd: float | None = None
    trades_24h: int | None = None
    unique_traders_24h: int | None = None
    holder_top10_pct: float | None = None  # % of supply held by top-10 wallets
    largest_holder_pct: float | None = None  # % of supply in the single largest wallet (creator bags)
    lp_locked: bool | None = None            # LP tokens locked or burned; None = unknown (fails)
    pool_created_at: datetime | None = None  # pool age guards against brand-new traps
    mint_authority_active: bool | None = None
    freeze_authority_active: bool | None = None
    transfer_restricted: bool | None = None  # honeypot-style sell/transfer restriction
    creator_prior_tokens: int | None = None
    creator_prior_rugs: int | None = None
    contract_verified: bool | None = None
    smart_money_net_flow_usd: float | None = None
    smart_money_wallets: int | None = None
    social_posts: list[SocialPost] = field(default_factory=list)
    migration_events: list[dict[str, Any]] = field(default_factory=list)
    high_impact_event_minutes: float | None = None  # minutes to/from a high-impact release (abs)
    market_open: bool | None = None
    instrument_listed: bool | None = None  # on the operator's broker/venue
    stop_loss: float | None = None
    target: float | None = None
    engine_score: float | None = None
    sentiment_score: float | None = None   # -1..+1 from a news model when there are no posts
    data_integrity_ok: bool | None = None  # candles validated (OHLC sane, no gaps) by the host system
    synthetic: bool = False
    notes: str = ""

    def to_json(self) -> dict[str, Any]:
        out = asdict(self)
        for key, value in list(out.items()):
            if isinstance(value, datetime):
                out[key] = value.isoformat()
        out["social_posts"] = [
            {**p, "timestamp": p["timestamp"].isoformat() if isinstance(p["timestamp"], datetime) else p["timestamp"]}
            for p in out["social_posts"]
        ]
        return out


@dataclass(frozen=True)
class RoleVote:
    role_id: int
    role: str
    vote: Vote
    reason: str
    evidence: tuple[str, ...] = ()
    data_timestamp: str | None = None
    uncertainty: float = 0.0  # 0 = deterministic measurement, 1 = no information
    critical: bool = False    # a deal-breaker: the risk gate vetoes whatever the vote count

    def to_json(self) -> dict[str, Any]:
        return {"role_id": self.role_id, "role": self.role, "vote": self.vote.value, "reason": self.reason,
                "evidence": list(self.evidence), "data_timestamp": self.data_timestamp,
                "uncertainty": round(self.uncertainty, 3), "critical": self.critical}


@dataclass(frozen=True)
class Decision:
    identifier: str
    decision_time: str
    approved: bool
    approvals: int
    rejections: int
    abstentions: int
    veto: bool
    veto_reason: str | None
    reasons: tuple[str, ...]
    votes: tuple[RoleVote, ...]
    config_hash: str
    synthetic: bool

    def to_json(self) -> dict[str, Any]:
        return {"identifier": self.identifier, "decision_time": self.decision_time, "approved": self.approved,
                "approvals": self.approvals, "rejections": self.rejections, "abstentions": self.abstentions,
                "veto": self.veto, "veto_reason": self.veto_reason, "reasons": list(self.reasons),
                "votes": [v.to_json() for v in self.votes], "config_hash": self.config_hash,
                "synthetic": self.synthetic}


def utc(value: Any) -> datetime | None:
    """Parse to an aware UTC datetime; None when missing or malformed (never guessed)."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        if isinstance(value, (int, float)):
            if not math.isfinite(float(value)):
                return None
            return datetime.fromtimestamp(float(value) / (1000 if value > 1e11 else 1), tz=timezone.utc)
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def finite(value: Any) -> float | None:
    """A finite float or None: NaN, inf, booleans and text are treated as missing."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None
