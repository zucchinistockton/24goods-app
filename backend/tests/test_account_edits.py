"""The buyer's own changes to a delivered account (ADR-089)."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from tests.helpers import delivered_order
from tests.test_lookup import lookup

CODES = [
    "me@old.example----first-pw----JBSWY3DPEHPK3PXP",
    "b@old.example----pw-b----GEZDGNBVGY3TQOJQ",
]
NEW = {
    "fields": {"0": "me@new.example", "1": " my own pässword "},
    "totp": "",
    "note": "line 1\nline 2",
}

JSON = {"content-type": "application/json"}


async def owned(env, qty: int = 1):
    p = await env.product(mode="auto_card")
    await env.import_codes(p, CODES)
    c, u = await env.login("buyer")
    order = await delivered_order(env, c, p, qty)
    return c, u, order


async def cards(c, order) -> list[dict]:
    r = await c.post(f"/api/v1/orders/{order['id']}/reveal")
    assert r.status_code == 200, r.text
    return r.json()["cards"]


def url(order, card) -> str:
    return f"/api/v1/orders/{order['id']}/cards/{card['id']}/edit"


async def test_buyer_saves_changes_and_sees_them_next_to_the_original(env, caplog):
    c, _, order = await owned(env, 2)
    one, two = await cards(c, order)
    assert "edit" not in one and "edited" not in one
    with caplog.at_level("DEBUG"):
        r = await c.put(url(order, one), json=NEW)
    assert r.status_code == 200 and r.json()["updated_at"], r.text
    assert "my own" not in caplog.text and "new.example" not in caplog.text

    a, b = await cards(c, order)
    assert a["code"] == one["code"], "the delivered account stays as it was"
    assert a["edit"]["fields"] == {"0": "me@new.example", "1": "my own pässword"}
    assert a["edit"]["note"] == "line 1\nline 2" and a["edit"]["at"] == r.json()["updated_at"]
    assert b == two, "only that account"

    # saving again replaces everything; empty removes the row
    r = await c.put(url(order, one), json={"totp": "GEZD GNBV GY3T QOJQ"})
    assert r.status_code == 200
    edit = (await cards(c, order))[0]["edit"]
    assert edit["fields"] == {} and edit["totp"] == "GEZD GNBV GY3T QOJQ" and edit["note"] == ""
    r = await c.put(url(order, one), json={"note": "  "})
    assert r.status_code == 200 and r.json() == {"updated_at": None}
    assert await cards(c, order) == [one, two]
    assert await env.scalar("SELECT count(*) FROM delivery_edits") == 0

    # on record: that something changed and where, never what
    rows = await env.scalar(
        "SELECT json_agg(detail ORDER BY id)::text FROM audit_log "
        "WHERE action IN ('order.account_edit_saved', 'order.account_edit_removed')"
    )
    first, _, last = json.loads(rows)
    assert first == {"card": one["id"], "fields": [0, 1], "totp": False, "note": True}
    assert last["fields"] == [] and "pässword" not in rows


async def test_the_api_can_write_but_never_read_it(env):
    c, _, order = await owned(env)
    (card,) = await cards(c, order)
    assert (await c.put(url(order, card), json=NEW)).status_code == 200
    blob = bytes(await env.scalar("SELECT blob FROM delivery_edits"))
    assert b"new.example" not in blob and b"my own" not in blob
    async with env.api_session(env.tenant_id) as db:
        assert await db.scalar(text("SELECT count(order_id) FROM delivery_edits")) == 1
        with pytest.raises(ProgrammingError, match="permission denied"):
            await db.execute(text("SELECT blob FROM delivery_edits"))
    async with env.api_session(env.other_tenant_id) as db:
        assert await db.scalar(text("SELECT count(order_id) FROM delivery_edits")) == 0

    # put in the card's place, or under another order, it does not open
    async with env.owner_session() as db:
        await db.execute(text("UPDATE card_stock SET blob = (SELECT blob FROM delivery_edits)"))
        await db.commit()
    assert (await c.post(f"/api/v1/orders/{order['id']}/reveal")).status_code == 503


async def test_a_damaged_change_never_hides_the_original(env):
    c, _, order = await owned(env)
    (card,) = await cards(c, order)
    await c.put(url(order, card), json=NEW)
    async with env.owner_session() as db:
        await db.execute(
            text("UPDATE delivery_edits SET blob = (SELECT blob FROM card_stock LIMIT 1)")
        )
        await db.commit()
    (again,) = await cards(c, order)
    assert again == {"id": card["id"], "code": card["code"], "edited": True}


async def test_nobody_else_reads_or_writes_it(env):
    c, _, order = await owned(env)
    (card,) = await cards(c, order)
    assert (await c.put(url(order, card), json=NEW)).status_code == 200
    other, _ = await env.login("buyer")
    staff, _ = await env.login("admin")
    for who in (other, staff):
        assert (await who.put(url(order, card), json={"note": "x"})).status_code == 404
        assert (await who.post(f"/api/v1/orders/{order['id']}/reveal")).status_code == 404
    assert (await env.client().put(url(order, card), json={"note": "x"})).status_code == 401
    # an access code may have been passed on: it tells that something changed, not what
    r = await lookup(env.client(), order["order_no"], order["access_code"], "/reveal")
    assert r.json()["cards"] == [{"id": card["id"], "code": card["code"], "edited": True}]
    # a card of somebody else's order under my own order
    d, _, mine = await _second(env)
    r = await d.put(f"/api/v1/orders/{mine['id']}/cards/{card['id']}/edit", json={"note": "x"})
    assert r.status_code == 404
    (still,) = await cards(c, order)
    assert still["edit"]["note"] == NEW["note"]


async def _second(env):
    p = await env.product(mode="auto_card")
    await env.import_codes(p, ["c@old.example----pw-c----x"])
    c, u = await env.login("buyer")
    return c, u, await delivered_order(env, c, p)


async def test_refuses_what_is_no_account_text(env):
    c, _, order = await owned(env)
    (card,) = await cards(c, order)
    for bad in (
        {"fields": {"20": "x"}},
        {"fields": {"-1": "x"}},
        {"fields": {"a": "x"}},
        {"fields": {"1": ""}},
        {"fields": {"1": "two\nlines"}},
        {"fields": {"1": "secret-" + "x" * 500}},
        {"totp": "a\x00b"},
        {"note": "x" * 1001},
        {"password": "x"},
    ):
        r = await c.put(url(order, card), json=bad)
        assert r.status_code == 422, bad
        assert "secret-" not in r.text
    r = await c.put(url(order, card), content=b'{"note": "\\ud800"}', headers=JSON)
    assert r.status_code == 422, "half a character cannot be stored"
    assert await env.scalar("SELECT count(*) FROM delivery_edits") == 0
    # the largest form there is still fits
    most = {"fields": {str(i): "\U0001f511" * 500 for i in range(20)}, "totp": "\U0001f511" * 500}
    r = await c.put(url(order, card), json=most | {"note": "\U0001f511" * 1000})
    assert r.status_code == 200, r.text

    p = await env.product(mode="manual")
    staff, _ = await env.login("agent")
    by_hand = await delivered_order(env, c, p, staff=staff)
    assert (await c.put(url(by_hand, card), json={"note": "x"})).status_code == 409


async def test_deleting_the_account_removes_the_changes(env):
    c, u, order = await owned(env)
    (card,) = await cards(c, order)
    await c.put(url(order, card), json=NEW)
    from app.modules.me.service import anonymize

    async with env.api_session(env.tenant_id) as db:
        from app.models import User

        await anonymize(db, await db.get(User, u.id))
        await db.commit()
    assert await env.scalar("SELECT count(*) FROM delivery_edits") == 0
    assert await env.scalar("SELECT count(*) FROM card_stock WHERE order_id IS NOT NULL") == 1
