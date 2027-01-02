"""ADR-097: what staff read in Telegram when an order goes to a backup supplier."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.core import notify_tg
from app.modules.payments import supplier_alerts as sa
from app.modules.payments.reconcile import alert_wallet_low
from app.suppliers.mock import MockSupplier
from tests.test_procurement_direct import _sql, dup  # noqa: F401
from tests.test_procurement_m2 import up  # noqa: F401


@pytest.fixture
def sent(monkeypatch):
    out: list[dict] = []

    def fake(res, tid, event, lines, *, link=None, once=None, label=None):
        out.append({
            "event": event, "once": once,
            "en": notify_tg.build_text(event, lines, link, label, "en"),
            "zh": notify_tg.build_text(event, lines, link, label, "zh-CN"),
        })  # fmt: skip

    monkeypatch.setattr(notify_tg, "notify_bg", fake)
    return out


async def _row(env, action: str, target: str = "x", **detail) -> None:
    await _sql(
        env,
        "INSERT INTO audit_log (tenant_id, actor_role, action, target, detail, severity) "
        "VALUES (:t, 'system', :a, :g, CAST(:d AS jsonb), 'warning')",
        t=env.tenant_id, a=action, g=target, d=json.dumps(detail),
    )  # fmt: skip


async def _run(env) -> int:
    async with env.api_session() as db:
        return await sa.alert_switches(env.res, db, env.tenant_id, datetime.now(timezone.utc))


@pytest.mark.parametrize(
    ("code", "reason", "todo"),
    [
        ("funds_insufficient", "its balance is too low", "top up Avanfinity"),
        ("quote_over_bound", "its price is above your limit", "check its price"),
        ("auto_card_amount_changed", "the card amount changed", None),
        ("checkout_blocked", "the payment page was blocked", "nothing now"),
        ("session_invalid", "did not accept the buyer's sign-in", None),
        ("http_503", "it did not answer", "check its website"),
        ("no_funding_card", "no card could pay", "daily limit"),
        ("region_not_offered", "does not offer this", None),
        ("something_new", "it refused the order", "your developer"),
    ],
)
def test_every_code_gets_words(code, reason, todo):
    lines = [notify_tg.render("en", x) for x in sa.explain(code, "avanfinity")]
    assert reason in lines[0] and f"({code})" in lines[0]
    assert len(lines) == (2 if todo else 1) and (todo or "") in lines[-1]
    zh = [notify_tg.render("zh-CN", x) for x in sa.explain(code, "avanfinity")]
    assert "why." not in "".join(zh) and "todo." not in "".join(zh) and "{" not in "".join(zh)


async def test_one_message_per_switch(env, sent):
    await _row(
        env, "procurement.precharge_failover", order_id=str(uuid.uuid4()),
        code="precharge_failed", problem="checkout_blocked", to="avanfinity",
        **{"from": "zovocard"},
    )  # fmt: skip
    await _row(
        env, "sms.backup_used", code="BALANCE_ERROR", country=63, to="herosms",
        **{"from": "smspool"},
    )  # fmt: skip
    await _row(
        env, "procurement.precharge_failover", code="quote_over_bound", vendor="quote_17.10",
        from_ref=None, to="zzshu", **{"from": "avanfinity"},
    )  # fmt: skip
    await _row(env, "procurement.issuer_switched", to="vmcardio", **{"from": "zovocard"})
    assert await _run(env) == 4
    first, sms, price, card = sent
    assert "above your limit (quote_over_bound, quote_17.10)" in price["en"]
    assert all(m["event"] == "supplier" for m in sent)
    assert "ZovoCard did not deliver. Avanfinity has the order now" in first["en"]
    assert "nothing was charged" in first["en"] and "(checkout_blocked)" in first["en"]
    assert "ZovoCard 未能发货，订单已转给 Avanfinity" in first["zh"]
    assert "SMSPool sold no number for country 63. HeroSMS did" in sms["en"]
    assert "top up SMSPool" in sms["en"] and "请给 SMSPool 充值" in sms["zh"]
    assert sms["once"] == ("sms_backup:smspool:BALANCE_ERROR", 6 * 3600)
    assert "ZovoCard opened no card for a ZZSHU order. vmcardio did" in card["en"]
    assert first["once"][0].startswith("supplier_row:")
    assert first["once"][0] != card["once"][0]


async def test_a_moved_and_a_recovered_supplier(env, up, sent):  # noqa: F811
    sid, _ = await up.supplier(MockSupplier("mock_a"))
    await _sql(env, "UPDATE suppliers SET code = 'zovocard' WHERE id = :s", s=sid)
    await _row(
        env, "procurement.direct_cooldown", f"supplier:{sid}", product="gpt", failures=3,
        cooldown_s=21600,
    )  # fmt: skip
    await _row(env, "procurement.supplier_recovered", f"supplier:{sid}", product="gpt")
    assert await _run(env) == 2
    assert "ZovoCard failed 3 ChatGPT orders in a row" in sent[0]["en"]
    assert "For 6 h new orders" in sent[0]["en"] and "6 小时内" in sent[0]["zh"]
    assert "ZovoCard finished a ChatGPT order" in sent[1]["en"]


async def test_low_avanfinity_balance_names_the_plans(env, up, sent):  # noqa: F811
    """Its wallet also sells SMS numbers (limit 3 USD); once it pays for plans the limit of the
    card wallets counts."""
    sid, oid = await up.supplier(MockSupplier("mock_a"))
    await _sql(
        env,
        "UPDATE suppliers SET code = 'avanfinity', adapter = 'avanfinity', env = 'production', "
        "enabled = true, last_balance = 15.20, last_balance_at = now() WHERE id = :s",
        s=sid,
    )

    async def alerts() -> int:
        async with env.api_session() as db:
            return await alert_wallet_low(env.res, db, env.tenant_id, datetime.now(timezone.utc))

    assert await alerts() == 0
    await _sql(
        env,
        "UPDATE supplier_offers SET kind = 'direct', enabled = true, currency = 'USD', "
        "cost_estimate = :c, params = CAST(:p AS jsonb) WHERE id = :o",
        o=oid, c=Decimal("20"), p='{"product": "gpt", "plan": "plus", "payment_country": "US"}',
    )  # fmt: skip
    assert await alerts() == 1
    assert sent[0]["event"] == "supplier" and "Avanfinity wallet is low: 15.20" in sent[0]["en"]
    assert "Not enough for: ChatGPT Plus" in sent[0]["en"] and "60 USD" in sent[0]["en"]
