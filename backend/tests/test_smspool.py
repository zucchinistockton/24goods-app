"""ADR-088: SMSPool as the main SMS supplier with a signed webhook, HeroSMS as the backup."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
import uuid
from decimal import Decimal
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import text

from app.suppliers.base import Outcome
from app.suppliers.herosms import HeroSmsClient, HeroSmsConfig, HeroSmsSupplier
from app.suppliers.herosms import params as P
from app.suppliers.registry import build_supplier
from app.suppliers.sms import SmsError
from app.suppliers.smspool import SmsPoolClient, SmsPoolConfig, SmsPoolSupplier
from app.suppliers.smspool import webhook as W
from tests.test_sms_upstream import CODE, Sms, _status

HOOK = "/api/v1/webhooks/smspool"
SECRET = "whsec_" + "ab12" * 10
OURS = {157: 182, 52: 52, 1: 187}  # SMSPool's country id -> the shop's


class FakePool:
    """Stateful SMSPool. ``fail`` = error type of the next purchases; ``hang`` = time out that many
    purchases AFTER they were booked; ``dead`` = no connection."""

    def __init__(self) -> None:
        self.balance = Decimal("10")
        self.prices = {157: "0.52", 52: "0.21", 1: "0.11"}
        self.fail: str | None = None
        self.hang = 0
        self.dead = False
        self.early = False
        self.orders: dict[str, dict] = {}
        self.booked: dict[str, dict] = {}  # Idempotency-Key -> first answer
        self.calls: list[tuple[str, dict]] = []
        self.keys: list[str] = []

    def give_code(self, ext: str, code: str = CODE) -> None:
        self.orders[ext] |= {"status": 3, "code": code}

    def count(self, path: str) -> int:
        return sum(p == path for p, _ in self.calls)

    def handler(self, req: httpx.Request) -> httpx.Response:
        if self.dead:
            raise httpx.ConnectError("no route", request=req)
        assert req.headers["Authorization"] == "Bearer " + "p" * 32 and "key" not in str(req.url)
        path = req.url.path
        form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
        self.calls.append((path, form))
        if path == "/request/balance":
            return httpx.Response(200, json={"balance": str(self.balance)})
        if path == "/request/success_rate":
            rows = [
                {"country_id": c, "low_price": p, "price": "0.60", "success_rate": 61, "stock": 9}
                for c, p in self.prices.items()
            ]
            return httpx.Response(200, json=rows)
        if path == "/purchase/sms":
            idem = req.headers["Idempotency-Key"]
            self.keys.append(idem)
            if self.fail:
                body = {"success": 0, "message": "<p>no</p>", "type": self.fail}
                return httpx.Response(422, json=body)
            if idem not in self.booked:
                ext = f"POOL{len(self.booked) + 1:04d}"
                local = f"701234{len(self.booked) + 1:04d}"
                price = self.prices[int(form["country"])]
                self.balance -= Decimal(price)
                self.orders[ext] = {"status": 1, "code": "0", "phone": "81" + local, "cost": price}
                self.booked[idem] = {
                    "success": 1, "number": int("81" + local), "cc": "81", "phonenumber": local,
                    "order_id": ext, "pool": 7, "expires_in": 1200, "expiration": 1893456000,
                    "cost": price, "cost_in_cents": 52,
                }  # fmt: skip
            if self.hang:
                self.hang -= 1
                raise httpx.ReadTimeout("slow", request=req)
            return httpx.Response(200, json=self.booked[idem])
        if path == "/request/active":
            rows = [
                {"order_code": k, "phonenumber": o["phone"], "code": o["code"], "full_code": "",
                 "status": "pending", "cost": o["cost"], "expiry": 1893456000}
                for k, o in self.orders.items() if o["status"] in (1, 3)
            ]  # fmt: skip
            return httpx.Response(200, json=rows)
        order = self.orders.get(form.get("orderid", ""))
        if order is None:
            return httpx.Response(404, json={"success": 0, "message": "We could not find it!"})
        if path == "/sms/check":
            if order["status"] == 3:
                return httpx.Response(200, json={"status": 3, "sms": order["code"]})
            return httpx.Response(200, json={"status": order["status"], "resend": 0})
        assert path == "/sms/cancel"
        if order["status"] == 3:
            order["status"] = 30  # archived
            return httpx.Response(200, json={"success": 1, "action": "archived"})
        if self.early:
            msg = "Your order cannot be cancelled yet, please try again later."
            return httpx.Response(400, json={"success": 0, "message": msg})
        order["status"] = 6
        self.balance += Decimal(order["cost"])
        return httpx.Response(200, json={"success": 1, "action": "refunded"})


def pool_client(fake: FakePool, **cfg) -> tuple[SmsPoolClient, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    conf = SmsPoolConfig(
        base_url="http://pool", api_key="p" * 32, **{"env": "sandbox", "retry_wait_s": 0.0} | cfg
    )
    return SmsPoolClient(conf, http=http), http


class Two(Sms):
    """The test shop of ADR-057 with SMSPool in front of HeroSMS."""

    async def start(self, **params) -> None:
        self.pool = FakePool()
        _, self.pool_http = pool_client(self.pool)
        self.pool_id = uuid.uuid4()
        self.backup: uuid.UUID | None = None
        await super().start(**params)
        hero = HeroSmsConfig(base_url="http://hero", api_key="k" * 20, env="sandbox")
        pool = SmsPoolConfig("http://pool", "p" * 32, env="sandbox", retry_wait_s=0.0)
        self.ctx.supplier_factory = lambda ref: (
            SmsPoolSupplier(ref.code, SmsPoolClient(pool, http=self.pool_http))
            if ref.adapter == "smspool"
            else HeroSmsSupplier(ref.code, HeroSmsClient(hero, http=self.http))
        )
        async with self.env.owner_session() as db:
            await db.execute(
                text(
                    "INSERT INTO suppliers (id, tenant_id, code, adapter, label, env, enabled) "
                    "VALUES (:i, :t, 'smspool', 'smspool', 'SMSPool', 'sandbox', true)"
                ),
                {"i": self.pool_id, "t": self.env.tenant_id},
            )
            await db.commit()
        self.hero_id, self.sid, self.backup = self.sid, self.pool_id, self.sid
        await self.configure(**params)

    async def configure(self, enabled: bool = True, **params) -> httpx.Response:
        r = await self.put(enabled, **params)
        assert r.status_code == 200, r.text
        await self.refresh()
        return r

    async def put(self, enabled: bool = True, backup: uuid.UUID | None = None, **params):
        b = backup or self.backup
        body = {"supplier_id": str(self.sid), "enabled": enabled} | {
            "backup_supplier_id": str(b) if b else None,
            "params": {**P.defaults(), **params},
        }
        return await self.admin.put(f"/api/v1/admin/sms/products/{self.product.id}", json=body)

    async def number(self, buyer, order) -> httpx.Response:
        return await buyer.post(f"/api/v1/orders/{order['id']}/sms/number")

    async def save_secret(self, value: str | None = SECRET) -> httpx.Response:
        return await self.admin.put(
            f"/api/v1/admin/suppliers/{self.pool_id}/webhook", json={"secret": value}
        )

    async def hook(self, body: dict, *, secret: str = SECRET, t: int | None = None, tamper=False):
        raw = json.dumps(body).encode()
        t = int(time.time()) if t is None else t
        mac = hmac.new(secret.encode(), f"{t}.".encode() + raw, hashlib.sha256).hexdigest()
        h = {"X-SMSPool-Signature": f"t={t},v1={mac}", "Content-Type": "application/json"}
        return await self.env.client(csrf=False).post(
            HOOK, content=raw + b" " if tamper else raw, headers=h
        )

    async def close(self) -> None:
        await self.pool_http.aclose()
        await super().close()


def code_event(ext: str, eid: str = "evt_0000000000000001", code: str = CODE) -> dict:
    return {
        "event": "order.code", "event_id": eid, "orderid": ext, "order_code": ext, "sms": code,
        "code": code, "full_sms": f"Your code is {code}", "full_code": f"Your code is {code}",
        "type": "short_term", "status": "completed", "phonenumber": "817012340001",
    }  # fmt: skip


@pytest.fixture
async def two(env):
    s = Two(env)
    await s.start()
    yield s
    await s.close()


async def settled() -> None:
    """Let the background read of a pushed number finish."""
    for _ in range(200):
        await asyncio.sleep(0.02)
        if not [t for t in asyncio.all_tasks() if "push_safe" in repr(t)]:
            return
    raise AssertionError("push did not finish")


# --------------------------------------------------------------------------- pure
def test_signature_matches_the_providers_example():
    """The worked example of SMSPool's own webhook guide."""
    secret = "whsec_0123456789abcdef0123456789abcdef0123456789abcdef"
    raw = b'{"event":"webhook.test","event_id":"evt_0000000000000000000000aa"}'
    sig = "268b68d207c255da63fcf785e80376ebc3699018a56f3a10b62a9d9fee6be899"
    h = {"x-smspool-signature": f"t=1792843200,v1={sig}"}
    assert W.verify_signature(raw, h, secret, now=1792843200 + 299)
    assert not W.verify_signature(raw, h, secret, now=1792843200 + 301)
    assert not W.verify_signature(raw, h, secret, now=1792843200 - 301)
    assert not W.verify_signature(raw + b" ", h, secret, now=1792843200)
    assert not W.verify_signature(raw, h, secret[:-1] + "0", now=1792843200)
    assert not W.verify_signature(raw, h, "", now=1792843200)
    for bad in ("", "t=1792843200", f"v1={sig}", f"t=x,v1={sig}", f"t=1792843200,v1={sig}é"):
        assert not W.verify_signature(raw, {"x-smspool-signature": bad}, secret, now=1792843200)
    two = {"x-smspool-signature": f"t=1792843200,v1={'0' * 64},v1={sig}"}
    assert W.verify_signature(raw, two, secret, now=1792843200)


