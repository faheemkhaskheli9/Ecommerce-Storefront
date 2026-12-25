"""Merge the backlog feature migrations that all branched from 20260926authlimit."""

revision = "20260926backlog"
down_revision = (
    "20260926advance",
    "20260926carts",
    "20260926catalog",
    "20260926codconfirm",
    "20260926history",
    "20260926invlog",
    "20260926reviews",
    "20260926tracking",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
