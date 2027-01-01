"""ADR-092 (issues #257, #258): a promo code on an unpaid order, fee-free codes, final prices and
payment methods chosen by staff for one order or offer."""

from __future__ import annotations

import pytest

from app.modules.payments.channels import price_before_fee, split_amount
from tests.helpers import buy, notify_params, open_conversation, pay_order, send_quote
from tests.test_commerce_v4 import NOTIFY, checkout, line, set_fee, set_settings
from tests.test_commerce_v5 import (
    FEATURES,
    assert_ledger_balanced,
    ledger_sum,
    make_promo,
    make_reseller,
)
from tests.test_usdt_v52 import mock, set_channels  # noqa: F401  (fixture re-export)

API = "/api/v1"


def promo_url(o) -> str:
    return f"{API}/orders/{o['id']}/promo"


def price_url(o) -> str:
    return f"{API}/admin/orders/{o['id']}/price"


def err(r) -> str:
    return r.json()["error"]["code"]


async def two_channels(env, alipay=50, usdt=10):
    await set_channels(
        env,
        {
            "zpay_alipay": {"surcharge_permille": alipay},
            "usdt_trc20": {"enabled": True, "surcharge_permille": usdt},
        },
    )


async def start(env, price=10000, floor=100, **promo):
    await set_fee(env, 50)
    admin, _ = await env.login("admin")
    if promo:
        await make_promo(admin, **promo)
    p = await env.product(mode="manual", price=price, floor=floor)
    buyer, _ = await env.login("buyer")
    return admin, buyer, p


# ---------------------------------------------------------------- the price left after a fee
@pytest.mark.parametrize("whole", [False, True])
@pytest.mark.parametrize("rate", [0, 10, 30, 50, 200])
def test_price_before_fee_is_the_largest_that_fits(rate, whole):
    for total in (1, 2, 99, 101, 10000, 12345, 99999):
        base = price_before_fee(total, rate, whole)
        assert base == 0 or split_amount(base, rate, 0, whole)[1] <= total
        assert split_amount(base + 1, rate, 0, whole)[1] > total


# ---------------------------------------------------------------- a code on an unpaid order
async def test_forgotten_code_on_an_unpaid_order(env):
    _admin, buyer, p = await start(env, code="FIVE", kind="fixed", value=500)
    o = await buy(buyer, p)
    assert (o["amount"], o["can_use_promo"]) == ("105.00", True)
    r = await buyer.post(promo_url(o), json={"code": " five "})
    assert r.status_code == 200, r.text
    n = r.json()
    assert (n["subtotal"], n["discount_minor"], n["fee"], n["amount"]) == (
        "100.00",
        500,
        "4.75",
        "99.75",
    )
    assert n["promo_code"] == "FIVE" and n["version"] == o["version"] + 1
    assert await env.scalar("SELECT used_count FROM promo_codes") == 1
    await pay_order(env, buyer, n)
    assert await env.scalar("SELECT status FROM orders") == "paid"
    assert await env.scalar("SELECT status FROM promo_redemptions") == "used"
    assert await ledger_sum(env, "promo_discount") == 500
    await assert_ledger_balanced(env)


async def test_code_can_be_replaced_and_taken_off(env):
    admin, buyer, p = await start(env, code="FIVE", kind="fixed", value=500)
    await make_promo(admin, code="TEN", kind="percent", value=100)
    o = await buy(buyer, p, promo_code="FIVE")
    n = (await buyer.post(promo_url(o), json={"code": "TEN"})).json()
    assert (n["promo_code"], n["discount_minor"]) == ("TEN", 1000)
    used = "SELECT used_count FROM promo_codes WHERE code=:c"
    assert await env.scalar(used, c="FIVE") == 0 and await env.scalar(used, c="TEN") == 1
    # the same code again is no second use (one per buyer)
    n = (await buyer.post(promo_url(o), json={"code": "TEN"})).json()
    assert n["discount_minor"] == 1000 and await env.scalar(used, c="TEN") == 1
    r = await buyer.delete(promo_url(o))
    assert r.status_code == 200, r.text
    assert (r.json()["amount"], r.json()["promo_code"]) == ("105.00", None)
    assert await env.scalar(used, c="TEN") == 0
    # paid without a code: the redemption row that was given back is not counted again
    await pay_order(env, buyer, r.json())
    assert await env.scalar(used, c="TEN") == 0
    assert await env.scalar("SELECT status FROM promo_redemptions") == "released"


