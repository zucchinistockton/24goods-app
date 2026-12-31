"""Issue #237: a direct order that failed before any charge can be placed once more - by the buyer
when the supplier's own log names a problem the buyer can solve, by staff in every other case. The
failed card is used again only when the account was the problem."""

from __future__ import annotations

import pytest
from sqlalchemy import text

from app.suppliers import direct_progress as dp
from tests.test_procurement_card_modes import _funding as _switches
from tests.test_procurement_card_modes import _posts, _two_cards, _vendor
from tests.test_procurement_direct import (
    JOBS,
    _creds,
    _drive,
    _job,
    _settle,
    _status,
    _zovo,
    dup,  # noqa: F401
    google_session,
    new_marker,
)

GOOGLE = {"product": "gemini", "plan": "ai_pro_monthly", "card_mode": "auto_existing",
          "payment_country": "JP"}  # fmt: skip
PROFILE = (
    "need_user_confirm",
    "该 Google 账号已存在「其它地区」的支付资料,请先删除后重新下单(本次未扣款)。",
)
BIND = ("bind_failed", "Gemini 下单未成功(未扣款),请稍后重试")
PROXY = ("proxy_down", "cc_sidecar_error: operation timed out")


def _fail(vendor, problem, n: int = 1) -> None:
    code, msg = problem
    vendor.direct_end, vendor.direct_fee_status = "failed_precharge", "released"
    vendor.direct_events = [
        {"id": f"ev-{n}", "category": "failed", "public_code": code, "public_message": msg}
    ]


def _heal(vendor) -> None:
    vendor.direct_end, vendor.direct_events = "completed", []


async def _held(env, dup, vendor, problem):  # noqa: F811
    _fail(vendor, problem)
    await _zovo(dup, vendor, GOOGLE)
    buyer, order = await dup.paid_direct(google_session(new_marker()))
    await _settle(dup)
    await env.drain()
    job = await _job(dup, order)
    assert (job.state, job.error_code) == ("needs_manual", "order_failed_precharge")
    assert await _status(buyer, order) == "manual_review"
    return buyer, order, job


async def _again(buyer, order, marker=None):
    body = {"session": google_session(marker or new_marker())}
    return await buyer.post(f"/api/v1/orders/{order['id']}/direct-session", json=body)


async def _chat(env) -> str:
    """Which of the two texts the buyer got when the order stopped."""
    return await env.scalar(
        "SELECT payload->>'event' FROM messages WHERE payload->>'event' IN "
        "('direct_fix', 'manual_review') ORDER BY id DESC LIMIT 1"
    )


async def _info(buyer, order) -> dict:
    return (await buyer.get(f"/api/v1/orders/{order['id']}/direct")).json()


async def test_the_buyer_closes_the_payments_profile_and_the_order_runs_again(env, dup):  # noqa: F811
    vendor = _two_cards()
    buyer, order, job = await _held(env, dup, vendor, PROFILE)
    info = await _info(buyer, order)
    assert info["can_retry"] is True
    p = info["progress"]
    assert (p["outcome"], p["reason"], p["terminal"]) == ("attention", "payments_profile", False)
    assert "need_user_confirm" not in str(info)  # a coarse key only
    assert await _chat(env) == "direct_fix"
    _heal(vendor)
    old = job.idempotency_key
    r = await _again(buyer, order)
    assert r.status_code == 200 and r.json() == {"ok": True, "started": True}
    assert await _status(buyer, order) == "paid"
    await _drive(env, dup, order, buyer)
    job = await _job(dup, order)
    assert job.state == "fulfilled" and job.idempotency_key != old and job.card_attempt == 1
    first, second = vendor.direct_orders.values()  # exactly two, never the same request
    assert first["client_request_id"] != second["client_request_id"]
    # the card was never asked for money: it pays the second order too
    assert vendor.direct_cards_sent == [4243, 4243] and await _creds(env, order) == 0
    (over,) = dp.attempts(job.progress)
    assert (over["by"], over["avoid"], over["card"]) == ("buyer", False, "4243")


async def test_a_card_that_was_refused_is_not_used_again(env, dup):  # noqa: F811
    vendor = _two_cards()
    buyer, order, _job1 = await _held(env, dup, vendor, BIND)
    assert (await _info(buyer, order))["progress"]["reason"] == "payment_method"
    _heal(vendor)
    assert (await _again(buyer, order)).json()["started"] is True
    await _drive(env, dup, order, buyer)
    assert vendor.direct_cards_sent == [4243, 4242]


async def test_a_new_card_is_opened_when_no_other_card_is_left(env, dup):  # noqa: F811
    """Twice in the same hour: the key of the second opening must not hand back the first card."""
    vendor = _vendor()
    vendor.usage_remaining[4242] = 0
    await _switches(env, auto_recharge=True, sweep_leftover=False)
    buyer, order, _job1 = await _held(env, dup, vendor, BIND)
    first = vendor.next_card
    assert vendor.card_opens == 1 and vendor.direct_cards_sent == [first]
    _heal(vendor)
    assert (await _again(buyer, order)).json()["started"] is True
    await _drive(env, dup, order, buyer)
    assert vendor.card_opens == 2 and vendor.direct_cards_sent == [first, vendor.next_card]
    assert vendor.next_card != first and len(set(_posts(vendor, "/cards/open"))) == 2


