"""Consented abandoned-cart snapshots, global reminder suppressions, reminder dedupe log, unsubscribe tokens and recovered-order attribution."""

from alembic import op
import sqlalchemy as sa

revision = "20260926carts"
down_revision = "20260926authlimit"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "abandoned_carts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("store_id", sa.Integer(), nullable=False),
        sa.Column("cart_token_hash", sa.String(64), nullable=False),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("email_canon_hash", sa.String(64), nullable=False),
        sa.Column("items", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reminded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("recovered_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["store_id"], ["stores.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("store_id", "cart_token_hash"),
        sa.UniqueConstraint("store_id", "email_canon_hash"),
    )
    op.create_table(
        "cart_reminder_suppressions",
        sa.Column("email_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("email_hash"),
    )
    op.create_table(
        "cart_reminder_logs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("email_canon_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "cart_unsubscribe_tokens",
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("store_id", sa.Integer(), nullable=True),
        sa.Column("email_canon_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["store_id"], ["stores.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("token_hash"),
    )
    op.create_index("ix_abandoned_carts_store_id", "abandoned_carts", ["store_id"])
    op.create_index("ix_abandoned_carts_updated_at", "abandoned_carts", ["updated_at"])
    op.create_index("ix_cart_reminder_logs_email_canon_hash", "cart_reminder_logs", ["email_canon_hash"])
    with op.batch_alter_table("orders") as batch:
        batch.add_column(sa.Column("recovered_from_reminder", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("orders") as batch:
        batch.drop_column("recovered_from_reminder")
    op.drop_index("ix_cart_reminder_logs_email_canon_hash", table_name="cart_reminder_logs")
    op.drop_index("ix_abandoned_carts_updated_at", table_name="abandoned_carts")
    op.drop_index("ix_abandoned_carts_store_id", table_name="abandoned_carts")
    op.drop_table("cart_unsubscribe_tokens")
    op.drop_table("cart_reminder_logs")
    op.drop_table("abandoned_carts")
    op.drop_table("cart_reminder_suppressions")
