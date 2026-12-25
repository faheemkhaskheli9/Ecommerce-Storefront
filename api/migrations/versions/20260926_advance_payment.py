"""Advance (partial) prepayment by bank transfer or Raast, verified manually by the merchant."""

from alembic import op
import sqlalchemy as sa


revision = "20260926advance"
down_revision = "20260926authlimit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("stores") as batch:
        batch.add_column(sa.Column("advance_payment_instructions", sa.String(length=1000), nullable=False, server_default=""))
        batch.add_column(sa.Column("advance_mode", sa.String(length=10), nullable=False, server_default="off"))
        batch.add_column(sa.Column("advance_value", sa.Numeric(10, 2), nullable=False, server_default="0"))
        batch.add_column(sa.Column("advance_min_order_total", sa.Numeric(10, 2), nullable=False, server_default="0"))

    with op.batch_alter_table("orders") as batch:
        batch.add_column(sa.Column("advance_due", sa.Numeric(10, 2), nullable=False, server_default="0"))
        batch.add_column(sa.Column("advance_instructions", sa.String(length=1000), nullable=False, server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("orders") as batch:
        batch.drop_column("advance_instructions")
        batch.drop_column("advance_due")

    with op.batch_alter_table("stores") as batch:
        batch.drop_column("advance_min_order_total")
        batch.drop_column("advance_value")
        batch.drop_column("advance_mode")
        batch.drop_column("advance_payment_instructions")
