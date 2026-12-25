"""Store hashed order lookup attempts for abuse throttling."""

from alembic import op
import sqlalchemy as sa

revision = "20260924lookup"
down_revision = "20260924reset"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "order_lookup_attempts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False),
        sa.Column("client_hash", sa.String(64), nullable=False),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_order_lookup_attempts_store_id", "order_lookup_attempts", ["store_id"])
    op.create_index("ix_order_lookup_attempts_client_hash", "order_lookup_attempts", ["client_hash"])
    op.create_index("ix_order_lookup_attempts_attempted_at", "order_lookup_attempts", ["attempted_at"])
    op.create_index("ix_order_lookup_attempts_scope_time", "order_lookup_attempts", ["store_id", "client_hash", "attempted_at"])


def downgrade() -> None:
    op.drop_index("ix_order_lookup_attempts_scope_time", table_name="order_lookup_attempts")
    op.drop_index("ix_order_lookup_attempts_attempted_at", table_name="order_lookup_attempts")
    op.drop_index("ix_order_lookup_attempts_client_hash", table_name="order_lookup_attempts")
    op.drop_index("ix_order_lookup_attempts_store_id", table_name="order_lookup_attempts")
    op.drop_table("order_lookup_attempts")
