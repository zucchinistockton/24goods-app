"""Backfill ``products.source_links`` again: 0050's backfill updated nothing on a live database.

``products`` is FORCE ROW LEVEL SECURITY, so even the table owner sees no rows without a pinned
tenant, and 0050's UPDATE silently matched none (found on production right after the deploy:
11 products with a ``source_url``, 0 with links). Same remedy as 0045: lift FORCE for the backfill
only and restore it in the same transaction. Only rows that still have no links are touched, so
links saved since 0050 are kept. Data only: nothing to undo.

Revision ID: 0051_source_links_backfill
Revises: 0050_product_source_links
"""

from __future__ import annotations

from alembic import op

revision = "0051_source_links_backfill"
down_revision = "0050_product_source_links"
branch_labels = None
depends_on = None

BACKFILL = (
    "UPDATE products SET source_links = jsonb_build_array("
    "jsonb_build_object('url', source_url, 'note', '')) "
    "WHERE source_links IS NULL AND source_url IS NOT NULL AND source_url <> ''"
)


def upgrade() -> None:
    op.execute("ALTER TABLE products NO FORCE ROW LEVEL SECURITY")
    op.execute(BACKFILL)
    op.execute("ALTER TABLE products FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    pass
