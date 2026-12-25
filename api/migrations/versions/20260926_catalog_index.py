"""Index published products per store for the public catalog."""

from alembic import op

revision = "20260926catalog"
down_revision = "20260926authlimit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_products_store_published_id", "products", ["store_id", "published", "id"])


def downgrade() -> None:
    op.drop_index("ix_products_store_published_id", table_name="products")
