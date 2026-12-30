"""Staff passkeys (WebAuthn) and address-bound API tokens (issues #224, #226; ADR-084).

``webauthn_credentials`` holds public keys only: nothing in it opens an account. RLS like
``user_totp``: ENABLE + FORCE + ``tenant_isolation``, and only app_api has access.

``api_tokens.allowed_ips``: where a token may be used from. Empty = a token made before this
revision (works from everywhere until it expires); the API requires a list for new tokens.

Revision ID: 0053_staff_passkeys
Revises: 0052_dedicated_card_kept
"""

from __future__ import annotations

from alembic import op

revision = "0053_staff_passkeys"
down_revision = "0052_dedicated_card_kept"
branch_labels = None
depends_on = None

TENANT_PREDICATE = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"


def upgrade() -> None:
    op.execute("""CREATE TABLE webauthn_credentials (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id uuid NOT NULL REFERENCES tenants(id),
        user_id uuid NOT NULL REFERENCES users(id),
        credential_id bytea NOT NULL UNIQUE,
        public_key bytea NOT NULL,
        sign_count bigint NOT NULL DEFAULT 0,
        aaguid varchar(36),
        backup_eligible boolean NOT NULL DEFAULT false,
        name varchar(60) NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        last_used_at timestamptz,
        last_used_ip varchar(64),
        revoked_at timestamptz)""")
    op.execute("CREATE INDEX ix_webauthn_user ON webauthn_credentials (tenant_id, user_id)")
    op.execute("ALTER TABLE webauthn_credentials ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE webauthn_credentials FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON webauthn_credentials USING ({TENANT_PREDICATE}) "
        f"WITH CHECK ({TENANT_PREDICATE})"
    )
    op.execute("GRANT SELECT, INSERT, UPDATE ON webauthn_credentials TO app_api")
    op.execute("ALTER TABLE api_tokens ADD COLUMN allowed_ips text[] NOT NULL DEFAULT '{}'")


def downgrade() -> None:
    op.execute("ALTER TABLE api_tokens DROP COLUMN IF EXISTS allowed_ips")
    op.execute("DROP TABLE IF EXISTS webauthn_credentials")
