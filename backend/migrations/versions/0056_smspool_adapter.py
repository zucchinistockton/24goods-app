"""SMSPool next to HeroSMS (ADR-088, issue #247).

* ``suppliers.adapter`` accepts ``smspool`` (the code rule ``ck_suppliers_code_adapter`` covers it).
* ``sms_products.backup_supplier_id``: the supplier asked when the main one cannot give a number.

Revision ID: 0056_smspool_adapter
Revises: 0055_gemini_sessions
"""

from __future__ import annotations

from alembic import op

revision = "0056_smspool_adapter"
down_revision = "0055_gemini_sessions"
branch_labels = None
depends_on = None


def _adapters(names: str, how: str = "") -> None:
    op.execute("ALTER TABLE suppliers DROP CONSTRAINT IF EXISTS suppliers_adapter_check")
    op.execute(
        "ALTER TABLE suppliers ADD CONSTRAINT suppliers_adapter_check "
        f"CHECK (adapter IN ({names})) {how}"
    )


def upgrade() -> None:
    _adapters("'zovocard', 'zzshu', 'vmcardio', 'herosms', 'smspool', 'mock', 'manual'")
    op.execute("ALTER TABLE sms_products ADD COLUMN backup_supplier_id uuid")
    op.execute(
        "ALTER TABLE sms_products ADD CONSTRAINT fk_sms_products_backup "
        "FOREIGN KEY (tenant_id, backup_supplier_id) REFERENCES suppliers (tenant_id, id)"
    )
    op.execute(
        "ALTER TABLE sms_products ADD CONSTRAINT ck_sms_products_backup "
        "CHECK (backup_supplier_id IS NULL OR "
        "(supplier_id IS NOT NULL AND backup_supplier_id <> supplier_id))"
    )
    op.execute("GRANT UPDATE (backup_supplier_id) ON sms_products TO app_api")


def downgrade() -> None:
    op.execute("ALTER TABLE sms_products DROP COLUMN IF EXISTS backup_supplier_id")
    # NOT VALID: an existing SMSPool row stays, only new ones are refused again
    _adapters("'zovocard', 'zzshu', 'vmcardio', 'herosms', 'mock', 'manual'", "NOT VALID")