async def test_refused_code_changes_nothing(env):
    _admin, buyer, p = await start(env, code="FIVE", kind="fixed", value=500)
    o = await buy(buyer, p, promo_code="FIVE")
    for code, want in (("NOPE", "promo_invalid"), ("x", "promo_invalid")):
        r = await buyer.post(promo_url(o), json={"code": code})
        assert r.status_code == 422 and err(r) == want
    now = (await buyer.get(f"{API}/orders/{o['id']}")).json()
    assert (now["amount"], now["promo_code"], now["version"]) == (o["amount"], "FIVE", o["version"])
    assert await env.scalar("SELECT used_count FROM promo_codes") == 1
    assert await env.scalar("SELECT status FROM promo_redemptions") == "reserved"


async def test_code_is_for_the_owner_and_an_unpaid_order_only(env):
    _admin, buyer, p = await start(env, code="FIVE", kind="fixed", value=500)
    o = await buy(buyer, p)
    other, _ = await env.login("buyer")
    assert (await other.post(promo_url(o), json={"code": "FIVE"})).status_code == 404
    anon = env.client()
    assert (await anon.post(promo_url(o), json={"code": "FIVE"})).status_code == 401
    await pay_order(env, buyer, o)
    r = await buyer.post(promo_url(o), json={"code": "FIVE"})
    assert r.status_code == 409, r.text
    assert await env.scalar("SELECT used_count FROM promo_codes") == 0
    assert (await buyer.get(f"{API}/orders/{o['id']}")).json()["can_use_promo"] is False


async def test_no_code_on_a_price_from_staff_or_in_a_cart(env):
    admin, buyer, p = await start(env, code="FIVE", kind="fixed", value=500)
    o = await buy(buyer, p)
    r = await admin.patch(price_url(o), json={"amount": "80.00", "reason": "deal"})
    assert r.status_code == 200, r.text
    r = await buyer.post(promo_url(o), json={"code": "FIVE"})
    assert r.status_code == 422 and err(r) == "promo_not_for_order"
    await checkout(buyer, [line(p), line(p)])
    oid = await env.scalar("SELECT id FROM orders WHERE checkout_id IS NOT NULL LIMIT 1")
    r = await buyer.post(f"{API}/orders/{oid}/promo", json={"code": "FIVE"})
    assert r.status_code == 422 and err(r) == "promo_not_for_order"


async def test_payment_being_checked_blocks_the_code(env):
    _admin, buyer, p = await start(env, code="FIVE", kind="fixed", value=500)
    o = await buy(buyer, p)
    await add_attempt(env, o, "unknown")
    r = await buyer.post(promo_url(o), json={"code": "FIVE"})
    assert r.status_code == 409 and err(r) == "promo_payment_open"


async def add_attempt(env, o, status):
    from sqlalchemy import text

    async with env.owner_session() as db:
        await db.execute(
            text(
                "INSERT INTO payment_attempts (id, tenant_id, local_ref, gateway_ref, channel, "
                "amount_minor, currency, status) SELECT gen_random_uuid(), tenant_id, order_no, "
                "order_no || 'X', 'zpay_alipay', amount_minor, currency, :s FROM orders "
                "WHERE id = :i"
            ),
            {"s": status, "i": o["id"]},
        )
        await db.commit()


