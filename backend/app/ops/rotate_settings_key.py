"""Re-seal everything that ``APP_SETTINGS_KEY`` protects under a new key (issue #227).

    docker compose stop api
    docker compose run --rm --no-deps -e APP_SETTINGS_KEY_NEW -e APP_MIGRATE_DATABASE_URL \\
        api python -m app.ops.rotate_settings_key
    (put the new key into api.env as APP_SETTINGS_KEY)
    docker compose up -d api

It connects as the migration role: the API's own role may not change gateway keys (and must not).

Covers the stored settings secrets, the keys of the payment gateways, the USDT token kept with each
USDT payment, and the authenticator secrets. One transaction per tenant, all committed together at
the end: a value that opens with neither key stops it and nothing is changed. Running it twice is
harmless. Recovery codes are stored as hashes under the old key and cannot be carried over: they are
cleared, and their owners make new ones (the authenticator itself keeps working).

Prints counts only, never a key or a value.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from collections import Counter
from collections.abc import Callable

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core import secretbox, totp
from app.core.config import Settings, get_settings
from app.core.db import make_engine, make_sessionmaker, tenant_session
from app.models import PaymentAttempt, PaymentGateway, Tenant, TenantSecret, UserTotp


class Unreadable(RuntimeError):
    """A sealed value opens with neither key."""


def _swap(
    opened: Callable[[bytes], str | None], sealed: Callable[[str], bytes], keys: tuple[bytes, bytes]
) -> bytes | None:
    """The value under the new key, or None when it already is."""
    old, new = keys
    if opened(new) is not None:
        return None
    plain = opened(old)
    if plain is None:
        raise Unreadable
    return sealed(plain)


async def reseal_tenant(
    db: AsyncSession, tid: uuid.UUID, old: Settings, new: Settings, done: Counter[str]
) -> None:
    keys = (old.settings_secret(), new.settings_secret())

    def box(name: str, blob: bytes) -> bytes | None:
        try:
            return _swap(
                lambda k: secretbox.unseal(k, tid, name, blob),
                lambda v: secretbox.seal(keys[1], tid, name, v),
                keys,
            )
        except Unreadable:
            raise Unreadable(f"{name} of tenant {tid} opens with neither key") from None

    for secret in await db.scalars(select(TenantSecret).where(TenantSecret.tenant_id == tid)):
        if (blob := box(secret.name, secret.ciphertext)) is not None:
            secret.ciphertext = blob
            done["settings secrets"] += 1
    for gw in await db.scalars(select(PaymentGateway).where(PaymentGateway.tenant_id == tid)):
        if (blob := box(f"payment_gateway:{gw.id}", gw.key_ciphertext)) is not None:
            gw.key_ciphertext = blob
            done["payment gateways"] += 1
    paid = select(PaymentAttempt).where(
        PaymentAttempt.tenant_id == tid, PaymentAttempt.data["provider_key"].astext.is_not(None)
    )
    for att in await db.scalars(paid):
        if (blob := box(f"usdt:{att.id}", bytes.fromhex(att.data["provider_key"]))) is not None:
            att.data = {**att.data, "provider_key": blob.hex()}
            done["USDT payments"] += 1
    tk = (old.totp_secret(), new.totp_secret())
    for row in await db.scalars(select(UserTotp).where(UserTotp.tenant_id == tid)):
        uid, sealed = row.user_id, row.secret_sealed
        try:
            fresh = _swap(
                lambda k, u=uid, s=sealed: totp.open_secret(k, tid, u, s),  # type: ignore[misc]
                lambda v, u=uid: totp.seal_secret(tk[1], tid, u, v),  # type: ignore[misc]
                tk,
            )
        except Unreadable:
            raise Unreadable(f"the authenticator of user {uid} opens with neither key") from None
        if fresh is not None:
            done["recovery codes cleared"] += len(row.recovery_hashes)
            row.secret_sealed, row.recovery_hashes = fresh, []
            done["authenticators"] += 1


async def rotate(
    maker: async_sessionmaker[AsyncSession], old: Settings, new: Settings
) -> Counter[str]:
    done: Counter[str] = Counter()
    async with tenant_session(maker, None) as db:
        tids = list(await db.scalars(select(Tenant.id)))
    async with tenant_session(maker, tids[0]) as db:
        for tid in tids:  # one transaction for all: half a rotation would lock values away
            await db.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tid)})
            await reseal_tenant(db, tid, old, new, done)
            await db.flush()
        await db.commit()
    return done


async def _main() -> int:
    old = get_settings()
    new = old.model_copy(update={"settings_key": os.environ.get("APP_SETTINGS_KEY_NEW", "")})
    if not new.settings_key or new.settings_secret() == old.settings_secret():
        print("APP_SETTINGS_KEY_NEW must hold a new key (32 bytes, base64)")
        return 2
    dsn = os.environ.get("APP_MIGRATE_DATABASE_URL", "")
    if not dsn:
        print("APP_MIGRATE_DATABASE_URL is needed (the migration role)")
        return 2
    engine = make_engine(dsn, pool_size=1, max_overflow=1)
    try:
        done = await rotate(make_sessionmaker(engine), old, new)
    except Unreadable as exc:
        print(f"nothing changed: {exc}")
        return 1
    finally:
        await engine.dispose()
    print("; ".join(f"{k}: {n}" for k, n in sorted(done.items())) or "nothing to do")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
