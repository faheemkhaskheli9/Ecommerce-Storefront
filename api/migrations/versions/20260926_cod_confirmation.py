"""Auto-cancel window for unconfirmed cash-on-delivery orders."""

from alembic import op
import sqlalchemy as sa

revision = "20260926codconfirm"
down_revision = "20260926authlimit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("stores") as batch:
        batch.add_column(sa.Column("unconfirmed_cancel_hours", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("stores") as batch:
        batch.drop_column("unconfirmed_cancel_hours")