async def test_old_payment_page_paid_after_the_code(env, gw):
    """The buyer pays the code of the old amount: held, and staff can accept what was paid."""
    admin, buyer, p = await start(env, code="FIVE", kind="fixed", value=500)
    o = await buy(buyer, p)
    r = await buyer.post(f"{API}/orders/{o['id']}/pay", json={"channel": "zpay_alipay"})
    assert "money=105.00" in r.json()["pay_url"]
    n = (await buyer.post(promo_url(o), json={"code": "FIVE"})).json()
    assert n["amount"] == "99.75"
    gw.paid[o["order_no"]] = ("105.00", "T1")
    r = await env.client().get(NOTIFY, params=notify_params(o["order_no"], "105.00", "T1"))
    assert await env.scalar("SELECT status FROM orders") == "manual_review"
    r = await admin.post(
        f"{API}/admin/orders/{o['id']}/release-hold",
        json={"outcome": "accept", "reason": "paid the old code", "accept_paid_amount": True},
    )
    assert r.status_code == 200, r.text
    assert await env.scalar("SELECT status FROM orders") == "paid"
    assert await env.scalar("SELECT amount_minor FROM orders") == 10500
    assert await env.scalar("SELECT discount_minor FROM orders") == 0
    assert await env.scalar("SELECT used_count FROM promo_codes") == 0  # free for the next order
    await assert_ledger_balanced(env)


async def test_reused_order_must_hold_the_code_asked_for(env):
    env.res.settings = env.res.settings.model_copy(update={"order_reuse_open": True})
    _admin, buyer, p = await start(env, code="FIVE", kind="fixed", value=500)
    o = await buy(buyer, p, promo_code="FIVE")
    assert (await buy(buyer, p, promo_code="FIVE"))["id"] == o["id"]
    await buyer.delete(promo_url(o))
    n = await buy(buyer, p, promo_code="FIVE")
    assert n["id"] != o["id"] and n["discount_minor"] == 500


async def test_code_held_by_the_buyers_own_unpaid_order_is_named(env):
    _admin, buyer, p = await start(env, code="FIVE", kind="fixed", value=500)
    o = await buy(buyer, p, promo_code="FIVE")
    again = {"product_id": str(p.id), "qty": 2, "promo_code": "FIVE"}
    assert err(await buyer.post(f"{API}/orders", json=again)) == "promo_on_unpaid_order"
    await pay_order(env, buyer, o)
    assert err(await buyer.post(f"{API}/orders", json=again)) == "promo_user_limit"


# ---------------------------------------------------------------- a code that waives the fee
async def test_fee_free_code(env, gw, mock):  # noqa: F811
    await two_channels(env)
    admin, _ = await env.login("admin")
    made = await make_promo(admin, code="NOFEE", kind="no_fee", value=77, max_discount_minor=5)
    assert (made["kind"], made["value"], made["max_discount_minor"]) == ("no_fee", 1, None)
    p = await env.product(mode="manual", price=10000, floor=100)
    buyer, _ = await env.login("buyer")
    v = await buyer.post(
        f"{API}/promo/validate",
        json={"code": "nofee", "items": [{"product_id": str(p.id), "qty": 1}]},
    )
    assert (v.json()["no_fee"], v.json()["fee_free"], v.json()["discount_minor"]) == (
        True,
        [True],
        0,
    )
    o = await buy(buyer, p, promo_code="NOFEE")
    assert (o["amount"], o["fee"], o["fee_rate"], o["fee_waived"]) == ("100.00", "0.00", "0%", True)
    for c in ("zpay_alipay", "usdt_trc20"):
        assert o["channel_totals"][c] == {"fee": "0.00", "fee_rate": "0%", "amount": "100.00"}
        r = await buyer.post(f"{API}/orders/{o['id']}/pay", json={"channel": c})
        assert r.status_code == 200, r.text
        assert (await buyer.get(f"{API}/orders/{o['id']}")).json()["amount"] == "100.00"
    # off again: the channel the buyer picked last has its fee back
    n = (await buyer.delete(promo_url(o))).json()
    assert (n["amount"], n["fee_waived"]) == ("101.00", False)


