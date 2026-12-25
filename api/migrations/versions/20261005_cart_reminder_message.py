"""Let a store write the opening of its abandoned-cart reminder email (issue #46)."""

from alembic import op
import sqlalchemy as sa


revision = "20261005cartremindermsg"
down_revision = "20261004cartreminders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Empty keeps the fixed text existing stores have been sending.
    with op.batch_alter_table("stores") as batch:
        batch.add_column(sa.Column("cart_reminder_message", sa.String(500), nullable=False, server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("stores") as batch:
        batch.drop_column("cart_reminder_message")
