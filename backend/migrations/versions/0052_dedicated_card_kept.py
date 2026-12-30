"""A dedicated card is kept and reused, never deleted (ADR-079): ``procurement_jobs.card_kept_at``.

ADR-066 froze a zzshu order's dedicated card for a hold and then DELETED it. The owner's rule of
2026-12-18: the issuer only freezes cards, a card may pay three orders, and opening a card costs a
fee - so a card is kept frozen and the next order unfreezes it instead of paying for a new one.

``card_kept_at`` is when the card became reusable (its hold ended, or it was never charged at all).
NULL = this job has nothing to hand on: no dedicated card, one still resting, one the issuer had to
delete, or one that a LATER order has already taken back into use. At most one job row per card
carries it, so the partial index answers the candidate query by ``(tenant_id, supplier_id)``; the
engine then checks the card at the issuer.

``procurement_fundings.kind`` gains ``reuse``: the top-up of a kept card taken back into use. It is
wallet money on a card and counts against the daily cap exactly like an ``open``, but no opening fee
was paid, so it is not recorded as one.

No grant is added: ``app_procurement`` holds table-level UPDATE on ``procurement_jobs`` and
``app_api`` (the console) only reads it.

Revision ID: 0052_dedicated_card_kept
Revises: 0051_source_links_backfill
"""

from __future__ import annotations

from alembic import op

revision = "0052_dedicated_card_kept"
down_revision = "0051_source_links_backfill"
branch_labels = None
depends_on = None

F = "procurement_fundings"


def upgrade() -> None:
    op.execute("ALTER TABLE procurement_jobs ADD COLUMN card_kept_at timestamptz")
    op.execute(
        "CREATE INDEX ix_procurement_jobs_card_kept ON procurement_jobs "
        "(tenant_id, supplier_id, card_id) WHERE card_kept_at IS NOT NULL"
    )
    op.execute(f"ALTER TABLE {F} DROP CONSTRAINT IF EXISTS {F}_kind_check")
    op.execute(
        f"ALTER TABLE {F} ADD CONSTRAINT {F}_kind_check "
        "CHECK (kind IN ('recharge', 'open', 'sweep', 'reuse'))"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_procurement_jobs_card_kept")
    op.execute("ALTER TABLE procurement_jobs DROP COLUMN IF EXISTS card_kept_at")
    op.execute("DELETE FROM procurement_fundings WHERE kind = 'reuse'")
    op.execute(f"ALTER TABLE {F} DROP CONSTRAINT IF EXISTS {F}_kind_check")
    op.execute(
        f"ALTER TABLE {F} ADD CONSTRAINT {F}_kind_check "
        "CHECK (kind IN ('recharge', 'open', 'sweep'))"
    )
