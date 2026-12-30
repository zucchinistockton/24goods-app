"""Google AI plans: the three tables that hold a sealed account session accept ``gemini``.

The product was added to the code on 2026-12-12 (ADR-071), but these checks still listed only
gpt, claude and grok, so every Gemini order failed at the last step of checkout.

Revision ID: 0055_gemini_sessions
Revises: 0054_passkey_transports
"""

from __future__ import annotations

from alembic import op

revision = "0055_gemini_sessions"
down_revision = "0054_passkey_transports"
branch_labels = None
depends_on = None

CHECKS = (
    ("procurement_credentials", "product"),
    ("support_sessions", "product"),
    ("half_price_checks", "vendor_product"),
)


def _allow(products: str, how: str = "") -> None:
    for table, column in CHECKS:
        name = f"{table}_{column}_check"
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}")
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK ({column} IN ({products})) {how}"
        )


def upgrade() -> None:
    _allow("'gpt', 'claude', 'grok', 'gemini'")


def downgrade() -> None:
    # NOT VALID: rows of running Gemini orders stay, only new ones are refused again
    _allow("'gpt', 'claude', 'grok'", "NOT VALID")
