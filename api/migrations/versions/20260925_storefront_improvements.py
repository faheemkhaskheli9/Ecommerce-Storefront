"""Storefront growth and operations improvements."""

from alembic import op
import sqlalchemy as sa


revision = "20260925improve"
down_revision = "20260924msgsec"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True))

    with op.batch_alter_table("stores") as batch:
        batch.add_column(sa.Column("low_stock_threshold", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("retention_days", sa.Integer(), nullable=False, server_default="0"))

    with op.batch_alter_table("products") as batch:
        batch.add_column(sa.Column("pending_image_url", sa.String(length=500), nullable=True))

    with op.batch_alter_table("orders") as batch:
        batch.add_column(sa.Column("payment_method", sa.String(length=40), nullable=False, server_default="cash_on_delivery"))
        batch.add_column(sa.Column("payment_status", sa.String(length=24), nullable=False, server_default="pending"))
        batch.add_column(sa.Column("payment_provider", sa.String(length=40), nullable=True))
        batch.add_column(sa.Column("payment_reference", sa.String(length=120), nullable=True))

    with op.batch_alter_table("email_outbox") as batch:
        batch.add_column(sa.Column("store_id", sa.Integer(), nullable=True))
        batch.create_index("ix_email_outbox_store_id", ["store_id"])
        batch.create_foreign_key("fk_email_outbox_store_id_stores", "stores", ["store_id"], ["id"], ondelete="CASCADE")

    with op.batch_alter_table("messages") as batch:
        batch.add_column(sa.Column("attachment_key", sa.String(length=180), nullable=True))
        batch.add_column(sa.Column("attachment_name", sa.String(length=160), nullable=True))
        batch.add_column(sa.Column("attachment_type", sa.String(length=60), nullable=True))

    op.create_table(
        "email_verification_tokens",
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("token_hash"),
    )
    op.create_index("ix_email_verification_tokens_user_id", "email_verification_tokens", ["user_id"])
    op.create_index("ix_email_verification_tokens_expires_at", "email_verification_tokens", ["expires_at"])

    op.create_table(
        "store_members",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("store_id", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column("role", sa.String(length=24), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["store_id"], ["stores.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("store_id", "email"),
    )
    op.create_index("ix_store_members_store_id", "store_members", ["store_id"])
    op.create_index("ix_store_members_user_id", "store_members", ["user_id"])
    op.create_index("ix_store_members_email", "store_members", ["email"])

    op.create_table(
        "storefront_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("store_id", sa.Integer(), nullable=False),
        sa.Column("session_id", sa.String(length=80), nullable=False),
        sa.Column("event_type", sa.String(length=40), nullable=False),
        sa.Column("product_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["store_id"], ["stores.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_storefront_events_store_id", "storefront_events", ["store_id"])
    op.create_index("ix_storefront_events_session_id", "storefront_events", ["session_id"])
    op.create_index("ix_storefront_events_event_type", "storefront_events", ["event_type"])
    op.create_index("ix_storefront_events_created_at", "storefront_events", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_storefront_events_created_at", table_name="storefront_events")
    op.drop_index("ix_storefront_events_event_type", table_name="storefront_events")
    op.drop_index("ix_storefront_events_session_id", table_name="storefront_events")
    op.drop_index("ix_storefront_events_store_id", table_name="storefront_events")
    op.drop_table("storefront_events")

    op.drop_index("ix_store_members_email", table_name="store_members")
    op.drop_index("ix_store_members_user_id", table_name="store_members")
    op.drop_index("ix_store_members_store_id", table_name="store_members")
    op.drop_table("store_members")

    op.drop_index("ix_email_verification_tokens_expires_at", table_name="email_verification_tokens")
    op.drop_index("ix_email_verification_tokens_user_id", table_name="email_verification_tokens")
    op.drop_table("email_verification_tokens")

    with op.batch_alter_table("messages") as batch:
        batch.drop_column("attachment_type")
        batch.drop_column("attachment_name")
        batch.drop_column("attachment_key")

    with op.batch_alter_table("email_outbox") as batch:
        batch.drop_constraint("fk_email_outbox_store_id_stores", type_="foreignkey")
        batch.drop_index("ix_email_outbox_store_id")
        batch.drop_column("store_id")

    with op.batch_alter_table("orders") as batch:
        batch.drop_column("payment_reference")
        batch.drop_column("payment_provider")
        batch.drop_column("payment_status")
        batch.drop_column("payment_method")

    with op.batch_alter_table("products") as batch:
        batch.drop_column("pending_image_url")

    with op.batch_alter_table("stores") as batch:
        batch.drop_column("retention_days")
        batch.drop_column("low_stock_threshold")

    with op.batch_alter_table("users") as batch:
        batch.drop_column("email_verified_at")
