"""Issue #172: staff hear about a sign-in attack on Telegram, once per source / shop per hour.

Production, 2026-12-09 to 12-16: 1,837 rejected sign-ins and 699 limiter refusals against 11
successful ones, and nobody was told.
"""

from __future__ import annotations

from types import SimpleNamespace

from app.core import notify_tg
from app.modules.auth import attack_alert
from tests.test_auth import _fail
from tests.test_epay_gateway_alerts import tg  # noqa: F401  (fixture)
from tests.test_telegram_v52 import _enable


async def test_one_source_alerts_once_at_the_threshold(env, tg, monkeypatch):  # noqa: F811
    admin, _ = await env.login("admin")
    await _enable(env, admin)
    monkeypatch.setattr(attack_alert, "IP_ALERT", 3)
    monkeypatch.setattr(attack_alert, "TENANT_ALERT", 1000)
    raised = [await attack_alert.on_denied(env.res, env.tenant_id, "203.0.113.7") for _ in range(5)]
    await notify_tg.drain()
    assert raised == [(), (), ("ip",), (), ()]
    assert len(tg.calls) == 1, tg.texts
    assert "URGENT" in tg.texts[0] and "203.0.113.7" in tg.texts[0]
    assert "3 refused sign-ins" in tg.texts[0]


async def test_a_spread_out_attack_alerts_for_the_shop(env, tg, monkeypatch):  # noqa: F811
    """A few tries from each of many IPs never trips one source's threshold."""
    admin, _ = await env.login("admin")
    await _enable(env, admin)
    monkeypatch.setattr(attack_alert, "IP_ALERT", 1000)
    monkeypatch.setattr(attack_alert, "TENANT_ALERT", 4)
    raised = [
        await attack_alert.on_denied(env.res, env.tenant_id, f"198.51.100.{i}") for i in range(6)
    ]
    await notify_tg.drain()
    assert raised == [(), (), (), ("shop",), (), ()]
    assert len(tg.calls) == 1, tg.texts
    assert "all sources" in tg.texts[0]


async def test_an_alert_is_sent_at_most_once_an_hour(env, tg, monkeypatch):  # noqa: F811
    admin, _ = await env.login("admin")
    await _enable(env, admin)
    monkeypatch.setattr(attack_alert, "IP_ALERT", 1)
    monkeypatch.setattr(attack_alert, "TENANT_ALERT", 1000)
    for _ in range(2):
        await attack_alert.on_denied(env.res, env.tenant_id, "203.0.113.9")
        await env.s.redis.delete(*[k async for k in env.s.redis.scan_iter("atk:*")])
    await notify_tg.drain()
    assert len(tg.calls) == 1  # the second crossing is inside the hour: throttled


async def test_the_sign_in_route_counts_refusals(env, tg, monkeypatch):  # noqa: F811
    admin, _ = await env.login("admin")
    await _enable(env, admin)
    monkeypatch.setattr(attack_alert, "IP_ALERT", 2)
    await env.user("buyer", email="victim@example.com")
    assert await _fail(env, "victim@example.com", "192.0.2.44") == 401
    assert await _fail(env, "victim@example.com", "192.0.2.44") == 401
    await notify_tg.drain()
    assert len(tg.calls) == 1, tg.texts
    assert "192.0.2.44" in tg.texts[0]


async def test_a_counter_failure_never_changes_the_answer(env):
    class Broken:
        def pipeline(self, **_kw):
            raise ConnectionError("redis down")

    res = SimpleNamespace(redis=Broken())
    assert await attack_alert.on_denied(res, env.tenant_id, "203.0.113.1") == ()  # type: ignore[arg-type]
