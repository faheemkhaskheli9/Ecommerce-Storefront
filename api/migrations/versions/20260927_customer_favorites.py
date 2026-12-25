"""Add saved products (wishlist) synced to a customer account."""

from alembic import op
import sqlalchemy as sa

revision = "20260927favorites"
down_revision = "20260927reviewreply"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "customer_favorites",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("customer_id", sa.Integer(), sa.ForeignKey("customers.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("product_id", sa.Integer(), sa.ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("customer_id", "product_id"),
    )


def downgrade() -> None:
    op.drop_table("customer_favorites")
