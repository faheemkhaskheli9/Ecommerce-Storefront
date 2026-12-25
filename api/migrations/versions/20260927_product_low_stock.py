"""Per-product low-stock alert level; NULL falls back to the store-wide level."""

from alembic import op
import sqlalchemy as sa


revision = "20260927prodlow"
down_revision = "20260927returns"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("products") as batch:
        batch.add_column(sa.Column("low_stock_threshold", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("products") as batch:
        batch.drop_column("low_stock_threshold")
