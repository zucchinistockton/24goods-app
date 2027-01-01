"""ADR-091: Telegram Premium through Avanfinity, a gift to the buyer's user name."""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest

from app.modules.admin.procurement_sources import _valid_params
from app.suppliers.avanfinity import AvanfinityClient, AvanfinityConfig, AvanfinitySupplier
from app.suppliers.avanfinity.telegram import load_usd, telegram_spec
from app.suppliers.base import JobSpec, Money, OfferSpec, Outcome
from app.suppliers.direct_credential import DIRECT_PRODUCTS, CredentialError, validate_credential
from app.suppliers.zovocard.direct import direct_spec
from tests.test_avanfinity import APP_ID, SECRET
from tests.test_procurement_direct import DUp, _creds, _drive, _settle
from tests.test_procurement_m2 import _status
from tests.test_procurement_vcc import _rows

CARD = 77
PARAMS = {"product": "telegram", "plan": "premium_3m", "card_id": CARD}
NAME = "Real_Buyer"
API = "/api/v1"


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


class FakeTelegram:
    """Stateful Avanfinity, Telegram and card part (fields of its OpenAPI file). ``paid`` lists
    every charge of our card: an order must never appear twice."""

    def __init__(self) -> None:
        self.wallet, self.on_card = Decimal("36.20"), Decimal("0")
        self.price = {"premium_3m": 1199, "premium_6m": 1599, "premium_12m": 2899}
        self.fee, self.currency, self.card_status = "0.20", "usd", "ACTIVE"
        self.on_sale = True
        self.known = {NAME.lower()}
        self.ineligible = False
        self.after = "completed"  # the state a confirmed order reaches at its next read
        self.confirm_error: tuple[int, str] | None = None
        self.lose_confirm = self.lose_topup = 0  # answers lost AFTER the work was done
        self.drop_confirm = 0  # requests lost BEFORE the work was done
        self.orders: dict[str, dict] = {}
        self.by_request: dict[str, str] = {}
        self.loads: dict[str, Decimal] = {}
        self.paid: list[str] = []
        self.calls: list[str] = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["X-App-Id"] == APP_ID and req.headers["X-App-Secret"] == SECRET
        path, post = req.url.path, req.method == "POST"
        self.calls.append(f"{req.method} {path}")
        body = json.loads(req.content) if req.content else {}
        idem = req.headers.get("Idempotency-Key", "")

        def err(status: int, code: str) -> httpx.Response:
            return httpx.Response(status, json={"error": "no", "errorCode": code, "requestId": "r"})

        def ok(data: dict) -> httpx.Response:
            return httpx.Response(200, json={"code": 200, "data": data})

        if path == "/balance":
            return ok({"balance": str(self.wallet), "totalBalance": str(self.wallet)})
        if path == "/tg-direct/plans":
            plans = [{"key": k, "enabled": True, "serviceFee": self.fee} for k in self.price]
            return ok({"paymentsEnabled": self.on_sale, "plans": plans})
        if path == f"/cards/{CARD}":
            return ok({"id": CARD, "status": self.card_status, "minAmount": "10.0000",
                       "availableAmount": str(self.on_card), "rechargeRate": "0.009",
                       "pendingOperationId": None})  # fmt: skip
        if path == f"/cards/{CARD}/recharge-quote":
            amount = Decimal(body["amount"])
            fee = (amount * Decimal("0.009")).quantize(Decimal("0.0001"))
            return ok({"amount": body["amount"], "fee": str(fee), "totalDebit": str(amount + fee)})
        if path == f"/cards/{CARD}/recharge":
            assert post and len(idem) >= 8
            if idem not in self.loads:
                self.loads[idem] = Decimal(body["amount"])
                self.on_card += Decimal(body["amount"])
                self.wallet -= Decimal(body["amount"]) + Decimal(body["expectedFee"])
            if self.lose_topup:
                self.lose_topup -= 1
                raise httpx.ReadTimeout("slow", request=req)
            return ok({"cardBalance": str(self.on_card), "walletBalance": str(self.wallet)})
        if path == "/tg-direct/orders/prepare":
            assert body["cardId"] == CARD and uuid.UUID(body["clientRequestId"]) and idem
            if body["recipient"].lower() not in self.known:
                return err(400, "INVALID_REQUEST")
            rid = body["clientRequestId"]
            if rid not in self.by_request:
                oid = self.by_request[rid] = str(uuid.uuid4())
                self.orders[oid] = {
                    "id": oid, "recipient": body["recipient"], "plan": body["plan"],
                    "cardId": CARD, "status": "ineligible" if self.ineligible else "prepared",
                    "serviceFee": self.fee, "serviceFeeStatus": "unpaid",
                    "paymentAttempted": False, "createdAt": _iso(),
                    "amountMinor": self.price[body["plan"]], "currency": self.currency,
                }  # fmt: skip
            return ok(self.orders[self.by_request[rid]])
        m = re.fullmatch(r"/tg-direct/orders/([0-9a-f-]{36})(/confirm)?", path)
        assert m, path
        o = self.orders[m[1]]
        if m[2]:
            if self.drop_confirm:
                self.drop_confirm -= 1
                raise httpx.ReadTimeout("slow", request=req)
            if self.confirm_error:
                return err(*self.confirm_error)
            assert body == {"expectedAmountMinor": o["amountMinor"], "currency": o["currency"],
                            "expectedServiceFee": o["serviceFee"]}  # fmt: skip
            if o["status"] == "prepared":
                usd = Decimal(o["amountMinor"]) / 100
                assert self.on_card >= usd and self.wallet >= Decimal(self.fee)
                self.on_card -= usd
                self.wallet -= Decimal(self.fee)
                self.paid.append(o["id"])
                o |= {"status": "processing", "paymentAttempted": True}
            if self.lose_confirm:
                self.lose_confirm -= 1
                raise httpx.ReadTimeout("slow", request=req)
            return ok(o)
        if o["status"] == "processing":
            o["status"] = self.after
        return ok(o)

    def supplier(self) -> AvanfinitySupplier:
        cfg = AvanfinityConfig("https://avan.test", APP_ID, SECRET, env="sandbox", poll_wait_s=0)
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        return AvanfinitySupplier("avanfinity", AvanfinityClient(cfg, http=http))


