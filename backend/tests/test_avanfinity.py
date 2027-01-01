"""ADR-090: Avanfinity as an SMS supplier (main or backup), and the switch of the main supplier."""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import text

from app.suppliers.avanfinity import AvanfinityClient, AvanfinityConfig, AvanfinitySupplier
from app.suppliers.base import Outcome
from app.suppliers.herosms import HeroSmsClient, HeroSmsConfig, HeroSmsSupplier
from app.suppliers.herosms import params as P
from app.suppliers.registry import SupplierConfigError, build_supplier
from app.suppliers.sms import SmsError
from tests.test_sms_upstream import CODE, Sms, _status

APP_ID, SECRET = "app_" + "0" * 32, "q" * 40


def _iso(seconds_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).isoformat()


class FakeAvan:
    """Stateful Avanfinity (fields of its OpenAPI file). ``refuse`` = errorCode of the next orders;
    ``hang`` = time out that many orders AFTER they were booked; ``slow`` = reads until the number
    is there; ``denied`` = (status, errorCode) for every call; ``dead`` = no connection."""

    def __init__(self) -> None:
        self.balance = Decimal("10")
        self.prices = {182: "0.48", 52: "0.15", 187: "0.70"}
        self.refuse: tuple[int, str] | None = None
        self.denied: tuple[int, str] | None = None
        self.no_quotes = False
        self.hang = 0
        self.slow = 0
        self.dead = False
        self.orders: dict[str, dict] = {}
        self.booked: dict[str, str] = {}  # Idempotency-Key -> order id
        self.quotes: dict[str, int] = {}
        self.calls: list[str] = []

    def give_code(self, ext: str, code: str | None = CODE, body: str = "Your code") -> None:
        msg = {"id": "m1", "code": code, "text": body, "receivedAt": _iso()}
        self.orders[ext]["messages"].append(msg)
        self.orders[ext] |= {"status": "received", "canCancel": False}

    def ripen(self) -> None:
        """Two minutes later: every waiting number may be given back."""
        for o in self.orders.values():
            if o["status"] == "waiting":
                o |= {"canCancel": True, "cancelAvailableAt": _iso(5), "createdAt": _iso(900)}

    def _assign(self, o: dict) -> None:
        o |= {"status": "waiting", "phone": f"+81 70-1234-{len(self.orders):04d}",
              "expiresAt": _iso(-1200), "cancelAvailableAt": _iso(-120)}  # fmt: skip

    def handler(self, req: httpx.Request) -> httpx.Response:
        if self.dead:
            raise httpx.ConnectError("no route", request=req)
        assert req.headers["X-App-Id"] == APP_ID and req.headers["X-App-Secret"] == SECRET
        assert SECRET not in str(req.url)
        path = req.url.path
        self.calls.append(f"{req.method} {path}")

        def err(status: int, code: str) -> httpx.Response:
            body = {"error": "no", "errorCode": code, "requestId": "r"}
            return httpx.Response(status, json=body)

        def ok(data: dict, status: int = 200) -> httpx.Response:
            return httpx.Response(status, json={"code": status, "data": data})

        if self.denied:
            return err(*self.denied)
        if path == "/balance":
            total = str(self.balance + 20)
            return ok({"balance": str(self.balance), "totalBalance": total})
        if path == "/sms/offers":
            service = req.url.params["service"]
            if self.no_quotes:
                empty = {"currency": "USD", "countries": [], "unavailableServices": [service]}
                return ok(empty)
            rows = [{"country": c, "price": p, "count": 7} for c, p in self.prices.items()]
            return ok({"currency": "USD", "countries": rows, "unavailableServices": []})
        body = json.loads(req.content) if req.content else {}
        if path == "/sms/quotes":
            price = self.prices.get(body["country"])
            if price is None:
                return err(503, "SMS_UNAVAILABLE")  # as seen live for Japan
            qid = str(uuid.uuid4())
            self.quotes[qid] = body["country"]
            return ok({"id": qid, "price": price, "expiresAt": _iso(-60)} | body)
        if path == "/sms/orders" and req.method == "POST":
            if self.refuse:
                return err(*self.refuse)
            idem = req.headers["Idempotency-Key"]
            if idem not in self.booked:
                ext, country = str(uuid.uuid4()), self.quotes[body["quoteId"]]
                self.orders[ext] = {
                    "id": ext, "service": "dr", "country": country, "status": "buying",
                    "price": self.prices[country], "phone": None, "expiresAt": None,
                    "createdAt": _iso(), "messages": [], "canCancel": False,
                    "cancelAvailableAt": None, "reads": self.slow,
                }  # fmt: skip
                self.balance -= Decimal(self.prices[country])
                self.booked[idem] = ext
            if self.hang:
                self.hang -= 1
                raise httpx.ReadTimeout("slow", request=req)
            return ok(self.orders[self.booked[idem]], 202)
        if path == "/sms/orders":
            return ok({"list": list(self.orders.values())[::-1], "page": 1, "hasMore": False})
        m = re.fullmatch(r"/sms/orders/([0-9a-f-]{36})(/cancel|/finish)?", path)
        assert m, path
        o = self.orders.get(m.group(1))
        if o is None:
            return err(404, "NOT_FOUND")
        if m.group(2) == "/cancel":
            if not o["canCancel"]:
                return err(409, "CONFLICT")
            o |= {"status": "refunded", "canCancel": False}
            self.balance += Decimal(o["price"])
            return ok(o, 202)
        if m.group(2) == "/finish":
            if not o["messages"]:
                return err(409, "SMS_FINISH_NOT_ALLOWED")
            o["status"] = "finished"
            return ok(o, 202)
        if o["status"] == "buying":
            if o["reads"] <= 0:
                self._assign(o)
            o["reads"] -= 1
        return ok(o)


