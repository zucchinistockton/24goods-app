"""Issue #227: everything sealed under the settings key moves to a new key, or nothing does."""

from __future__ import annotations

import base64
import secrets

import pytest
from sqlalchemy import select, text

from app.core import secretbox, totp
from app.core.db import make_sessionmaker
from app.models import PaymentGateway, UserTotp
from app.ops.rotate_settings_key import Unreadable, rotate
from tests.test_twofactor import enrol


def _owner(env):
    return make_sessionmaker(env.s.owner_engine)


def _new(settings):
    key = base64.b64encode(secrets.token_bytes(32)).decode()
    return settings.model_copy(update={"settings_key": key})


async def _fill(env) -> tuple[object, str]:
    _c, u, secret, _codes = await enrol(env, role="admin")
    old = env.res.settings
    for tid, pw in ((env.tenant_id, "mail-pw-1"), (env.other_tenant_id, "mail-pw-2")):
        async with env.api_session(tid) as db:
            await secretbox.set_secret(db, old, tid, "smtp_password", pw)
            await db.commit()
    async with env.owner_session() as db:
        gw = PaymentGateway(
            tenant_id=env.tenant_id, label="g", gateway="https://g.example", merchant_id="1",
            mode="redirect", enabled=False, key_ciphertext=b"x", created_by=u.id,
        )  # fmt: skip
        db.add(gw)
        await db.flush()
        gw.key_ciphertext = secretbox.seal(
            old.settings_secret(), env.tenant_id, f"payment_gateway:{gw.id}", "gw-key"
        )
        await db.commit()
    return u, secret


async def test_everything_opens_with_the_new_key_only(env):
    u, secret = await _fill(env)
    old, new = env.res.settings, _new(env.res.settings)
    done = await rotate(_owner(env), old, new)
    assert done["settings secrets"] == 2 and done["payment gateways"] == 1
    assert done["authenticators"] == 1 and done["recovery codes cleared"] == 10
    for tid, pw in ((env.tenant_id, "mail-pw-1"), (env.other_tenant_id, "mail-pw-2")):
        async with env.api_session(tid) as db:
            assert await secretbox.get_secret(db, new, tid, "smtp_password") == pw
            assert await secretbox.get_secret(db, old, tid, "smtp_password") is None
    async with env.api_session() as db:
        gw = await db.scalar(select(PaymentGateway))
        name = f"payment_gateway:{gw.id}"
        got = secretbox.unseal(new.settings_secret(), env.tenant_id, name, gw.key_ciphertext)
        assert got == "gw-key"
        row = await db.scalar(select(UserTotp))
        assert row.recovery_hashes == []
        assert totp.open_secret(new.totp_secret(), env.tenant_id, u.id, row.secret_sealed) == secret
    assert not await rotate(_owner(env), old, new)  # a second run finds nothing to do


async def test_one_unreadable_value_changes_nothing(env):
    await _fill(env)
    async with env.owner_session() as db:
        await db.execute(text("UPDATE payment_gateways SET key_ciphertext = '\\x00'::bytea"))
        await db.commit()
    with pytest.raises(Unreadable):
        await rotate(_owner(env), env.res.settings, _new(env.res.settings))
    async with env.api_session() as db:
        got = await secretbox.get_secret(db, env.res.settings, env.tenant_id, "smtp_password")
        assert got == "mail-pw-1"
