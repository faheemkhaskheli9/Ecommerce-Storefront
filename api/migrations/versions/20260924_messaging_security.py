"""Add customer conversations, WebRTC signaling, and merchant audit events."""
from alembic import op
import sqlalchemy as sa

revision = "20260924msgsec"
down_revision = "20260924variants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "conversations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False),
        sa.Column("order_id", sa.Integer(), sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("customer_name", sa.String(120), nullable=False),
        sa.Column("customer_email", sa.String(254), nullable=False),
        sa.Column("customer_token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    for name, columns in [("store_id", ["store_id"]), ("order_id", ["order_id"]),
                          ("customer_email", ["customer_email"]), ("customer_token_hash", ["customer_token_hash"]),
                          ("updated_at", ["updated_at"])]:
        op.create_index(f"ix_conversations_{name}", "conversations", columns, unique=name == "customer_token_hash")
    op.create_table(
        "messages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("conversation_id", sa.Integer(), sa.ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("sender", sa.String(12), nullable=False),
        sa.Column("body", sa.String(2000), nullable=False),
        sa.Column("is_read", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_messages_conversation_id", "messages", ["conversation_id"])
    op.create_index("ix_messages_is_read", "messages", ["is_read"])
    op.create_index("ix_messages_created_at", "messages", ["created_at"])
    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("action", sa.String(80), nullable=False),
        sa.Column("resource_type", sa.String(40), nullable=False),
        sa.Column("resource_id", sa.String(80), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_audit_logs_store_id", "audit_logs", ["store_id"])
    op.create_index("ix_audit_logs_actor_user_id", "audit_logs", ["actor_user_id"])
    op.create_index("ix_audit_logs_created_at", "audit_logs", ["created_at"])
    op.create_table(
        "call_signals",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("conversation_id", sa.Integer(), sa.ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False),
        sa.Column("call_id", sa.String(36), nullable=False),
        sa.Column("sender", sa.String(12), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_call_signals_conversation_id", "call_signals", ["conversation_id"])
    op.create_index("ix_call_signals_call_id", "call_signals", ["call_id"])
    op.create_index("ix_call_signals_created_at", "call_signals", ["created_at"])
    op.add_column("stores", sa.Column("custom_domain", sa.String(253), nullable=True))
    op.add_column("stores", sa.Column("domain_verification_token", sa.String(64), nullable=True))
    op.create_index("ix_stores_custom_domain", "stores", ["custom_domain"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_stores_custom_domain", table_name="stores")
    op.drop_column("stores", "domain_verification_token")
    op.drop_column("stores", "custom_domain")
    for table, indexes in {
        "call_signals": ["conversation_id", "call_id", "created_at"],
        "audit_logs": ["store_id", "actor_user_id", "created_at"],
        "messages": ["conversation_id", "is_read", "created_at"],
        "conversations": ["store_id", "order_id", "customer_email", "customer_token_hash", "updated_at"],
    }.items():
        for name in indexes:
            op.drop_index(f"ix_{table}_{name}", table_name=table)
        op.drop_table(table)