def avan(fake: FakeAvan, **cfg) -> tuple[AvanfinityClient, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    conf = AvanfinityConfig(
        "http://avan", APP_ID, SECRET, **{"env": "sandbox", "poll_wait_s": 0.0} | cfg
    )
    return AvanfinityClient(conf, http=http), http


class Pair(Sms):
    """The test shop of ADR-057 (HeroSMS as the main supplier) with Avanfinity as its backup."""

    async def start(self, **params) -> None:
        self.avan = FakeAvan()
        _, self.avan_http = avan(self.avan)
        self.avan_id = uuid.uuid4()
        await super().start(**params)
        hero = HeroSmsConfig(base_url="http://hero", api_key="k" * 20, env="sandbox")
        conf = AvanfinityConfig("http://avan", APP_ID, SECRET, env="sandbox", poll_wait_s=0.0)
        self.ctx.supplier_factory = lambda ref: (
            AvanfinitySupplier(ref.code, AvanfinityClient(conf, http=self.avan_http))
            if ref.adapter == "avanfinity"
            else HeroSmsSupplier(ref.code, HeroSmsClient(hero, http=self.http))
        )
        async with self.env.owner_session() as db:
            await db.execute(
                text(
                    "INSERT INTO suppliers (id, tenant_id, code, adapter, label, env, enabled) "
                    "VALUES (:i, :t, 'avanfinity', 'avanfinity', 'Avanfinity', 'sandbox', true)"
                ),
                {"i": self.avan_id, "t": self.env.tenant_id},
            )
            await db.commit()
        r = await self.admin.put(
            f"/api/v1/admin/sms/products/{self.product.id}",
            json={"supplier_id": str(self.sid), "backup_supplier_id": str(self.avan_id),
                  "enabled": True, "params": {**P.defaults(), **params}},
        )  # fmt: skip
        assert r.status_code == 200, r.text
        await self.refresh()

    async def number(self, buyer, order) -> httpx.Response:
        return await buyer.post(f"/api/v1/orders/{order['id']}/sms/number")

    async def main(self, supplier: uuid.UUID, **body) -> httpx.Response:
        return await self.admin.post(
            "/api/v1/admin/supply/main", json={"supplier_id": str(supplier), **body}
        )

    async def close(self) -> None:
        await self.avan_http.aclose()
        await super().close()


@pytest.fixture
async def pair(env):
    s = Pair(env)
    await s.start()
    yield s
    await s.close()


# --------------------------------------------------------------------------- client
async def test_client_buys_once_and_waits_for_the_number():
    fake = FakeAvan()
    c, http = avan(fake)
    fake.hang, fake.slow = 1, 2  # the answer got lost, then the number takes a moment
    a = await c.buy(service="dr", country=182, max_price=Decimal("0.60"))
    assert a.phone == "817012340001" and a.price == Decimal("0.48") and a.expires_at is not None
    assert len(fake.booked) == 1 and fake.balance == Decimal("9.52")
    assert await c.balance() == Decimal("9.52")  # not the total with the part held back
    assert await c.offers("dr", [182, 52, 9999]) == {
        182: (Decimal("0.48"), 7), 52: (Decimal("0.15"), 7)}  # fmt: skip
    assert await c.open_activations() == ([], False)
    look = await c.look(a.upstream_id)
    assert look.codes == () and look.open is True
    with pytest.raises(SmsError) as e:
        await c.cancel(a.upstream_id)
    assert e.value.error_code == "EARLY_CANCEL_DENIED"
    fake.give_code(a.upstream_id)
    assert (await c.look(a.upstream_id)).codes == (CODE,)
    with pytest.raises(SmsError) as e:  # the code was faster than the cancel
        await c.cancel(a.upstream_id)
    assert e.value.error_code == "HAS_CODE"
    await c.finish(a.upstream_id)
    assert (await c.look(a.upstream_id)) == (await c.look(a.upstream_id))
    assert (await c.look(a.upstream_id)).open is False
    await http.aclose()


async def test_a_message_without_a_recognised_code():
    fake = FakeAvan()
    c, http = avan(fake)
    a = await c.buy(service="dr", country=182, max_price=Decimal("0.60"))
    fake.give_code(a.upstream_id, None, "Your ChatGPT code is 004219. Do not share it")
    assert (await c.look(a.upstream_id)).codes == ("004219",)
    await http.aclose()


async def test_price_above_the_cap_buys_nothing():
    fake = FakeAvan()
    c, http = avan(fake)
    for country, cap in ((182, "0.47"), (9999, "5")):
        with pytest.raises(SmsError) as e:
            await c.buy(service="dr", country=country, max_price=Decimal(cap))
        assert (e.value.error_code, e.value.outcome) == ("NO_NUMBERS", Outcome.UNAVAILABLE)
    assert not fake.booked
    await http.aclose()


@pytest.mark.parametrize(
    ("status", "kind", "code", "outcome"),
    [
        (409, "SMS_OUT_OF_STOCK", "NO_NUMBERS", Outcome.UNAVAILABLE),
        (409, "SPENDABLE_BALANCE_INSUFFICIENT", "NO_BALANCE", Outcome.UNAVAILABLE),
        (402, "PAYMENT_REQUIRED", "NO_BALANCE", Outcome.UNAVAILABLE),
        (403, "API_DEPOSIT_REQUIRED", "DEPOSIT_REQUIRED", Outcome.UNAVAILABLE),
        (403, "FORBIDDEN", "NO_ACCESS", Outcome.FATAL),
        (401, "UNAUTHORIZED", "BAD_KEY", Outcome.FATAL),
        (429, "SMS_RATE_LIMITED", "RATE_LIMITED", Outcome.RETRYABLE),
        (503, "RESULT_UNCONFIRMED", "RESULT_UNCONFIRMED", Outcome.AMBIGUOUS),
    ],
)
async def test_refusals_are_translated(status, kind, code, outcome):
    fake = FakeAvan()
    c, http = avan(fake)
    fake.refuse = (status, kind)
    with pytest.raises(SmsError) as e:
        await c.buy(service="dr", country=182, max_price=Decimal("0.60"))
    assert (e.value.error_code, e.value.outcome) == (code, outcome)
    await http.aclose()


async def test_no_writes_without_the_production_switch():
    from app.suppliers.zovocard.client import ProductionWriteBlocked

    fake = FakeAvan()
    c, http = avan(fake, env="production")
    with pytest.raises(ProductionWriteBlocked):
        await c.buy(service="dr", country=182, max_price=Decimal("0.60"))
    assert not fake.calls and await c.balance() == Decimal("10")
    await http.aclose()


def test_registry_needs_both_parts_of_the_key():
    env = {"AVANFINITY_APP_ID": APP_ID, "AVANFINITY_APP_SECRET": SECRET}
    how = {"code": "avanfinity", "adapter": "avanfinity", "env": "production", "app_env": "prod"}
    sup = build_supplier(**how, environ=env)
    assert isinstance(sup, AvanfinitySupplier)
    assert sup.client.base == "https://www.avanfinity.com/api/v1"
    assert SECRET not in repr(sup.client.cfg)
    for missing in env:
        with pytest.raises(SupplierConfigError) as e:
            build_supplier(**how, environ={k: v for k, v in env.items() if k != missing})
        assert missing in str(e.value) and SECRET not in str(e.value)


# --------------------------------------------------------------------------- in the shop
async def test_backup_delivers_the_code(env, pair):
    from app.procurement import sms

    s = pair
    s.fake.no_numbers = {182, 52, 187}
    buyer, order = await s.paid()
    r = await s.number(buyer, order)
    assert r.status_code == 200 and r.json()["current"]["phone"] == "817012340001", r.text
    ext = next(iter(s.avan.orders))
    assert await sms.poll_once(s.ctx) == 1
    s.avan.give_code(ext)
    assert await sms.poll_once(s.ctx) == 0
    assert await env.drain() >= 1
    assert await _status(buyer, order) == "delivered"
    assert s.avan.orders[ext]["status"] == "finished"
    assert await env.scalar("SELECT cost FROM sms_attempts") == Decimal("0.48")


async def test_unused_number_is_given_back(env, pair):
    from app.procurement import sms

    s = pair
    s.fake.no_numbers = {182, 52, 187}
    buyer, order = await s.paid()
    assert (await s.number(buyer, order)).status_code == 200
    await s.age_numbers(500)  # no code in time, but the supplier's two minutes are not over
    assert await sms.poll_once(s.ctx) == 1
    s.avan.ripen()
    assert await sms.poll_once(s.ctx) == 0
    assert s.avan.balance == Decimal("10")
    assert await env.scalar("SELECT state FROM sms_attempts") == "no_code"


async def test_a_number_that_came_too_late_is_given_back(env, pair, monkeypatch):
    """Accepted and charged, but no number while the buyer waited: the order goes on with another
    supplier, and the late number is cancelled once no purchase can still be running."""
    from app.procurement import sms
    from app.suppliers.avanfinity import client

    s = pair
    s.fake.no_numbers = {182}
    s.avan.slow = 99
    monkeypatch.setattr(client, "BUY_WINDOW_S", -1.0)
    buyer, order = await s.paid()
    r = await s.number(buyer, order)  # Japan: Avanfinity is late; Thailand: HeroSMS
    assert r.status_code == 200 and len(s.fake.open) == 1, r.text
    late = next(iter(s.avan.orders))
    s.avan._assign(s.avan.orders[late])
    assert await sms.release_strays(s.ctx) == 0  # too young: it could belong to a running purchase
    s.avan.ripen()
    assert await sms.release_strays(s.ctx) == 1
    assert s.avan.orders[late]["status"] == "refunded" and s.avan.balance == Decimal("10")
    assert await sms.release_strays(s.ctx) == 0
    assert len(s.fake.open) == 1  # HeroSMS numbers are never touched


async def test_a_number_of_an_order_is_not_a_stray(env, pair):
    from app.procurement import sms

    s = pair
    s.fake.no_numbers = {182, 52, 187}
    buyer, order = await s.paid()
    assert (await s.number(buyer, order)).status_code == 200
    s.avan.ripen()
    assert await sms.release_strays(s.ctx) == 0
    assert next(iter(s.avan.orders.values()))["status"] == "waiting"


async def test_account_without_a_deposit_keeps_the_shop_on_the_other_supplier(env, pair):
    s = pair
    assert (await s.main(s.avan_id)).json()["changed"] == 1
    s.avan.denied = (403, "API_DEPOSIT_REQUIRED")
    assert await s.refresh() == (True, "on_backup")
    buyer, order = await s.paid()
    assert (await s.number(buyer, order)).status_code == 200
    assert len(s.fake.open) == 1
    s.fake.balance = Decimal(0)
    assert await s.refresh() == (False, "DEPOSIT_REQUIRED")
    s.avan.denied, s.avan.no_quotes = None, True
    assert await s.refresh() == (False, "no_quotes")


# --------------------------------------------------------------------------- main supplier
async def test_switch_the_main_sms_supplier(env, pair):
    s = pair
    view = (await s.admin.get("/api/v1/admin/supply")).json()
    row = next(i for i in view["items"] if i["product_id"] == str(s.product.id))
    assert row["kind"] == "sms" and row["options"] == 1
    assert {x["supplier_id"]: (x["main"], x["available"]) for x in row["suppliers"]} == {
        str(s.sid): (1, 1), str(s.avan_id): (0, 1)}  # fmt: skip
    r = await s.main(s.avan_id, product_ids=[str(s.product.id)])
    assert r.status_code == 200 and r.json()["changed"] == 1, r.text
    cfg = (await s.admin.get(f"/api/v1/admin/sms/products/{s.product.id}")).json()
    assert (cfg["supplier_id"], cfg["backup_supplier_id"]) == (str(s.avan_id), str(s.sid))
    assert (await s.main(s.avan_id)).json()["changed"] == 0  # already first
    buyer, order = await s.paid()
    assert (await s.number(buyer, order)).status_code == 200
    assert len(s.avan.orders) == 1 and not s.fake.open
    sql = "SELECT count(*) FROM audit_log WHERE action = 'procurement.main_supplier_changed'"
    assert await env.scalar(sql) == 1


async def test_switch_is_refused_for_a_supplier_that_is_off(env, pair):
    s = pair
    async with env.owner_session() as db:
        await db.execute(text("UPDATE suppliers SET enabled = false WHERE code = 'avanfinity'"))
        await db.commit()
    r = await s.main(s.avan_id)
    assert r.status_code == 409 and r.json()["error"]["code"] == "supplier_off"
    assert (await s.main(uuid.uuid4())).status_code == 404
    buyer, _ = await env.login("buyer")
    r = await buyer.post("/api/v1/admin/supply/main", json={"supplier_id": str(s.sid)})
    assert r.status_code == 403 and (await buyer.get("/api/v1/admin/supply")).status_code == 403


async def test_switch_the_sources_of_many_options_at_once(env, pair):
    """Options where the other supplier is not set up, or switched off, stay as they are."""
    s = pair
    a, b = uuid.uuid4(), uuid.uuid4()
    plus, go = await env.product(title="Plus"), await env.product(title="Go")
    ids = {k: uuid.uuid4() for k in ("plus_a", "plus_b", "go_a", "go_b", "go_b2")}
    async with env.owner_session() as db:
        for sid, code in ((a, "mock"), (b, "manual")):
            await db.execute(
                text(
                    "INSERT INTO suppliers (id, tenant_id, code, adapter, label, env, enabled) "
                    "VALUES (:i, :t, :c, :c, :c, 'sandbox', true)"
                ),
                {"i": sid, "t": env.tenant_id, "c": code},
            )
        for key, product, sup, prio, on in (
            ("plus_a", plus, a, 100, True), ("plus_b", plus, b, 200, True),
            ("go_a", go, a, 100, True), ("go_b", go, b, 200, False),
        ):  # fmt: skip
            await db.execute(
                text(
                    "INSERT INTO supplier_offers (id, tenant_id, supplier_id, product_id, kind, "
                    "params, priority, enabled) VALUES (:i, :t, :s, :p, 'cdk', '{}', :n, :e)"
                ),
                {"i": ids[key], "t": env.tenant_id, "s": sup, "p": product.id, "n": prio, "e": on},
            )
        await db.commit()
    order = "SELECT array_agg(s.code::text ORDER BY o.priority) FROM supplier_offers o "
    order += "JOIN suppliers s ON s.id = o.supplier_id WHERE o.product_id = "
    r = await s.main(b)
    assert r.status_code == 200 and r.json()["changed"] == 1, r.text
    assert await env.scalar(f"{order}'{plus.id}'") == ["manual", "mock"]
    assert await env.scalar(f"{order}'{go.id}'") == ["mock", "manual"]
    row = next(i for i in r.json()["items"] if i["product_id"] == str(go.id))
    assert [(x["supplier_id"], x["main"]) for x in row["suppliers"]] == [(str(a), 1)]
    assert (await s.main(a)).json()["changed"] == 1  # and back
    assert await env.scalar(f"{order}'{plus.id}'") == ["mock", "manual"]