async def test_the_buyer_gets_two_new_attempts_then_staff_take_over(env, dup):  # noqa: F811
    vendor = _two_cards()
    buyer, order, _j = await _held(env, dup, vendor, PROFILE)
    for n in (2, 3):
        _fail(vendor, PROFILE, n)
        assert (await _again(buyer, order)).json()["started"] is True, n
        await _settle(dup)
        await env.drain()
        assert await _status(buyer, order) == "manual_review"
    info = await _info(buyer, order)
    p = info["progress"]
    assert (info["can_retry"], p["outcome"], p["reason"]) == (False, "failed", "not_charged")
    r = await _again(buyer, order)  # the stored one is kept for staff, nothing is started
    assert r.status_code == 409 and r.json()["error"]["code"] == "session_exists"
    assert len(vendor.direct_orders) == 3
    # one buyer's account says nothing about the supplier: no cool-down, the source stays on
    assert await env.scalar(
        "SELECT count(*) FROM audit_log WHERE action IN "
        "('procurement.direct_cooldown', 'procurement.offer_declining')"
    ) == 0  # fmt: skip


async def test_a_supplier_problem_stays_with_staff_who_can_start_it_again(env, dup):  # noqa: F811
    vendor = _two_cards()
    buyer, order, job = await _held(env, dup, vendor, PROXY)
    info = await _info(buyer, order)
    assert info["can_retry"] is False and info["progress"]["reason"] == "not_charged"
    assert await _chat(env) == "manual_review"
    assert (await _again(buyer, order)).json()["error"]["code"] == "session_exists"
    admin, _ = await env.login("admin")
    view = (await admin.get(f"{JOBS}/{job.id}")).json()
    assert "new_attempt" in view["actions"]
    assert (await buyer.post(f"{JOBS}/{job.id}/new-attempt", json={})).status_code == 403
    _heal(vendor)
    r = await admin.post(f"{JOBS}/{job.id}/new-attempt", json={})  # the stored session is used
    assert r.status_code == 200 and r.json()["state"] == "queued", r.text
    r = await admin.post(f"{JOBS}/{job.id}/new-attempt", json={})  # a second click
    assert r.status_code == 409 and r.json()["error"]["code"] == "job_state"
    await _drive(env, dup, order, buyer)
    assert vendor.direct_cards_sent == [4243, 4242] and len(vendor.direct_orders) == 2


@pytest.mark.parametrize("change", ["held", "completed", "unreadable"])
async def test_nothing_starts_unless_the_supplier_says_now_that_nothing_was_charged(
    env, dup, change  # noqa: F811
):  # fmt: skip
    vendor = _two_cards()
    buyer, order, job = await _held(env, dup, vendor, PROFILE)
    code, want = 409, "retry_not_possible"
    if change == "held":  # our row says "released", the vendor no longer does
        vendor.direct_fee_status = "held"
    elif change == "completed":
        (o,) = vendor.direct_orders.values()
        o["status"] = "completed"
    else:
        vendor.force(f"/gpt-direct/orders/{job.upstream_ref}", "500", times=9)
        code, want = 503, "retry_unavailable"
    r = await _again(buyer, order)
    assert r.status_code == code and r.json()["error"]["code"] == want, r.text
    now = await _job(dup, order)
    assert (now.state, now.upstream_ref, now.idempotency_key) == (
        "needs_manual", job.upstream_ref, job.idempotency_key,
    )  # fmt: skip
    assert await _status(buyer, order) == "manual_review" and len(vendor.direct_orders) == 1


async def test_a_refused_session_is_replaced_and_the_order_goes_on(env, dup):  # noqa: F811
    """Nothing was sent yet and the refused session is still stored: "session_exists" was a dead end
    for the buyer."""
    vendor = _two_cards()
    await _zovo(dup, vendor, GOOGLE)
    buyer, order = await dup.paid_direct(google_session(new_marker()))
    vendor.reject_sessions = True
    await _settle(dup, 3)
    await env.drain()
    job = await _job(dup, order)
    assert job.state == "needs_manual" and not job.upstream_ref and await _creds(env, order) == 1
    info = await _info(buyer, order)
    assert info["can_retry"] is True and info["progress"]["reason"] == "account"
    vendor.reject_sessions = False
    assert (await _again(buyer, order)).json()["started"] is True
    await _drive(env, dup, order, buyer)
    assert len(vendor.direct_orders) == 1


async def test_a_payments_profile_of_another_country_is_named_before_payment(env, dup):  # noqa: F811
    vendor = _two_cards()
    await _zovo(dup, vendor, GOOGLE)
    buyer, _ = await env.login("buyer")

    async def attempt(**detect):
        vendor.preflight_over = {"gemini_detect": detect}
        body = {"product_id": str(dup.product.id), "qty": 1}
        return await buyer.post(
            "/api/v1/orders", json={**body, "session": google_session(new_marker())}
        )

    r = await attempt(account_country="Japan", has_profile=True, profile_country="Turkey")
    assert r.status_code == 422 and r.json()["error"]["code"] == "preflight_google_profile"
    for ok in (
        {"has_profile": True, "profile_country": "Japan"},
        {"has_profile": True, "profile_country": "JP"},
        {"has_profile": True},  # the vendor names no country: never a reason to refuse
        {"has_profile": False, "profile_country": "Turkey"},
    ):
        r = await attempt(**ok)
        assert r.status_code == 200, (ok, r.text)


async def test_an_order_held_before_this_existed_is_not_offered(env, dup):  # noqa: F811
    """Staff may have bought the plan by hand since: no second purchase one click away."""
    vendor = _two_cards()
    buyer, order, _j = await _held(env, dup, vendor, PROFILE)
    async with env.owner_session() as db:
        await db.execute(text("UPDATE procurement_jobs SET progress = progress - 'held'"))
        await db.commit()
    info = await _info(buyer, order)
    assert info["can_retry"] is False and info["progress"]["outcome"] == "failed"
    assert (await _again(buyer, order)).json()["error"]["code"] == "session_exists"
    assert len(vendor.direct_orders) == 1
