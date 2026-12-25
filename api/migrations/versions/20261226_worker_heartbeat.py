"""Last time the background worker was seen, for /health and the platform admin page."""

from alembic import op
import sqlalchemy as sa


revision = "20261226heartbeat"
down_revision = "20261225orderfpmedia"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "worker_heartbeats",
        sa.Column("name", sa.String(40), primary_key=True),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("worker_heartbeats")
