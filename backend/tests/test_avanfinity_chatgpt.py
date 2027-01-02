"""ADR-096: ChatGPT through Avanfinity, and the automatic change of the supplier."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import replace
from decimal import Decimal
from typing import ClassVar

import httpx
import pytest

from app.modules.admin.procurement_sources import _valid_params
from app.procurement import routing
from app.suppliers.avanfinity import AvanfinityClient, AvanfinityConfig, AvanfinitySupplier
from app.suppliers.avanfinity.chatgpt import best_card, gpt_spec
from app.suppliers.base import JobSpec, Money, OfferSpec, Outcome
from app.suppliers.direct_progress import SESSION_NEEDED
from tests.test_avanfinity import APP_ID, SECRET
from tests.test_procurement_card_modes import _audit
from tests.test_procurement_direct import (
    _creds,
    _drive,
    _job,
    _settle,
    _sql,
    dup,  # noqa: F401
    gpt_session,
    new_marker,
)
from tests.test_procurement_m2 import _status
from tests.test_zzshu import GPT, _both, _vendor, _zovo_failing, vendor_supplier  # noqa: F401

PLUS = {"product": "gpt", "plan": "plus", "payment_country": "PH"}
TELEGRAM_CARD = 51228


class FakeGpt:
    """Stateful Avanfinity, ChatGPT part (field names of its OpenAPI file of 2026-11-01)."""

    def __init__(self) -> None:
        self.wallet = Decimal("60")
        self.price = {"plus": "15.29", "go": "4.67", "credits_250": "10.00"}
        self.current, self.subscription = "free", {}
        self.end = "completed"  # what an order becomes at its next read
        self.plan_on = True
        self.session_error: str | None = None
        self.down = False  # every preflight answers 503
        self.buffer: str | None = "3"  # what the quote says a card needs on top of the price
        self.loads: set[tuple[str, bool]] | None = None  # accepted (initAmount, reuseExisting)
        self.lose_order = 0  # answers lost AFTER the order exists
        self.order_error: list[tuple[int, str]] = []
        self.card_rows = [
            # best accepted, openable
            self.card("XL1", "0.60", 9913),
            self.card("XL2", "0.50", 9000),
            self.card("BLOCKED", "0.10", 9999, openAiBlocked=True),
            self.card("DEAR", "9.00", 9999),
        ]
        self.orders: dict[str, dict] = {}
        self.by_key: dict[str, str] = {}
        self.bodies: list[dict] = []
        self.calls: list[str] = []

    @staticmethod
    def card(code: str, fee: str, score: int, **kw) -> dict:
        row = {"productCode": code, "openFee": fee, "rechargeRate": "0.009", "minAmount": "10.00",
               "canOpen": True, "openQuoteVersion": f"v-{code}",
               "openAiAuthorization": {"selectionScoreBps": score}}  # fmt: skip
        return row | kw

    # the evidence of each way an order can end
    ENDS: ClassVar[dict[str, dict]] = {
        "completed": {
            "status": "completed", "willRenew": False, "observedPlan": "plus",
            "payment": {"status": "paid", "submitted": True, "targetConfirmed": True},
            "processing": {"status": "finished", "active": False},
        },
        "refused": {  # the checkout refused the card: nothing left it
            "status": "failed",
            "payment": {"status": "declined", "authorizationObserved": False},
            "processing": {"status": "finished", "active": False},
            "fundingHoldStatus": "released", "serviceFeeStatus": "released",
            "failure": {"code": "risk_rejected", "stage": "payment", "message": "refused"},
        },
        "unclear": {
            "status": "failed",
            "payment": {"status": "unknown", "authorizationObserved": None},
            "processing": {"status": "finished", "active": False},
        },
        "session": {"status": "requires_action", "nextAction": "submit_session"},
    }  # fmt: skip

    def handler(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["X-App-Id"] == APP_ID and req.headers["X-App-Secret"] == SECRET
        path, post = req.url.path, req.method == "POST"
        self.calls.append(f"{req.method} {path}")
        body = json.loads(req.content) if req.content else {}

        def err(status: int, code: str) -> httpx.Response:
            return httpx.Response(status, json={"error": "no", "errorCode": code, "requestId": "r"})

        def ok(data) -> httpx.Response:
            return httpx.Response(200, json={"code": 200, "data": data})

        if path == "/balance":
            return ok({"balance": str(self.wallet)})
        if path == "/products":
            return ok(self.card_rows)
        if path == "/gpt-direct/plans":
            rows = [{"key": k, "enabled": self.plan_on, "customerServiceFee": "0.20"}
                    for k in self.price]  # fmt: skip
            lands = [{"country": c} for c in ("PH", "JP", "CL", "US", "EG")]
            return ok({"version": 2, "plans": rows, "checkoutCountries": lands})
        if path == "/gpt-direct/preflight":
            assert post and json.loads(body["credential"]["session"])["accessToken"]
            if self.down:
                return err(503, "SERVICE_UNAVAILABLE")
            if self.session_error:
                return err(400, self.session_error)
            return ok({
                "preflightToken": f"token-{len(self.calls)}", "currentPlan": self.current,
                "subscription": self.subscription, "route": "primary",
                "fundingBufferUsd": self.buffer, "quoteEstimatesUsd": self.price,
            })  # fmt: skip
        if path == "/gpt-direct/orders" and post:
            assert req.headers["Idempotency-Key"] == body["clientRequestId"]
            if self.order_error:
                return err(*self.order_error.pop(0))
            key, ask = body["clientRequestId"], body["autoCard"]
            if self.loads is not None and (
                (ask["initAmount"], ask["reuseExisting"]) not in self.loads
            ):
                return err(409, "AUTO_CARD_AMOUNT_CHANGED")
            if key not in self.by_key:
                self.bodies.append(body)
                oid = self.by_key[key] = str(uuid.uuid4())
                email = json.loads(body["credential"]["session"])["user"]["email"]
                self.orders[oid] = {
                    "id": oid, "clientRequestId": key, "plan": body["plan"], "email": email,
                    "status": "processing", "cardId": 900 + len(self.bodies),
                    "cardLastFour": "4321", "payment": {"status": "not_submitted"},
                }  # fmt: skip
            if self.lose_order:
                self.lose_order -= 1
                raise httpx.ReadTimeout("slow", request=req)
            return ok(self.orders[self.by_key[key]])
        if path == "/gpt-direct/orders":
            return ok({"list": list(reversed(self.orders.values()))})
        m = re.fullmatch(r"/gpt-direct/orders/([0-9a-f-]{36})(/session|/cancel)?", path)
        assert m, path
        o = self.orders[m[1]]
        if m[2] == "/session":
            if self.session_error:
                return err(400, self.session_error)
            assert o.pop("nextAction") == "submit_session"
            o["status"] = "processing"
            return ok({})
        if m[2] == "/cancel":
            o |= {"status": "cancelled", "payment": self.ENDS["refused"]["payment"],
                  "processing": {"status": "finished", "active": False}}  # fmt: skip
            return ok(o)
        if o["status"] == "processing":
            o |= self.ENDS[self.end]
            if "observedPlan" in o:
                o["observedPlan"] = o["plan"]
        return ok({"order": o, "events": []})

    def supplier(self) -> AvanfinitySupplier:
        cfg = AvanfinityConfig("https://avan.test", APP_ID, SECRET, env="sandbox", poll_wait_s=0)
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        return AvanfinitySupplier("avanfinity", AvanfinityClient(cfg, http=http))


def _spec(**kw) -> JobSpec:
    base = dict(
        job_id="a" * 32,
        step="submit",
        idempotency_key="pj:" + "a" * 32 + ":submit",
        offer=OfferSpec("direct", PLUS, cost_usd=Decimal("15.49")),
        credential=gpt_session(new_marker()),
        cost_bound=Money(Decimal("17"), "USD"),
    )
    return JobSpec(**(base | kw))


async def _add(dup, fake: FakeGpt, priority: int = 15, **params):  # noqa: F811
    return await dup.supplier(
        fake.supplier(), code="avanfinity", adapter="avanfinity", priority=priority,
        params={**PLUS, **params},
    )  # fmt: skip


async def _off(env, *codes: str) -> None:
    for code in codes:
        await _sql(
            env,
            "UPDATE supplier_offers SET enabled = false WHERE supplier_id IN "
            "(SELECT id FROM suppliers WHERE code = :c)",
            c=code,
        )


# ------------------------------------------------------------------ the adapter alone
def test_what_a_chatgpt_source_may_say():
    def spec(**kw):
        return gpt_spec(OfferSpec(kind="direct", params={**PLUS, **kw}))

    assert (spec().plan, spec().currency) == ("plus", "PHP")
    assert spec(plan="plus_half").half and spec(plan="plus_half").plan == "plus"
    assert spec(plan="pro_50x").plan == "pro_25x" and spec(plan="codex_500") is None
    assert spec(payment_country="JP").currency == "JPY" and spec(payment_country="TR") is None
    assert spec(card_id=5) is None and spec(product="gemini") is None
    assert _valid_params("direct", PLUS, "avanfinity")
    assert not _valid_params("direct", {**PLUS, "card_id": 5}, "avanfinity")
    assert _valid_params(
        "direct", {"product": "telegram", "plan": "premium_3m", "card_id": 5}, "avanfinity"
    )
    assert best_card(FakeGpt().card_rows).product == "XL1"
    assert best_card([]) is None


async def test_one_order_with_our_limits_and_the_plan_confirmed():
    fake = FakeGpt()
    sup = fake.supplier()
    job = _spec(avoid_cards=(str(TELEGRAM_CARD), "x"))
    res = await sup.submit(job)
    assert res.outcome is Outcome.ACCEPTED_PENDING and res.cost == Money(Decimal("15.49"), "USD")
    (body,) = fake.bodies
    card = body["autoCard"]
    assert body["declineRetry"] is False and body["pricingVersion"] == 2
    assert card["productCode"] == "XL1" and card["excludedCardIds"] == [TELEGRAM_CARD]
    assert card["initAmount"] == "18.29" and card["quotedAmountUsd"] == "15.29"  # price + 3
    assert "priceMode" not in body
    done = await sup.query(replace(job, upstream_ref=res.upstream_ref))
    assert done.outcome is Outcome.OK and done.detail == "completed"
    assert done.secrets[0].startswith("gpt/plus----") and res.upstream_ref in done.secrets[0]
    assert job.credential not in repr(res) + repr(done)


async def test_a_lost_answer_is_looked_up_and_never_ordered_twice():
    fake = FakeGpt()
    sup = fake.supplier()
    fake.lose_order = 1  # repeated once with the same key
    first = await sup.submit(_spec())
    assert first.upstream_ref and len(fake.orders) == 1
    fake = FakeGpt()
    sup = fake.supplier()
    fake.lose_order = 2  # both answers lost: found by our own request id
    res = await sup.submit(_spec())
    assert res.upstream_ref and len(fake.orders) == 1
    again = await sup.submit(_spec(prior_send=True))
    assert again.upstream_ref == res.upstream_ref and len(fake.orders) == 1


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"price": {"plus": "19.00"}}, "quote_over_bound"),
        ({"wallet": Decimal("18")}, "funds_insufficient"),
        ({"price": {"go": "4"}}, "quote_unavailable"),
        ({"current": "plus"}, "plan_already_active"),
        ({"current": "plus", "subscription": {"overdue": True}}, "subscription_recovery_required"),
        ({"session_error": "GPT_SESSION_INVALID"}, "session_invalid"),
        ({"card_rows": []}, "not_purchasable"),
        ({"order_error": [(409, "GPT_ACCOUNT_COOLDOWN")]}, "supplier_cooldown"),
    ],
)
async def test_what_stops_an_order_before_it_exists(change, code):
    fake = FakeGpt()
    for k, v in change.items():
        setattr(fake, k, v)
    res = await fake.supplier().submit(_spec())
    assert res.outcome is Outcome.FATAL and res.error_code == code
    assert not fake.orders and not res.upstream_ref


async def test_a_quote_that_ran_out_is_asked_for_once_more():
    fake = FakeGpt()
    fake.order_error = [(409, "QUOTE_CHANGED")]
    res = await fake.supplier().submit(_spec())
    assert res.upstream_ref and fake.bodies[0]["clientRequestId"].endswith(":2")
    fake.order_error = [(409, "QUOTE_CHANGED")] * 4
    res = await fake.supplier().submit(_spec(idempotency_key="pj:" + "b" * 32 + ":submit"))
    assert res.outcome is Outcome.FATAL and len(fake.orders) == 1


@pytest.mark.parametrize(
    ("buffer", "accepts", "keys"),
    [
        (None, ("16.29", True), ""),  # no amount named: 1 USD, as on the supplier's own pages
        ("3", ("18.29", True), ""),
        ("3", ("16.29", True), ":2"),  # the named amount is refused: the other known one
        (None, ("18.29", True), ":2"),
        ("2", ("19.00", True), None),  # nothing we may ask for is accepted
        ("3", ("18.29", False), ":3"),  # only a card of its own
    ],
)
async def test_a_refused_card_amount_is_asked_again_in_another_way(buffer, accepts, keys):
    """ADR-097: 2027-01-02 the supplier refused the documented load; nothing was ordered."""
    fake = FakeGpt()
    fake.buffer, fake.loads = buffer, {accepts}
    job = _spec(avoid_cards=(str(TELEGRAM_CARD),))
    res = await fake.supplier().submit(job)
    if keys is None:
        assert res.outcome is Outcome.FATAL and res.error_code == "AUTO_CARD_AMOUNT_CHANGED"
        assert not fake.orders and fake.calls.count("POST /gpt-direct/orders") == 3
        assert res.detail == "price_15.29_load_17.29"  # staff read both figures
        return
    assert res.upstream_ref and len(fake.orders) == 1
    (body,) = fake.bodies
    assert body["clientRequestId"] == job.idempotency_key + keys
    # an own new card: the supplier wants no excluded cards with it
    assert body["autoCard"]["excludedCardIds"] == ([TELEGRAM_CARD] if accepts[1] else [])
    again = await fake.supplier().submit(replace(job, prior_send=True))
    assert again.upstream_ref == res.upstream_ref and len(fake.orders) == 1


def test_the_log_keeps_the_explanation_without_personal_data():
    from app.suppliers.avanfinity.client import _said

    said = _said("Card 4242424242424242 of a@b.example\nwas refused: token " + "x" * 40)
    assert said == "Card <x> of <mail> was refused: token <x>" and _said(None) == ""
    assert len(_said("no " * 300)) <= 200


@pytest.mark.parametrize(
    ("end", "clean"),
    [
        ({}, True),
        ({"payment": {"status": "declined"}}, False),  # nothing said about an authorization
        ({"payment": {"status": "declined", "authorizationObserved": True}}, False),
        ({"payment": {"status": "unknown", "authorizationObserved": False}}, False),
        ({"fundingHoldStatus": "held"}, False),
        ({"serviceFeeStatus": "charged"}, False),
        ({"retry": {"blockedReason": "authorization_unresolved"}}, False),
        ({"processing": {"status": "running", "active": False}}, False),
    ],
)
async def test_unknown_is_not_uncharged(end, clean):
    fake = FakeGpt()
    sup = fake.supplier()
    ref = (await sup.submit(_spec())).upstream_ref
    fake.orders[ref] |= FakeGpt.ENDS["refused"] | end
    res = await sup.query(_spec(upstream_ref=ref))
    assert res.outcome is Outcome.FATAL and res.precharge_clean is clean
    assert res.error_code == ("order_failed_precharge" if clean else "order_failed")


async def test_a_charged_card_without_the_plan_is_not_a_delivery():
    fake = FakeGpt()
    sup = fake.supplier()
    ref = (await sup.submit(_spec())).upstream_ref
    fake.orders[ref] |= FakeGpt.ENDS["completed"] | {
        "payment": {"status": "paid", "targetConfirmed": False}, "observedPlan": None,
    }  # fmt: skip
    res = await sup.query(_spec(upstream_ref=ref))
    assert res.outcome is Outcome.ACCEPTED_PENDING and res.detail == "completed:unconfirmed"


async def test_a_human_check_nobody_did_is_cancelled_and_counts_as_uncharged():
    fake = FakeGpt()
    sup = fake.supplier()
    ref = (await sup.submit(_spec())).upstream_ref
    fake.orders[ref] |= {
        "status": "requires_action", "nextAction": "verify",
        "verificationRetry": {"running": False, "lastResult": "expired"},
        "fundingHoldStatus": "none", "serviceFeeStatus": "released",
    }  # fmt: skip
    look = await sup.query(_spec(upstream_ref=ref, read_only=True))
    assert look.error_code == "check_not_passed"  # reading changes nothing
    assert not any(c.endswith("/cancel") for c in fake.calls)
    res = await sup.query(_spec(upstream_ref=ref))
    assert res.error_code == "order_failed_precharge" and res.precharge_clean


async def test_stock_follows_plan_country_and_wallet():
    async def reason(**kw):
        fake = FakeGpt()
        offer = OfferSpec("direct", {**PLUS, **kw.pop("params", {})}, cost_usd=Decimal("15.49"))
        for k, v in kw.items():
            setattr(fake, k, v)
        return (await fake.supplier().availability(offer)).reason

    assert await reason() is None
    assert await reason(wallet=Decimal("18")) == "funds_insufficient"
    assert await reason(plan_on=False) == "not_purchasable"
    assert await reason(params={"payment_country": "MX"}) == "region_not_offered"


async def test_the_account_check_before_payment():
    async def ask(**kw):
        fake = FakeGpt()
        offer = OfferSpec("direct", {**PLUS, **kw.pop("params", {})})
        for k, v in kw.items():
            setattr(fake, k, v)
        res = await fake.supplier().offer_check(offer, gpt_session(new_marker()))
        return res.status, res.reason

    assert await ask() == ("passed", "")
    assert await ask(session_error="GPT_SESSION_INVALID") == ("blocked", "session_invalid")
    assert await ask(current="plus") == ("blocked", "plan_active")
    assert await ask(subscription={"overdue": True}) == ("blocked", "renewal_unpaid")
    assert await ask(params={"plan": "credit500"}) == ("blocked", "plan_required")
    assert await ask(params={"plan": "credit500"}, current="plus") == ("passed", "")
    assert (await ask(down=True))[0] == "unavailable"
    assert (await ask(current="go"))[0] == "passed"


# ------------------------------------------------------------------ in the shop
async def test_zovocard_then_avanfinity_then_zzshu(env, dup):  # noqa: F811
    from app.devtools.mock_zzshu import MockZzshu

    vendor, zz, fake = _vendor(), MockZzshu(), FakeGpt()
    _zovo_failing(vendor)
    await _both(env, dup, vendor, zz)  # priorities 10 and 20
    sid, _oid = await _add(dup, fake)  # 15
    buyer, order = await dup.paid_direct(gpt_session(new_marker()))
    await _drive(env, dup, order, buyer, rounds=14)
    job = await _job(dup, order)
    assert job.state == "fulfilled" and job.supplier_id == sid and zz.creates == 0
    assert vendor.direct_executions == 1 and len(fake.orders) == 1
    assert job.used_card_id == "901" and job.used_last4 == "4321"
    assert job.cost == Decimal("15.49") and job.currency == "USD"  # what THIS supplier took
    # the next order: Avanfinity refuses too, ZZSHU delivers
    fake.end = "refused"
    buyer, order = await dup.paid_direct(gpt_session(new_marker()))
    await _drive(env, dup, order, buyer, rounds=18)
    assert vendor.direct_executions == 2 and len(fake.orders) == 2 and zz.creates == 1
    moves = [r[1] for r in await _audit(env, "procurement.precharge_failover")]
    assert sorted((m["from"], m["to"]) for m in moves) == [
        ("avanfinity", "zzshu"), ("zovocard", "avanfinity"), ("zovocard", "avanfinity"),
    ]  # fmt: skip
    assert await _creds(env, order) == 0


async def test_three_failures_make_avanfinity_the_first(env, dup):  # noqa: F811
    vendor, fake = _vendor(), FakeGpt()
    from app.devtools.mock_zzshu import MockZzshu

    _zovo_failing(vendor)
    await _both(env, dup, vendor, MockZzshu())
    await _add(dup, fake)
    for _ in range(4):
        buyer, order = await dup.paid_direct(gpt_session(new_marker()))
        await _drive(env, dup, order, buyer, rounds=14)
    assert vendor.direct_executions == 3 and len(fake.orders) == 4
    zsid = await env.scalar("SELECT id FROM suppliers WHERE code = 'zovocard'")
    assert await routing.behind(env.res.redis, zsid, "gpt")
    assert 5 * 3600 < await env.res.redis.ttl(routing.pause_key(zsid, "gpt")) <= 6 * 3600
    ((_sev, moved, *_),) = await _audit(env, "procurement.direct_cooldown")
    assert moved["failures"] == 3 and moved["cooldown_s"] == 6 * 3600
    # the pause is over: one finished order puts it back, and staff are told once
    await env.res.redis.delete(routing.pause_key(zsid, "gpt"))
    vendor.direct_end = "completed"
    for n in (1, 1):
        buyer, order = await dup.paid_direct(gpt_session(new_marker()))
        await _drive(env, dup, order, buyer, rounds=14)
        assert len(await _audit(env, "procurement.supplier_recovered")) == n
    assert len(fake.orders) == 4 and vendor.direct_executions == 5


async def test_the_pause_grows_to_a_day_at_most(env):
    sid = uuid.uuid4()
    got = []
    for _ in range(7):
        got.append(await routing.failed(env.res.redis, sid, "gpt"))
        await env.res.redis.delete(routing.pause_key(sid, "gpt"))  # the pause is over
    hours = [round(g[1] / 3600) if g else None for g in got]
    assert hours == [None, None, 6, 12, 24, 24, 24]
    assert await routing.worked(env.res.redis, sid, "gpt") is True
    assert await routing.worked(env.res.redis, sid, "gpt") is False


async def test_a_card_with_a_blocked_checkout_is_not_used_again(env, dup):  # noqa: F811
    """ADR-097: the vendor refused the payment page for card 4243; the next order takes another.
    ADR-098: a new card of another range was tried for the same order; it is not used again."""
    from app.devtools.mock_zovocard import products_fixture
    from app.devtools.mock_zzshu import MockZzshu
    from tests.test_procurement_card_modes import _two_cards
    from tests.test_procurement_direct import _zovo

    vendor = _two_cards()
    vendor.direct_fee_status = "released"
    vendor.products = [{**products_fixture()[0], "bin": "532604"}]
    vendor.bad_bins = {"537800", "532604"}
    await _both(env, dup, _vendor(), MockZzshu(), zovo=False)
    auto = {"product": "gpt", "plan": "plus", "card_mode": "auto_existing"}
    sid, _ = await _zovo(dup, vendor, auto, code="zovocard_b", priority=5)
    buyer, order = await dup.paid_direct(gpt_session(new_marker()))
    await _drive(env, dup, order, buyer, rounds=18)
    refused = [str(c) for c in vendor.direct_cards_sent]
    assert len(refused) == 2 and refused[0] == "4243"
    assert await routing.blocked_cards(env.res.redis, sid, "gpt") == set(refused)
    (row,) = await _audit(env, "procurement.precharge_failover")
    assert row[1]["problem"] == "checkout_blocked" and row[1]["to"] == "zzshu"
    vendor.bad_bins = set()
    buyer, order = await dup.paid_direct(gpt_session(new_marker()))
    await _drive(env, dup, order, buyer, rounds=14)
    assert str(vendor.direct_cards_sent[-1]) not in refused


async def test_a_sign_in_both_suppliers_refuse_is_asked_for_again(env, dup):  # noqa: F811
    vendor, fake = _vendor(), FakeGpt()
    from app.devtools.mock_zzshu import MockZzshu

    zz = MockZzshu()
    await _both(env, dup, vendor, zz)
    await _add(dup, fake, priority=5)
    marker = new_marker()
    buyer, order = await dup.paid_direct(gpt_session(marker))
    fake.session_error, vendor.reject_sessions = "GPT_SESSION_INVALID", True
    await _settle(dup, 8)
    await env.drain()
    job = await _job(dup, order)
    assert job.state == "needs_manual" and "session" in job.error_code.lower()
    assert zz.creates == 0 and vendor.direct_executions == 0  # ZZSHU would open a card first
    assert (await buyer.get(f"/api/v1/orders/{order['id']}/direct")).json()["can_retry"] is True
    fake.session_error, vendor.reject_sessions = None, False
    r = await buyer.post(
        f"/api/v1/orders/{order['id']}/direct-session", json={"session": gpt_session(marker)}
    )
    assert r.status_code == 200 and r.json()["started"] is True, r.text
    await _drive(env, dup, order, buyer, rounds=10)
    assert vendor.direct_executions == 1


async def test_an_unclear_end_stays_with_staff(env, dup):  # noqa: F811
    vendor, fake = _vendor(), FakeGpt()
    from app.devtools.mock_zzshu import MockZzshu

    zz = MockZzshu()
    await _both(env, dup, vendor, zz)
    await _add(dup, fake, priority=5)
    fake.end = "unclear"
    _b, order = await dup.paid_direct(gpt_session(new_marker()))
    await _settle(dup, 8)
    job = await _job(dup, order)
    assert job.state == "needs_manual" and job.error_code == "order_failed"
    assert vendor.direct_executions == 0 and zz.creates == 0


@pytest.mark.parametrize(
    ("change", "moves"),
    [
        ({"wallet": Decimal("1")}, True),
        ({"price": {"plus": "99.00"}}, True),
        ({"order_error": [(422, "CARD_PRODUCT_UNAVAILABLE")]}, True),
        ({"session_error": "GPT_SESSION_INVALID"}, True),  # the next one checks it for free
        ({"current": "plus"}, False),  # the account has the plan: never pay for it again
    ],
)
async def test_a_refusal_before_the_order_moves_on(env, dup, change, moves):  # noqa: F811
    vendor, fake = _vendor(), FakeGpt()
    from app.devtools.mock_zzshu import MockZzshu

    await _both(env, dup, vendor, MockZzshu())
    await _add(dup, fake, priority=5)
    buyer, order = await dup.paid_direct(gpt_session(new_marker()))
    for k, v in change.items():
        setattr(fake, k, v)
    if moves:
        await _drive(env, dup, order, buyer, rounds=14)
        assert vendor.direct_executions == 1
    else:
        await _settle(dup, 6)
        job = await _job(dup, order)
        assert job.state == "needs_manual" and vendor.direct_executions == 0
    assert not fake.orders


async def test_a_silent_supplier_does_not_hold_a_paid_order(env, dup):  # noqa: F811
    vendor, fake = _vendor(), FakeGpt()
    from app.devtools.mock_zzshu import MockZzshu

    await _both(env, dup, vendor, MockZzshu())
    await _add(dup, fake, priority=5)
    buyer, order = await dup.paid_direct(gpt_session(new_marker()))
    fake.down = True
    await _drive(env, dup, order, buyer, rounds=14)
    assert vendor.direct_executions == 1 and not fake.orders


async def test_the_buyer_signs_in_again_and_the_same_order_goes_on(env, dup):  # noqa: F811
    from app.devtools.mock_zzshu import MockZzshu

    vendor, fake = _vendor(), FakeGpt()
    await _both(env, dup, vendor, MockZzshu())
    await _add(dup, fake, priority=5)
    marker = new_marker()
    fake.end = "session"
    buyer, order = await dup.paid_direct(gpt_session(marker))
    await _settle(dup, 5)
    await env.drain()
    job = await _job(dup, order)
    assert (job.state, job.error_code) == ("needs_manual", SESSION_NEEDED)
    assert vendor.direct_executions == 0  # an open order is never given to another supplier
    info = (await buyer.get(f"/api/v1/orders/{order['id']}/direct")).json()
    assert info["can_retry"] is True
    assert info["progress"]["reason"] in ("account", "session")
    fake.end, key = "completed", job.idempotency_key
    fake.current = "plus"  # even paid already: no second account check, no second order
    r = await buyer.post(
        f"/api/v1/orders/{order['id']}/direct-session", json={"session": gpt_session(marker)}
    )
    assert r.status_code == 200 and r.json()["started"] is True, r.text
    await _drive(env, dup, order, buyer, rounds=8)
    job = await _job(dup, order)
    assert job.state == "fulfilled" and job.idempotency_key == key and len(fake.orders) == 1
    assert sum(c.endswith("/session") for c in fake.calls) == 1
    assert await _creds(env, order) == 0 and await _status(buyer, order) == "delivered"


async def test_the_telegram_card_is_never_used_for_chatgpt(env, dup):  # noqa: F811
    fake = FakeGpt()
    sid, _oid = await _add(dup, fake)
    await _sql(
        env,
        "INSERT INTO supplier_offers (id, tenant_id, supplier_id, product_id, kind, params, "
        "priority, enabled, currency) SELECT gen_random_uuid(), tenant_id, supplier_id, "
        "product_id, 'direct', cast(:p AS jsonb), 900, false, 'USD' FROM supplier_offers "
        "WHERE supplier_id = :s",
        p=json.dumps({"product": "telegram", "plan": "premium_3m", "card_id": TELEGRAM_CARD}),
        s=sid,
    )
    buyer, order = await dup.paid_direct(gpt_session(new_marker()))
    await _drive(env, dup, order, buyer)
    assert fake.bodies[0]["autoCard"]["excludedCardIds"] == [TELEGRAM_CARD]


async def test_avanfinity_checks_the_account_when_the_first_supplier_cannot(env, dup):  # noqa: F811
    from app.devtools.mock_zzshu import MockZzshu

    vendor, fake = _vendor(), FakeGpt()
    await _both(env, dup, vendor, MockZzshu())
    await _add(dup, fake)

    async def silent(*a, **kw):
        from app.suppliers.base import SupplierError

        raise SupplierError("down", outcome=Outcome.RETRYABLE, error_code="http_503")

    vendor_supplier(dup).account_check = silent
    await dup.paid_direct(gpt_session(new_marker()))  # the sale is not lost
    assert "POST /gpt-direct/preflight" in fake.calls


def test_its_price_contains_every_fee():
    from types import SimpleNamespace

    from app.modules.admin.procurement_pricing import _source

    offer = SimpleNamespace(kind="direct", params=PLUS, cost_estimate=Decimal(15), currency="USD")
    src, why = _source(offer, {}, None, "CNY", "avanfinity")
    assert (src.kind, src.direct_product, why) == ("cdk", None, None)  # none of ZovoCard's fees
    src, _why = _source(offer, {}, None, "CNY", "zovocard")
    assert (src.kind, src.direct_product) == ("direct", "gpt")
