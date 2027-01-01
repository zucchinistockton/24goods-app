"""Final prices, fee-free promo codes and payment methods per order or offer (issues #257, #258).

* ``orders.fee_waived``: the buyer pays no channel fee, whichever channel is used.
* ``orders.price_agreed``: staff set the price; a promo code can no longer be added.
* ``orders.pay_channels`` / ``quotes.pay_channels``: narrows the product's list (NULL = no limit).
* ``quotes.final_price``: the offer's amount is all the buyer pays.
* ``promo_codes.kind = 'no_fee'``: takes no money off, so its redemption may hold 0.

Revision ID: 0060_final_price
Revises: 0059_telegram_recipient
"""

from __future__ import annotations

from alembic import op

revision = "0060_final_price"
down_revision = "0059_telegram_recipient"
branch_labels = None
depends_on = None


def _kinds(kinds: str, how: str = "") -> None:
    op.execute("ALTER TABLE promo_codes DROP CONSTRAINT IF EXISTS promo_codes_kind_check")
    op.execute(
        "ALTER TABLE promo_codes ADD CONSTRAINT promo_codes_kind_check "
        f"CHECK (kind IN ({kinds})) {how}"
    )


def _redeemed(rule: str, how: str = "") -> None:
    name = "promo_redemptions_discount_minor_check"
    op.execute(f"ALTER TABLE promo_redemptions DROP CONSTRAINT IF EXISTS {name}")
    op.execute(f"ALTER TABLE promo_redemptions ADD CONSTRAINT {name} CHECK ({rule}) {how}")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE orders "
        "ADD COLUMN IF NOT EXISTS fee_waived boolean NOT NULL DEFAULT false, "
        "ADD COLUMN IF NOT EXISTS price_agreed boolean NOT NULL DEFAULT false, "
        "ADD COLUMN IF NOT EXISTS pay_channels text[]"
    )
    op.execute(
        "ALTER TABLE quotes "
        "ADD COLUMN IF NOT EXISTS final_price boolean NOT NULL DEFAULT false, "
        "ADD COLUMN IF NOT EXISTS pay_channels text[]"
    )
    op.execute(
        "ALTER TABLE orders ADD CONSTRAINT ck_orders_fee_waived "
        "CHECK (NOT fee_waived OR (fee_minor = 0 AND fee_permille = 0))"
    )
    for table in ("orders", "quotes"):
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT ck_{table}_pay_channels_not_empty "
            "CHECK (pay_channels IS NULL OR cardinality(pay_channels) BETWEEN 1 AND 32)"
        )
    _kinds("'percent', 'fixed', 'no_fee'")
    _redeemed("discount_minor >= 0")


def downgrade() -> None:
    _redeemed("discount_minor > 0", "NOT VALID")
    _kinds("'percent', 'fixed'", "NOT VALID")
    for table in ("orders", "quotes"):
        op.execute(
            f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS ck_{table}_pay_channels_not_empty"
        )
    op.execute("ALTER TABLE orders DROP CONSTRAINT IF EXISTS ck_orders_fee_waived")
    op.execute(
        "ALTER TABLE orders DROP COLUMN IF EXISTS fee_waived, "
        "DROP COLUMN IF EXISTS price_agreed, DROP COLUMN IF EXISTS pay_channels"
    )
    op.execute(
        "ALTER TABLE quotes DROP COLUMN IF EXISTS final_price, DROP COLUMN IF EXISTS pay_channels"
    )
