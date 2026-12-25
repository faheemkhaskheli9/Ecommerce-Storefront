"""Let a store turn off storefront analytics, and index the funnel queries."""

from alembic import op
import sqlalchemy as sa

revision = "20260927analytics"
down_revision = "20260927catalogidx"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # On by default: every existing store already has events the dashboard funnel reads.
    with op.batch_alter_table("stores") as batch:
        batch.add_column(sa.Column("analytics_enabled", sa.Boolean(), nullable=False, server_default=sa.true()))
    # The funnel counts and the top-viewed list both filter store + type over a date range.
    op.create_index("ix_storefront_events_store_type_created", "storefront_events", ["store_id", "event_type", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_storefront_events_store_type_created", table_name="storefront_events")
    with op.batch_alter_table("stores") as batch:
        batch.drop_column("analytics_enabled")
