"""Shipping zones/methods, discount codes and COD risk threshold (v2 M1). Copies each v1 store code into discount_codes;
the old stores.discount_code/discount_percent columns stay one more release so a rollback still reads them."""

from datetime import datetime, timezone

from alembic import op
import sqlalchemy as sa


revision = "20260928shipdisc"
down_revision = "20260927structaddr"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "shipping_zones",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "shipping_zone_rules",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("zone_id", sa.Integer(), sa.ForeignKey("shipping_zones.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("country", sa.String(2), nullable=False),
        sa.Column("region", sa.String(100), nullable=True),
        sa.Column("city", sa.String(100), nullable=True),
    )
    op.create_table(
        "shipping_methods",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("zone_id", sa.Integer(), sa.ForeignKey("shipping_zones.id", ondelete="CASCADE"), nullable=True, index=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("fee", sa.Numeric(10, 2), nullable=False),
        sa.Column("free_over", sa.Numeric(10, 2), nullable=True),
        sa.Column("estimate", sa.String(120), nullable=False),
        sa.Column("instructions", sa.String(500), nullable=False),
        sa.Column("cod_allowed", sa.Boolean(), nullable=False),
    )
    codes = op.create_table(
        "discount_codes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("value", sa.Numeric(10, 2), nullable=False),
        sa.Column("min_subtotal", sa.Numeric(10, 2), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("max_uses", sa.Integer(), nullable=True),
        sa.Column("per_buyer_limit", sa.Integer(), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("product_ids", sa.JSON(), nullable=False),
        sa.Column("categories", sa.JSON(), nullable=False),
        sa.Column("uses", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("store_id", "code"),
    )
    op.create_table(
        "discount_redemptions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("store_id", sa.Integer(), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("code_id", sa.Integer(), sa.ForeignKey("discount_codes.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("order_id", sa.Integer(), sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False, unique=True),
        sa.Column("email_hash", sa.String(64), nullable=False, index=True),
        sa.Column("amount", sa.Numeric(10, 2), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    with op.batch_alter_table("orders") as batch:
        batch.add_column(sa.Column("shipping_zone", sa.String(80), nullable=True))
        batch.add_column(sa.Column("shipping_method", sa.String(80), nullable=True))
        batch.add_column(sa.Column("shipping_estimate", sa.String(120), nullable=True))
        batch.add_column(sa.Column("discount_code_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("fk_orders_discount_code_id", "discount_codes", ["discount_code_id"], ["id"], ondelete="SET NULL")
    with op.batch_alter_table("stores") as batch:
        batch.add_column(sa.Column("cod_risk_threshold", sa.Integer(), nullable=False, server_default="0"))

    # v1 codes: a code with a 0% discount did nothing at checkout, so it carries over switched off.
    stores = sa.table("stores", sa.column("id", sa.Integer), sa.column("discount_code", sa.String), sa.column("discount_percent", sa.Numeric))
    rows = (
        op.get_bind()
        .execute(
            sa.select(stores.c.id, stores.c.discount_code, stores.c.discount_percent).where(stores.c.discount_code.is_not(None), stores.c.discount_code != "")
        )
        .all()
    )
    if rows:
        now = datetime.now(timezone.utc)
        op.get_bind().execute(
            codes.insert(),
            [
                {
                    "store_id": store_id,
                    "code": code.upper(),
                    "kind": "percent",
                    "value": percent or 0,
                    "min_subtotal": 0,
                    "starts_at": None,
                    "ends_at": None,
                    "max_uses": None,
                    "per_buyer_limit": None,
                    "active": bool(percent and percent > 0),
                    "product_ids": [],
                    "categories": [],
                    "uses": 0,
                    "created_at": now,
                }
                for store_id, code, percent in rows
            ],
        )


def downgrade() -> None:
    with op.batch_alter_table("stores") as batch:
        batch.drop_column("cod_risk_threshold")
    with op.batch_alter_table("orders") as batch:
        batch.drop_constraint("fk_orders_discount_code_id", type_="foreignkey")
        batch.drop_column("discount_code_id")
        batch.drop_column("shipping_estimate")
        batch.drop_column("shipping_method")
        batch.drop_column("shipping_zone")
    op.drop_table("discount_redemptions")
    op.drop_table("discount_codes")
    op.drop_table("shipping_methods")
    op.drop_table("shipping_zone_rules")
    op.drop_table("shipping_zones")
