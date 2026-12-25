"""Add optional per-store buyer accounts, their tokens and saved addresses."""

from alembic import op
import sqlalchemy as sa

revision = "20260927customers"
down_revision = "20260926backlog"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "customers",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("password_hash", sa.String(256), nullable=False),
        sa.Column("name", sa.String(120), nullable=False, server_default=""),
        sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("store_id", "email", name="uq_customers_store_id_email"),
    )
    op.create_index("ix_customers_store_id", "customers", ["store_id"])
    op.create_index("ix_customers_email", "customers", ["email"])

    op.create_table(
        "customer_tokens",
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("customer_id", sa.Integer(), sa.ForeignKey("customers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("purpose", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_customer_tokens_customer_id", "customer_tokens", ["customer_id"])
    op.create_index("ix_customer_tokens_expires_at", "customer_tokens", ["expires_at"])
    op.create_index("ix_customer_tokens_customer_purpose", "customer_tokens", ["customer_id", "purpose"])

    op.create_table(
        "customer_addresses",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("customer_id", sa.Integer(), sa.ForeignKey("customers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("label", sa.String(40), nullable=False, server_default=""),
        sa.Column("recipient_name", sa.String(120), nullable=False),
        sa.Column("phone", sa.String(40), nullable=False, server_default=""),
        sa.Column("address", sa.String(500), nullable=False),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_customer_addresses_customer_id", "customer_addresses", ["customer_id"])


def downgrade() -> None:
    op.drop_index("ix_customer_addresses_customer_id", table_name="customer_addresses")
    op.drop_table("customer_addresses")
    op.drop_index("ix_customer_tokens_customer_purpose", table_name="customer_tokens")
    op.drop_index("ix_customer_tokens_expires_at", table_name="customer_tokens")
    op.drop_index("ix_customer_tokens_customer_id", table_name="customer_tokens")
    op.drop_table("customer_tokens")
    op.drop_index("ix_customers_email", table_name="customers")
    op.drop_index("ix_customers_store_id", table_name="customers")
    op.drop_table("customers")
