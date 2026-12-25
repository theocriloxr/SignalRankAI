"""Economic calendar history: keep released figures (10 Dec 2026).

Owner request: get as much data as possible from Forex Factory. The news sync kept only
title/currency/impact/time and deleted events two days after release, so the forecast,
previous and actual figures (and the history needed to learn how releases move prices,
point in time) were thrown away every week. These nullable columns hold them; the sync
now upserts them and keeps history (``NEWS_EVENT_RETENTION_DAYS``, default 3650).

Revision ID: 0064_economic_event_history
Revises: 0063_user_trade_ideas
"""
from alembic import op

revision = "0064_economic_event_history"
down_revision = "0063_user_trade_ideas"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE economic_events ADD COLUMN IF NOT EXISTS forecast VARCHAR(32)")
    op.execute("ALTER TABLE economic_events ADD COLUMN IF NOT EXISTS previous VARCHAR(32)")
    op.execute("ALTER TABLE economic_events ADD COLUMN IF NOT EXISTS actual VARCHAR(32)")
    op.execute("ALTER TABLE economic_events ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP WITHOUT TIME ZONE")


def downgrade() -> None:
    for column in ("updated_at", "actual", "previous", "forecast"):
        op.execute(f"ALTER TABLE economic_events DROP COLUMN IF EXISTS {column}")