async def test_fee_free_code_in_a_cart_covers_its_products_only(env):
    await set_fee(env, 50)
    admin, _ = await env.login("admin")
    a = await env.product(mode="manual", price=10000, floor=100, title="A")
    b = await env.product(mode="manual", price=2000, floor=100, title="B")
    await make_promo(admin, code="NOFEE", kind="no_fee", product_ids=[str(a.id)])
    buyer, _ = await env.login("buyer")
    items = [line(a), line(b)]
    q = (await buyer.post(f"{API}/cart/quote", json={"items": items, "promo_code": "NOFEE"})).json()
    assert (q["fee"], q["total"], q["promo"]["no_fee"]) == ("1.00", "121.00", True)
    r = await checkout(buyer, items, promo_code="NOFEE")
    assert r.status_code == 200, r.text
    co = r.json()["checkout"]
    assert co["amount"] == "121.00" and co["channel_totals"]["zpay_alipay"]["amount"] == "121.00"
    pay = await buyer.post(
        f"{API}/checkouts/{co['checkout_no']}/pay", json={"channel": "zpay_alipay"}
    )
    assert pay.status_code == 200 and "money=121.00" in pay.json()["pay_url"]


async def test_fee_free_code_limits_count(env):
    _admin, buyer, p = await start(
        env, code="NOFEE", kind="no_fee", usage_limit=1, min_subtotal_minor=20000
    )
    r = await buyer.post(
        f"{API}/orders", json={"product_id": str(p.id), "qty": 1, "promo_code": "NOFEE"}
    )
    assert err(r) == "promo_min_subtotal"
    o = await buy(buyer, p, qty=2, promo_code="NOFEE")
    other, _ = await env.login("buyer")
    r = await other.post(
        f"{API}/orders", json={"product_id": str(p.id), "qty": 2, "promo_code": "NOFEE"}
    )
    assert err(r) == "promo_exhausted"
    await pay_order(env, buyer, o)
    assert await ledger_sum(env, "surcharge_revenue") == 0
    await assert_ledger_balanced(env)


async def test_percent_code_still_needs_a_value(env):
    admin, _ = await env.login("admin")
    r = await admin.post(f"{API}/admin/promo-codes", json={"code": "ABC", "kind": "percent"})
    assert r.status_code == 422


# ---------------------------------------------------------------- final price set by staff
async def test_final_price_is_what_the_buyer_pays_on_every_channel(env, gw, mock):  # noqa: F811
    await two_channels(env)
    agent, _ = await env.login("agent")
    p = await env.product(mode="manual", price=10000, floor=100)
    buyer, _ = await env.login("buyer")
    o = await buy(buyer, p)
    assert o["amount"] == "105.00"
    r = await agent.patch(
        price_url(o), json={"amount": "88.00", "reason": "agreed in the chat", "final": True}
    )
    assert r.status_code == 200, r.text
    n = r.json()
    assert (n["amount"], n["subtotal"], n["fee"], n["fee_waived"], n["price_agreed"]) == (
        "88.00",
        "88.00",
        "0.00",
        True,
        True,
    )
    mine = (await buyer.get(f"{API}/orders/{o['id']}")).json()
    assert {c: t["amount"] for c, t in mine["channel_totals"].items()} == {
        "zpay_alipay": "88.00",
        "usdt_trc20": "88.00",
    }
    assert "price_agreed" not in mine and "pay_channels" not in mine
    r = await buyer.post(f"{API}/orders/{o['id']}/pay", json={"channel": "usdt_trc20"})
    assert r.status_code == 200, r.text
    r = await buyer.post(f"{API}/orders/{o['id']}/pay", json={"channel": "zpay_alipay"})
    assert "money=88.00" in r.json()["pay_url"]


