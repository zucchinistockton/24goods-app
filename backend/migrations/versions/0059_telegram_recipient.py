"""Telegram Premium: the tables that hold what a buyer gives for a direct order accept ``telegram``.

Revision ID: 0059_telegram_recipient
Revises: 0058_avanfinity_adapter
"""

from __future__ import annotations

from alembic import op

revision = "0059_telegram_recipient"
down_revision = "0058_avanfinity_adapter"
branch_labels = None
depends_on = None

TABLES = ("procurement_credentials", "support_sessions")
BEFORE = "'gpt', 'claude', 'grok', 'gemini'"


def _allow(products: str, how: str = "") -> None:
    for table in TABLES:
        name = f"{table}_product_check"
        op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}")
        op.execute(
            f"ALTER TABLE {table} ADD CONSTRAINT {name} CHECK (product IN ({products})) {how}"
        )


def upgrade() -> None:
    _allow(f"{BEFORE}, 'telegram'")


def downgrade() -> None:
    # NOT VALID: rows of running Telegram orders stay, only new ones are refused again
    _allow(BEFORE, "NOT VALID")
