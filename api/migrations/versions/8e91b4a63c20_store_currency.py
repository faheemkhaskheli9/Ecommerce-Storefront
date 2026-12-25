"""Add currency to each store."""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "8e91b4a63c20"
down_revision: Union[str, None] = "764dbcf91ac2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("stores", sa.Column("currency", sa.String(length=3), nullable=False, server_default="USD"))


def downgrade() -> None:
    op.drop_column("stores", "currency")