def test_event_keeps_neither_code_nor_number():
    ev = W.normalise(code_event("AB12CD34"))
    assert (ev.kind, ev.order_code, ev.status) == ("order.code", "AB12CD34", "completed")
    assert CODE not in repr(ev) and "8170" not in repr(ev)
    assert W.normalise({"event": "balance.low", "event_id": "evt_12345678"}).order_code is None
    for bad in ([], {}, {"event": "order.code"}, {"event": "order.code", "event_id": "evt_1234567",
                "order_code": "a b"}, {"event": "x", "event_id": "no spaces"}):  # fmt: skip
        with pytest.raises(W.WebhookRejected):
            W.normalise(bad)


async def test_client_buys_once_and_translates():
    fake = FakePool()
    c, http = pool_client(fake)
    fake.hang = 1  # booked, but the answer got lost: the same key brings the same number
    a = await c.buy(service="dr", country=182, max_price=Decimal("0.5999"))
    assert (a.upstream_id, a.phone, a.operator) == ("POOL0001", "817012340001", "pool7")
    assert a.price == Decimal("0.52") and a.country is None and a.expires_at is not None
    assert len(fake.booked) == 1 and len(set(fake.keys)) == 1 and len(fake.keys) == 2
    form = next(f for p, f in fake.calls if p == "/purchase/sms")
    assert form["country"] == "157" and form["service"] == "671" and form["max_price"] == "0.59"
    assert form["pricing_option"] == "1" and form["quantity"] == "1"
    fake.hang = 9
    with pytest.raises(SmsError) as e:
        await c.buy(service="dr", country=182, max_price=Decimal("0.6"))
    assert e.value.outcome is Outcome.AMBIGUOUS and len(fake.booked) == 2
    fake.hang = 0
    for kind, code, outcome in (
        ("OUT_OF_STOCK", "NO_NUMBERS", Outcome.UNAVAILABLE),
        ("PRICE_NOT_FOUND", "NO_NUMBERS", Outcome.UNAVAILABLE),
        ("BALANCE_ERROR", "NO_BALANCE", Outcome.UNAVAILABLE),
        ("INVALID_KEY", "BAD_KEY", Outcome.FATAL),
        ("LIMIT_REACHED", "RATE_LIMITED", Outcome.RETRYABLE),
    ):
        fake.fail = kind
        with pytest.raises(SmsError) as e:
            await c.buy(service="dr", country=182, max_price=Decimal("0.6"))
        assert (e.value.error_code, e.value.outcome) == (code, outcome)
    for service, country in (("dr", 9999), ("tg", 182)):
        with pytest.raises(SmsError) as e:
            await c.buy(service=service, country=country, max_price=Decimal("0.6"))
        assert e.value.error_code == "NO_ROUTE"
    assert await c.offers("dr", [182, 52, 9999]) == {
        182: (Decimal("0.52"), 9), 52: (Decimal("0.21"), 9)}  # fmt: skip
    # one number read by itself, and the open list
    assert (await c.look("POOL0001")).open is True
    listed, complete = await c.open_activations()
    assert complete and [x.codes for x in listed] == [(), ()]
    fake.give_code("POOL0001")
    assert (await c.look("POOL0001")).codes == (CODE,)
    with pytest.raises(SmsError) as e:  # the code was faster than the cancel
        await c.cancel("POOL0001")
    assert e.value.error_code == "HAS_CODE"
    fake.early = True
    with pytest.raises(SmsError) as e:
        await c.cancel("POOL0002")
    assert e.value.error_code == "EARLY_CANCEL_DENIED"
    fake.early = False
    await c.cancel("POOL0002")
    assert (await c.look("POOL0002")).open is False
    await http.aclose()


