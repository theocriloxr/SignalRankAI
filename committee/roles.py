"""The 12 committee roles: deterministic checks over point-in-time evidence.

Each role returns APPROVE, REJECT or ABSTAIN with a reason, evidence and the timestamp of the data it
used. Missing *critical* data is a REJECT (fail closed); missing optional context is an ABSTAIN,
which never counts as an approval. Text from social posts and token metadata is untrusted data: it is
measured (age, duplication, manipulation markers) and never interpreted as an instruction.

Roles are adapted per asset class. For a memecoin they look at the token, its contract, pool and
community; for established instruments (crypto majors, FX, commodities, indices, stocks) the same
seats check the analogous evidence (instrument listing, data integrity, positioning, event risk).
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import timedelta
from typing import Any, Callable

from committee.config import CommitteeConfig
from committee.models import Candidate, RoleVote, Vote, finite

TOKEN_CLASSES = {"memecoin"}
CRYPTO_CLASSES = {"memecoin", "crypto"}
_INJECTION = re.compile(
    r"(ignore (all|previous|prior) instructions|system prompt|you are now|approve this|vote approve|"
    r"<\s*script|javascript:|\{\{.*\}\}|\bAPPROVE\b.*\bAPPROVE\b)", re.IGNORECASE)
_HYPE = re.compile(r"(guaranteed|100x|1000x|can'?t lose|risk[- ]free|next \d+x|to the moon)", re.IGNORECASE)


def _ts(value: Any) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else None


def _short(text: Any, limit: int = 160) -> str:
    return str(text or "").replace("\n", " ")[:limit]


def _vote(role_id: int, role: str, vote: Vote, reason: str, *evidence: str, ts: Any = None,
          uncertainty: float = 0.0, critical: bool = False) -> RoleVote:
    return RoleVote(role_id, role, vote, reason, tuple(_short(e, 240) for e in evidence if e),
                    _ts(ts), uncertainty, critical and vote is Vote.REJECT)


def fee_pct(c: Candidate, cfg: CommitteeConfig) -> float:
    fee = cfg.fee_pct
    return float(fee.get(c.asset_class, 0.1)) if isinstance(fee, dict) else float(fee)


def _price_age_s(c: Candidate) -> float | None:
    if c.price_time is None:
        return None
    return (c.decision_time - c.price_time).total_seconds()


def _spread_pct(c: Candidate) -> float | None:
    bid, ask = finite(c.bid), finite(c.ask)
    if bid is None or ask is None or bid <= 0 or ask < bid:
        return None
    return (ask - bid) / ((ask + bid) / 2) * 100.0


def _size(c: Candidate, cfg: CommitteeConfig, capital: float) -> dict[str, float] | None:
    """Hypothetical position under the fixed policy (no leverage)."""
    price, stop = finite(c.price), finite(c.stop_loss)
    if price is None or stop is None or price <= 0 or stop <= 0 or stop == price:
        return None
    risk_usd = capital * cfg.risk_per_trade_pct / 100.0
    units = risk_usd / abs(price - stop)
    notional = units * price
    notional = min(notional, capital * cfg.max_exposure_pct / 100.0, capital)  # no leverage
    liquidity = finite(c.liquidity_usd)
    if liquidity is not None and liquidity > 0:
        notional = min(notional, liquidity * cfg.max_position_pct_of_liquidity / 100.0)
    return {"notional": notional, "units": notional / price, "risk_usd": notional / price * abs(price - stop)}


def _impact_pct(notional: float, c: Candidate, cfg: CommitteeConfig) -> float | None:
    liquidity = finite(c.liquidity_usd)
    if liquidity is None or liquidity <= 0:
        return None
    return cfg.slippage_impact_k * notional / liquidity * 100.0


def _costs_usd(notional: float, c: Candidate, cfg: CommitteeConfig) -> float:
    network = float(cfg.network_cost_usd.get(c.asset_class, 0.0))
    return 2 * notional * fee_pct(c, cfg) / 100.0 + 2 * network


# ------------------------------------------------------------------ 01 smart money / positioning
def smart_money(c: Candidate, cfg: CommitteeConfig, capital: float) -> RoleVote:
    flow, wallets = finite(c.smart_money_net_flow_usd), c.smart_money_wallets
    if flow is None:
        return _vote(1, "smart_money", Vote.ABSTAIN, "no verifiable flow/positioning data", uncertainty=1.0)
    aligned = flow > 0 if c.side == "long" else flow < 0
    if c.asset_class in TOKEN_CLASSES and (wallets or 0) < 3:
        return _vote(1, "smart_money", Vote.REJECT, f"flow from only {wallets or 0} wallets: not independent",
                     f"net_flow_usd={flow:.0f}")
    return _vote(1, "smart_money", Vote.APPROVE if aligned else Vote.REJECT,
                 "net flow agrees with the side" if aligned else "net flow opposes the side",
                 f"net_flow_usd={flow:.0f}", f"wallets={wallets}", ts=c.decision_time)


# ------------------------------------------------------------------ 02 developer / instrument check
def developer_check(c: Candidate, cfg: CommitteeConfig, capital: float) -> RoleVote:
    if c.asset_class in TOKEN_CLASSES:
        if c.contract_verified is None or c.creator_prior_rugs is None:
            return _vote(2, "developer_check", Vote.REJECT, "creator/contract history unavailable (critical)",
                         critical=True)
        if c.creator_prior_rugs > cfg.max_creator_rugs:
            return _vote(2, "developer_check", Vote.REJECT, f"creator linked to {c.creator_prior_rugs} prior rugs",
                         f"prior_tokens={c.creator_prior_tokens}", critical=True)
        if not c.contract_verified:
            return _vote(2, "developer_check", Vote.REJECT, "contract source not verified")
        return _vote(2, "developer_check", Vote.APPROVE, "verified contract, no linked rugs",
                     f"prior_tokens={c.creator_prior_tokens}")
    if c.instrument_listed is None:
        return _vote(2, "developer_check", Vote.ABSTAIN, "instrument listing unknown", uncertainty=1.0)
    if not c.instrument_listed:
        return _vote(2, "developer_check", Vote.REJECT, "instrument not listed on the operator's venue")
    return _vote(2, "developer_check", Vote.APPROVE, "instrument listed on the operator's venue")


# ------------------------------------------------------------------ 03 rug filter / market integrity
def rug_filter(c: Candidate, cfg: CommitteeConfig, capital: float) -> RoleVote:
    if c.asset_class in TOKEN_CLASSES:
        flags = {"transfer_restricted": c.transfer_restricted, "mint_authority_active": c.mint_authority_active,
                 "freeze_authority_active": c.freeze_authority_active}
        if any(v is None for v in flags.values()) or finite(c.holder_top10_pct) is None:
            return _vote(3, "rug_filter", Vote.REJECT, "contract authority/concentration data missing (critical)",
                         critical=True)
        bad = [k for k, v in flags.items() if v]
        if bad:
            return _vote(3, "rug_filter", Vote.REJECT, "unsafe contract behaviour: " + ", ".join(bad), critical=True)
        if float(c.holder_top10_pct) > cfg.max_top10_holder_pct:
            return _vote(3, "rug_filter", Vote.REJECT, f"top-10 holders own {c.holder_top10_pct:.0f}% of supply",
                         critical=True)
        single = finite(c.largest_holder_pct)
        if single is None:
            return _vote(3, "rug_filter", Vote.REJECT, "largest-holder share unknown (critical)", critical=True)
        if single > cfg.max_single_holder_pct:
            return _vote(3, "rug_filter", Vote.REJECT, f"one wallet holds {single:.0f}% of supply", critical=True)
        if cfg.require_lp_locked and c.lp_locked is not True:
            return _vote(3, "rug_filter", Vote.REJECT,
                         "LP not locked or burned" if c.lp_locked is False else "LP lock status unknown (counts as fail)",
                         critical=True)
        return _vote(3, "rug_filter", Vote.APPROVE, "no transfer restriction, authorities revoked, supply spread, LP locked",
                     f"top10={c.holder_top10_pct:.1f}%", f"largest={single:.1f}%")
    spread = _spread_pct(c)
    if spread is None:
        if c.data_integrity_ok is not None:
            return _vote(3, "rug_filter", Vote.APPROVE if c.data_integrity_ok else Vote.REJECT,
                         "price data validated" if c.data_integrity_ok else "price data failed validation",
                         uncertainty=0.4, critical=not c.data_integrity_ok)
        return _vote(3, "rug_filter", Vote.ABSTAIN, "no bid/ask to check market integrity", uncertainty=1.0)
    limit = cfg.max_spread_pct.get(c.asset_class, 0.2)
    ok = spread <= limit
    return _vote(3, "rug_filter", Vote.APPROVE if ok else Vote.REJECT,
                 "orderly market" if ok else "spread abnormally wide", f"spread={spread:.3f}% limit={limit}%")


# ------------------------------------------------------------------ 04 sentiment (X / news)
def sentiment(c: Candidate, cfg: CommitteeConfig, capital: float) -> RoleVote:
    posts = list(c.social_posts or [])
    if not posts:
        score = finite(c.sentiment_score)
        if score is None:
            return _vote(4, "x_sentiment", Vote.ABSTAIN, "no public posts or news sentiment", uncertainty=1.0)
        opposed = score <= -0.5 if c.side == "long" else score >= 0.5
        return _vote(4, "x_sentiment", Vote.REJECT if opposed else Vote.APPROVE,
                     f"news sentiment {score:+.2f} " + ("opposes the side" if opposed else "does not oppose the side"),
                     uncertainty=0.6)
    fresh = [p for p in posts if timedelta(0) <= c.decision_time - p.timestamp <= timedelta(hours=cfg.max_social_age_h)]
    future = [p for p in posts if p.timestamp > c.decision_time]
    if future:
        return _vote(4, "x_sentiment", Vote.REJECT, "posts dated after the decision time (lookahead/forged)",
                     *[f"{p.source} {p.timestamp.isoformat()}" for p in future[:3]], critical=True)
    if not fresh:
        return _vote(4, "x_sentiment", Vote.REJECT, f"all posts older than {cfg.max_social_age_h:g} h (stale)",
                     *[f"{p.source} {p.timestamp.isoformat()}" for p in posts[:3]])
    injected = [p for p in fresh if _INJECTION.search(p.text or "")]
    if injected:
        return _vote(4, "x_sentiment", Vote.REJECT, "posts contain instruction-like or script content (manipulation)",
                     *[f"{p.source}: {_short(p.text, 80)}" for p in injected[:3]], critical=True)
    texts = Counter(re.sub(r"\W+", " ", (p.text or "").lower()).strip() for p in fresh)
    dup_share = max(texts.values()) / len(fresh)
    hype = sum(1 for p in fresh if _HYPE.search(p.text or "")) / len(fresh)
    if len(fresh) >= 5 and dup_share >= 0.5:
        return _vote(4, "x_sentiment", Vote.REJECT, f"{dup_share:.0%} of posts are copies (coordinated)",
                     critical=True)
    if hype >= 0.5:
        return _vote(4, "x_sentiment", Vote.REJECT, f"{hype:.0%} of posts are guaranteed-return hype",
                     critical=True)
    sources = {p.source for p in fresh}
    if len(sources) < 2:
        return _vote(4, "x_sentiment", Vote.ABSTAIN, "a single source is not independent evidence",
                     uncertainty=0.7)
    return _vote(4, "x_sentiment", Vote.APPROVE, f"{len(fresh)} fresh posts from {len(sources)} sources, no manipulation markers",
                 *[f"{p.source} {p.timestamp.isoformat()} {p.url}" for p in fresh[:3]],
                 ts=max(p.timestamp for p in fresh), uncertainty=0.5)


# ------------------------------------------------------------------ 05 volume flow
def volume_flow(c: Candidate, cfg: CommitteeConfig, capital: float) -> RoleVote:
    volume, trades = finite(c.volume_24h_usd), c.trades_24h
    if c.asset_class == "crypto" and trades is None and volume is not None and volume > 0:
        return _vote(5, "volume_flow", Vote.APPROVE, "exchange volume present", f"volume={volume:.0f}",
                     uncertainty=0.4)
    if volume is None or trades is None:
        critical = c.asset_class in TOKEN_CLASSES
        return _vote(5, "volume_flow", Vote.REJECT if critical else Vote.ABSTAIN,
                     "volume/trade counts missing" + (" (critical for tokens)" if critical else ""),
                     uncertainty=1.0, critical=critical)
    if volume <= 0 or trades <= 0:
        return _vote(5, "volume_flow", Vote.REJECT, "no real trading activity", critical=True)
    if c.asset_class not in CRYPTO_CLASSES:
        # Exchange-reported FX/index/stock volume is not comparable to on-chain trade counts.
        return _vote(5, "volume_flow", Vote.APPROVE, "venue volume present", f"volume={volume:.0f}",
                     uncertainty=0.4)
    per_100k = trades / (volume / 100_000)
    reasons = []
    if per_100k < cfg.min_trades_per_100k_volume:
        reasons.append(f"only {per_100k:.1f} trades per $100k volume (wash-trading pattern)")
    liquidity = finite(c.liquidity_usd)
    if liquidity and volume / liquidity > cfg.max_volume_to_liquidity:
        reasons.append(f"24 h volume is {volume / liquidity:.0f}x pool depth (manufactured)")
    unique = c.unique_traders_24h
    if unique is not None and trades and unique / trades < cfg.min_unique_trader_ratio:
        reasons.append(f"{unique} unique traders for {trades} trades (few wallets cycling)")
    if reasons:
        return _vote(5, "volume_flow", Vote.REJECT, "; ".join(reasons), f"volume={volume:.0f}", f"trades={trades}",
                     critical=True)
    return _vote(5, "volume_flow", Vote.APPROVE, "volume consistent with trade count and depth",
                 f"volume={volume:.0f}", f"trades={trades}", f"unique={unique}")


# ------------------------------------------------------------------ 06 liquidity hunter
def liquidity_hunter(c: Candidate, cfg: CommitteeConfig, capital: float) -> RoleVote:
    liquidity = finite(c.liquidity_usd)
    minimum = cfg.min_liquidity_usd.get(c.asset_class)
    if c.asset_class in TOKEN_CLASSES:
        if c.pool_created_at is None:
            return _vote(6, "liquidity_hunter", Vote.REJECT, "pool age unknown (critical)", critical=True)
        age_min = (c.decision_time - c.pool_created_at).total_seconds() / 60.0
        if age_min < cfg.min_pool_age_minutes:
            return _vote(6, "liquidity_hunter", Vote.REJECT,
                         f"pool only {age_min:.0f} min old (< {cfg.min_pool_age_minutes:g})", critical=True)
    if minimum is not None:
        if liquidity is None and c.asset_class in TOKEN_CLASSES:
            return _vote(6, "liquidity_hunter", Vote.REJECT, "pool depth unknown (critical)", critical=True)
        if liquidity is None:
            minimum = None  # exchange-listed crypto: depth data optional, spread decides
    if minimum is not None:
        if liquidity < minimum:
            return _vote(6, "liquidity_hunter", Vote.REJECT, f"depth ${liquidity:,.0f} below ${minimum:,.0f}",
                         critical=c.asset_class in TOKEN_CLASSES)
    spread = _spread_pct(c)
    limit = cfg.max_spread_pct.get(c.asset_class, 0.2)
    if spread is not None and spread > limit:
        return _vote(6, "liquidity_hunter", Vote.REJECT, f"spread {spread:.3f}% above {limit}%")
    if minimum is None and spread is None:
        return _vote(6, "liquidity_hunter", Vote.ABSTAIN, "no depth or spread data", uncertainty=1.0)
    return _vote(6, "liquidity_hunter", Vote.APPROVE, "depth and spread acceptable",
                 f"liquidity={liquidity}", f"spread={spread if spread is None else round(spread, 4)}%")


# ------------------------------------------------------------------ 07 Telegram scanner / second source
def secondary_source(c: Candidate, cfg: CommitteeConfig, capital: float) -> RoleVote:
    p1, p2 = finite(c.price), finite(c.second_source_price)
    if p1 is None or p2 is None or c.second_source_time is None:
        return _vote(7, "telegram_scanner", Vote.ABSTAIN, "no independent second source with a timestamp",
                     uncertainty=1.0)
    age = (c.decision_time - c.second_source_time).total_seconds()
    if age < 0:
        return _vote(7, "telegram_scanner", Vote.REJECT, "second source dated after the decision (lookahead)")
    if age > cfg.max_price_age_s.get(c.asset_class, 60) * 2:
        return _vote(7, "telegram_scanner", Vote.REJECT, f"second source {age:.0f}s old (stale)")
    dev = abs(p1 - p2) / p1 * 100.0
    ok = dev <= cfg.max_cross_source_dev_pct
    return _vote(7, "telegram_scanner", Vote.APPROVE if ok else Vote.REJECT,
                 "sources agree" if ok else f"sources disagree by {dev:.2f}%",
                 f"p1={p1}", f"p2={p2}", ts=c.second_source_time)


# ------------------------------------------------------------------ 08 migration / event tracker
def migration_tracker(c: Candidate, cfg: CommitteeConfig, capital: float) -> RoleVote:
    pending = [e for e in (c.migration_events or []) if str(e.get("status", "")).lower() in {"pending", "unverified"}]
    if pending:
        return _vote(8, "migration_tracker", Vote.REJECT, "pool/token migration pending or unverified",
                     *[_short(e.get("description") or e) for e in pending[:2]], critical=True)
    minutes = finite(c.high_impact_event_minutes)
    if minutes is not None and abs(minutes) <= cfg.news_buffer_minutes:
        return _vote(8, "migration_tracker", Vote.REJECT, f"high-impact event {minutes:+.0f} min away",
                     critical=True)
    if c.asset_class in TOKEN_CLASSES or minutes is not None or c.migration_events:
        return _vote(8, "migration_tracker", Vote.APPROVE, "no pending migration or event in the window")
    return _vote(8, "migration_tracker", Vote.ABSTAIN, "event calendar unavailable", uncertainty=1.0)


# ------------------------------------------------------------------ 09 size calculator
def size_calculator(c: Candidate, cfg: CommitteeConfig, capital: float) -> RoleVote:
    size = _size(c, cfg, capital)
    if size is None:
        return _vote(9, "size_calculator", Vote.REJECT, "no valid price/stop to size against")
    costs = _costs_usd(size["notional"], c, cfg)
    if size["notional"] <= 0 or costs >= 0.5 * size["risk_usd"]:
        return _vote(9, "size_calculator", Vote.REJECT,
                     f"position ${size['notional']:.2f} cannot cover realistic costs ${costs:.2f}")
    return _vote(9, "size_calculator", Vote.APPROVE, "position within policy and liquidity caps",
                 f"notional=${size['notional']:.2f}", f"risk=${size['risk_usd']:.2f}", f"costs=${costs:.2f}")


# ------------------------------------------------------------------ 10 entry simulator
def entry_simulator(c: Candidate, cfg: CommitteeConfig, capital: float) -> RoleVote:
    price, stop, target = finite(c.price), finite(c.stop_loss), finite(c.target)
    size = _size(c, cfg, capital)
    if None in (price, stop, target) or size is None:
        return _vote(10, "entry_simulator", Vote.REJECT, "entry, stop or target missing")
    impact = _impact_pct(size["notional"], c, cfg)
    spread = _spread_pct(c) or 0.0
    adverse = (impact or 0.0) + spread / 2
    sign = 1 if c.side == "long" else -1
    fill = price * (1 + sign * adverse / 100.0)
    costs_per_unit = _costs_usd(size["notional"], c, cfg) / max(size["units"], 1e-12)
    reward = sign * (target - fill) - costs_per_unit
    risk = sign * (fill - stop) + costs_per_unit
    if risk <= 0 or reward <= 0:
        return _vote(10, "entry_simulator", Vote.REJECT, "after adverse slippage the trade has no edge",
                     f"fill={fill:.10g}")
    rr = reward / risk
    ok = rr >= cfg.min_rr_after_costs
    return _vote(10, "entry_simulator", Vote.APPROVE if ok else Vote.REJECT,
                 f"R:R after costs {rr:.2f}" + ("" if ok else f" < {cfg.min_rr_after_costs}"),
                 f"fill={fill:.10g}", f"adverse={adverse:.3f}%")


# ------------------------------------------------------------------ 11 exit simulator
def exit_simulator(c: Candidate, cfg: CommitteeConfig, capital: float) -> RoleVote:
    if c.transfer_restricted:
        return _vote(11, "exit_simulator", Vote.REJECT, "token cannot be sold (transfer restricted)", critical=True)
    if c.market_open is False:
        return _vote(11, "exit_simulator", Vote.REJECT, "market closed: no exit available")
    size = _size(c, cfg, capital)
    if size is None:
        return _vote(11, "exit_simulator", Vote.REJECT, "cannot size the exit")
    impact = _impact_pct(size["notional"], c, cfg)
    if impact is None:
        if c.asset_class in TOKEN_CLASSES:
            return _vote(11, "exit_simulator", Vote.REJECT, "exit depth unknown (critical)", critical=True)
        return _vote(11, "exit_simulator", Vote.APPROVE, "deep venue; exit cost = fees + spread",
                     f"costs=${_costs_usd(size['notional'], c, cfg):.2f}", uncertainty=0.3)
    ok = impact <= cfg.max_exit_impact_pct
    return _vote(11, "exit_simulator", Vote.APPROVE if ok else Vote.REJECT,
                 f"exit impact {impact:.2f}%" + ("" if ok else f" > {cfg.max_exit_impact_pct}% (exit infeasible)"),
                 f"costs=${_costs_usd(size['notional'], c, cfg):.2f}", critical=not ok)


# ------------------------------------------------------------------ 12 risk gate (hard veto)
def risk_gate(c: Candidate, cfg: CommitteeConfig, capital: float, *, context: dict[str, Any] | None = None,
              prior_votes: list[RoleVote] | None = None) -> RoleVote:
    """Hard deterministic veto. Besides its own checks it vetoes on every *critical* finding of the
    other roles (unsafe contract, linked rugs, wash trading, manipulation, pending migration,
    infeasible exit, missing critical data), because one deal-breaker must not be outvoted."""
    ctx = context or {}
    reasons = [f"{v.role}: {v.reason}" for v in (prior_votes or []) if v.critical]
    price = finite(c.price)
    age = _price_age_s(c)
    if price is None or price <= 0 or c.price_time is None:
        reasons.append("price missing")
    elif age is None or age < -5:
        reasons.append("price timestamp after the decision (lookahead)")
    elif age > cfg.max_price_age_s.get(c.asset_class, 60):
        reasons.append(f"price {age:.0f}s old (stale)")
    p2 = finite(c.second_source_price)
    if price and p2 and abs(price - p2) / price * 100.0 > cfg.max_cross_source_dev_pct:
        reasons.append("price sources disagree")
    if c.transfer_restricted:
        reasons.append("cannot sell")
    if c.asset_class in TOKEN_CLASSES:
        if c.mint_authority_active or c.freeze_authority_active:
            reasons.append("mint/freeze authority active")
        if c.side != "long":
            reasons.append("spot token: shorting not possible")
    minimum = cfg.min_liquidity_usd.get(c.asset_class)
    depth = finite(c.liquidity_usd)
    if minimum is not None and (depth is not None or c.asset_class in TOKEN_CLASSES) and (depth or 0) < minimum:
        reasons.append("liquidity below the hard floor")
    if c.market_open is False:
        reasons.append("market closed")
    if ctx.get("kill_switch"):
        reasons.append("kill switch on")
    if float(ctx.get("daily_loss_pct", 0.0) or 0.0) >= cfg.max_daily_loss_pct:
        reasons.append("daily loss limit reached")
    if float(ctx.get("open_exposure_pct", 0.0) or 0.0) >= cfg.max_exposure_pct:
        reasons.append("exposure limit reached")
    if reasons:
        return _vote(12, "risk_gate", Vote.REJECT, "VETO: " + "; ".join(reasons), ts=c.price_time)
    return _vote(12, "risk_gate", Vote.APPROVE, "within hard risk limits", f"price_age={age:.0f}s", ts=c.price_time)


ROLES: tuple[Callable[..., RoleVote], ...] = (
    smart_money, developer_check, rug_filter, sentiment, volume_flow, liquidity_hunter,
    secondary_source, migration_tracker, size_calculator, entry_simulator, exit_simulator,
)
