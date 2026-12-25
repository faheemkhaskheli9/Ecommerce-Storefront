"""Why the worker gave up importing a product's captured image link (PRD v2 7.18, plan item 25)."""

from alembic import op
import sqlalchemy as sa


revision = "20261003imageimport"
down_revision = "20260928shipdisc"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("products") as batch:
        batch.add_column(sa.Column("image_import_error", sa.String(length=120), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("products") as batch:
        batch.drop_column("image_import_error")
