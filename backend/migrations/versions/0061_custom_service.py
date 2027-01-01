"""Custom services (issue #259, ADR-093): link-only products, final prices, delivery history.

* ``products.unlisted``: in no list, search or sitemap; whoever has the link can open and buy it.
* ``products.final_price``: the price is all the buyer pays (orders get ``fee_waived``, ADR-092).
* ``order_deliveries`` (NEW, tenant-scoped, ENABLE + FORCE RLS): one row per version of a manual
  delivery. ``app_api`` may SELECT and INSERT only: a version is never changed or removed.
  ``app_delivery`` (live order updates) reads.

Every manual delivery made before gets its version 1 from the order.

Revision ID: 0061_custom_service
Revises: 0060_final_price
"""

from __future__ import annotations

from alembic import op

revision = "0061_custom_service"
down_revision = "0060_final_price"
branch_labels = None
depends_on = None

PRED = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
T = "order_deliveries"

TABLE = f"""CREATE TABLE {T} (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id uuid NOT NULL REFERENCES tenants(id),
    order_id uuid NOT NULL REFERENCES orders(id),
    version integer NOT NULL CHECK (version >= 1),
    text text,
    file_ids uuid[] NOT NULL DEFAULT '{{}}' CHECK (cardinality(file_ids) <= 10),
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_{T}_version UNIQUE (order_id, version),
    CONSTRAINT ck_{T}_not_empty CHECK (text IS NOT NULL OR cardinality(file_ids) > 0)
)"""

BACKFILL = """INSERT INTO order_deliveries
       (tenant_id, order_id, version, text, file_ids, created_at)
SELECT tenant_id, id, 1, NULLIF(manual_delivery_text, ''),
       CASE WHEN manual_delivery_attachment_id IS NULL THEN '{}'::uuid[]
            ELSE ARRAY[manual_delivery_attachment_id] END,
       coalesce(delivered_at, updated_at)
FROM orders
WHERE delivery_mode = 'manual'
  AND (NULLIF(manual_delivery_text, '') IS NOT NULL OR manual_delivery_attachment_id IS NOT NULL)
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE products "
        "ADD COLUMN IF NOT EXISTS unlisted boolean NOT NULL DEFAULT false, "
        "ADD COLUMN IF NOT EXISTS final_price boolean NOT NULL DEFAULT false"
    )
    op.execute(TABLE)
    op.execute(f"CREATE INDEX ix_{T}_files ON {T} USING gin (file_ids)")
    # orders is FORCE ROW LEVEL SECURITY: without a pinned tenant even the owner reads no rows and
    # the backfill would silently copy nothing. Lifted for the backfill only (as 0045 does).
    op.execute("ALTER TABLE orders NO FORCE ROW LEVEL SECURITY")
    op.execute(BACKFILL)
    op.execute("ALTER TABLE orders FORCE ROW LEVEL SECURITY")
    for stmt in (
        f"ALTER TABLE {T} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE {T} FORCE ROW LEVEL SECURITY",
        f"CREATE POLICY tenant_isolation ON {T} USING ({PRED}) WITH CHECK ({PRED})",
        f"REVOKE ALL ON {T} FROM PUBLIC",
        f"GRANT SELECT, INSERT ON {T} TO app_api",
        f"GRANT SELECT ON {T} TO app_delivery",  # live order updates
    ):
        op.execute(stmt)


def downgrade() -> None:
    op.execute(f"DROP TABLE IF EXISTS {T}")
    op.execute(
        "ALTER TABLE products DROP COLUMN IF EXISTS unlisted, DROP COLUMN IF EXISTS final_price"
    )
