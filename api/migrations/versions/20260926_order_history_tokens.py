"""Add emailed buyer order-history link tokens."""

from alembic import op
import sqlalchemy as sa

revision = "20260926history"
down_revision = "20260926authlimit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "order_history_tokens",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_order_history_tokens_store_id", "order_history_tokens", ["store_id"])
    op.create_index("ix_order_history_tokens_expires_at", "order_history_tokens", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_order_history_tokens_expires_at", table_name="order_history_tokens")
    op.drop_index("ix_order_history_tokens_store_id", table_name="order_history_tokens")
    op.drop_table("order_history_tokens")