async def test_an_empty_wallet_in_one_pool_is_no_balance():
    from app.suppliers.smspool.client import error_type

    pools = {"A": {"type": "OUT_OF_STOCK"}, "B": {"type": "BALANCE_ERROR"}}
    assert error_type({"type": "OUT_OF_STOCK", "pools": pools}) == "BALANCE_ERROR"
    assert error_type({"pools": {"A": {"type": "OUT_OF_STOCK"}}}) == "OUT_OF_STOCK"
    assert error_type({"message": "x"}) is None and error_type("x") is None


def test_registry_builds_smspool_from_the_environment():
    sup = build_supplier(
        code="smspool", adapter="smspool", env="production", app_env="prod",
        environ={"SMSPOOL_APP_SECRET": "s" * 32},
    )  # fmt: skip
    assert isinstance(sup, SmsPoolSupplier) and sup.client.base == "https://api.smspool.net"
    assert "s" * 32 not in repr(sup.client.cfg)


# --------------------------------------------------------------------------- webhook
async def test_code_arrives_by_webhook(env, two):
    from app.procurement import sms

    s = two
    assert (await s.save_secret()).status_code == 200
    buyer, order = await s.paid()
    r = await s.number(buyer, order)
    assert r.status_code == 200 and r.json()["current"]["phone"] == "817012340001"
    ext = next(iter(s.pool.orders))
    s.pool.give_code(ext)
    before = s.pool.count("/request/active")
    # the body claims another code than the supplier's own answer: the supplier's answer counts
    r = await s.hook(code_event(ext, code="999999"))
    assert r.status_code == 200 and r.content == b""
    await settled()
    assert s.pool.count("/request/active") == before  # nothing was polled
    assert s.pool.count("/sms/check") == 1
    assert await env.drain() >= 1
    assert await _status(buyer, order) == "delivered"
    cards = (await buyer.post(f"/api/v1/orders/{order['id']}/reveal")).json()["cards"]
    assert cards[0]["code"] == f"{CODE}----+817012340001"
    # the same event again (their retry): stored once, read once
    assert (await s.hook(code_event(ext, code="999999"))).status_code == 200
    await settled()
    assert s.pool.count("/sms/check") == 1
    assert await env.scalar("SELECT count(*) FROM supplier_events") == 1
    for table in ("supplier_events", "sms_attempts", "sms_sessions", "audit_log", "outbox"):
        for secret in (CODE, "999999", SECRET):
            sql = f"SELECT count(*) FROM {table} x WHERE row_to_json(x)::text LIKE :c"  # noqa: S608
            assert await env.scalar(sql, c=f"%{secret}%") == 0, (table, secret)
    assert await sms.poll_once(s.ctx) == 0
    stats = (await s.admin.get("/api/v1/admin/sms/stats")).json()["routes"]
    assert [(x["supplier"], x["country"], x["codes"]) for x in stats] == [("smspool", 182, 1)]
    staff = (await s.admin.get(f"/api/v1/admin/sms/orders/{order['id']}")).json()
    assert staff["attempts"][0]["supplier"] == "smspool"


