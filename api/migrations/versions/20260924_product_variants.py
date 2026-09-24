"""Add per-variant stock and price overrides."""
from alembic import op
import sqlalchemy as sa

revision = "20260924variants"
down_revision = "20260924lookup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "product_variants",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("products.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("sku", sa.String(64), nullable=True),
        sa.Column("price", sa.Numeric(10, 2), nullable=True),
        sa.Column("inventory", sa.Integer(), nullable=False, server_default="0"),
        sa.UniqueConstraint("product_id", "sku"),
        sa.UniqueConstraint("product_id", "name"),
    )
    op.create_index("ix_product_variants_product_id", "product_variants", ["product_id"])
    op.add_column("order_items", sa.Column("variant_id", sa.Integer(), sa.ForeignKey("product_variants.id", ondelete="SET NULL"), nullable=True))


def downgrade() -> None:
    op.drop_column("order_items", "variant_id")
    op.drop_index("ix_product_variants_product_id", table_name="product_variants")
    op.drop_table("product_variants")
