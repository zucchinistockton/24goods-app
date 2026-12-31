"""The account check starts at the paste and its answer serves the order (issues #191, #210)."""

from __future__ import annotations

# ruff: noqa: F811  (fixtures are imported from other tests)
import asyncio
import json

import pytest

from app.core import notify_tg
from app.modules.orders import precheck
from app.procurement import preflight as proc_preflight
from app.suppliers.gpt_session import session_facts
from tests.test_direct_preflight import _attempt, _orders, _refusals
from tests.test_epay_gateway_alerts import tg  # noqa: F401
from tests.test_procurement_direct import GPT, _vendor, dup, gpt_session, new_marker  # noqa: F401
from tests.test_procurement_vcc import _zovo
from tests.test_telegram_v52 import _enable

URL = "/api/v1/orders/direct-precheck"


@pytest.fixture(autouse=True)
def quick_recheck(monkeypatch):
    monkeypatch.setattr(proc_preflight, "RECHECK_AFTER_S", 0.0)


async def _check(buyer, dup, session: str):
    return await buyer.post(URL, json={"product_id": str(dup.product.id), "session": session})


def _slow(env, monkeypatch, delay: float) -> list[float]:
    """Procurement answers after ``delay`` seconds."""
    calls: list[float] = []
    real = env.res.procurement.post

    async def post(url, **kw):
        if url == "/internal/direct-preflight":
            calls.append(delay)
            await asyncio.sleep(delay)
        return await real(url, **kw)

    monkeypatch.setattr(env.res.procurement, "post", post)
    return calls


async def test_the_order_uses_the_check_that_ran_at_the_paste(env, dup):
    vendor = _vendor()
    await _zovo(dup, vendor, GPT)
    buyer, _ = await env.login("buyer")
    session = gpt_session(new_marker())
    r = await _check(buyer, dup, session)
    assert r.status_code == 200 and r.json() == {"status": "passed"}
    assert await _orders(env) == 0 and vendor.direct_executions == 0  # creates nothing
    r = await _attempt(buyer, dup, session)
    assert r.status_code == 200, r.text
    assert vendor.preflights == 1  # one vendor read for both


async def test_an_order_placed_during_the_check_joins_it(env, dup, monkeypatch):
    vendor = _vendor()
    await _zovo(dup, vendor, GPT)
    buyer, _ = await env.login("buyer")
    calls = _slow(env, monkeypatch, 0.5)
    session = gpt_session(new_marker())
    check = asyncio.create_task(_check(buyer, dup, session))
    async with asyncio.timeout(5):
        while not calls:  # the check is under way: only then does the buyer order
            await asyncio.sleep(0.01)
    ordered = await _attempt(buyer, dup, session)
    checked = await check
    assert checked.status_code == 200 and ordered.status_code == 200, ordered.text
    assert len(calls) == 1 and vendor.preflights == 1