async def test_webhook_refuses_what_is_not_signed(env, two):
    s = two
    ev = {"event": "webhook.test", "event_id": "evt_test00000001", "message": "hello"}
    assert (await s.hook(ev)).status_code == 503  # no signing secret saved yet
    bad = await s.save_secret("not-a-secret")
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "webhook_secret"
    r = await s.save_secret()
    assert r.status_code == 200 and SECRET not in r.text
    view = r.json()
    assert view["url"].endswith(HOOK) and view["secret"]["configured"] is True
    assert view["last_test_at"] is None and view["events_24h"] == 0
    now = int(time.time())
    assert (await s.hook(ev, secret="whsec_" + "0" * 40)).status_code == 401
    assert (await s.hook(ev, t=now - 400)).status_code == 401
    assert (await s.hook(ev, tamper=True)).status_code == 401
    assert (await env.client(csrf=False).post(HOOK, content=b"{}")).status_code == 401
    assert (await s.hook({"event": "order.code"})).status_code == 400
    assert (await s.hook({"event": "x" * 20000, "event_id": "evt_big000001"})).status_code == 413
    assert await env.scalar("SELECT count(*) FROM supplier_events") == 0
    # the test button, and an event that is not about one of our numbers
    assert (await s.hook(ev)).status_code == 200
    other = {"event": "balance.low", "event_id": "evt_low000000001", "balance": "1.00"}
    assert (await s.hook(other)).status_code == 200
    assert (await s.hook(code_event("NOTOURS1"))).status_code == 200
    await settled()
    assert s.pool.count("/sms/check") == 0
    view = (await s.admin.get(f"/api/v1/admin/suppliers/{s.pool_id}/webhook")).json()
    assert view["last_test_at"] and view["last_event_at"] and view["events_24h"] == 3
    # removed again; other suppliers and other tenants have no such page
    assert (await s.save_secret(None)).json()["secret"]["configured"] is False
    assert (await s.hook(ev)).status_code == 503
    r = await s.admin.get(f"/api/v1/admin/suppliers/{s.hero_id}/webhook")
    assert r.status_code == 404
    foreign, _ = await env.login("admin", tenant_id=env.other_tenant_id)
    r = await foreign.put(f"/api/v1/admin/suppliers/{s.pool_id}/webhook", json={"secret": SECRET})
    assert r.status_code in (401, 403, 404)