async def test_final_price_limited_to_one_method_and_opened_again(env, gw, mock):  # noqa: F811
    await two_channels(env)
    agent, _ = await env.login("agent")
    p = await env.product(mode="manual", price=10000, floor=100)
    buyer, _ = await env.login("buyer")
    o = await buy(buyer, p)
    body = {"amount": "88.00", "reason": "x", "final": True}
    r = await agent.patch(price_url(o), json={**body, "pay_channels": ["usdt_trc20"]})
    assert r.status_code == 200 and r.json()["pay_channels"] == ["usdt_trc20"]
    assert list(r.json()["channel_totals"]) == ["usdt_trc20"]
    r = await buyer.post(f"{API}/orders/{o['id']}/pay", json={"channel": "zpay_alipay"})
    assert r.status_code == 422 and err(r) == "channel_not_allowed"
    # a later change that does not mention the methods keeps them; [] opens all again
    r = await agent.patch(price_url(o), json={"amount": "90.00", "reason": "x"})
    n = r.json()
    assert (n["amount"], n["fee_waived"], list(n["channel_totals"])) == (
        "90.90",
        False,
        ["usdt_trc20"],
    )
    r = await agent.patch(price_url(o), json={"amount": "90.00", "reason": "x", "pay_channels": []})
    assert r.json()["pay_channels"] is None and len(r.json()["channel_totals"]) == 2
    r = await agent.patch(price_url(o), json={**body, "pay_channels": ["nonsense"]})
    assert r.status_code == 422


async def test_limit_that_leaves_no_method_is_refused(env):
    await two_channels(env)
    agent, _ = await env.login("agent")
    p = await env.product(mode="manual", price=10000, floor=100)
    buyer, _ = await env.login("buyer")
    o = await buy(buyer, p)
    r = await agent.patch(
        price_url(o), json={"amount": "88.00", "reason": "x", "pay_channels": ["usdt_bep20"]}
    )
    assert r.status_code == 422 and err(r) == "no_channel_left"
    assert await env.scalar("SELECT amount_minor FROM orders") == 10500


async def test_floor_counts_what_is_left_after_the_highest_fee(env):
    agent_admin, buyer, p = await start(env, price=10000, floor=8000)
    o = await buy(buyer, p)
    r = await agent_admin.patch(
        price_url(o), json={"amount": "83.99", "reason": "x", "final": True}
    )
    assert r.status_code == 422 and err(r) == "reprice_below_floor"
    r = await agent_admin.patch(
        price_url(o), json={"amount": "84.00", "reason": "x", "final": True}
    )
    assert r.status_code == 200, r.text


async def test_final_price_settles_and_removes_a_code(env):
    admin, buyer, p = await start(env, code="FIVE", kind="fixed", value=500)
    o = await buy(buyer, p, promo_code="FIVE")
    r = await admin.patch(price_url(o), json={"amount": "60.00", "reason": "x", "final": True})
    assert r.status_code == 200, r.text
    await pay_order(env, buyer, r.json())
    assert await env.scalar("SELECT status FROM orders") == "paid"
    assert await env.scalar("SELECT used_count FROM promo_codes") == 0
    assert await ledger_sum(env, "sales_revenue") == -6000
    assert await ledger_sum(env, "surcharge_revenue") == 0
    await assert_ledger_balanced(env)


async def test_old_price_paid_after_a_final_price(env, gw):
    admin, buyer, p = await start(env)
    o = await buy(buyer, p)
    await buyer.post(f"{API}/orders/{o['id']}/pay", json={"channel": "zpay_alipay"})
    r = await admin.patch(
        price_url(o),
        json={"amount": "60.00", "reason": "x", "final": True, "confirm_open_payment": True},
    )
    assert r.status_code == 200, r.text
    gw.paid[o["order_no"]] = ("105.00", "T1")
    await env.client().get(NOTIFY, params=notify_params(o["order_no"], "105.00", "T1"))
    r = await admin.post(
        f"{API}/admin/orders/{o['id']}/release-hold",
        json={"outcome": "accept", "reason": "paid the old price", "accept_paid_amount": True},
    )
    assert r.status_code == 200, r.text
    row = "SELECT amount_minor || '/' || fee_minor || '/' || fee_permille || '/' || fee_waived"
    assert await env.scalar(f"{row} FROM orders") == "10500/500/50/false"
    await assert_ledger_balanced(env)


