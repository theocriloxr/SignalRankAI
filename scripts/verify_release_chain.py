"""Hermetic verification of the complete current Alembic release chain."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_HEAD = os.getenv("EXPECTED_ALEMBIC_HEAD", "0065_time_window_indexes")


def main() -> int:
    cfg = Config(str(ROOT / "alembic.ini"))
    script = ScriptDirectory.from_config(cfg)
    heads = list(script.get_heads())
    if heads != [EXPECTED_HEAD]:
        raise SystemExit(f"ALEMBIC_HEAD_BLOCKED expected={[EXPECTED_HEAD]} actual={heads}")

    env = os.environ.copy()
    env["DATABASE_MIGRATION_URL"] = "postgresql+psycopg2://cleanroom:cleanroom@localhost/cleanroom"
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head", "--sql"],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=180,
        check=False,
    )
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        raise SystemExit(f"ALEMBIC_OFFLINE_RENDER_BLOCKED exit={proc.returncode}")

    rendered = proc.stdout
    required = (
        "0045_mt5_credential_retirement",
        "credential_format",
        "trg_trading_account_ledger_immutable",
        "0046_decision_log",
        "CREATE TABLE IF NOT EXISTS decision_log",
        "0047_event_outbox",
        "0048_runtime_schema_bridge",
        "0049_research_trial_ledger",
        "0050_profile_health_index",
        "0051_strategy_health_baselines",
        "0052_research_dataset_snapshots",
        "0053_research_market_inputs",
        "0054_shadow_pending_index",
        "0055_user_renewal_default",
        "0056_ai_usage_ledger",
        "CREATE TABLE ai_usage_ledger",
        "ai_usage_ledger_is_append_only",
        "0057_expectancy_shadow_index",
        "ix_decision_log_expectancy_shadow_created",
        "expectancy_shadow_index_invalid_or_definition_mismatch",
        "0058_exclude_no_trade_outcomes",
        "migration_0058_exclude_no_trade_outcomes",
        "degenerate_stop_abs_r_gt_10",
        "0059_close_pending_terminal",
        "migration_0059_close_pending_terminal",
        "0060_notification_channels",
        "CREATE TABLE IF NOT EXISTS notification_channel_deliveries",
        "0061_tracked_shadow_index",
        "ix_decision_log_tracked_id",
        "tracked_shadow_index_invalid_or_definition_mismatch",
        "0062_candidate_shadow_index",
        "ix_ml_rejected_candidate_shadow",
        "candidate_shadow_index_invalid_or_definition_mismatch",
        "0063_user_trade_ideas",
        "CREATE TABLE IF NOT EXISTS user_trade_ideas",
        "0064_economic_event_history",
        "ALTER TABLE economic_events ADD COLUMN IF NOT EXISTS actual",
        "0065_time_window_indexes",
        "ix_outcomes_closed_at",
        "ix_ml_shadow_predictions_model_created",
        "ALTER TABLE users ALTER COLUMN auto_renew SET DEFAULT FALSE",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_decision_log_ml_pending_created",
        "shadow_pending_index_invalid_or_definition_mismatch",
        "CREATE TABLE research_market_inputs",
        "research_market_inputs_immutable",
        "research_market_inputs_no_truncate",
        "CREATE TABLE research_dataset_snapshots",
        "research_dataset_snapshots_immutable",
        "research_dataset_snapshots_no_truncate",
        "CREATE TABLE strategy_health_baselines",
        "CREATE TABLE strategy_health_events",
        "ix_adaptive_evidence_profile_signal",
        "reject_research_evidence_mutation",
        "CREATE TABLE IF NOT EXISTS event_outbox",
        "ix_event_outbox_claim",
    )
    missing = [marker for marker in required if marker not in rendered]
    if missing:
        raise SystemExit("ALEMBIC_OFFLINE_RENDER_BLOCKED missing=" + ",".join(missing))

    print(f"ALEMBIC_RELEASE_CHAIN_PASS head={EXPECTED_HEAD} required_markers={len(required)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
