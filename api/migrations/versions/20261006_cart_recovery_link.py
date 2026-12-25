"""Signed recovery link that restores a reminded bag on another device (issue #46)."""

from alembic import op
import sqlalchemy as sa


revision = "20261006cartrecovery"
down_revision = "20261005cartremindermsg"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Null for bags reminded before this release: their emails only link to the shop.
    with op.batch_alter_table("abandoned_carts") as batch:
        batch.add_column(sa.Column("recovery_token_hash", sa.String(64), nullable=True))
        batch.create_unique_constraint("uq_abandoned_carts_recovery_token_hash", ["recovery_token_hash"])


def downgrade() -> None:
    with op.batch_alter_table("abandoned_carts") as batch:
        batch.drop_constraint("uq_abandoned_carts_recovery_token_hash", type_="unique")
        batch.drop_column("recovery_token_hash")