def _job(**kw) -> JobSpec:
    base = dict(
        job_id="a" * 32,
        step="submit",
        idempotency_key="pj:" + "a" * 32 + ":submit",
        offer=OfferSpec("direct", PARAMS, cost_usd=Decimal("12.19")),
        credential=NAME,
        cost_bound=Money(Decimal("13.41"), "USD"),
    )
    return JobSpec(**(base | kw))


@pytest.fixture
async def tg(env):
    """A Telegram product in the shop, served by the simulator."""
    up, fake = DUp(env), FakeTelegram()
    await up.start()
    sup = fake.supplier()
    await up.supplier(sup, code="avanfinity", adapter="avanfinity", params=dict(PARAMS))
    up.fake, up.sup = fake, sup
    yield up
    await up.close()


# ------------------------------------------------------------------ what the buyer gives
@pytest.mark.parametrize(
    "raw", ["Real_Buyer", "@Real_Buyer", " https://t.me/Real_Buyer ", "t.me/Real_Buyer/"]
)
def test_the_usual_ways_to_write_a_user_name(raw):
    c = validate_credential("telegram", raw)
    assert (c.canonical, c.email_masked) == ("Real_Buyer", "@Real_Buyer")


@pytest.mark.parametrize(
    "raw", ["", "abc", "1abcde", "My Name", "+8613800000000", "a" * 33, "https://t.me/+AbCdEfGh",
            "https://evil.test/Real_Buyer", "name@example.com", "Real-Buyer", "t.me/a/b"]
)  # fmt: skip
def test_anything_else_is_refused(raw):
    with pytest.raises(CredentialError) as e:
        validate_credential("telegram", raw)
    assert e.value.code == "telegram_name"


def test_only_avanfinity_gets_a_telegram_order():
    """ZovoCard turns a word it does not know into a paid ChatGPT order."""
    offer = OfferSpec("direct", PARAMS)
    assert "telegram" not in DIRECT_PRODUCTS and direct_spec(offer) is None
    assert telegram_spec(offer) is not None
    for adapter in ("zovocard", "zzshu", "smspool", "herosms", "vmcardio"):
        assert not _valid_params("direct", dict(PARAMS), adapter)
    assert _valid_params("direct", dict(PARAMS), "avanfinity")
    for bad in ({"card_id": None}, {"card_id": True}, {"plan": "premium_1m"}, {"product": "gpt"},
                {"payment_country": "US"}):  # fmt: skip
        assert not _valid_params("direct", PARAMS | bad, "avanfinity")
    assert not _valid_params("cdk", dict(PARAMS), "avanfinity")


