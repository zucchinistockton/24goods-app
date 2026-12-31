"""The buyer's own changes to a delivered account (owner 2026-12-31, ADR-089).

``delivery_edits`` (NEW, tenant-scoped, ENABLE + FORCE RLS): one row per delivered card whose buyer
noted a new password, 2FA key or remark. ``blob`` is sealed with the card vault's public key; the
delivered card itself (``card_stock``) is never changed.

================  =========================================================================
``app_api``       INSERT, DELETE, UPDATE (blob, updated_at); SELECT of everything but ``blob``.
``app_delivery``  SELECT (it alone holds the key and shows the row to its buyer).
everyone else     nothing.
================  =========================================================================

Revision ID: 0057_delivery_edits
Revises: 0056_smspool_adapter
"""

from __future__ import annotations

from alembic import op

revision = "0057_delivery_edits"
down_revision = "0056_smspool_adapter"
branch_labels = None
depends_on = None

PRED = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
T = "delivery_edits"

UP = [
    f"""CREATE TABLE {T} (
        card_stock_id uuid PRIMARY KEY REFERENCES card_stock(id),
        tenant_id uuid NOT NULL REFERENCES tenants(id),
        order_id uuid NOT NULL REFERENCES orders(id),
        blob bytea NOT NULL CHECK (octet_length(blob) BETWEEN 64 AND 65536),
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )""",
    f"CREATE INDEX ix_{T}_order ON {T} (order_id)",
    f"ALTER TABLE {T} ENABLE ROW LEVEL SECURITY",
    f"ALTER TABLE {T} FORCE ROW LEVEL SECURITY",
    f"CREATE POLICY tenant_isolation ON {T} USING ({PRED}) WITH CHECK ({PRED})",
    f"REVOKE ALL ON {T} FROM PUBLIC",
    f"GRANT INSERT, DELETE ON {T} TO app_api",
    f"GRANT UPDATE (blob, updated_at) ON {T} TO app_api",
    f"GRANT SELECT (card_stock_id, tenant_id, order_id, created_at, updated_at) ON {T} TO app_api",
    f"GRANT SELECT ON {T} TO app_delivery",
]


def upgrade() -> None:
    for stmt in UP:
        op.execute(stmt)


def downgrade() -> None:
    op.execute(f"DROP TABLE IF EXISTS {T}")
