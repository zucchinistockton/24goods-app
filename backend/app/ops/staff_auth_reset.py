"""Last resort for a staff member whose passkeys are gone (docs/passkey-step-up.md, "Lost device").

    docker compose exec api python -m app.ops.staff_auth_reset <email> --yes

Removes the passkeys of ONE staff account, ends its sessions and switches "passkey required" off, so
that password and authenticator code work again. Writes a critical audit row and alerts the staff
chat. Root on this host could do the same by hand: the command adds no new power.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone

from sqlalchemy import select, update

from app.core import notify_tg
from app.core.audit import audit
from app.core.config import get_settings
from app.core.db import tenant_session
from app.core.resources import Resources, build_resources
from app.core.security import STAFF_ROLES
from app.core.settings_v5 import merge
from app.models import Tenant, User, WebAuthnCredential
from app.modules.auth import passkeys


async def reset(res: Resources, email: str) -> int | None:
    """Number of removed passkeys, or None when no staff account has this address."""
    async with tenant_session(res.maker, None) as db:
        tids = list(await db.scalars(select(Tenant.id).where(Tenant.kind == "platform")))
    for tid in tids:
        async with tenant_session(res.maker, tid) as db:
            user = await db.scalar(
                select(User).where(
                    User.tenant_id == tid,
                    User.email == email.strip().lower(),
                    User.role.in_(STAFF_ROLES),
                )
            )
            if user is None:
                continue
            uid = user.id
            done = await db.execute(
                update(WebAuthnCredential)
                .where(
                    WebAuthnCredential.tenant_id == tid,
                    WebAuthnCredential.user_id == uid,
                    WebAuthnCredential.revoked_at.is_(None),
                )
                .values(revoked_at=datetime.now(timezone.utc))
            )
            tenant = await db.scalar(select(Tenant).where(Tenant.id == tid).with_for_update())
            assert tenant is not None
            new = dict(tenant.settings or {})
            new["security"] = merge(new, "security", {"staff_passkey_required": False})
            tenant.settings = new
            removed = int(done.rowcount or 0)  # type: ignore[attr-defined]
            await audit(
                db,
                tenant_id=tid,
                action="security.staff_auth_reset",
                target=f"user:{uid}",
                detail={"passkeys_removed": removed, "source": "operator"},
                severity="critical",
            )
            await db.commit()
        await res.sessions.revoke_user_sessions(uid)
        passkeys.security_alert(res, tid, "security.staff_auth_reset")
        await notify_tg.drain()
        return removed
    return None


async def _main(email: str) -> int:
    res = build_resources(get_settings())
    try:
        removed = await reset(res, email)
    finally:
        await res.close()
    if removed is None:
        print("no staff account with this address")
        return 1
    print(f"removed {removed} passkey(s); sessions ended; passkey no longer required")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[2] != "--yes":
        print(__doc__)
        raise SystemExit(2)
    raise SystemExit(asyncio.run(_main(sys.argv[1])))
