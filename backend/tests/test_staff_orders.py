"""ADR-095: staff activate a product for a customer who paid outside the shop."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal

import pytest
from sqlalchemy import text

from app import staff_order as command
from tests.test_api_tokens_v52 import bearer
from tests.test_procurement_direct import _creds, _settle
from tests.test_telegram_premium import NAME, tg  # noqa: F401  (tg: fixture)

URL = "/api/v1/admin/staff-orders"
IP = "203.0.113.7"


@pytest.fixture
async def shop(env, tg):  # noqa: F811
    """A token that may only place orders, and the body of an order."""
    admin, user = await env.login("admin")
    r = await admin.post(
        "/api/v1/admin/api-tokens",
        json={"name": "agent", "scopes": ["orders:place"], "allowed_ips": [IP]},
    )
    assert r.status_code == 201
    tg.admin, tg.user = admin, user
    tg.agent = bearer(env, r.json()["token"], **{"X-Forwarded-For": IP})
    tg.body = {"product_id": str(tg.product.id), "account": "@" + NAME, "key": "first-order"}
    return tg


async def finish(env, tg) -> None:  # noqa: F811
    await env.drain()
    await _settle(tg)
    await env.drain()


async def test_from_a_name_to_the_gift(env, shop):
    (item,) = (await shop.agent.get(f"{URL}/products")).json()["items"]
    assert item["product_id"] == str(shop.product.id) and item["needs"] == "Telegram user name"
    r = await shop.agent.post(f"{URL}/check", json={k: shop.body[k] for k in ("product_id",
                              "account")})  # fmt: skip
    assert r.json() == {"status": "passed", "price": item["price"], "currency": "CNY"}
    assert await env.scalar("SELECT count(*) FROM orders") == 0
    body = shop.body | {"received": "88.50", "method": " bank  transfer", "customer": "Li",
                        "note": "asked by phone"}  # fmt: skip
    r = await shop.agent.post(URL, json=body)
    o = r.json()
    assert r.status_code == 201 and o["placed"] and o["status"] == "paid" and not o["done"]
    assert (o["received"], o["method"], o["customer"]) == ("88.50", "bank transfer", "Li")
    await finish(env, shop)
    o = (await shop.agent.get(f"{URL}/{o['order_no']}")).json()
    assert o["activated"] and o["done"] and not o["needs_staff"] and o["seconds"] >= 0
    assert o["account"] == "@" + NAME and o["supplier"] == "avanfinity"
    assert o["task"]["cost"] == "12.190000" and o["task"]["cost_currency"] == "USD"
    assert len(shop.fake.paid) == 1 and await _creds(env) == 0
    # the books: received outside the shop, no fee
    rows = {a: n for a, n in await _all(env, "SELECT account, amount_minor FROM ledger_entries")}
    assert rows == {"gateway_clearing:offline": 8850, "sales_revenue": -8850}
    assert await env.scalar("SELECT sold FROM products WHERE id = :p", p=shop.product.id) == 1
    rep = (await shop.agent.get(URL)).json()
    (s,) = rep["summary"]
    assert (s["orders"], s["activated"], s["needs_staff"], s["received"]) == (1, 1, 0, "88.50")
    assert s["cost"] == {"USD": "12.190000"} and len(rep["items"]) == 1


async def _all(env, sql: str) -> list:
    async with env.owner_session() as db:
        return [tuple(r) for r in await db.execute(text(sql))]


async def test_one_key_is_one_order(env, shop):
    shop.fake.wallet = Decimal("200")
    first = (await shop.agent.post(URL, json=shop.body)).json()
    again = await shop.agent.post(URL, json=shop.body)
    assert again.status_code == 200 and again.json()["placed"] is False
    assert again.json()["order_id"] == first["order_id"]
    await finish(env, shop)
    assert (await shop.agent.post(URL, json=shop.body)).json()["activated"]
    # the same account with a new key: only when it is meant
    other = shop.body | {"key": "second-order"}
    r = await shop.agent.post(URL, json=other)
    assert r.status_code == 409 and r.json()["error"]["code"] == "same_account_recently"
    assert await env.scalar("SELECT count(*) FROM orders") == 1 and len(shop.fake.paid) == 1
    assert (await shop.agent.post(URL, json=other | {"again": True})).status_code == 201
    await finish(env, shop)
    assert len(shop.fake.paid) == 2


async def test_a_refused_account_leaves_nothing_behind(env, shop):
    r = await shop.agent.post(URL, json=shop.body | {"account": "Nobody_Here"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "preflight_recipient_refused"
    r = await shop.agent.post(URL, json=shop.body | {"account": "not a name"})
    assert r.json()["error"]["code"] == "session_telegram_name" and "not a name" not in r.text
    for bad in ({"received": "-1"}, {"received": "1.234"}, {"key": "short"}, {"extra": 1}):
        r = await shop.agent.post(URL, json=shop.body | bad)
        assert r.status_code == 422 and NAME not in r.text, bad
    assert await env.scalar("SELECT count(*) FROM orders") == 0 and shop.fake.paid == []
    # the key and the account are free for the right data
    assert (await shop.agent.post(URL, json=shop.body)).status_code == 201


async def test_an_own_test_books_nothing_and_can_be_closed(env, shop):
    r = await shop.agent.post(URL, json=shop.body | {"received": "0"})
    assert r.status_code == 201 and r.json()["received"] == "0.00"
    shop.fake.price["premium_3m"] = 9900  # the supplier asks too much: nothing is paid
    shop.fake.by_request.clear()
    await finish(env, shop)
    o = (await shop.agent.get(f"{URL}/{r.json()['order_no']}")).json()
    assert o["needs_staff"] and not o["activated"] and shop.fake.paid == []
    assert (await shop.agent.get(URL)).json()["summary"][0]["needs_staff"] == 1
    assert await env.scalar("SELECT count(*) FROM ledger_entries") == 0
    assert await env.scalar("SELECT sold FROM products WHERE id = :p", p=shop.product.id) == 0
    r = await shop.admin.post(
        f"/api/v1/admin/orders/{o['order_id']}/refund", json={"reference": "own test"}
    )
    assert r.status_code == 200 and r.json()["status"] == "refunded", r.text
    assert await env.scalar("SELECT count(*) FROM ledger_entries") == 0


async def test_who_may_place_orders(env, shop):
    buyer, _ = await env.login("buyer")
    agent, _ = await env.login("agent")
    for c in (buyer, agent):
        assert (await c.post(URL, json=shop.body)).status_code == 403
        assert (await c.get(URL)).status_code == 403
    r = await shop.admin.post(
        "/api/v1/admin/api-tokens",
        json={"name": "reader", "scopes": ["orders:read"], "allowed_ips": [IP]},
    )
    reader = bearer(env, r.json()["token"], **{"X-Forwarded-For": IP})
    r = await reader.post(URL, json=shop.body)
    assert r.status_code == 403 and r.json()["error"]["code"] == "token_scope"
    assert (await shop.agent.get("/api/v1/admin/orders")).status_code == 403  # only this one thing
    assert await env.scalar("SELECT count(*) FROM orders") == 0
    # only products a supplier performs on an account
    async with env.owner_session() as db:
        await db.execute(text("UPDATE products SET delivery_mode = 'manual'"))
        await db.commit()
    r = await shop.agent.post(URL, json=shop.body)
    assert r.status_code == 422 and r.json()["error"]["code"] == "not_direct"


async def test_orders_are_limited_and_reported_to_staff(env, shop, monkeypatch):
    from app.modules.orders import staff_orders as svc

    told = []
    monkeypatch.setattr(svc.notify_tg, "order_event", lambda _res, o, ev, extra: told.append(ev))
    monkeypatch.setattr(svc, "PER_HOUR", (1, 3600))
    assert (await shop.agent.post(URL, json=shop.body)).status_code == 201
    r = await shop.agent.post(URL, json=shop.body | {"key": "another-one", "again": True})
    assert r.status_code == 429 and told == ["order_paid"]
    assert await env.scalar("SELECT count(*) FROM audit_log WHERE action='order.staff_placed'") == 1


async def test_the_command_on_the_server(env, shop):
    async def run(req) -> dict:
        return await command.answer(env.res, req)

    assert len((await run({"do": "products"}))["items"]) == 1
    o = await run({"do": "place", **shop.body, "received": "50"})
    assert o["placed"] and o["received"] == "50.00"
    await finish(env, shop)
    assert (await run({"do": "status", "ref": o["order_no"]}))["activated"]
    assert (await run({"do": "report"}))["summary"][0]["activated"] == 1
    bad = await run({"do": "place", **shop.body, "key": "x"})
    assert bad["error"]["code"] == "validation" and NAME not in json.dumps(bad)
    assert (await run({"do": "status", "ref": "nothing"}))["error"]["code"] == "not_found"
    assert "error" in await run({"do": "drop"})
    for raw in ("no json", "[]", '"' + "x" * command.MAX_INPUT + '"'):
        assert (await command.run(raw))["error"]["code"] == "validation"


async def test_the_same_key_twice_at_once(env, shop):
    shop.fake.wallet = Decimal("200")
    both = await asyncio.gather(*(shop.agent.post(URL, json=shop.body) for _ in range(2)))
    assert sorted(r.status_code for r in both) == [200, 201], [r.text for r in both]
    assert len({r.json()["order_id"] for r in both}) == 1
    await finish(env, shop)
    assert len(shop.fake.paid) == 1 and await env.scalar("SELECT count(*) FROM orders") == 1
