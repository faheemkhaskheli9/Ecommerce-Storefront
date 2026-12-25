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
    with op.batch_alter_table("order_items") as batch_op:
        batch_op.add_column(sa.Column("variant_id", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            "fk_order_items_variant_id_product_variants",
            "product_variants",
            ["variant_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("order_items") as batch_op:
        batch_op.drop_constraint("fk_order_items_variant_id_product_variants", type_="foreignkey")
        batch_op.drop_column("variant_id")
    op.drop_index("ix_product_variants_product_id", table_name="product_variants")
    op.drop_table("product_variants")
