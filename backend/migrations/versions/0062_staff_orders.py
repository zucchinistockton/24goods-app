"""Staff orders (issue #264, ADR-095): an order paid outside the shop may have the amount 0.

The amount of an order stays above 0, except for ``channel = 'offline'`` (an own test or a gift):
only the staff order code writes that channel.

Revision ID: 0062_staff_orders
Revises: 0061_custom_service
"""

from __future__ import annotations

from alembic import op

revision = "0062_staff_orders"
down_revision = "0061_custom_service"
branch_labels = None
depends_on = None

FREE = "(channel = 'offline' AND amount_minor = 0 AND subtotal_minor = 0 AND discount_minor = 0)"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_amount_minor_check")
    op.execute(
        "ALTER TABLE orders ADD CONSTRAINT orders_amount_minor_check "
        f"CHECK (amount_minor > 0 OR coalesce({FREE}, false))"
    )
    op.execute("ALTER TABLE orders DROP CONSTRAINT IF EXISTS ck_orders_discount_le_subtotal")
    op.execute(
        "ALTER TABLE orders ADD CONSTRAINT ck_orders_discount_le_subtotal "
        f"CHECK (discount_minor < subtotal_minor OR coalesce({FREE}, false))"
    )


def downgrade() -> None:  # fails while orders with the amount 0 exist: they are real records
    op.execute("ALTER TABLE orders DROP CONSTRAINT IF EXISTS ck_orders_discount_le_subtotal")
    op.execute(
        "ALTER TABLE orders ADD CONSTRAINT ck_orders_discount_le_subtotal "
        "CHECK (discount_minor < subtotal_minor)"
    )
    op.execute("ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_amount_minor_check")
    op.execute(
        "ALTER TABLE orders ADD CONSTRAINT orders_amount_minor_check CHECK (amount_minor > 0)"
    )
