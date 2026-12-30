"""R1 (owner 2026-12-17): repeated refused sign-ins lock that source out for a while.

The alert of issue #172 told the staff an attack was happening but nothing stopped it. The lockout
is an ordinary expiring row in the tenant's blocked-IP list, so it lifts itself, staff see it next
to the manual ones and can remove it early.

What must stay true: only one hammering source is ever locked out (never the shop-wide signal),
never a staff-allowlisted address, never another tenant, and a human's block is never touched.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.core import ipblock, notify_tg
from app.modules.auth import attack_alert
from tests.test_auth import _fail
from tests.test_epay_gateway_alerts import tg  # noqa: F401  (fixture)
from tests.test_staff_access_v52 import _from
from tests.test_telegram_v52 import _enable
from tests.test_v5_core import put_site

API = "/api/v1"
ATTACKER = "198.51.100.23"


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    """The middleware caches the config for a few seconds; the tests want it read every time."""
    monkeypatch.setattr(ipblock, "CFG_TTL_S", 0.0)


async def _configure(env, admin, **over) -> None:
    body = {"login_lockout_enabled": True, "login_lockout_threshold": 5, **over}
    await put_site(env, admin, {"security": body})


async def _trip(env, ip: str = ATTACKER, times: int = 5) -> list[tuple[str, ...]]:
    """``times`` refused sign-ins from one source, straight at the counter."""
    return [await attack_alert.on_denied(env.res, env.tenant_id, ip) for _ in range(times)]


async def _blocks(env, tenant_id=None) -> list:
    tid = tenant_id or env.tenant_id
    async with env.owner_session(tid) as db:
        rows = await db.execute(
            text("SELECT cidr, note, expires_at, created_by FROM blocked_ips WHERE tenant_id = :t"),
            {"t": tid},
        )
        return list(rows.all())


async def _clear_window(env) -> None:
    """Forget the 10-minute refusal counters, keeping the repeat counter that drives doubling."""
    async for key in env.res.redis.scan_iter("atk:ip:*"):
        await env.res.redis.delete(key)


async def test_a_hammering_source_is_blocked_and_the_block_expires(env, tg, monkeypatch):  # noqa: F811
    admin, _ = await env.login("admin")
    await _enable(env, admin)
    monkeypatch.setattr(attack_alert, "TENANT_ALERT", 10_000)
    await _configure(env, admin, login_lockout_minutes=60)

    assert (await _from(env, ATTACKER).get(f"{API}/products")).status_code == 200
    raised = await _trip(env)
    assert raised == [(), (), (), (), ("ip",)]  # blocked on the refusal that crosses the threshold

    rows = await _blocks(env)
    assert len(rows) == 1
    assert rows[0].cidr == f"{ATTACKER}/32"
    assert rows[0].note == attack_alert.AUTO_NOTE
    assert rows[0].created_by is None  # nobody made it: that is what marks it automatic
    left = rows[0].expires_at - datetime.now(timezone.utc)
    assert timedelta(minutes=58) < left <= timedelta(minutes=60)

    # it is in force now, and only for that source
    assert (await _from(env, ATTACKER).get(f"{API}/products")).status_code == 403
    assert (await _from(env, "198.51.100.24").get(f"{API}/products")).status_code == 200

    # the staff were told, with the lockout on the message
    await notify_tg.drain()
    assert len(tg.calls) == 1, tg.texts
    assert ATTACKER in tg.texts[0] and "blocked for 60 min" in tg.texts[0]

    # and it lifts itself when the expiry passes - no job has to run
    async with env.owner_session() as db:
        await db.execute(text("UPDATE blocked_ips SET expires_at = now() - interval '1 second'"))
        await db.commit()
    await env.res.redis.delete(ipblock.cfg_key(env.tenant_id))
    assert (await _from(env, ATTACKER).get(f"{API}/products")).status_code == 200


async def test_a_repeat_doubles_the_block_up_to_the_ceiling(env, tg, monkeypatch):  # noqa: F811
    admin, _ = await env.login("admin")
    await _enable(env, admin)
    monkeypatch.setattr(attack_alert, "TENANT_ALERT", 10_000)
    await _configure(env, admin, login_lockout_minutes=60, login_lockout_max_minutes=90)

    async def _minutes() -> float:
        rows = await _blocks(env)
        assert len(rows) == 1  # the earlier row is replaced, never piled up
        return (rows[0].expires_at - datetime.now(timezone.utc)).total_seconds() / 60

    await _trip(env)
    assert 58 < await _minutes() <= 60
    await _clear_window(env)
    await _trip(env)
    assert 88 < await _minutes() <= 90  # 120 asked for, capped at the ceiling
    await _clear_window(env)
    await _trip(env)
    assert 88 < await _minutes() <= 90  # stays at the ceiling


async def test_the_staff_allowlist_is_never_locked_out(env, monkeypatch):
    admin, _ = await env.login("admin")
    monkeypatch.setattr(attack_alert, "TENANT_ALERT", 10_000)
    await _configure(env, admin, staff_ip_allowlist=[f"{ATTACKER}/32"])
    await _trip(env)
    assert await _blocks(env) == []  # the allowlist wins at enforcement anyway: never hide it
    assert (await _from(env, ATTACKER).get(f"{API}/products")).status_code == 200


async def test_a_spread_out_attack_blocks_nothing(env, monkeypatch):
    """Many sources with a few tries each: there is no one source to lock out."""
    admin, _ = await env.login("admin")
    monkeypatch.setattr(attack_alert, "IP_ALERT", 10_000)
    monkeypatch.setattr(attack_alert, "TENANT_ALERT", 4)
    await _configure(env, admin)
    raised = [
        await attack_alert.on_denied(env.res, env.tenant_id, f"203.0.113.{i}") for i in range(8)
    ]
    assert ("shop",) in raised
    assert await _blocks(env) == []


async def test_a_block_a_human_made_is_left_alone(env, monkeypatch):
    admin, a = await env.login("admin")
    monkeypatch.setattr(attack_alert, "TENANT_ALERT", 10_000)
    await _configure(env, admin)
    r = await admin.post(
        f"{API}/admin/blocked-ips", json={"cidr": ATTACKER, "note": "manual, keep forever"}
    )
    assert r.status_code == 201 and r.json()["auto"] is False
    await _trip(env)
    rows = await _blocks(env)
    assert len(rows) == 1
    assert rows[0].note == "manual, keep forever"  # not replaced
    assert rows[0].expires_at is None  # and not given an expiry it never had
    assert rows[0].created_by == a.id


async def test_staff_see_the_lockout_and_can_lift_it_early(env, monkeypatch):
    admin, _ = await env.login("admin")
    monkeypatch.setattr(attack_alert, "TENANT_ALERT", 10_000)
    await _configure(env, admin)
    await _trip(env)
    items = (await admin.get(f"{API}/admin/blocked-ips")).json()["items"]
    assert len(items) == 1
    row = items[0]
    assert row["auto"] is True and row["expires_at"] and row["created_by"] is None
    assert (await admin.delete(f"{API}/admin/blocked-ips/{row['id']}")).status_code == 204
    assert (await _from(env, ATTACKER).get(f"{API}/products")).status_code == 200
    # the audit trail names the server as the actor and says why
    async with env.owner_session() as db:
        rows = await db.execute(
            text("SELECT actor_id, actor_role, after, detail FROM audit_log WHERE action = :a"),
            {"a": "blocked_ip.auto_add"},
        )
        audit = list(rows.all())
    assert len(audit) == 1
    assert audit[0].actor_id is None and audit[0].actor_role == "system"
    assert audit[0].detail["refusals"] == 5 and audit[0].detail["minutes"] > 0


async def test_the_lockout_stays_inside_one_tenant(env, monkeypatch):
    admin, _ = await env.login("admin")
    monkeypatch.setattr(attack_alert, "TENANT_ALERT", 10_000)
    await _configure(env, admin)
    await _trip(env)
    assert len(await _blocks(env)) == 1
    # the other shop neither stores nor enforces it
    assert await _blocks(env, env.other_tenant_id) == []
    other = await ipblock.raw_cfg(env.res, env.other_tenant_id)
    assert other["blocks"] == []


async def test_turning_it_off_leaves_only_the_alert(env, monkeypatch):
    admin, _ = await env.login("admin")
    monkeypatch.setattr(attack_alert, "IP_ALERT", 5)
    monkeypatch.setattr(attack_alert, "TENANT_ALERT", 10_000)
    await put_site(env, admin, {"security": {"login_lockout_enabled": False}})
    assert await _trip(env) == [(), (), (), (), ("ip",)]
    assert await _blocks(env) == []


async def test_the_sign_in_route_locks_the_source_out(env, monkeypatch):
    """End to end: real refused sign-ins, then that address cannot reach the API at all.

    The exact number of requests is deliberately not asserted. Every refusal counts, and from the
    fourth failure on the API answers ``428 pow_required`` first -- itself a refusal -- so one call
    to ``_fail`` (which solves the challenge and retries) counts twice.
    """
    admin, _ = await env.login("admin")
    monkeypatch.setattr(attack_alert, "TENANT_ALERT", 10_000)
    await _configure(env, admin, login_lockout_minutes=15)
    await env.user("buyer", email="victim-r1@example.com")
    codes: list[int] = []
    for _ in range(8):
        codes.append(await _fail(env, "victim-r1@example.com", ATTACKER))
        if await _blocks(env):
            break
    # 401 wrong password, 429 limiter, 403 once the lockout is in force: all of them are refusals
    assert codes[0] in (401, 429), codes
    rows = await _blocks(env)
    assert len(rows) == 1 and rows[0].note == attack_alert.AUTO_NOTE, codes
    assert (await _from(env, ATTACKER).get(f"{API}/products")).status_code == 403


async def test_a_database_failure_never_changes_the_sign_in_answer(env, monkeypatch):
    admin, _ = await env.login("admin")
    monkeypatch.setattr(attack_alert, "TENANT_ALERT", 10_000)
    await _configure(env, admin)

    def boom(*a, **k):
        raise RuntimeError("database gone")

    monkeypatch.setattr(attack_alert, "tenant_session", boom)
    assert await _trip(env) == [(), (), (), (), ()]  # no alert, no crash, no block
    assert await _blocks(env) == []
