"""Append-only inventory adjustment ledger for product and variant stock changes."""

from alembic import op
import sqlalchemy as sa

revision = "20260926invlog"
down_revision = "20260926authlimit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "inventory_adjustments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("products.id", ondelete="CASCADE"), nullable=False),
        sa.Column("variant_id", sa.Integer(), sa.ForeignKey("product_variants.id", ondelete="CASCADE"), nullable=True),
        sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("order_id", sa.Integer(), sa.ForeignKey("orders.id", ondelete="SET NULL"), nullable=True),
        sa.Column("reason", sa.String(16), nullable=False),
        sa.Column("change", sa.Integer(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_inventory_adjustments_store_id", "inventory_adjustments", ["store_id"])
    op.create_index("ix_inventory_adjustments_product_id", "inventory_adjustments", ["product_id"])


def downgrade() -> None:
    op.drop_index("ix_inventory_adjustments_product_id", table_name="inventory_adjustments")
    op.drop_index("ix_inventory_adjustments_store_id", table_name="inventory_adjustments")
    op.drop_table("inventory_adjustments")
