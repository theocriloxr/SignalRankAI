"""Vote aggregation: at least 10 APPROVE of 12, abstentions never count, the risk gate always wins.

A role that raises is recorded as REJECT (fail closed). An optional reviewer (for example an LLM with
its own independent context) can replace a role; its output is validated like any other vote and
anything malformed becomes a REJECT. A passing vote is not proof of safety: roles can share the same
flawed data or assumptions.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping, Sequence

from committee.config import DEFAULT, ROLE_COUNT, CommitteeConfig
from committee.models import Candidate, Decision, RoleVote, Vote
from committee.roles import ROLES, risk_gate

_ID_OK = re.compile(r"^[A-Za-z0-9._:/\-]{1,64}$")
_ASSET_CLASSES = {"memecoin", "crypto", "forex", "commodity", "index", "stock"}


def _role_name(fn: Callable[..., RoleVote]) -> str:
    return {"secondary_source": "telegram_scanner", "sentiment": "x_sentiment"}.get(fn.__name__, fn.__name__)


def _checked(raw: Any, role_id: int, role: str) -> RoleVote:
    """Accept a reviewer's vote only in the exact structured shape; anything else is a REJECT."""
    if isinstance(raw, RoleVote) and raw.role_id == role_id and isinstance(raw.vote, Vote):
        return raw
    if isinstance(raw, Mapping):
        try:
            vote = Vote(str(raw.get("vote", "")).upper())
            return RoleVote(role_id, role, vote, str(raw.get("reason") or "")[:300],
                            tuple(str(e)[:240] for e in (raw.get("evidence") or [])[:10]),
                            str(raw.get("timestamp") or "")[:40] or None,
                            min(1.0, max(0.0, float(raw.get("uncertainty", 0.5)))))
        except (ValueError, TypeError):
            pass
    return RoleVote(role_id, role, Vote.REJECT, "reviewer returned a malformed vote (fail closed)")


def evaluate(candidate: Candidate, *, config: CommitteeConfig = DEFAULT, capital_usd: float = 10_000.0,
             context: dict[str, Any] | None = None,
             reviewers: Mapping[int, Callable[[Candidate], Any]] | None = None,
             forced_votes: Mapping[int, Vote] | None = None,
             second_opinions: Sequence[Callable[[Candidate], RoleVote | None]] = ()) -> Decision:
    """Run the 12 roles and aggregate. ``forced_votes`` exists for tests and what-if replays only.

    ``second_opinions`` (for example ``committee.grok.second_opinion``) are veto-only extras: they
    never count towards the 10/12 and never turn a rejection into an approval; any REJECT (or a crash)
    from one blocks the candidate.
    """
    reasons: list[str] = []
    if not _ID_OK.match(str(candidate.identifier or "")):
        reasons.append("identifier rejected: unexpected characters or length")
    if candidate.asset_class not in _ASSET_CLASSES:
        reasons.append(f"unknown asset class {str(candidate.asset_class)[:20]!r}")
    if candidate.side not in {"long", "short"}:
        reasons.append("side must be long or short")

    votes: list[RoleVote] = []
    for role_id, fn in enumerate(ROLES, start=1):
        name = _role_name(fn)
        if forced_votes and role_id in forced_votes:
            votes.append(RoleVote(role_id, name, forced_votes[role_id], "forced (test/what-if)"))
            continue
        try:
            if reviewers and role_id in reviewers:
                votes.append(_checked(reviewers[role_id](candidate), role_id, name))
            else:
                votes.append(fn(candidate, config, capital_usd))
        except Exception as exc:  # fail closed: a crashing check is a rejection, never a pass
            votes.append(RoleVote(role_id, name, Vote.REJECT, f"check failed: {type(exc).__name__}"))
    if forced_votes and ROLE_COUNT in forced_votes:
        gate = RoleVote(ROLE_COUNT, "risk_gate", forced_votes[ROLE_COUNT], "forced (test/what-if)")
    else:
        try:
            gate = risk_gate(candidate, config, capital_usd, context=context, prior_votes=votes)
        except Exception as exc:
            gate = RoleVote(ROLE_COUNT, "risk_gate", Vote.REJECT, f"VETO: risk gate failed: {type(exc).__name__}")
    votes.append(gate)

    approvals = sum(1 for v in votes if v.vote is Vote.APPROVE)
    rejections = sum(1 for v in votes if v.vote is Vote.REJECT)
    abstentions = sum(1 for v in votes if v.vote is Vote.ABSTAIN)
    veto = gate.vote is not Vote.APPROVE
    if approvals < config.required_approvals:
        reasons.append(f"{approvals}/{ROLE_COUNT} approvals < {config.required_approvals}")
    if veto:
        reasons.append(gate.reason)
    for opinion in second_opinions:
        try:
            extra = opinion(candidate)
        except Exception as exc:
            extra = RoleVote(ROLE_COUNT + 1, "second_opinion", Vote.REJECT, f"failed: {type(exc).__name__}")
        if extra is None:
            continue
        votes.append(extra)
        if extra.vote is not Vote.APPROVE:
            reasons.append(f"second opinion veto ({extra.role}): {extra.reason}")
    approved = not reasons
    return Decision(
        identifier=str(candidate.identifier)[:64], decision_time=candidate.decision_time.isoformat(),
        approved=approved, approvals=approvals, rejections=rejections, abstentions=abstentions, veto=veto,
        veto_reason=gate.reason if veto else None, reasons=tuple(reasons), votes=tuple(votes),
        config_hash=config.hash(), synthetic=bool(candidate.synthetic),
    )