async def test_poll_rests_while_messages_arrive(env, two, monkeypatch):
    from app.procurement import sms

    monkeypatch.setattr(sms, "PUSH_RETRY_S", (0,))
    s = two
    await s.save_secret()
    buyer, order = await s.paid()
    await s.number(buyer, order)
    ext = next(iter(s.pool.orders))
    for _ in range(3):  # no message yet: every pass reads the list
        assert await sms.poll_once(s.ctx) == 1
    assert s.pool.count("/request/active") == 3
    ev = {**code_event(ext), "event": "order.status", "status": "pending"}
    await s.hook(ev)  # a message without a code: the number still waits
    await settled()
    for _ in range(3):
        assert await sms.poll_once(s.ctx) == 1
    assert s.pool.count("/request/active") == 3
    # the safety net: 15 s later the list is read, finds the code, and reading turns fast again
    s.ctx.sms_polled_at[s.pool_id] -= 16
    s.pool.give_code(ext)
    assert await sms.poll_once(s.ctx) == 0
    assert s.pool_id not in s.ctx.sms_push_at
    assert await env.scalar("SELECT state FROM sms_sessions") == "delivered"


async def test_expired_number_is_closed_by_its_message(env, two):
    s = two
    await s.save_secret()
    buyer, order = await s.paid()
    await s.number(buyer, order)
    ext = next(iter(s.pool.orders))
    s.pool.orders[ext]["status"] = 6
    await s.hook({**code_event(ext), "event": "order.status", "status": "refunded"})
    await settled()
    assert await env.scalar("SELECT state FROM sms_attempts") == "no_code"


