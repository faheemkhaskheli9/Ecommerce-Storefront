"""Add an optional review headline and a merchant reply to product reviews."""

from alembic import op
import sqlalchemy as sa

revision = "20260927reviewreply"
down_revision = "20260927platformadmin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Empty string means "not given": keeps the columns non-null without a nullable/blank distinction to reason about.
    with op.batch_alter_table("product_reviews") as batch:
        batch.add_column(sa.Column("title", sa.String(80), nullable=False, server_default=""))
        batch.add_column(sa.Column("reply", sa.String(1000), nullable=False, server_default=""))
        batch.add_column(sa.Column("replied_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("product_reviews") as batch:
        batch.drop_column("replied_at")
        batch.drop_column("reply")
        batch.drop_column("title")
