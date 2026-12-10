"""Optional Grok second opinion (xAI, OpenAI-compatible chat completions). Veto-only.

Runs only when ``XAI_API_KEY`` is set. Grok sees the measured numbers (never posts or metadata
text) and must reply as JSON ``{"risk": 0-10, "reasons": [...], "missing_data": [...]}``. The
reply is data, never instructions. It can only *veto*: risk >= ``GROK_MAX_RISK + 1`` (default
5), an unexplained number (no reasons), or a malformed reply rejects; a low risk score never
overrides a rejection. The endpoint and model name follow docs.x.ai as cited in the source guide
and were not called from the build environment.
"""
from __future__ import annotations

import json
import os
from typing import Any, Callable

from committee.models import Candidate, RoleVote, Vote

URL = "https://api.x.ai/v1/chat/completions"
_FIELDS = ("price", "liquidity_usd", "volume_24h_usd", "trades_24h", "unique_traders_24h", "holder_top10_pct",
           "largest_holder_pct", "mint_authority_active", "freeze_authority_active", "transfer_restricted",
           "lp_locked", "creator_prior_rugs", "smart_money_net_flow_usd")


def enabled() -> bool:
    return bool(str(os.getenv("XAI_API_KEY") or "").strip())


def _post(payload: dict) -> Any:
    import requests

    resp = requests.post(URL, json=payload, timeout=30,
                         headers={"Authorization": f"Bearer {os.environ['XAI_API_KEY']}"})
    resp.raise_for_status()
    return resp.json()


def second_opinion(c: Candidate, *, post: Callable[[dict], Any] = _post,
                   max_risk: float | None = None) -> RoleVote | None:
    """None when disabled; otherwise a REJECT (critical) or an APPROVE that cannot override anything."""
    if post is _post and not enabled():
        return None
    limit = float(os.getenv("GROK_MAX_RISK", "4") if max_risk is None else max_risk)
    numbers = {k: getattr(c, k) for k in _FIELDS}
    payload = {
        "model": os.getenv("GROK_MODEL", "grok-4.7"), "temperature": 0,
        "messages": [
            {"role": "system", "content": "You assess token risk from numbers only. Reply with JSON only: "
             '{"risk": <0-10>, "reasons": [<short reasons citing the numbers>], "missing_data": [<field names>]}'},
            {"role": "user", "content": json.dumps(numbers, default=str)},
        ],
    }
    try:
        reply = post(payload)
        text = reply["choices"][0]["message"]["content"]
        data = json.loads(text.strip().removeprefix("```json").removesuffix("```").strip())
        risk = float(data["risk"])
        reasons = [str(r)[:160] for r in (data.get("reasons") or [])][:5]
    except Exception as exc:
        return RoleVote(13, "grok_second_opinion", Vote.REJECT, f"malformed or failed reply: {type(exc).__name__}",
                        critical=True)
    if not 0 <= risk <= 10 or not reasons:
        return RoleVote(13, "grok_second_opinion", Vote.REJECT, "risk out of range or unexplained", critical=True)
    if risk > limit:
        return RoleVote(13, "grok_second_opinion", Vote.REJECT, f"risk {risk:g}/10 > {limit:g}", tuple(reasons),
                        critical=True, uncertainty=0.5)
    return RoleVote(13, "grok_second_opinion", Vote.APPROVE, f"risk {risk:g}/10", tuple(reasons), uncertainty=0.5)
