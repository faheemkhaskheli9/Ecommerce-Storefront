"""Add persisted storefront template and palette choices.

Revision ID: 8e7ac451d210
Revises: 764dbcf91ac2
Create Date: 2026-09-24
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "8e7ac451d210"
down_revision: Union[str, None] = "764dbcf91ac2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("stores", sa.Column("template", sa.String(length=24), nullable=False, server_default="botanical"))
    op.add_column("stores", sa.Column("palette", sa.String(length=24), nullable=False, server_default="sage"))


def downgrade() -> None:
    op.drop_column("stores", "palette")
    op.drop_column("stores", "template")
