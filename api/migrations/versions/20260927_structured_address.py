"""Optional structured address parts (country, region, city, postal code) on orders and saved addresses."""

from alembic import op
import sqlalchemy as sa


revision = "20260927structaddr"
down_revision = "20260927prodlow"
branch_labels = None
depends_on = None

TABLES = ("orders", "customer_addresses")


def upgrade() -> None:
    for table in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.add_column(sa.Column("country", sa.String(2), nullable=True))
            batch.add_column(sa.Column("region", sa.String(100), nullable=True))
            batch.add_column(sa.Column("city", sa.String(100), nullable=True))
            batch.add_column(sa.Column("postal_code", sa.String(20), nullable=True))


def downgrade() -> None:
    for table in reversed(TABLES):
        with op.batch_alter_table(table) as batch:
            batch.drop_column("postal_code")
            batch.drop_column("city")
            batch.drop_column("region")
            batch.drop_column("country")
