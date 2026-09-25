"""Add a per-store low-stock alert threshold."""
from alembic import op
import sqlalchemy as sa

revision = "20260925lowstock"
down_revision = "20260924msgsec"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("stores") as batch:
        batch.add_column(sa.Column("low_stock_threshold", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("stores") as batch:
        batch.drop_column("low_stock_threshold")
