"""Let a store turn off abandoned-cart reminder emails (issue #46)."""

from alembic import op
import sqlalchemy as sa


revision = "20261004cartreminders"
down_revision = "20261003imageimport"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # On by default: existing stores have been sending reminders since v1.
    with op.batch_alter_table("stores") as batch:
        batch.add_column(sa.Column("cart_reminders_enabled", sa.Boolean(), nullable=False, server_default=sa.true()))


def downgrade() -> None:
    with op.batch_alter_table("stores") as batch:
        batch.drop_column("cart_reminders_enabled")