# ------------------------------------------------------------------ whole orders
async def test_from_checkout_to_delivery(env, tg):
    buyer, order = await tg.paid_direct("@" + NAME)
    assert tg.fake.paid == []  # the check before payment only asked for a price
    await _drive(env, tg, order, buyer)
    assert len(tg.fake.paid) == 1 and await _creds(env, order) == 0
    (job,) = await tg.jobs(order["id"])
    assert job.account_mask == "@" + NAME and job.upstream_ref == tg.fake.paid[0]
    assert job.cost == Decimal("12.19") and job.currency == "USD"
    info = (await buyer.get(f"{API}/orders/{order['id']}/direct")).json()
    assert info["account"] == "@" + NAME and info["progress"]["step"] == "completed"
    assert sum(tg.fake.loads.values()) == load_usd(Decimal("11.99")) == Decimal("13.09")


async def test_what_is_left_on_the_card_pays_the_next_order(env, tg):
    tg.fake.on_card = Decimal("40")
    buyer, order = await tg.paid_direct(NAME)
    await _drive(env, tg, order, buyer)
    assert tg.fake.loads == {} and len(tg.fake.paid) == 1


@pytest.mark.parametrize("how", ["lose_confirm", "drop_confirm", "lose_topup"])
async def test_a_lost_answer_never_pays_twice(env, tg, how):
    setattr(tg.fake, how, 1)
    buyer, order = await tg.paid_direct(NAME)
    await _drive(env, tg, order, buyer)
    assert len(tg.fake.paid) == 1 and len(tg.fake.loads) == 1


