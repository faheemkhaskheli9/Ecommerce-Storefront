"""Add buyer return requests with a merchant resolution and its own refund state."""

from alembic import op
import sqlalchemy as sa

revision = "20260927returns"
down_revision = "20260927analytics"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0 days = returns off, so existing shops keep today's behaviour until they publish a policy.
    with op.batch_alter_table("stores") as batch:
        batch.add_column(sa.Column("return_window_days", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("return_policy", sa.String(length=1000), nullable=False, server_default=""))
    op.create_table(
        "return_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("order_id", sa.Integer(), sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("reason", sa.String(length=32), nullable=False),
        sa.Column("notes", sa.String(length=1000), nullable=False, server_default=""),
        sa.Column("status", sa.String(length=12), nullable=False, server_default="requested", index=True),
        sa.Column("resolution", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("refund_status", sa.String(length=12), nullable=False, server_default="none"),
        sa.Column("restocked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("resolved_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, index=True),
        sa.UniqueConstraint("order_id", name="uq_return_requests_order"),
    )


def downgrade() -> None:
    op.drop_table("return_requests")
    with op.batch_alter_table("stores") as batch:
        batch.drop_column("return_policy")
        batch.drop_column("return_window_days")
