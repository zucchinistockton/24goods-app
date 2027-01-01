"""Avanfinity as an SMS supplier (ADR-090, issue #253).

The adapter list accepts ``avanfinity``; the code rule ``ck_suppliers_code_adapter`` covers it.

Revision ID: 0058_avanfinity_adapter
Revises: 0057_delivery_edits
"""

from __future__ import annotations

from alembic import op

revision = "0058_avanfinity_adapter"
down_revision = "0057_delivery_edits"
branch_labels = None
depends_on = None

BEFORE = "'zovocard', 'zzshu', 'vmcardio', 'herosms', 'smspool', 'mock', 'manual'"


def _adapters(names: str, how: str = "") -> None:
    op.execute("ALTER TABLE suppliers DROP CONSTRAINT IF EXISTS suppliers_adapter_check")
    op.execute(
        "ALTER TABLE suppliers ADD CONSTRAINT suppliers_adapter_check "
        f"CHECK (adapter IN ({names})) {how}"
    )


def upgrade() -> None:
    _adapters(f"'avanfinity', {BEFORE}")


def downgrade() -> None:
    # NOT VALID: an existing Avanfinity row stays, only new ones are refused again
    _adapters(BEFORE, "NOT VALID")
