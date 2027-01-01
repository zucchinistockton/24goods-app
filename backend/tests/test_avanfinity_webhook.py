"""ADR-094: Avanfinity's signed events are hints: stored once, then the supplier is asked again."""

from __future__ import annotations

import hashlib
import hmac
import json
import time

import pytest
from sqlalchemy import text

from app.suppliers.avanfinity import webhook as W
from app.suppliers.base import WebhookRejected
from tests.test_telegram_premium import NAME, _settle, tg  # noqa: F401  (tg: fixture)

HOOK, SECRET = "/api/v1/webhooks/avanfinity", "whsec_" + "0a" * 32
ADMIN = "/api/v1/admin/suppliers"


def event(kind: str, n: int = 1, **obj) -> dict:
    return {
        "id": f"evt_{n:08x}_7c1a4b2c_9d3ea4f5_b6c7d8e9",
        "type": kind,
        "apiVersion": "2026-08-01",
        "createdAt": "2027-01-01T10:00:00Z",
        "data": {"object": obj or {"test": True}},
    }


def signed(body: dict, secret: str = SECRET, t: int | None = None) -> tuple[bytes, dict[str, str]]:
    raw, stamp = json.dumps(body).encode(), str(int(time.time()) if t is None else t)
    mac = hmac.new(secret.encode(), stamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
    return raw, {
        "X-Avanfinity-Webhook-Id": "evt_other",
        "X-Avanfinity-Webhook-Timestamp": stamp,
        "X-Avanfinity-Signature": f"v1={mac}",
        "Content-Type": "application/json",
    }


@pytest.fixture
async def hook(env, tg):  # noqa: F811
    admin, _ = await env.login("admin")
    sid = await env.scalar("SELECT id FROM suppliers WHERE adapter = 'avanfinity'")

    async def send(body: dict, **kw):
        raw, headers = signed(body, **kw)
        return await env.client(csrf=False).post(HOOK, content=raw, headers=headers)

    send.admin, send.url = admin, f"{ADMIN}/{sid}/webhook"
    return send


# ------------------------------------------------------------------ pure
def test_signature():
    raw, h = signed(event("webhook.test"), t=1_800_000_000)
    h = {k.lower(): v for k, v in h.items()}
    assert W.verify_signature(raw, h, SECRET, now=1_800_000_299)
    assert not W.verify_signature(raw, h, SECRET, now=1_800_000_301)
    assert not W.verify_signature(raw, h, SECRET, now=1_799_999_699)
    assert not W.verify_signature(raw + b" ", h, SECRET, now=1_800_000_000)
    assert not W.verify_signature(raw, h, "whsec_" + "1" * 64, now=1_800_000_000)
    assert not W.verify_signature(raw, h, "", now=1_800_000_000)
    for bad in ({"x-avanfinity-signature": h["x-avanfinity-signature"][3:]},
                {"x-avanfinity-signature": "v1="}, {"x-avanfinity-signature": "v1=é"},
                {"x-avanfinity-webhook-timestamp": "soon"}):  # fmt: skip
        assert not W.verify_signature(raw, h | bad, SECRET, now=1_800_000_000)


def test_only_ids_and_states_are_kept():
    ev = W.normalise(
        event(
            "openai.direct.progress",
            orderId="gpt_1",
            toStatus="running",
            order={"receiptUrl": "https://pay.test/secret"},
        )
    )
    assert ev.payload == {"order_id": "gpt_1", "status": "running"} and W.wakes(ev)
    ev = W.normalise(
        event("card.transaction.updated", cardId=7, status="SETTLED", merchantName="TG")
    )
    assert ev.payload == {"card_id": "7", "status": "SETTLED"} and W.wakes(ev)
    ev = W.normalise(event("deposit.updated", gatewayRef="g", status="confirmed", amount="10"))
    assert ev.payload == {"status": "confirmed"} and not W.wakes(ev)
    assert not W.wakes(W.normalise(event("openai.direct.failed", orderId="a b")))
    for bad in ([], {}, event("Bad Kind"), event("x" * 60), event("webhook.test") | {"id": "x"},
                event("webhook.test") | {"data": None}):  # fmt: skip
        with pytest.raises(WebhookRejected):
            W.normalise(bad)


# ------------------------------------------------------------------ whole way
async def test_what_is_not_signed_is_refused(env, hook):
    ev = event("webhook.test")
    assert (await hook(ev)).status_code == 503  # no secret saved yet
    for wrong in ("not-a-secret", "whsec_" + "Z" * 64):
        r = await hook.admin.put(hook.url, json={"secret": wrong})
        assert r.status_code == 422 and r.json()["error"]["code"] == "webhook_secret"
    r = await hook.admin.put(hook.url, json={"secret": SECRET})
    assert r.status_code == 200 and SECRET not in r.text
    assert r.json()["url"].endswith(HOOK) and r.json()["secret"]["configured"] is True
    assert (await hook(ev, secret="whsec_" + "1" * 64)).status_code == 401
    assert (await hook(ev, t=int(time.time()) - 400)).status_code == 401
    assert (await env.client(csrf=False).post(HOOK, content=b"{}")).status_code == 401
    assert (await hook(event("card.open.updated") | {"data": 1})).status_code == 400
    assert (await hook(event("card.open.updated", x="x" * 70_000))).status_code == 413
    assert await env.scalar("SELECT count(*) FROM supplier_events") == 0
    assert (await hook(ev)).status_code == 200
    view = (await hook.admin.get(hook.url)).json()
    assert view["last_test_at"] and view["last_event_at"] is None and view["events_24h"] == 1
    assert await env.scalar("SELECT count(*) FROM outbox WHERE topic = 'supplier.event'") == 0


async def test_a_card_event_makes_an_open_order_due_once(env, tg, hook):  # noqa: F811
    from app.procurement.engine import process_outbox_one

    await hook.admin.put(hook.url, json={"secret": SECRET})
    tg.fake.after = "processing"
    _buyer, order = await tg.paid_direct(NAME)
    await _settle(tg)
    (job,) = await tg.jobs(order["id"])
    assert job.state == "accepted_pending" and len(tg.fake.paid) == 1

    async def due() -> bool:
        return await env.scalar("SELECT next_poll_at <= now() FROM procurement_jobs")

    async def later() -> None:
        async with env.owner_session() as db:
            await db.execute(
                text("UPDATE procurement_jobs SET next_poll_at = now() + interval '1 hour', "
                     "lease_until = NULL")
            )  # fmt: skip
            await db.commit()

    async def consume() -> None:
        while await process_outbox_one(tg.ctx):
            pass

    await later()
    assert (await hook(event("openai.direct.updated", 1, orderId="another"))).status_code == 200
    assert (await hook(event("deposit.updated", 2, status="confirmed"))).status_code == 200
    await consume()
    assert not await due()
    ev = event("card.transaction.updated", 3, cardId=7, status="SETTLED")
    assert (await hook(ev)).status_code == 200
    await consume()
    assert await due()
    (job,) = await tg.jobs(order["id"])
    assert job.state == "accepted_pending"  # the event itself decides nothing
    await later()
    assert (await hook(ev)).status_code == 200  # their retry: stored and used once
    await consume()
    assert not await due()
    own = event("openai.direct.completed", 4, orderId=job.upstream_ref)
    assert (await hook(own)).status_code == 200
    await consume()
    assert await due() and len(tg.fake.paid) == 1
