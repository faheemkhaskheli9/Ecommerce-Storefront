"""Composite indexes on orders for buyer history/lookup and COD risk counts."""
from alembic import op


revision = "20261024orderindexes"
down_revision = "20261006cartrecovery"
branch_labels = None
depends_on = None

INDEXES = (("ix_orders_store_buyer_email", ["store_id", "buyer_email"]),
           ("ix_orders_store_buyer_phone_status", ["store_id", "buyer_phone", "status"]))


def upgrade() -> None:
    for name, columns in INDEXES:
        op.create_index(name, "orders", columns)


def downgrade() -> None:
    for name, _ in reversed(INDEXES):
        op.drop_index(name, table_name="orders")
