"""How a passkey is reached (usb, nfc, internal): the browser then asks for the right device.

Revision ID: 0054_passkey_transports
Revises: 0053_staff_passkeys
"""

from __future__ import annotations

from alembic import op

revision = "0054_passkey_transports"
down_revision = "0053_staff_passkeys"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE webauthn_credentials ADD COLUMN transports text[] NOT NULL DEFAULT '{}'"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE webauthn_credentials DROP COLUMN IF EXISTS transports")