async def test_a_used_answer_is_not_used_for_a_second_order(env, dup):
    """The account may hold the plan by then: the second order must be checked again."""
    vendor = _vendor()
    await _zovo(dup, vendor, GPT)
    buyer, _ = await env.login("buyer")
    session = gpt_session(new_marker())
    assert (await _attempt(buyer, dup, session)).status_code == 200
    vendor.direct_current_plan = "plus"
    r = await buyer.post(
        "/api/v1/orders",
        json={
            "product_id": str(dup.product.id),
            "qty": 1,
            "session": session,
            "share_session": True,  # not the identical order that would be reused
        },
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "preflight_plan_active"
    assert vendor.preflights == 2


async def test_an_answer_belongs_to_one_buyer_and_one_session(env, dup):
    vendor = _vendor()
    await _zovo(dup, vendor, GPT)
    first, _ = await env.login("buyer")
    second, _ = await env.login("buyer")
    session = gpt_session(new_marker())
    assert (await _check(first, dup, session)).status_code == 200
    vendor.direct_current_plan = "plus"
    # another buyer with the same text, and the same buyer with another text: both are asked anew
    assert (await _check(second, dup, session)).json()["error"]["code"] == "preflight_plan_active"
    r = await _check(first, dup, gpt_session(new_marker()))
    assert r.json()["error"]["code"] == "preflight_plan_active"
    assert vendor.preflights == 3


async def test_a_slow_vendor_does_not_hold_the_checkout_and_the_retry_finds_the_answer(
    env, dup, monkeypatch
):
    vendor = _vendor()
    await _zovo(dup, vendor, GPT)
    buyer, _ = await env.login("buyer")
    calls = _slow(env, monkeypatch, 1.6)
    monkeypatch.setattr(precheck, "WAIT_S", 0.2)
    session = gpt_session(new_marker())
    r = await _attempt(buyer, dup, session)
    assert r.status_code == 503 and r.json()["error"]["code"] == "preflight_unavailable"
    assert await _orders(env) == 0  # still fail closed
    await precheck.drain()
    r = await _attempt(buyer, dup, session)
    assert r.status_code == 200, r.text
    assert len(calls) == 1


async def test_a_check_that_could_not_run_is_asked_again(env, dup):
    vendor = _vendor()
    vendor.force("/gpt-direct/preflight", "503")
    await _zovo(dup, vendor, GPT)
    buyer, _ = await env.login("buyer")
    session = gpt_session(new_marker())
    r = await _check(buyer, dup, session)
    assert r.status_code == 503 and r.json()["error"]["code"] == "preflight_unavailable"
    r = await _attempt(buyer, dup, session)
    assert r.status_code == 200, r.text


async def test_redis_holds_the_answer_but_never_the_session(env, dup):
    vendor = _vendor()
    await _zovo(dup, vendor, GPT)
    buyer, _ = await env.login("buyer")
    marker = new_marker()
    assert (await _check(buyer, dup, gpt_session(marker))).status_code == 200
    keys = [k async for k in env.res.redis.scan_iter(match="*")]
    kept = [
        k for k in keys if (k.decode() if isinstance(k, bytes) else k).startswith(precheck.PREFIX)
    ]
    assert len(kept) == 1 and 0 < await env.res.redis.ttl(kept[0]) <= precheck.KEEP_S
    raw = await env.res.redis.get(kept[0])
    text = raw.decode() if isinstance(raw, bytes) else raw
    assert json.loads(text)["status"] == "passed"
    assert marker not in text and all(marker not in str(k) for k in keys)


async def test_a_dead_redis_falls_back_to_a_direct_check():
    class Dead:
        def __getattr__(self, _name):
            async def fail(*_a, **_k):
                raise ConnectionError

            return fail

    async def ask():
        return {"status": "passed"}

    async def nothing():
        return None

    assert await precheck.answer(Dead(), "k", ask, nothing) == ({"status": "passed"}, "asked")


async def test_other_products_and_signed_out_visitors_are_refused(env, dup):
    buyer, _ = await env.login("buyer")
    plain = await env.product(mode="manual")
    r = await buyer.post(URL, json={"product_id": str(plain.id), "session": "x" * 40})
    assert r.status_code == 422 and r.json()["error"]["code"] == "precheck_not_needed"
    r = await env.client().post(URL, json={"product_id": str(plain.id), "session": "x" * 40})
    assert r.status_code in (401, 403)


async def test_one_address_cannot_use_up_the_vendor_budget(env, dup, monkeypatch):
    from app.modules.orders import router

    monkeypatch.setattr(router, "PRECHECKS_PER_IP", (2, 600))
    vendor = _vendor()
    await _zovo(dup, vendor, GPT)
    codes = []
    for _ in range(3):  # a new account each time
        buyer, _u = await env.login("buyer")
        codes.append((await _check(buyer, dup, gpt_session(new_marker()))).status_code)
    assert codes == [200, 200, 429] and vendor.preflights == 2


# ---- issue #210: a refused session explains itself


async def test_a_refused_session_is_repeated_once_and_recorded(env, dup):
    vendor = _vendor()
    await _zovo(dup, vendor, GPT)
    buyer, _ = await env.login("buyer")
    session = gpt_session(new_marker() + "invalid")  # the simulator refuses this text
    r = await _check(buyer, dup, session)
    assert r.json()["error"]["code"] == "preflight_session_invalid"
    assert "same_session" not in r.json()["error"]
    row = json.loads((await _refusals(env))[0])
    assert row["vendor_code"] == "GPT_SESSION_INVALID" and row["same_session"] is False
    assert row["check"] == "asked" and isinstance(row["waited_ms"], int)
    reads = vendor.preflights
    # the same text again: answered at once, and the buyer is told it is the same text
    r = await _attempt(buyer, dup, session)
    assert r.json()["error"]["same_session"] == "1" and vendor.preflights == reads
    assert await _orders(env) == 0


async def test_a_momentary_refusal_passes(env, dup, monkeypatch):
    vendor = _vendor()
    await _zovo(dup, vendor, GPT)
    buyer, _ = await env.login("buyer")
    real, asked = proc_preflight._ask_vendor, []

    async def flaky(*args):
        asked.append(1)
        if len(asked) == 1:
            return proc_preflight.Outcome(
                "blocked", "session_invalid", detail="GPT_SESSION_INVALID"
            )
        return await real(*args)

    monkeypatch.setattr(proc_preflight, "_ask_vendor", flaky)
    r = await _attempt(buyer, dup, gpt_session(new_marker()))
    assert r.status_code == 200, r.text
    assert len(asked) == 2


async def test_staff_hear_once_about_a_buyer_who_is_stuck(env, dup, tg):
    admin, _ = await env.login("admin")
    await _enable(env, admin)
    vendor = _vendor()
    vendor.direct_current_plan = "plus"
    await _zovo(dup, vendor, GPT)
    buyer, user = await env.login("buyer")
    for n in range(5):
        await _check(buyer, dup, gpt_session(new_marker()))
        await notify_tg.drain()
        assert len(tg.calls) == (1 if n >= 2 else 0)  # from the third refusal, once
    assert "3 refused account checks" in tg.texts[0] and "plan_active" in tg.texts[0]
    assert user.email not in tg.texts[0]


def test_session_facts_hold_no_secret():
    marker = new_marker()
    facts = session_facts(gpt_session(marker))
    assert set(facts) <= {"token_age_min", "token_expired", "session_plan", "unpaid_renewal"}
    assert "token_expired" in facts and facts["session_plan"]
    assert marker not in json.dumps(facts)
    assert session_facts("not json") == {} and session_facts("{}") == {}