async def test_an_unknown_name_is_refused_before_payment(env, tg):
    buyer, _ = await env.login("buyer")
    body = {"product_id": str(tg.product.id), "qty": 1}
    r = await buyer.post(f"{API}/orders", json=body | {"session": "Nobody_Here"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "preflight_recipient_refused"
    r = await buyer.post(f"{API}/orders", json=body | {"session": "My Name"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "session_telegram_name"
    tg.fake.ineligible = True
    r = await buyer.post(f"{API}/orders", json=body | {"session": NAME})
    assert r.status_code == 422 and r.json()["error"]["code"] == "preflight_recipient_refused"
    assert await env.scalar("SELECT count(*) FROM orders") == 0 and tg.fake.paid == []


async def test_our_own_problem_is_not_blamed_on_the_name(env, tg):
    """A card the issuer refuses is a shop problem: "try later", not "wrong user name"."""
    inner = tg.fake.handler

    def refuse(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/prepare"):
            body = {"error": "no", "errorCode": "PAYMENT_CARD_REJECTED"}
            return httpx.Response(422, json=body)
        return inner(req)

    tg.sup.client._http = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    buyer, _ = await env.login("buyer")
    body = {"product_id": str(tg.product.id), "qty": 1, "session": NAME}
    r = await buyer.post(f"{API}/orders", json=body)
    assert r.status_code == 503 and r.json()["error"]["code"] == "preflight_unavailable"


async def test_a_higher_price_goes_to_staff_unpaid(env, tg):
    buyer, order = await tg.paid_direct(NAME)
    tg.fake.price["premium_3m"] = 9900
    tg.fake.by_request.clear()
    await _settle(tg)
    await env.drain()
    (job,) = await tg.jobs(order["id"])
    assert (job.state, job.error_code) == ("needs_manual", "quote_over_bound")
    assert tg.fake.paid == [] and tg.fake.loads == {} and not job.maybe_sent
    assert await _status(buyer, order) == "manual_review"


async def test_an_order_that_stays_open_is_held_as_possibly_charged(env, tg):
    from dataclasses import replace

    tg.ctx.settings = replace(tg.ctx.settings, direct_pending_max_s=0.0)
    tg.fake.after = "review_required"
    _buyer, order = await tg.paid_direct(NAME)
    await _settle(tg)
    (job,) = await tg.jobs(order["id"])
    assert (job.state, job.error_code) == ("needs_manual", "pending_too_long")
    assert job.maybe_sent and len(tg.fake.paid) == 1


async def test_the_user_name_is_sealed_and_not_in_the_audit_log(env, tg):
    buyer, order = await tg.paid_direct(NAME)
    await _drive(env, tg, order, buyer)
    rows = await _rows(env, "SELECT detail::text FROM audit_log")
    assert all(NAME not in (r[0] or "") for r in rows)


# ------------------------------------------------------------------ single steps
async def test_stock_follows_card_wallet_and_plan():
    f = FakeTelegram()
    sup, offer = f.supplier(), OfferSpec("direct", PARAMS, cost_usd=Decimal("12.19"))
    assert (await sup.availability(offer)).available
    f.wallet = Decimal("5")
    assert (await sup.availability(offer)).reason == "funds_insufficient"
    f.on_card = Decimal("20")
    assert (await sup.availability(offer)).available
    f.card_status = "FROZEN"
    assert (await sup.availability(offer)).reason == "card_not_active"
    f.card_status, f.on_sale = "ACTIVE", False
    assert (await sup.availability(offer)).reason == "not_purchasable"
    unknown = OfferSpec("direct", PARAMS)
    assert (await sup.availability(unknown)).reason == "cost_unknown"


async def test_too_little_money_pays_nothing():
    f = FakeTelegram()
    f.wallet = Decimal("5")
    res = await f.supplier().submit(_job())
    assert (res.outcome, res.error_code) == (Outcome.FATAL, "funds_insufficient")
    assert f.paid == [] and f.loads == {} and res.upstream_ref is None


async def test_an_old_quote_is_replaced_but_a_paid_one_never():
    f = FakeTelegram()
    sup = f.supplier()
    f.wallet = Decimal("5")
    await sup.submit(_job())
    (first,) = f.orders.values()
    first["createdAt"] = _iso(1800)
    f.wallet = Decimal("36")
    res = await sup.submit(_job())
    assert res.outcome is Outcome.ACCEPTED_PENDING and len(f.orders) == 2
    assert f.paid == [res.upstream_ref] and f.paid != [first["id"]]
    f.orders[f.paid[0]]["createdAt"] = _iso(3600)
    again = await sup.submit(_job(prior_send=True))  # the job lost the id: same key, same order
    assert again.upstream_ref == res.upstream_ref and len(f.paid) == 1


@pytest.mark.parametrize("change", [{"plan": "premium_12m"}, {"recipient": "Other"}, {"cardId": 5}])
async def test_an_order_that_is_not_ours_is_never_paid_or_counted(change):
    f = FakeTelegram()
    sup = f.supplier()
    f.confirm_error = (409, "QUOTE_CHANGED")
    res = await sup.submit(_job())
    assert (res.outcome, res.error_code) == (Outcome.FATAL, "QUOTE_CHANGED") and f.paid == []
    (o,) = f.orders.values()
    o |= change
    f.confirm_error = None
    res = await sup.submit(_job())
    assert (res.outcome, res.error_code) == (Outcome.FATAL, "order_mismatch") and f.paid == []
    o["status"] = "completed"
    res = await sup.query(_job(upstream_ref=o["id"], account_mask="@" + NAME))
    assert (res.outcome, res.error_code) == (Outcome.FATAL, "order_mismatch")


async def test_another_currency_uses_the_estimate_or_stops():
    f = FakeTelegram()
    f.currency = "eur"
    res = await f.supplier().submit(_job())
    assert (res.outcome, res.error_code) == (Outcome.FATAL, "quote_unreadable") and f.paid == []


async def test_a_country_that_is_not_sold_does_not_stop_the_supplier():
    """Seen live on 2027-01-01: Japan answers 503 SMS_UNAVAILABLE, Thailand sells."""
    from app.suppliers.sms import SmsError

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/sms/quotes"
        return httpx.Response(503, json={"error": "no", "errorCode": "SMS_UNAVAILABLE"})

    cfg = AvanfinityConfig("https://avan.test", APP_ID, SECRET, env="sandbox", poll_wait_s=0)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(SmsError) as e:
        await AvanfinityClient(cfg, http=http).buy(
            service="dr", country=182, max_price=Decimal("0.60")
        )
    assert (e.value.error_code, e.value.outcome) == ("NO_NUMBERS", Outcome.UNAVAILABLE)


def test_the_profit_page_adds_no_zovocard_fee():
    from app.core import costmodel as cm
    from app.models import SupplierOffer
    from app.modules.admin.procurement_pricing import _source

    offer = SupplierOffer(
        kind="direct", params=dict(PARAMS), cost_estimate=Decimal("12.19"), currency="USD"
    )
    st = cm.normalize({})
    src, why = _source(offer, st, None, "CNY")
    est = cm.estimate(st, src, Decimal("15"), Decimal(0))
    assert why is None and est.incomplete == [] and est.total_cost == Decimal("12.19")


async def test_a_check_our_side_cannot_finish_does_not_blame_the_name():
    f = FakeTelegram()
    inner = f.handler

    def review(req: httpx.Request) -> httpx.Response:
        res = inner(req)
        if req.url.path.endswith("/prepare"):
            data = json.loads(res.content)
            data["data"]["status"] = "review_required"
            return httpx.Response(200, json=data)
        return res

    sup = f.supplier()
    sup.client._http = httpx.AsyncClient(transport=httpx.MockTransport(review))
    out = await sup.offer_check(OfferSpec("direct", PARAMS, cost_usd=Decimal("12.19")), NAME)
    assert (out.status, out.reason) == ("unavailable", "review_required")
