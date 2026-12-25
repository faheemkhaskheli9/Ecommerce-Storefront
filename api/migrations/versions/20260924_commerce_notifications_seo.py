"""Add store commerce settings, order totals and merchant notifications."""

from alembic import op
import sqlalchemy as sa

revision = "20260924commerce"
down_revision = ("8e7ac451d210", "8e91b4a63c20")
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name, column in [
        ("shipping_fee", sa.Column("shipping_fee", sa.Numeric(10, 2), nullable=False, server_default="0.00")),
        ("tax_rate", sa.Column("tax_rate", sa.Numeric(5, 2), nullable=False, server_default="0.00")),
        ("discount_code", sa.Column("discount_code", sa.String(32), nullable=True)),
        ("discount_percent", sa.Column("discount_percent", sa.Numeric(5, 2), nullable=False, server_default="0.00")),
        ("seo_title", sa.Column("seo_title", sa.String(70), nullable=False, server_default="")),
        ("seo_description", sa.Column("seo_description", sa.String(160), nullable=False, server_default="")),
    ]:
        op.add_column("stores", column)
    for column in [
        sa.Column("subtotal", sa.Numeric(10, 2), nullable=False, server_default="0.00"),
        sa.Column("shipping", sa.Numeric(10, 2), nullable=False, server_default="0.00"),
        sa.Column("tax", sa.Numeric(10, 2), nullable=False, server_default="0.00"),
        sa.Column("discount", sa.Numeric(10, 2), nullable=False, server_default="0.00"),
        sa.Column("currency", sa.String(3), nullable=False, server_default="USD"),
    ]:
        op.add_column("orders", column)
    op.create_table(
        "notifications",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False),
        sa.Column("order_id", sa.Integer(), sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=True),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("is_read", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_notifications_store_id", "notifications", ["store_id"])
    op.create_index("ix_notifications_is_read", "notifications", ["is_read"])


def downgrade() -> None:
    op.drop_index("ix_notifications_is_read", table_name="notifications")
    op.drop_index("ix_notifications_store_id", table_name="notifications")
    op.drop_table("notifications")
    for name in ("currency", "discount", "tax", "shipping", "subtotal"):
        op.drop_column("orders", name)
    for name in ("seo_description", "seo_title", "discount_percent", "discount_code", "tax_rate", "shipping_fee"):
        op.drop_column("stores", name)
