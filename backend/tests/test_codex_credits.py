"""Codex credits (owner 2026-12-31): a one-off top-up of a ChatGPT account that has a plan.

The account rules are the opposite of a subscription's: a running Plus / Pro plan is required, not
refused. ZovoCard (``credit250`` / ``credit500``) is the first source, zzshu (``codex`` +
``creditQuantity``) the standby after a refusal that provably charged nothing.
"""

from __future__ import annotations

# ruff: noqa: F811  (the ``dup`` fixture is imported from the direct tests)
import httpx
import pytest

from app.devtools.mock_zzshu import OK_KEY, MockZzshu, create_mock_zzshu
from app.suppliers.base import OfferSpec
from app.suppliers.zovocard.direct import (
    CREDIT_COUNTRIES,
    CREDIT_PLANS,
    Preflight,
    credit_problem,
    direct_spec,
)
from app.suppliers.zzshu import ZzshuClient, ZzshuConfig, ZzshuSupplier, zzshu_spec
from tests.test_procurement_card_modes import _funding
from tests.test_procurement_direct import (
    _creds,
    _drive,
    _job,
    _settle,
    _vendor,
    dup,  # noqa: F401
    gpt_session,
    new_marker,
)
from tests.test_procurement_vcc import _sql, _zovo

CREDIT = {
    "product": "gpt",
    "plan": "credit250",
    "card_id": 4242,
    "payment_country": "PH",
    "payment_currency": "PHP",
}


def _plus_vendor(plan: str = "plus"):
    """An account with a running plan, as the vendor reports it: active, next plan in the future."""
    v = _vendor()
    v.direct_current_plan = plan
    v.preflight_over = {
        "subscription_has_active": True,
        "can_purchase_at": "2099-01-01T00:00:00Z",
    }
    return v


async def _attempt(buyer, dup):
    return await buyer.post(
        "/api/v1/orders",
        json={
            "product_id": str(dup.product.id),
            "qty": 1,
            "session": gpt_session(new_marker()),
        },
    )


# ------------------------------------------------------------------ pure parts
def test_only_the_listed_credit_keys_are_accepted_and_always_with_a_country():
    def spec(**over):
        return direct_spec(OfferSpec(kind="direct", params={**CREDIT, **over}))

    for plan in CREDIT_PLANS:
        s = spec(plan=plan)
        assert s and (s.plan, s.country, s.currency) == (plan, "PH", "PHP")
    for plan in ("credit", "credit1", "credit25000", "credit250_renew", "credits250"):
        assert spec(plan=plan) is None, plan
    assert spec(payment_country=None, payment_currency=None) is None
    for country in ("SE", "DE", "MX"):  # the vendor sells plans there, but no credits
        assert country not in CREDIT_COUNTRIES
        assert spec(payment_country=country, payment_currency="EUR") is None
    assert spec(product="claude", payment_country="US", payment_currency="USD") is None


def _pf(plan, **over):
    base = {"account_mask": None, "expires_at": None, "quote_error": False}
    return Preflight(token="t" * 8, current_plan=plan, **{**base, **over})


@pytest.mark.parametrize(
    ("pf", "why"),
    [
        (_pf("plus", has_active=True), None),
        (_pf("pro_20x"), None),
        (_pf("prolite", has_active=True), None),
        (_pf(None, has_active=True), None),
        (_pf(None), "credit_plan_required"),
        (_pf("free"), "credit_plan_required"),
        (_pf("go", has_active=True), "credit_plan_required"),
        (_pf("team", has_active=True), "credit_plan_required"),
        (_pf("plus", blocking_reason="risk"), "preflight_blocked"),
        (_pf("plus", recovery_required=True), "subscription_recovery_required"),
    ],
)
def test_credits_need_a_running_plus_or_pro_plan(pf, why):
    assert credit_problem(pf) == why


def test_the_standby_names_the_size_of_the_credits():
    def spec(plan, country="PH"):
        params = {"product": "gpt", "plan": plan, "payment_country": country}
        return zzshu_spec(OfferSpec(kind="direct", params=params))

    s = spec("credit250")
    assert s and (s.plan_type, s.credits) == ("codex", 250)
    s = spec("credit500")
    assert s and (s.plan_type, s.credits) == ("codex", 500)
    assert spec("plus").credits is None
    assert spec("credit7") is None and spec("credit250", "JP") is None


# ------------------------------------------------------------------ checkout to delivery
@pytest.mark.parametrize("plan", ["credit250", "credit500"])
async def test_an_account_with_a_plan_gets_its_credits(env, dup, plan):
    vendor = _plus_vendor()
    await _zovo(dup, vendor, {**CREDIT, "plan": plan})
    buyer, order = await dup.paid_direct(gpt_session(new_marker()))
    await _drive(env, dup, order, buyer)
    job = await _job(dup, order)
    assert job.state == "fulfilled" and vendor.direct_executions == 1
    (sent,) = vendor.direct_orders.values()
    assert (sent["plan"], sent["product"]) == (plan, "gpt")
    cards = (await buyer.post(f"/api/v1/orders/{order['id']}/reveal")).json()["cards"]
    assert cards[0]["code"] == f"gpt/{plan}----b***@example.test----{job.upstream_ref}"
    assert await _creds(env) == 0


