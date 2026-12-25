"""Add courier and tracking number to orders."""

from alembic import op
import sqlalchemy as sa


revision = "20260926tracking"
down_revision = "20260926authlimit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("orders") as batch:
        batch.add_column(sa.Column("courier", sa.String(length=60), nullable=True))
        batch.add_column(sa.Column("tracking_number", sa.String(length=80), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("orders") as batch:
        batch.drop_column("tracking_number")
        batch.drop_column("courier")
