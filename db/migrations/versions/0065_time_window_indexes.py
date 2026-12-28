"""Time-window indexes for outcomes and replay evidence (28 Dec 2026).

* ``outcomes (closed_at)``: about 40 places filter or sort on it and no index led with it. On
  production the table was read in full 44,082 times; 59 of 13,025 rows fall in the last 60 days.
* ``ml_shadow_predictions (model_name, created_at)``: the replay evidence and daily-pick reads want
  one model and one time window. The model_name index alone walks every replay row ever stored
  (50-60k added per day).

Built CONCURRENTLY; index only, no data change.

Revision ID: 0065_time_window_indexes
Revises: 0064_economic_event_history
"""
from alembic import op

revision = "0065_time_window_indexes"
down_revision = "0064_economic_event_history"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_outcomes_closed_at", "outcomes", "(closed_at)"),
    ("ix_ml_shadow_predictions_model_created", "ml_shadow_predictions", "(model_name, created_at)"),
)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, table, columns in INDEXES:
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} {columns}")
            op.execute(
                f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_index WHERE indexrelid = to_regclass('{name}') "  # nosec B608 - fixed names above
                f"AND indrelid = '{table}'::regclass AND indisvalid AND indisready) "
                f"THEN RAISE EXCEPTION '{name}_invalid'; END IF; END $$"
            )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name, _table, _columns in reversed(INDEXES):
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
