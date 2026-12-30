"""ADR-084: staff passkeys, "passkey required", and the operator's way back in."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from tests.authenticator import SoftKey, proof_header
from tests.conftest import PASSWORD
from tests.test_twofactor import code, enrol, password_step

API = "/api/v1"
KEYS = f"{API}/me/passkeys"


async def add_first(c, key: SoftKey, name: str = "Laptop", **proof) -> dict:
    r = await c.post(f"{KEYS}/options", json={"password": PASSWORD, **proof})
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "no-store"
    o = r.json()
    r = await c.post(
        KEYS,
        json={
            "challenge_id": o["challenge_id"],
            "credential": key.create(o["options"]),
            "name": name,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


async def confirmed(c, key: SoftKey, method: str, url: str, body: dict | None = None):
    """Send, get the 428, sign, send again."""
    r = await c.request(method, url, json=body)
    assert r.status_code == 428, r.text
    conf = r.json()["error"]["confirmation"]
    assert conf["method"] == "passkey"
    return await c.request(
        method, url, json=body, headers=proof_header(conf, passkey=key.get(conf["options"]))
    )


async def add_more(c, have: SoftKey, key: SoftKey, name: str = "Spare") -> dict:
    r = await confirmed(c, have, "POST", f"{KEYS}/options", {})
    assert r.status_code == 200, r.text
    o = r.json()
    r = await c.post(
        KEYS,
        json={
            "challenge_id": o["challenge_id"],
            "credential": key.create(o["options"]),
            "name": name,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


async def sign_in(env, key: SoftKey, client=None):
    c = client or env.client()
    o = (await c.post(f"{API}/auth/passkey/options")).json()
    r = await c.post(
        f"{API}/auth/passkey/login",
        json={"challenge_id": o["challenge_id"], "credential": key.get(o["options"])},
    )
    return c, r


async def audits(env, action: str) -> int:
    return await env.scalar("SELECT count(*) FROM audit_log WHERE action = :a", a=action)


async def test_register_and_sign_in(env):
    c, _u = await env.login("admin", email="boss@example.com")
    key = SoftKey()
    row = await add_first(c, key)
    assert row["name"] == "Laptop" and row["synced"] is False and row["last_used_at"] is None
    c2, r = await sign_in(env, key)
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "admin" and "sid=" in r.headers["set-cookie"]
    assert (await c2.get(f"{API}/admin/site")).status_code == 200
    st = (await c2.get(KEYS)).json()
    assert st["required"] is False and st["items"][0]["last_used_at"]
    assert "public_key" not in str(st) and "credential_id" not in str(st)
    assert await audits(env, "auth.passkey_added") == 1


async def test_first_passkey_needs_password_and_fresh_code(env):
    c, _u, secret, _ = await enrol(env, role="admin", email="boss@example.com")
    r = await c.post(f"{KEYS}/options", json={"password": "wrong", "code": code(secret, 1)})
    assert r.status_code == 403 and r.json()["error"]["code"] == "invalid_password"
    r = await c.post(f"{KEYS}/options", json={"password": PASSWORD})
    assert r.status_code == 422 and r.json()["error"]["code"] == "two_factor_invalid"
    await add_first(c, SoftKey(), code=code(secret, 1))


async def test_buyers_have_no_passkeys(env):
    c, _ = await env.login("buyer")
    assert (await c.get(KEYS)).status_code == 403
    assert (await c.post(f"{KEYS}/options", json={"password": PASSWORD})).status_code == 403


async def test_challenge_works_once(env):
    c, _ = await env.login("admin")
    key = SoftKey()
    await add_first(c, key)
    x = env.client()
    o = (await x.post(f"{API}/auth/passkey/options")).json()
    body = {"challenge_id": o["challenge_id"], "credential": key.get(o["options"])}
    assert (await x.post(f"{API}/auth/passkey/login", json=body)).status_code == 200
    r = await env.client().post(f"{API}/auth/passkey/login", json=body)
    assert r.status_code == 401 and r.json()["error"]["code"] == "passkey_invalid"


@pytest.mark.parametrize("fault", ["origin", "rp", "no_pin", "counter", "other_key", "unknown"])
async def test_refused_signatures(env, fault):
    c, _ = await env.login("admin")
    key = SoftKey()
    await add_first(c, key)
    if fault == "origin":
        key.origin = "http://testserver.evil.example"
    elif fault == "rp":
        key.rp_id = "evil.example"
    elif fault == "no_pin":
        key.uv = False
    elif fault == "counter":
        key.count = -1  # a cloned key: its counter is behind
    elif fault == "other_key":
        key.key = SoftKey().key
    else:
        key.id = b"x" * 32
    _, r = await sign_in(env, key)
    assert r.status_code == 401 and r.json()["error"]["code"] == "passkey_invalid"
    assert "set-cookie" not in r.headers
    assert await audits(env, "auth.passkey_failed") == 1


async def test_other_tenant_cannot_use_or_see_it(env):
    c, u = await env.login("admin")
    key = SoftKey()
    row = await add_first(c, key)
    async with env.api_session(env.other_tenant_id) as db:
        assert await db.scalar(text("SELECT count(*) FROM webauthn_credentials")) == 0
    # the same key signs a challenge of the other tenant: nothing is found there
    from app.modules.auth import passkeys

    cid, _ = await passkeys.new_challenge(env.s.redis, "login", env.other_tenant_id)
    async with env.api_session(env.other_tenant_id) as db:
        o = await passkeys.login_options(env.s.redis, env.res.settings, env.other_tenant_id, None)
        with pytest.raises(passkeys.PasskeyInvalid):
            await passkeys.login(
                db, env.res, env.other_tenant_id, o["challenge_id"], key.get(o["options"]), None
            )
    # and a challenge of one tenant is worthless in another
    assert await passkeys.take_challenge(env.s.redis, "login", cid, env.tenant_id) is None
    # a colleague cannot touch it either
    c2, _ = await env.login("admin")
    assert (await c2.patch(f"{KEYS}/{row['id']}", json={"name": "mine"})).status_code == 404
    assert (await c2.delete(f"{KEYS}/{row['id']}")).status_code == 404
    assert u.id


async def test_more_keys_need_an_existing_one(env):
    c, _ = await env.login("admin")
    first, second = SoftKey(), SoftKey(synced=True)
    await add_first(c, first)
    # the password alone adds nothing now
    r = await c.post(f"{KEYS}/options", json={"password": PASSWORD})
    assert r.status_code == 428
    row = await add_more(c, first, second)
    assert row["synced"] is True
    r = await confirmed(c, second, "DELETE", f"{KEYS}/{row['id']}")
    assert r.status_code == 204
    assert (await sign_in(env, second))[1].status_code == 401
    assert (await sign_in(env, first))[1].status_code == 200


async def test_required_mode(env):
    c, _u, secret, _ = await enrol(env, role="admin", email="boss@example.com")
    a, b = SoftKey(), SoftKey()
    await add_first(c, a, code=code(secret, 1))
    await add_more(c, a, b)
    # a key counts once it has worked: only the first has
    r = await c.put(f"{KEYS}/required", json={"required": True})
    assert r.status_code == 409 and r.json()["error"]["code"] == "passkey_need_two"
    assert (await sign_in(env, b))[1].status_code == 200
    # a colleague without a key would be locked out
    mate = await env.user("agent", email="mate@example.com")
    r = await c.put(f"{KEYS}/required", json={"required": True})
    assert r.status_code == 409 and r.json()["error"]["code"] == "passkey_staff_without"
    async with env.owner_session() as db:
        await db.execute(text("UPDATE users SET status='disabled' WHERE id=:i"), {"i": mate.id})
        await db.commit()
    good, r = await sign_in(env, a)
    old = c
    r = await confirmed(good, a, "PUT", f"{KEYS}/required", {"required": True})
    assert r.status_code == 200 and r.json() == {"required": True}
    # the older session is gone, the passkey session lives, a password opens nothing
    assert (await old.get(f"{API}/admin/site")).status_code == 401
    assert (await good.get(f"{API}/admin/site")).status_code == 200
    r = await env.client().post(
        f"{API}/auth/login", json={"email": "boss@example.com", "password": PASSWORD}
    )
    assert r.status_code == 403 and r.json()["error"]["code"] == "passkey_required"
    assert "set-cookie" not in r.headers and "pending_token" not in r.text
    # a session made some other way is refused at the door
    weak, _ = await env.login("admin", email="x@example.com")
    r = await weak.get(f"{API}/admin/site")
    assert r.status_code == 401 and r.json()["error"]["code"] == "passkey_required"
    # buyers are not concerned
    await env.user("buyer", email="buyer@example.com")
    await password_step(env, "buyer@example.com")
    # the general settings route cannot switch it off
    r = await good.put(f"{API}/admin/site", json={"security": {"staff_passkey_required": False}})
    assert (await good.get(KEYS)).json()["required"] is True
    # two keys are the minimum
    pid = (await good.get(KEYS)).json()["items"][0]["id"]
    r = await good.delete(f"{KEYS}/{pid}")
    assert r.status_code == 403 and r.json()["error"]["code"] == "passkey_need_two"
    # lost both: the operator command
    from app.ops.staff_auth_reset import reset

    assert await reset(env.res, "nobody@example.com") is None
    assert await reset(env.res, "boss@example.com") == 2
    assert (await good.get(f"{API}/admin/site")).status_code == 401
    assert (await sign_in(env, a))[1].status_code == 401
    _, r = await password_step(env, "boss@example.com")
    assert r.json()["two_factor_required"] is True
    assert await audits(env, "security.staff_auth_reset") == 1


async def test_staff_sign_in_is_announced(env, monkeypatch):
    from app.core import notify_tg

    sent: list[str] = []
    monkeypatch.setattr(
        notify_tg, "notify_bg", lambda _r, _t, _e, lines, **_k: sent.extend(x.key for x in lines)
    )
    await env.user("admin", email="boss@example.com")
    await password_step(env, "boss@example.com")
    await password_step(env, "boss@example.com")
    await env.user("buyer", email="b@example.com")
    await password_step(env, "b@example.com")
    assert sent == ["security.staff_signin_new", "security.staff_signin"]


async def ask_key(c, have: SoftKey | None = None) -> dict:
    body = {"security_key": True} | ({} if have else {"password": PASSWORD})
    if have is None:
        r = await c.post(f"{KEYS}/options", json=body)
    else:
        r = await confirmed(c, have, "POST", f"{KEYS}/options", body)
    assert r.status_code == 200, r.text
    return r.json()


async def answer(c, o: dict, key: SoftKey):
    return await c.post(
        KEYS,
        json={
            "challenge_id": o["challenge_id"],
            "credential": key.create(o["options"]),
            "name": "YubiKey",
        },
    )


async def test_hardware_key_is_asked_for_and_marked(env):
    c, _u = await env.login("admin", email="boss@example.com")
    o = await ask_key(c)
    assert o["options"]["authenticatorSelection"]["authenticatorAttachment"] == "cross-platform"
    assert o["options"]["hints"] == ["security-key"]
    key = SoftKey(transports=["usb", "nfc", "nonsense"])
    r = await answer(c, o, key)
    assert r.status_code == 201, r.text
    assert r.json()["security_key"] is True and r.json()["synced"] is False
    # a confirmation then names the way to the key, so the browser asks for it directly
    r = await c.post(f"{KEYS}/options", json={})
    allow = r.json()["error"]["confirmation"]["options"]["allowCredentials"]
    assert sorted(allow[0]["transports"]) == ["nfc", "usb"]
    _, r = await sign_in(env, key)
    assert r.status_code == 200, r.text


@pytest.mark.parametrize(
    "wrong", [{"synced": True}, {"transports": ["internal"]}, {"transports": ["hybrid"]}]
)
async def test_computer_or_phone_instead_of_the_key_is_refused(env, wrong):
    c, _u = await env.login("admin", email="boss@example.com")
    r = await answer(c, await ask_key(c), SoftKey(**wrong))
    assert r.status_code == 422 and r.json()["error"]["code"] == "passkey_not_key"
    assert (await c.get(KEYS)).json()["items"] == []


async def test_this_computer_is_not_marked_as_a_key(env):
    c, _u = await env.login("admin", email="boss@example.com")
    row = await add_first(c, SoftKey(transports=["internal"]))
    assert row["security_key"] is False
