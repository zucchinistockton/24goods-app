"""#190: an identical buy-now while the first order is unpaid returns that order (no second order,
no second vendor pre-check); anything that changes the order makes a new one."""

# ruff: noqa: F811  (the ``dup`` fixture is imported from the direct tests)
from __future__ import annotations

import uuid

import pytest

from app.modules.orders import reuse
from tests.test_procurement_direct import GPT, _vendor, dup, gpt_session, new_marker  # noqa: F401
from tests.test_procurement_vcc import _zovo

API = "/api/v1"


@pytest.fixture(autouse=True)
def _reuse_on(env):
    env.res.settings = env.res.settings.model_copy(update={"order_reuse_open": True})


async def _buy(client, p, **extra):
    r = await client.post(f"{API}/orders", json={"product_id": str(p.id), "qty": 1, **extra})
    assert r.status_code == 200, r.text
    return r.json()


async def _count(env, buyer_id) -> int:
    return await env.scalar("SELECT count(*) FROM orders WHERE buyer_id = :b", b=buyer_id)


async def test_the_same_buy_now_returns_the_open_order(env):
    p = await env.product(mode="manual", price=1000, floor=100)
    buyer, bu = await env.login("buyer")
    first = await _buy(buyer, p)
    assert first["reused"] is False
    again = await _buy(buyer, p)
    assert again["id"] == first["id"] and again["reused"] is True
    assert again["access_code"] is None  # the access code is shown once, at creation
    assert await _count(env, bu.id) == 1
    n = await env.scalar(
        "SELECT count(*) FROM audit_log WHERE action = 'order.reused' AND target = :t",
        t=f"order:{first['id']}",
    )
    assert n == 1


async def test_a_different_order_is_created_as_before(env):
    p = await env.product(mode="manual", price=1000, floor=100)
    buyer, bu = await env.login("buyer")
    first = await _buy(buyer, p)
    r = await buyer.post(f"{API}/orders", json={"product_id": str(p.id), "qty": 2})
    assert r.status_code == 200 and r.json()["id"] != first["id"]  # another quantity
    other, ou = await env.login("buyer")  # another buyer never gets this buyer's order
    assert (await _buy(other, p))["id"] != first["id"]
    assert await _count(env, bu.id) == 2 and await _count(env, ou.id) == 1


async def test_an_expired_paid_or_cancelled_order_is_never_reused(env):
    p = await env.product(mode="manual", price=1000, floor=100)
    buyer, _ = await env.login("buyer")
    first = await _buy(buyer, p)
    async with env.owner_session() as db:
        from sqlalchemy import text

        # too close to expiry to pay: a fresh order is better
        await db.execute(
            text("UPDATE orders SET expires_at = now() + interval '1 minute' WHERE id = :i"),
            {"i": first["id"]},
        )
        await db.commit()
    second = await _buy(buyer, p)
    assert second["id"] != first["id"] and second["reused"] is False
    async with env.owner_session() as db:
        from sqlalchemy import text

        await db.execute(
            text("UPDATE orders SET status = 'cancelled' WHERE id = :i"), {"i": second["id"]}
        )
        await db.commit()
    third = await _buy(buyer, p)
    assert third["id"] not in (first["id"], second["id"])


async def test_a_price_change_is_never_reused_at_the_old_price(env):
    p = await env.product(mode="manual", price=1000, floor=100)
    buyer, _ = await env.login("buyer")
    first = await _buy(buyer, p)
    async with env.owner_session() as db:
        from sqlalchemy import text

        await db.execute(text("UPDATE products SET price_minor = 1200 WHERE id = :i"), {"i": p.id})
        await db.commit()
    second = await _buy(buyer, p)
    assert second["id"] != first["id"] and second["reused"] is False


async def test_an_index_pointing_into_another_tenant_finds_nothing(env):
    """Cross-tenant: even a planted index entry cannot hand a buyer another tenant's order."""
    p = await env.product(mode="manual", price=1000, floor=100)
    c1, _ = await env.login("buyer")
    foreign = await _buy(c1, p)  # an open order in the first tenant
    intruder = await env.user("buyer", tenant_id=env.other_tenant_id)
    k = reuse.key(env.res.settings, intruder, ["x"])
    assert k is not None
    await env.res.redis.set(k, f"{foreign['id']}|1000", ex=600)
    async with env.api_session(env.other_tenant_id) as db:
        assert await reuse.find(db, env.res.redis, k, intruder, 1000) is None
    # and the key itself is per tenant and buyer
    assert k != reuse.key(env.res.settings, await env.user("buyer"), ["x"])


async def test_a_redis_outage_falls_back_to_a_new_order(env, monkeypatch):
    p = await env.product(mode="manual", price=1000, floor=100)
    buyer, _ = await env.login("buyer")
    first = await _buy(buyer, p)

    real_get = env.res.redis.get

    async def down(name, *a, **k):
        if str(name).startswith(reuse.PREFIX):  # only the index is down, sessions still work
            raise ConnectionError("redis down")
        return await real_get(name, *a, **k)

    monkeypatch.setattr(env.res.redis, "get", down)
    second = await _buy(buyer, p)
    assert second["id"] != first["id"]


async def test_a_direct_order_is_reused_without_a_second_vendor_check(env, dup):
    vendor = _vendor()
    await _zovo(dup, vendor, GPT)
    buyer, bu = await env.login("buyer")
    session = gpt_session(new_marker())
    first = await _buy(buyer, dup.product, session=session)
    assert vendor.preflights == 1
    again = await _buy(buyer, dup.product, session=session)
    assert again["id"] == first["id"] and again["reused"] is True
    assert vendor.preflights == 1  # going back and ordering again costs no vendor read
    # another account session is another order (and its own pre-check)
    third = await _buy(buyer, dup.product, session=gpt_session(new_marker()))
    assert third["id"] != first["id"] and vendor.preflights == 2
    assert await _count(env, bu.id) == 2


async def test_the_key_never_contains_its_inputs(env):
    buyer = type("U", (), {"tenant_id": uuid.uuid4(), "id": uuid.uuid4()})()
    k = reuse.key(env.res.settings, buyer, ["secret-session-text"])
    assert k is not None and "secret" not in k and k.startswith(reuse.PREFIX)


async def test_an_older_direct_order_is_checked_again_before_it_is_handed_back(env, dup):
    """Security review #201: the account may have changed at the vendor since the first check."""
    from sqlalchemy import text

    vendor = _vendor()
    await _zovo(dup, vendor, GPT)
    buyer, _ = await env.login("buyer")
    session = gpt_session(new_marker())
    first = await _buy(buyer, dup.product, session=session)
    async with env.owner_session() as db:
        await db.execute(
            text("UPDATE orders SET created_at = now() - interval '6 minutes' WHERE id = :i"),
            {"i": first["id"]},
        )
        await db.commit()
    again = await _buy(buyer, dup.product, session=session)
    assert again["id"] == first["id"] and vendor.preflights == 2  # passed again: same order
    vendor.direct_current_plan = "plus"  # the plan was bought elsewhere meanwhile
    r = await buyer.post(
        f"{API}/orders", json={"product_id": str(dup.product.id), "qty": 1, "session": session}
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "preflight_plan_active"
