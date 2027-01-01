"""ADR-093 (issue #259): link-only products, final prices, delivery versions, after-sales period."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.modules.uploads.processing import sanitize_filename
from tests.helpers import buy, open_conversation, pay_order
from tests.test_commerce_v4 import checkout, line, set_fee, set_settings
from tests.test_commerce_v5 import FEATURES, make_promo, make_reseller
from tests.test_seo_v52 import shell  # noqa: F401  (autouse: the page template, a fresh sitemap)

API = "/api/v1"
NEW = {
    "title_i18n": {"en": "Proxy setup for Ann", "zh-CN": "代理配置"},
    "price": "200.00",
    "delivery_mode": "manual",
    "category": "gift_cards",
    "unlisted": True,
    "final_price": True,
    "pay_channels": ["zpay_alipay"],
}


def err(r) -> str:
    return r.json()["error"]["code"]


async def custom(env, admin, **over) -> dict:
    r = await admin.post(f"{API}/admin/products", json={**NEW, **over})
    assert r.status_code == 200, r.text
    return r.json()


async def upload(client, name="node.yaml", data=b"proxies: []\n") -> dict:
    r = await client.post(
        f"{API}/uploads", files={"file": (name, data, "text/plain")}, data={"kind": "file"}
    )
    assert r.status_code == 200, r.text
    return r.json()


async def start(env, **over):
    await set_fee(env, 50)
    admin, _ = await env.login("admin")
    return admin, await custom(env, admin, **over)


# ------------------------------------------------------------------------------- the listing
async def test_link_only_product_is_in_no_list_but_can_be_opened_and_bought(env):
    admin, p = await start(env)
    assert p["unlisted"] is True and p["final_price"] is True
    shown = await env.product(mode="manual", price=5000, floor=100)
    buyer, _ = await env.login("buyer")
    pid = p["id"]

    async def listed(path: str, **params) -> bool:
        r = await buyer.get(path, params=params)
        assert r.status_code == 200, (path, r.text)
        return pid in r.text

    assert not await listed(f"{API}/products", page_size=50)
    assert not await listed(f"{API}/products", q="Proxy setup")
    assert not await listed(f"{API}/products/recommended", **{"for": str(shown.id), "limit": 8})
    assert str(shown.id) in (await buyer.get("/sitemap.xml")).text
    assert not await listed("/sitemap.xml")
    assert not await listed("/")
    r = await buyer.get(f"/p/{pid}")
    assert r.status_code == 200 and 'content="noindex' in r.text
    assert "Proxy setup for Ann" in r.text
    assert 'content="noindex' not in (await buyer.get(f"/p/{shown.id}")).text

    d = (await buyer.get(f"{API}/products/{pid}")).json()
    assert d["final_price"] is True and "unlisted" not in d
    o = (await buyer.post(f"{API}/orders", json={"product_id": pid, "qty": 1})).json()
    assert (o["amount"], o["fee"], o["fee_waived"]) == ("200.00", "0.00", True)
    assert list(o["channel_totals"]) == ["zpay_alipay"]
    await pay_order(env, buyer, o)
    # bought by somebody: still not shown under recent purchases
    assert pid not in (await buyer.get(f"{API}/recent-purchases")).text
    assert pid in (await admin.get(f"{API}/admin/products", params={"q": "Proxy"})).text


async def test_a_reseller_neither_sees_nor_sells_it(env):
    _admin, p = await start(env)
    await set_settings(env, FEATURES)
    reseller, user = await env.login("buyer")
    await make_reseller(env, user)
    assert p["id"] not in (await reseller.get(f"{API}/reseller/products")).text
    r = await reseller.put(f"{API}/reseller/products/{p['id']}", json={"hidden": False})
    assert r.status_code == 404


async def test_final_price_in_the_cart_and_with_codes(env):
    admin, p = await start(env, manual_stock=None, pay_channels=None)
    plain = await env.product(mode="manual", price=10000, floor=100)
    await make_promo(admin, code="TEN", kind="percent", value=100, per_user_limit=5)
    await make_promo(admin, code="NOFEE", kind="no_fee", value=1, per_user_limit=5)
    buyer, _ = await env.login("buyer")
    mine = type("P", (), {"id": uuid.UUID(p["id"])})
    items = [line(mine), line(plain)]
    q = (await buyer.post(f"{API}/cart/quote", json={"items": items})).json()
    assert (q["subtotal"], q["fee"], q["total"]) == ("300.00", "5.00", "305.00")
    co = (await checkout(buyer, items)).json()
    fees = sorted(o["fee"] for o in co["orders"])
    assert fees == ["0.00", "5.00"]
    # a percentage code lowers the final price and still adds no fee
    o = (
        await buyer.post(
            f"{API}/orders", json={"product_id": p["id"], "qty": 1, "promo_code": "TEN"}
        )
    ).json()
    assert (o["amount"], o["fee"]) == ("180.00", "0.00")
    r = await buyer.delete(f"{API}/orders/{o['id']}/promo")
    assert (r.json()["amount"], r.json()["fee"]) == ("200.00", "0.00")
    # there is no fee that a fee-free code could waive
    r = await buyer.post(f"{API}/orders/{o['id']}/promo", json={"code": "NOFEE"})
    assert r.status_code == 422 and err(r) == "promo_not_applicable"


async def test_listing_switches_can_be_changed(env):
    admin, p = await start(env)
    r = await admin.patch(
        f"{API}/admin/products/{p['id']}", json={"unlisted": False, "final_price": False}
    )
    assert r.status_code == 200
    buyer, _ = await env.login("buyer")
    assert p["id"] in (await buyer.get(f"{API}/products", params={"page_size": 50})).text
    o = (await buyer.post(f"{API}/orders", json={"product_id": p["id"], "qty": 1})).json()
    assert (o["amount"], o["fee_waived"]) == ("210.00", False)


# ------------------------------------------------------------------------------- delivery
async def paid(env, **over):
    admin, p = await start(env, **over)
    buyer, _ = await env.login("buyer")
    o = (await buyer.post(f"{API}/orders", json={"product_id": p["id"], "qty": 1})).json()
    await pay_order(env, buyer, o)
    return admin, buyer, o


def admin_url(o, what: str) -> str:
    return f"{API}/admin/orders/{o['id']}/{what}"


async def test_files_versions_and_who_may_read_them(env):
    admin, buyer, o = await paid(env)
    conf = await upload(admin)
    notes = await upload(admin, "Read me.txt", b"hello")
    assert (conf["name"], notes["name"]) == ("node.yaml", "Read me.txt")
    both = [conf["id"], notes["id"]]
    r = await admin.post(admin_url(o, "deliver"), json={"attachment_ids": both})
    assert r.status_code == 200, r.text
    mine = f"{API}/orders/{o['id']}"
    d = (await buyer.get(mine)).json()["manual_delivery"]
    assert [f["name"] for f in d["files"]] == ["node.yaml", "Read me.txt"]
    assert (d["version"], d["text"], d["history"], d["updated_at"]) == (1, None, [], None)
    assert d["attachment"]["id"] == conf["id"]  # older clients

    new = await upload(admin, data=b"proxies: [a]\n")
    body = {"text": "new node", "attachment_ids": [new["id"], notes["id"]]}
    r = await admin.put(admin_url(o, "delivery"), json=body)
    assert r.status_code == 200, r.text
    d = (await buyer.get(mine)).json()["manual_delivery"]
    assert (d["version"], d["text"]) == (2, "new node") and d["updated_at"]
    assert [f["id"] for f in d["files"]] == [new["id"], notes["id"]]
    (old,) = d["history"]
    assert old["version"] == 1 and [f["id"] for f in old["files"]] == both

    got = await buyer.get(f"{API}/files/{conf['id']}")  # the earlier version stays readable
    assert got.content == b"proxies: []\n" and "node.yaml" in got.headers["content-disposition"]
    assert got.headers["content-type"].startswith("text/plain")
    other, _ = await env.login("buyer")
    assert (await other.get(f"{API}/files/{conf['id']}")).status_code == 404
    assert (await other.get(f"{API}/files/{new['id']}")).status_code == 404
    audit = await env.scalar(
        "SELECT detail::text FROM audit_log WHERE action = 'order.delivery_updated'"
    )
    assert '"version": 2' in audit and "new node" not in audit


async def test_a_recalled_chat_message_does_not_take_a_delivered_file_away(env):
    admin, buyer, o = await paid(env)
    conv = await open_conversation(buyer)
    f = await upload(admin)
    r = await admin.post(
        f"{API}/admin/conversations/{conv['id']}/messages",
        json={"client_msg_id": "recall-1", "type": "file", "attachment_id": f["id"]},
    )
    assert r.status_code == 200, r.text
    await admin.post(admin_url(o, "deliver"), json={"attachment_ids": [f["id"]]})
    await admin.put(admin_url(o, "delivery"), json={"text": "without a file"})
    r = await admin.post(f"{API}/chat/messages/{r.json()['id']}/recall", json={})
    assert r.status_code == 200, r.text
    assert (await buyer.get(f"{API}/files/{f['id']}")).content == b"proxies: []\n"


async def test_versions_cannot_be_changed_by_the_application(env):
    admin, _buyer, o = await paid(env)
    await admin.post(admin_url(o, "deliver"), json={"text": "one"})
    for sql in ("UPDATE order_deliveries SET text = 'x'", "DELETE FROM order_deliveries"):
        async with env.api_session() as db:
            with pytest.raises(DBAPIError, match="permission denied"):
                await db.execute(text(sql))
    assert await env.scalar("SELECT text FROM order_deliveries") == "one"


async def test_delivery_rules(env):
    admin, buyer, o = await paid(env)
    for body in ({}, {"text": "   "}):
        r = await admin.post(admin_url(o, "deliver"), json=body)
        assert r.status_code == 422 and err(r) == "delivery_empty"
    # a buyer's private upload never becomes a delivery, not even on an update
    theirs = await upload(buyer, "mine.yaml")
    assert theirs["name"] == "mine.yaml.txt"  # buyers' files always end in .txt
    r = await admin.post(admin_url(o, "deliver"), json={"attachment_ids": [theirs["id"]]})
    assert r.status_code == 404
    r = await admin.put(admin_url(o, "delivery"), json={"text": "early"})
    assert r.status_code == 409  # nothing was delivered yet
    assert (await admin.post(admin_url(o, "deliver"), json={"text": "one"})).status_code == 200
    r = await admin.put(admin_url(o, "delivery"), json={"attachment_ids": [theirs["id"]]})
    assert r.status_code == 404
    r = await buyer.put(admin_url(o, "delivery"), json={"text": "x"})
    assert r.status_code == 403
    assert await env.scalar("SELECT count(*) FROM order_deliveries") == 1


async def test_another_staff_member_can_keep_the_files(env):
    admin, buyer, o = await paid(env)
    f = await upload(admin)
    await admin.post(admin_url(o, "deliver"), json={"text": "a", "attachment_ids": [f["id"]]})
    agent, _ = await env.login("agent")
    r = await agent.put(admin_url(o, "delivery"), json={"text": "b", "attachment_ids": [f["id"]]})
    assert r.status_code == 200, r.text
    d = (await buyer.get(f"{API}/orders/{o['id']}")).json()["manual_delivery"]
    assert d["text"] == "b" and [x["id"] for x in d["files"]] == [f["id"]]


def at(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


@pytest.mark.parametrize(
    ("period", "length"),
    [({"hours": 72}, timedelta(hours=72)), ({"hours": 0}, None), ({"months": 1}, timedelta(30))],
)
async def test_after_sales_period_at_delivery_and_later(env, period, length):
    admin, buyer, o = await paid(env, after_sales_hours=24)
    r = await admin.post(admin_url(o, "deliver"), json={"text": "one", "after_sales": period})
    assert r.status_code == 200, r.text

    async def left() -> timedelta | None:
        v = (await buyer.get(f"{API}/orders/{o['id']}")).json()
        end = v["after_sales_until"]
        return at(end) - at(v["delivered_at"]) if end else None

    got = await left()
    assert got == length if length is None or "hours" in period else got >= timedelta(28)
    # changed later: counted from the delivery, not from today
    r = await admin.put(admin_url(o, "after-sales-period"), json={"hours": 240})
    assert r.status_code == 200 and await left() == timedelta(hours=240)
    assert await env.scalar("SELECT terms->>'after_sales_hours' FROM orders") == "240"


async def test_after_sales_period_needs_one_unit_and_a_delivery(env):
    admin, _buyer, o = await paid(env)
    for bad in ({}, {"hours": 1, "months": 1}, {"hours": -1}, {"months": 13}):
        assert (await admin.put(admin_url(o, "after-sales-period"), json=bad)).status_code == 422
    r = await admin.put(admin_url(o, "after-sales-period"), json={"hours": 1})
    assert r.status_code == 409


async def test_a_replacement_is_a_new_version(env):
    admin, buyer, o = await paid(env)
    f = await upload(admin)
    await admin.post(admin_url(o, "deliver"), json={"text": "one", "attachment_ids": [f["id"]]})
    r = await buyer.post(
        f"{API}/orders/{o['id']}/after-sales", json={"reason": "other", "description": "It fails"}
    )
    assert r.status_code in (200, 201), r.text
    tid = (await admin.get(f"{API}/admin/after-sales")).json()["items"][0]["id"]
    r = await admin.post(
        f"{API}/admin/after-sales/{tid}/action", json={"action": "replace", "delivery_text": "two"}
    )
    assert r.status_code == 200, r.text
    d = (await buyer.get(f"{API}/orders/{o['id']}")).json()["manual_delivery"]
    assert (d["version"], d["text"], d["history"][0]["text"]) == (2, "two", "one")
    assert [x["id"] for x in d["files"]] == [f["id"]]


@pytest.mark.parametrize(
    ("raw", "buyer", "staff"),
    [
        ("node.yaml", "node.yaml.txt", "node.yaml"),
        ("A.B.YML", "A.B.YML.txt", "A.B.yml"),
        ("page.html", "page.html.txt", "page.html.txt"),
        ("run.sh", "run.sh.txt", "run.sh.txt"),
        (".yaml", "yaml.txt", "yaml.txt"),
        ("../../x/conf.json", "conf.json.txt", "conf.json"),
        ("x" * 200 + ".yaml", "x" * 96 + ".txt", "x" * 95 + ".yaml"),
        (None, "message.txt", "message.txt"),
    ],
)
def test_file_names(raw, buyer, staff):
    assert sanitize_filename(raw) == buyer
    assert sanitize_filename(raw, keep=True) == staff
    assert len(staff) <= 100


async def test_plain_buy_still_works(env):
    await set_fee(env, 50)
    p = await env.product(mode="manual", price=10000, floor=100)
    buyer, _ = await env.login("buyer")
    o = await buy(buyer, p)
    assert (o["amount"], o["fee_waived"]) == ("105.00", False)
