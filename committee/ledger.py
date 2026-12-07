"""Paper ledger: hypothetical fills only. Nothing here can reach a broker, wallet or chain.

Costs are always applied: fees on both sides, a network cost per transaction (also paid when the
transaction fails), adverse slippage from spread plus liquidity impact on entry and exit, and failed
exits (an unsellable or drained pool leaves the position worth zero). No leverage. Entries that cannot
cover realistic costs are skipped, not forced.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

from committee.config import CommitteeConfig
from committee.models import Candidate, finite, utc
from committee.roles import _size, _spread_pct, fee_pct


@dataclass
class Trade:
    identifier: str
    entry_time: str
    side: str
    notional: float
    entry_fill: float
    exit_fill: float | None = None
    exit_time: str | None = None
    exit_reason: str = ""
    costs: float = 0.0
    net_pnl: float = 0.0
    failed_tx: bool = False
    failed_exit: bool = False
    synthetic: bool = True

    def to_json(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class PaperLedger:
    starting_capital: float
    config: CommitteeConfig
    balance: float = 0.0
    trades: list[Trade] = field(default_factory=list)
    equity_curve: list[tuple[str, float]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.balance = float(self.starting_capital)

    def _tx_fails(self, identifier: str) -> bool:
        """Deterministic (seeded by the identifier) so every replay is reproducible."""
        h = int(hashlib.sha256(identifier.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
        return h < self.config.failed_tx_rate

    def simulate(self, c: Candidate, path: list[dict[str, Any]]) -> Trade | None:
        """Open at the decision bar, walk the path bar by bar, close on stop/target/end."""
        cfg = self.config
        size = _size(c, cfg, self.balance)
        price, stop, target = finite(c.price), finite(c.stop_loss), finite(c.target)
        if size is None or price is None or stop is None or target is None or self.balance <= 0:
            return None
        network = float(cfg.network_cost_usd.get(c.asset_class, 0.0))
        notional = size["notional"]
        fee = fee_pct(c, cfg)
        if notional <= 0 or 2 * (notional * fee / 100.0 + network) >= 0.5 * size["risk_usd"]:
            return None  # cannot cover realistic costs: skipped, never forced
        sign = 1 if c.side == "long" else -1
        spread_half = (_spread_pct(c) or 0.0) / 2
        liquidity = finite(c.liquidity_usd)
        entry_impact = cfg.slippage_impact_k * notional / liquidity * 100.0 if liquidity else 0.0
        entry_fill = price * (1 + sign * (spread_half + entry_impact) / 100.0)
        trade = Trade(c.identifier, c.decision_time.isoformat(), c.side, notional, entry_fill, synthetic=c.synthetic)
        if self._tx_fails(c.identifier):
            trade.failed_tx = True
            trade.costs = network
            trade.net_pnl = -network
            trade.exit_reason = "entry transaction failed (network cost paid)"
            self._book(trade, c.decision_time.isoformat())
            return trade
        units = notional / entry_fill
        exit_price, exit_time, reason, exit_liq, sellable = None, None, "end_of_data", liquidity, True
        for bar in path:
            t = utc(bar.get("t"))
            if t is None or t <= c.decision_time:
                continue  # only bars after the decision can fill (no lookahead)
            high, low, close = finite(bar.get("high")), finite(bar.get("low")), finite(bar.get("close"))
            if high is None or low is None or close is None:
                continue
            exit_liq = finite(bar.get("exit_liquidity_usd")) if bar.get("exit_liquidity_usd") is not None else exit_liq
            sellable = bool(bar.get("sellable", True))
            hit_stop = low <= stop if sign > 0 else high >= stop
            hit_target = high >= target if sign > 0 else low <= target
            if hit_stop:  # stop first when both are inside one bar (conservative)
                exit_price, exit_time, reason = stop, t, "stop"
                break
            if hit_target:
                exit_price, exit_time, reason = target, t, "target"
                break
            exit_price, exit_time = close, t
        if exit_price is None:
            exit_price, exit_time, reason = price, c.decision_time, "no_data_after_entry"
        if not sellable or (exit_liq is not None and exit_liq <= 0):
            trade.failed_exit = True
            proceeds = 0.0
            exit_fill = 0.0
            reason = f"{reason}: exit failed (unsellable or drained pool), position written off"
        else:
            exit_notional = units * exit_price
            exit_impact = (cfg.slippage_impact_k * exit_notional / exit_liq * 100.0) if exit_liq else 0.0
            exit_fill = exit_price * (1 - sign * (spread_half + exit_impact) / 100.0)
            proceeds = units * exit_fill if sign > 0 else units * (2 * entry_fill - exit_fill)
        fees = notional * fee / 100.0 + max(proceeds, 0.0) * fee / 100.0
        costs = fees + 2 * network
        trade.exit_fill = exit_fill
        trade.exit_time = exit_time.isoformat() if hasattr(exit_time, "isoformat") else str(exit_time)
        trade.exit_reason = reason
        trade.costs = costs
        trade.net_pnl = proceeds - notional - costs
        self._book(trade, trade.exit_time)
        return trade

    def _book(self, trade: Trade, when: str) -> None:
        self.balance += trade.net_pnl
        self.trades.append(trade)
        self.equity_curve.append((when, self.balance))

    def max_drawdown_pct(self) -> float:
        peak, worst = self.starting_capital, 0.0
        for _when, equity in self.equity_curve:
            peak = max(peak, equity)
            if peak > 0:
                worst = max(worst, (peak - equity) / peak * 100.0)
        return worst
