"""Index the catalog's price sort and category filter."""

from alembic import op

revision = "20260927catalogidx"
down_revision = "20260927favorites"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_products_store_published_price", ["store_id", "published", "price"]),
    ("ix_products_store_published_category", ["store_id", "published", "category"]),
)


def upgrade() -> None:
    for name, columns in INDEXES:
        op.create_index(name, "products", columns)


def downgrade() -> None:
    for name, _ in INDEXES:
        op.drop_index(name, table_name="products")
