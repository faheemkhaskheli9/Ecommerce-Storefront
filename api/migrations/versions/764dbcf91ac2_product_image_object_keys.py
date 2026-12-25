"""Move product images from database payloads to object storage keys.

Revision ID: 764dbcf91ac2
Revises: d1434f680c52
Create Date: 2026-09-24
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "764dbcf91ac2"
down_revision: Union[str, None] = "d1434f680c52"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("products", sa.Column("image_key", sa.String(length=180), nullable=True))
    op.drop_column("products", "image_data")


def downgrade() -> None:
    op.add_column("products", sa.Column("image_data", sa.Text(), nullable=True))
    op.drop_column("products", "image_key")
