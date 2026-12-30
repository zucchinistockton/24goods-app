"""Several supplier links per product, each with a note (owner 2026-12-16, issue #172 §3):
``products.source_links``.

A JSON array of ``{"url", "note"}`` (staff-only, like ``source_url``; at most 10, the API checks
each entry). ``source_url`` stays and always mirrors the FIRST link, so everything that reads it
keeps working. Existing rows with a ``source_url`` get it as their one link, with no note.

Revision ID: 0050_product_source_links
Revises: 0049_downloads
"""

from __future__ import annotations

from alembic import op

revision = "0050_product_source_links"
down_revision = "0049_downloads"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE products ADD COLUMN source_links jsonb")
    op.execute(
        "ALTER TABLE products ADD CONSTRAINT ck_products_source_links_shape CHECK ("
        "source_links IS NULL OR (jsonb_typeof(source_links) = 'array' "
        "AND jsonb_array_length(source_links) BETWEEN 1 AND 10))"
    )
    op.execute(
        "UPDATE products SET source_links = jsonb_build_array("
        "jsonb_build_object('url', source_url, 'note', '')) "
        "WHERE source_url IS NOT NULL AND source_url <> ''"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE products DROP CONSTRAINT IF EXISTS ck_products_source_links_shape")
    op.execute("ALTER TABLE products DROP COLUMN IF EXISTS source_links")
