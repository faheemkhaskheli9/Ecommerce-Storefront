"""Order request fingerprint for idempotent retries, and a queue of possibly unused product images."""
from alembic import op
import sqlalchemy as sa


revision = "20261225orderfpmedia"
down_revision = "20261024orderindexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("idempotency_fingerprint", sa.String(64), nullable=True))
    op.create_table("media_cleanup",
                    sa.Column("id", sa.Integer(), primary_key=True),
                    sa.Column("key", sa.String(180), nullable=False),
                    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_media_cleanup_key", "media_cleanup", ["key"])
    op.create_index("ix_media_cleanup_created_at", "media_cleanup", ["created_at"])


def downgrade() -> None:
    op.drop_table("media_cleanup")
    op.drop_column("orders", "idempotency_fingerprint")