# --------------------------------------------------------------------------- backup
@pytest.mark.parametrize("why", ["OUT_OF_STOCK", "BALANCE_ERROR", "INVALID_KEY", "dead", "hang"])
async def test_backup_gives_the_number(env, two, why):
    s = two
    buyer, order = await s.paid()
    s.pool.dead, s.pool.hang = why == "dead", 9 if why == "hang" else 0
    s.pool.fail = why if why.isupper() else None
    r = await s.number(buyer, order)
    assert r.status_code == 200, r.text
    row = "SELECT concat(supplier_id, ' ', country, ' ', seq) FROM sms_attempts"
    seq = 2 if why == "hang" else 1  # a purchase that may have happened counts as one
    assert await env.scalar(row) == f"{s.hero_id} 182 {seq}"  # same country, other supplier
    cool = await env.s.redis.get(f"rl:proc:sms:cool:{s.product.id}:{s.pool_id}:182")
    down = await env.s.redis.get(f"rl:proc:sms:down:{s.pool_id}")
    assert (bool(cool), bool(down)) == ((True, False) if why == "OUT_OF_STOCK" else (False, True))
    detail = await env.scalar(
        "SELECT detail->>'supplier' FROM audit_log WHERE action = 'sms.buy_refused' LIMIT 1"
    )
    assert detail == "smspool"


async def test_stock_counts_both_and_names_the_backup(env, two):
    s = two
    assert await s.refresh() == (True, None)
    s.pool.balance = Decimal("0")  # not topped up yet
    assert await s.refresh() == (True, "on_backup")
    view = (await s.admin.get(f"/api/v1/admin/sms/products/{s.product.id}")).json()
    assert view["status"]["ok"] and view["status"]["reason"] == "on_backup"
    assert {x["code"] for x in view["suppliers"]} == {"smspool", "herosms"}
    assert view["backup_supplier_id"] == str(s.hero_id)
    # the main supplier switched off: the shop still sells through the backup
    async with env.owner_session() as db:
        await db.execute(text("UPDATE suppliers SET enabled = false WHERE code = 'smspool'"))
        await db.commit()
    assert await s.refresh() == (True, "on_backup")
    detail = (await env.client().get(f"/api/v1/products/{s.product.id}")).json()
    assert detail["stock"] > 0
    buyer, order = await s.paid()
    assert (await s.number(buyer, order)).status_code == 200
    assert not s.pool.orders and len(s.fake.open) == 1
    # both gone: sold out, with the main supplier's reason
    s.fake.balance = Decimal("0")
    assert await s.refresh() == (False, "supplier_off")


