"""Store hashed auth attempts for login/register/reset rate limiting."""

from alembic import op
import sqlalchemy as sa

revision = "20260926authlimit"
down_revision = "20260925improve"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "auth_attempts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("key_hash", sa.String(64), nullable=False),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_auth_attempts_attempted_at", "auth_attempts", ["attempted_at"])
    op.create_index("ix_auth_attempts_key_time", "auth_attempts", ["key_hash", "attempted_at"])


def downgrade() -> None:
    op.drop_index("ix_auth_attempts_key_time", table_name="auth_attempts")
    op.drop_index("ix_auth_attempts_attempted_at", table_name="auth_attempts")
    op.drop_table("auth_attempts")