@pytest.mark.parametrize(
    ("plan", "over", "code"),
    [
        ("free", {}, "preflight_plan_required"),
        ("go", {"subscription_has_active": True}, "preflight_plan_required"),
        ("plus", {"blocking_reason": "risk_control"}, "preflight_account_blocked"),
        ("plus", {"subscription_recovery_required": True}, "preflight_account_blocked"),
    ],
)
async def test_an_account_that_cannot_take_credits_never_pays(env, dup, plan, over, code):
    vendor = _vendor()
    vendor.direct_current_plan, vendor.preflight_over = plan, over
    await _zovo(dup, vendor, CREDIT)
    buyer, _ = await env.login("buyer")
    r = await _attempt(buyer, dup)
    assert r.status_code == 422 and r.json()["error"]["code"] == code, r.text
    assert await env.scalar("SELECT count(*) FROM orders") == 0
    assert vendor.direct_executions == 0


async def test_a_plan_that_ended_after_payment_stops_before_the_supplier_order(env, dup):
    vendor = _plus_vendor()
    await _zovo(dup, vendor, CREDIT)
    _buyer, order = await dup.paid_direct(gpt_session(new_marker()))
    vendor.direct_current_plan, vendor.preflight_over = "free", {}
    await _settle(dup)
    job = await _job(dup, order)
    assert (job.state, job.error_code) == ("needs_manual", "credit_plan_required")
    assert vendor.direct_executions == 0


@pytest.mark.parametrize("quoted", [False, True])
async def test_the_price_limit_holds_with_and_without_a_quote(env, dup, quoted):
    """565 PHP is about 8.86 USD: a source budgeted at 5 USD must never send the order. Without a
    quote in the preflight the catalogue's own price is what the limit is checked against."""
    vendor = _plus_vendor()
    vendor.direct_quote_credits = quoted
    await _zovo(dup, vendor, CREDIT)
    await _sql(env, "UPDATE supplier_offers SET cost_estimate = 5")
    _buyer, order = await dup.paid_direct(gpt_session(new_marker()))
    await _settle(dup)
    job = await _job(dup, order)
    assert (job.state, job.error_code) == ("needs_manual", "quote_over_bound")
    assert vendor.direct_executions == 0


async def test_no_price_in_the_order_currency_means_no_order(env, dup):
    """The catalogue prices credits in PHP only: for another region an unquoted price is unknown."""
    vendor = _plus_vendor()
    await _zovo(dup, vendor, {**CREDIT, "payment_country": "EG", "payment_currency": "EGP"})
    await _sql(env, "UPDATE suppliers SET env = 'production'")
    for sup in dup.mocks.values():
        sup.env = "production"
    _buyer, order = await dup.paid_direct(gpt_session(new_marker()))
    await _settle(dup)
    job = await _job(dup, order)
    assert (job.state, job.error_code) == ("needs_manual", "quote_missing")
    assert vendor.direct_executions == 0


# ------------------------------------------------------------------ the standby supplier
async def _with_standby(env, dup, vendor, zz, plan):
    await _funding(env, auto_recharge=True, zzshu_card_hold_days=0)
    zsid, _o = await _zovo(dup, vendor, {**CREDIT, "plan": plan}, priority=10)
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_mock_zzshu(zz)))
    client = ZzshuClient(
        ZzshuConfig(base_url="http://mockzz/api/v1/third-party", api_key=OK_KEY, env="sandbox"),
        http=http,
    )
    sup = ZzshuSupplier("zzshu", client, dup.mocks[zsid])
    sup.status_recheck_s = 0
    dup.zz_http = http
    await dup.supplier(
        sup,
        code="zzshu",
        adapter="zzshu",
        params={"product": "gpt", "plan": plan, "payment_country": "PH"},
        priority=20,
    )


@pytest.mark.parametrize(("plan", "credits"), [("credit250", 250), ("credit500", 500)])
async def test_a_refusal_before_any_charge_goes_to_the_standby(env, dup, plan, credits):
    vendor, zz = _plus_vendor(), MockZzshu()
    vendor.rate_per_min = 100_000
    vendor.direct_end, vendor.direct_fee_status = "failed_precharge", "released"
    await _with_standby(env, dup, vendor, zz, plan)
    buyer, order = await dup.paid_direct(gpt_session(new_marker()))
    await _drive(env, dup, order, buyer, rounds=14)
    (sent,) = zz.orders.values()
    assert (sent["plan_type"], sent["credits"], sent["region"]) == ("codex", credits, "PH")
    job = await _job(dup, order)
    assert job.state == "fulfilled" and zz.creates == 1
    # the renewal of the buyer's own plan is not ours to cancel, so nothing is "unconfirmed"
    assert "renew_unconfirmed" not in str(job.upstream_status)


async def test_a_standby_order_of_another_size_is_never_delivered(env, dup):
    vendor, zz = _plus_vendor(), MockZzshu()
    vendor.rate_per_min = 100_000
    vendor.direct_end, vendor.direct_fee_status = "failed_precharge", "released"
    await _with_standby(env, dup, vendor, zz, "credit250")
    _buyer, order = await dup.paid_direct(gpt_session(new_marker()))
    for _ in range(14):
        await dup.make_due()
        await dup.run()
        for o in zz.orders.values():
            o["credits"] = 500
    job = await _job(dup, order)
    assert (job.state, job.error_code) == ("needs_manual", "order_mismatch")