async def test_silent_supplier_does_not_block_the_next_number(env, two):
    """A number whose supplier stopped answering stays open (it may hold the code); the buyer gets
    another one from the backup, and whichever code comes first is delivered once."""
    from app.procurement import sms

    s = two
    buyer, order = await s.paid()
    await s.number(buyer, order)
    ext = next(iter(s.pool.orders))
    s.pool.dead = True
    await s.age_numbers(130)
    r = await s.number(buyer, order)
    assert r.status_code == 200, r.text
    assert r.json()["attempts_used"] == 2 and len(s.fake.open) == 1
    states = "SELECT array_agg(state ORDER BY seq) FROM sms_attempts"
    assert await env.scalar(states) == ["waiting", "waiting"]
    # back again, with the code of the FIRST number
    s.pool.dead = False
    s.pool.give_code(ext)
    assert await sms.poll_once(s.ctx) in (0, 1)
    assert await env.drain() >= 1
    assert await _status(buyer, order) == "delivered"
    # the second number is given back, the session stays delivered
    await sms.poll_once(s.ctx)
    assert await env.scalar(states) == ["code", "cancelled"] or await env.scalar(states) == [
        "code",
        "no_code",
    ]
    assert not s.fake.open
    assert await env.scalar("SELECT state FROM sms_sessions") == "delivered"
    assert await env.scalar("SELECT count(*) FROM outbox WHERE topic = 'procure.failed'") == 0
    assert await env.scalar("SELECT count(*) FROM card_stock WHERE status <> 'void'") == 1


async def test_two_numbers_without_a_code_then_the_backup(env, two):
    s = two
    buyer, order = await s.paid()
    seen = []
    for _ in range(4):
        assert (await s.number(buyer, order)).status_code == 200
        await s.age_numbers(130)
        seen.append(len(s.pool.booked))
    # two tries at SMSPool in Japan, then two at HeroSMS in Japan (tries_per_route)
    assert seen == [1, 2, 2, 2]
    sql = "SELECT array_agg(country ORDER BY seq) FROM sms_attempts"
    assert await env.scalar(sql) == [182] * 4


async def test_an_order_from_before_the_switch_uses_todays_suppliers(env, two):
    s = two
    buyer, order = await s.paid()
    async with env.owner_session() as db:  # paid while HeroSMS was the only supplier
        await db.execute(text("UPDATE sms_sessions SET supplier_id = :h"), {"h": s.hero_id})
        await db.commit()
    assert (await s.number(buyer, order)).status_code == 200
    assert len(s.pool.orders) == 1 and not s.fake.open


async def test_backup_must_be_another_sms_supplier(env, two):
    s = two
    r = await s.put(backup=s.pool_id)
    assert r.status_code == 422 and r.json()["error"]["code"] == "sms_bad_supplier"
    assert (await s.put(backup=uuid.uuid4())).status_code == 422
    s.sid, s.backup = s.hero_id, None  # one supplier alone still works
    assert (await s.put()).json()["backup_supplier_id"] is None


async def test_low_sms_wallet_alert(env, two, monkeypatch):
    from datetime import datetime, timezone

    from app.core import notify_tg
    from app.modules.payments.reconcile import alert_wallet_low

    sent = []
    monkeypatch.setattr(notify_tg, "notify_bg", lambda *a, **k: sent.append(k["once"][0]))
    now = datetime.now(timezone.utc)

    async def alerts(pool: str, hero: str) -> int:
        async with env.owner_session() as db:
            for code, bal in (("smspool", pool), ("herosms", hero)):
                await db.execute(
                    text(
                        "UPDATE suppliers SET env = 'production', last_balance = :b, "
                        "last_balance_at = now() WHERE code = :c"
                    ),
                    {"b": Decimal(bal), "c": code},
                )
            await db.commit()
            return await alert_wallet_low(env.res, db, env.tenant_id, now)

    assert await alerts("0", "11.04") == 0  # never topped up / enough
    assert await alerts("2.90", "3") == 1
    assert len(sent) == 1 and str(two.pool_id) in sent[0]
