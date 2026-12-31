"""Committee thresholds. Freeze them (hash) before an untouched test period; a replay of the test
period refuses to run when the thresholds changed after the freeze."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

REQUIRED_APPROVALS = 10
ROLE_COUNT = 12


@dataclass(frozen=True)
class CommitteeConfig:
    required_approvals: int = REQUIRED_APPROVALS
    # Freshness (seconds) of the price the committee looks at, by asset class.
    max_price_age_s: dict = field(default_factory=lambda: {
        "memecoin": 60, "crypto": 30, "forex": 60, "commodity": 120, "index": 120, "stock": 120})
    max_social_age_h: float = 6.0          # older posts are stale for sentiment
    max_cross_source_dev_pct: float = 1.0  # two price sources must agree
    min_liquidity_usd: dict = field(default_factory=lambda: {
        "memecoin": 50_000, "crypto": 1_000_000})  # crypto: enforced only when depth data is supplied
    max_spread_pct: dict = field(default_factory=lambda: {
        "memecoin": 3.0, "crypto": 0.3, "forex": 0.05, "commodity": 0.15, "index": 0.1, "stock": 0.2})
    max_top10_holder_pct: float = 35.0
    max_single_holder_pct: float = 10.0        # one wallet above 10 % can dump the price
    require_lp_locked: bool = True             # unknown LP status fails, never passes
    min_pool_age_minutes: float = 10.0
    max_creator_rugs: int = 0
    min_trades_per_100k_volume: float = 20.0   # wash-trading check: too few trades for the volume
    max_volume_to_liquidity: float = 50.0      # 24 h volume beyond 50x pool depth looks manufactured
    min_unique_trader_ratio: float = 0.15      # unique traders / trades
    max_position_pct_of_liquidity: float = 1.0
    max_exit_impact_pct: float = 3.0
    min_rr_after_costs: float = 1.2
    news_buffer_minutes: float = 60.0
    # Paper ledger policy (virtual capital, no leverage).
    risk_per_trade_pct: float = 1.0
    max_exposure_pct: float = 10.0
    fee_pct: dict = field(default_factory=lambda: {    # per side: DEX swap fee / exchange / broker commission
        "memecoin": 0.3, "crypto": 0.1, "forex": 0.003, "commodity": 0.01, "index": 0.01, "stock": 0.05})
    network_cost_usd: dict = field(default_factory=lambda: {"memecoin": 0.50, "crypto": 0.0})
    slippage_impact_k: float = 1.0             # price impact = k * size / liquidity (adverse)
    failed_tx_rate: float = 0.05               # deterministic, seeded; failed tx still pays network cost
    max_daily_loss_pct: float = 3.0

    def to_json(self) -> dict:
        return asdict(self)

    def hash(self) -> str:
        return hashlib.sha256(json.dumps(self.to_json(), sort_keys=True).encode()).hexdigest()[:16]


DEFAULT = CommitteeConfig()


def freeze(config: CommitteeConfig, path: str | Path, *, frozen_before: str) -> dict:
    """Record the threshold hash and the start of the untouched test period."""
    record = {"config_hash": config.hash(), "frozen_before": frozen_before, "config": config.to_json()}
    Path(path).write_text(json.dumps(record, indent=2, sort_keys=True))
    return record


def check_frozen(config: CommitteeConfig, path: str | Path) -> dict:
    record = json.loads(Path(path).read_text())
    if record.get("config_hash") != config.hash():
        raise ValueError(f"thresholds changed after the freeze: frozen {record.get('config_hash')} "
                         f"!= current {config.hash()}; the test period result would not be out-of-sample")
    return record
