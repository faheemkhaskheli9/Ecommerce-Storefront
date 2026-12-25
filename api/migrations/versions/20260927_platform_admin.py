"""Add store/account suspension, abuse reports, and platform-scoped audit rows."""

from alembic import op
import sqlalchemy as sa

revision = "20260927platformadmin"
down_revision = "20260927customers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("users", "stores"):
        with op.batch_alter_table(table) as batch:
            batch.add_column(sa.Column("suspended_at", sa.DateTime(timezone=True), nullable=True))
            batch.add_column(sa.Column("suspension_reason", sa.String(200), nullable=False, server_default=""))

    # Platform-admin actions are not scoped to one tenant, so the audit trail must allow a null store.
    with op.batch_alter_table("audit_logs") as batch:
        batch.alter_column("store_id", existing_type=sa.Integer(), nullable=True)

    op.create_table(
        "abuse_reports",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("products.id", ondelete="SET NULL"), nullable=True),
        sa.Column("reporter_email", sa.String(254), nullable=False, server_default=""),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("details", sa.String(1000), nullable=False, server_default=""),
        sa.Column("status", sa.String(12), nullable=False, server_default="open"),
        sa.Column("resolution", sa.String(500), nullable=False, server_default=""),
        sa.Column("resolved_by_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_abuse_reports_store_id", "abuse_reports", ["store_id"])
    op.create_index("ix_abuse_reports_status", "abuse_reports", ["status"])
    op.create_index("ix_abuse_reports_created_at", "abuse_reports", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_abuse_reports_created_at", table_name="abuse_reports")
    op.drop_index("ix_abuse_reports_status", table_name="abuse_reports")
    op.drop_index("ix_abuse_reports_store_id", table_name="abuse_reports")
    op.drop_table("abuse_reports")
    op.execute("DELETE FROM audit_logs WHERE store_id IS NULL")
    with op.batch_alter_table("audit_logs") as batch:
        batch.alter_column("store_id", existing_type=sa.Integer(), nullable=False)
    for table in ("stores", "users"):
        with op.batch_alter_table(table) as batch:
            batch.drop_column("suspension_reason")
            batch.drop_column("suspended_at")