async def test_final_price_takes_a_resellers_markup_from_what_is_left(env):
    await set_fee(env, 50)
    await set_settings(env, FEATURES)
    _rb, ru = await env.login("buyer")
    await make_reseller(env, ru, "shopa", kind="fixed", value=300)
    p = await env.product(mode="manual", price=10000, floor=100)
    buyer, _ = await env.login("buyer")
    r = await buyer.post(
        f"{API}/orders",
        json={"product_id": str(p.id), "qty": 1},
        headers={"X-Storefront": "shopa"},
    )
    assert r.json()["can_use_promo"] is False
    agent, _ = await env.login("agent")
    r = await agent.patch(
        price_url(r.json()), json={"amount": "106.05", "reason": "x", "final": True}
    )
    assert r.status_code == 200, r.text
    assert await env.scalar("SELECT reseller_markup_minor FROM orders") == 100  # 101.00 - 100.00


# ---------------------------------------------------------------- offers in the chat
async def test_offer_with_a_final_price_and_one_method(env, gw, mock):  # noqa: F811
    await two_channels(env)
    agent, _ = await env.login("agent")
    p = await env.product(mode="manual", price=10000, floor=100)
    buyer, _ = await env.login("buyer")
    conv = await open_conversation(buyer, p.id)
    sent = await send_quote(
        agent,
        conv["id"],
        "88.00",
        product_id=str(p.id),
        final=True,
        pay_channels=["usdt_trc20"],
    )
    card = sent.get("payload") or sent
    assert card["final_price"] is True and card["pay_channels"] == ["usdt_trc20"]
    r = await buyer.post(f"{API}/quotes/{card['quote_id']}/accept")
    assert r.status_code == 200, r.text
    o = r.json()
    o = (await buyer.get(f"{API}/orders/{o.get('id') or o['order']['id']}")).json()
    assert (o["amount"], o["fee_waived"], o["can_use_promo"]) == ("88.00", True, False)
    assert list(o["channel_totals"]) == ["usdt_trc20"]


async def test_changed_offer_is_refused(env):
    """Neither the final price nor the methods can be changed behind the signature."""
    from sqlalchemy import text

    await two_channels(env)
    agent, _ = await env.login("agent")
    p = await env.product(mode="manual", price=10000, floor=100)
    for change in ("final_price = true", "pay_channels = ARRAY['usdt_trc20']"):
        buyer, _ = await env.login("buyer")
        conv = await open_conversation(buyer, p.id)
        sent = await send_quote(agent, conv["id"], "88.00", product_id=str(p.id))
        card = sent.get("payload") or sent
        async with env.owner_session() as db:
            await db.execute(
                text(f"UPDATE quotes SET {change} WHERE id = :i"),  # noqa: S608
                {"i": card["quote_id"]},
            )
            await db.commit()
        r = await buyer.post(f"{API}/quotes/{card['quote_id']}/accept")
        assert r.status_code == 409, r.text


async def test_offer_below_the_floor_after_the_fee(env):
    admin, buyer, p = await start(env, price=10000, floor=8000)
    conv = await open_conversation(buyer, p.id)
    body = {"title": "Deal", "amount": "83.99", "qty": 1, "expires_in_minutes": 30, "final": True}
    url = f"{API}/admin/conversations/{conv['id']}/quotes"
    r = await admin.post(url, json={**body, "product_id": str(p.id)})
    assert r.status_code == 422
    r = await admin.post(url, json={**body, "amount": "84.00", "product_id": str(p.id)})
    assert r.status_code == 200, r.text
