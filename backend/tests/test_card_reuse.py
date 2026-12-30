"""Owner 2026-12-16 (#172): a funding card at its use cap is reset once nothing charged it for
``card_reuse_after_days``. Real procurement context -> real ZovoCard adapter ->
``app/devtools/mock_zovocard.py``; the pure checks are tested on their own first."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.core import funding as fs
from app.procurement import cardreuse as cr
from tests.test_procurement_cards import _job, _vendor2
from tests.test_procurement_direct import dup  # noqa: F401  (fixture)
from tests.test_procurement_vcc import _rows, _sql, _zovo

AUTO = {"product": "gpt", "plan": "plus", "card_mode": "auto_existing"}
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


def _tx(days_ago: float, status: str = "COMPLETE", now: datetime = NOW) -> dict:
    t = now - timedelta(days=days_ago)
    return {"auth_time": t.strftime("%Y-%m-%d %H:%M:%S"), "status": status, "type": "Authorization",
            "merchant_name": "OPENAI *CHATGPT SUBSCR"}  # fmt: skip


# ----------------------------------------------------------------------------- the pure checks
def test_a_card_has_rested_only_when_no_row_is_inside_the_window_plus_a_day():
    assert cr.rested([], NOW, 40) == (True, None)  # never charged
    ok, newest = cr.rested([_tx(45), _tx(60)], NOW, 40)
    assert ok and newest == NOW - timedelta(days=45)
    # the vendor writes local time without a zone: one extra day absorbs it
    assert cr.rested([_tx(40.5)], NOW, 40)[0] is False
    assert cr.rested([_tx(41.5)], NOW, 40)[0] is True
    # a declined attempt is a use too
    assert cr.rested([_tx(50), _tx(3, "DECLINED")], NOW, 40)[0] is False


def test_an_unreadable_or_incomplete_record_counts_as_recent():
    assert cr.rested(None, NOW, 40) == (False, None)
    assert cr.rested([{"auth_time": "yesterday"}], NOW, 40)[0] is False
    assert cr.rested(["x"], NOW, 40)[0] is False
    # a full first page in the newest-first order: later pages are older, so its oldest row decides
    full_old = [_tx(50 + i) for i in range(cr.TX_PAGE)]
    assert cr.rested(full_old, NOW, 40)[0] is True
    # a full page in any other order proves nothing about the pages after it
    assert cr.rested(list(reversed(full_old)), NOW, 40)[0] is False


def test_at_cap_needs_a_used_up_capped_tier_and_a_card_that_is_not_busy():
    used_up = {
        "readable": True,
        "light": {"cap": 3, "remaining": 0},
        "pro20": {"cap": 3, "remaining": 3},
    }
    assert cr.at_cap(used_up)
    assert not cr.at_cap({**used_up, "busy": True})
    assert not cr.at_cap({**used_up, "locked": True})
    assert not cr.at_cap({"readable": False})
    assert not cr.at_cap({"readable": True, "light": {"cap": 3, "remaining": 1}, "pro20": {}})
    assert not cr.at_cap(
        {"readable": True, "light": {"cap": 0, "remaining": 0}, "pro20": {}}
    )  # unlimited


def test_capped_products_and_the_setting():
    rules = {"gpt": {"light_max_uses": 3}, "claude": {"light_max_uses": 0, "pro20_max_uses": 0},
             "gemini": {"light_max_uses": 15}, "grok": {"light_max_uses": True}}  # fmt: skip
    assert cr.capped_products(rules) == ["gpt", "gemini"]
    assert fs.normalize(None)["card_reuse_after_days"] == 40
    assert fs.validate({"card_reuse_after_days": 0})["card_reuse_after_days"] == 0
    assert fs.validate({"card_reuse_after_days": "60"})["card_reuse_after_days"] == 60
    for bad in (10, 29, 366, -1, True, "x", 40.5):
        with pytest.raises(ValueError):
            fs.validate({"card_reuse_after_days": bad})
    assert cr.reuse_days({"card_reuse_after_days": 45}) == 45
    assert cr.reuse_days({"card_reuse_after_days": 0}) == 0
    assert cr.reuse_days({"card_reuse_after_days": "junk"}) == 0  # unreadable = never reset


# ----------------------------------------------------------------------------- the sweep
async def _capped_pool(env, dup, *, rest_4242: float = 50, rest_4243: float = 10):  # noqa: F811
    vendor = _vendor2()  # funding cards 4242 and 4243
    now = datetime.now(timezone.utc)
    vendor.usage_remaining.update({4242: 0, 4243: 0})  # both at the cap
    vendor.card_txns[4242] = [_tx(rest_4242, now=now)]
    vendor.card_txns[4243] = [_tx(rest_4243, now=now)]
    sid, _ = await _zovo(dup, vendor, AUTO)
    return vendor, sid


async def test_a_rested_capped_card_is_reset_once_and_audited(env, dup):  # noqa: F811
    vendor, sid = await _capped_pool(env, dup)
    await _job(env, env.tenant_id, sid, card="4242", outcome="fulfilled", days_ago=50)
    await _job(env, env.tenant_id, sid, card="4243", outcome="fulfilled", days_ago=50)
    assert await cr.sweep_reusable_cards(dup.ctx, force=True) == 1
    # 4243: our jobs are old, but the vendor saw a charge 10 days ago (a use we did not make)
    assert vendor.usage_resets == [{"card_ids": [4242], "scope": "all"}]
    assert vendor.usage_remaining.get(4242) is None and vendor.usage_remaining[4243] == 0
    (row,) = await _rows(
        env,
        "SELECT actor_id, actor_role, severity, target, detail FROM audit_log "
        "WHERE action = 'procurement.card_usage_reset'",
    )
    assert row.actor_id is None and row.actor_role == "system" and row.severity == "warning"
    assert row.target == "card_usage:all"
    d = row.detail
    assert d["scope"] == "all" and d["reason"] == "rested" and d["card_ids"] == [4242]
    assert d["rest_days"] == 40 and d["products_at_cap"] and d["last_charge"] and d["last_job"]
    assert "5378" not in json.dumps(d)  # never a card number
    # the next pass is throttled; a forced one finds nothing left to do
    assert await cr.sweep_reusable_cards(dup.ctx) == 0
    assert await cr.sweep_reusable_cards(dup.ctx, force=True) == 0
    assert len(vendor.usage_resets) == 1


async def test_a_recent_or_open_job_of_ours_keeps_the_card_capped(env, dup):  # noqa: F811
    vendor, sid = await _capped_pool(env, dup, rest_4243=50)
    await _job(env, env.tenant_id, sid, card="4242", outcome="fulfilled", days_ago=12)
    await _job(env, env.tenant_id, sid, card="4243", outcome="flight", days_ago=60)
    # another tenant's old job on the same id changes nothing (cross-tenant attempt)
    await _job(env, env.other_tenant_id, None, card="4242", outcome="fulfilled", days_ago=90)
    assert await cr.sweep_reusable_cards(dup.ctx, force=True) == 0
    assert vendor.usage_resets == []


async def test_a_buyers_card_a_busy_card_or_the_setting_off_is_never_reset(env, dup):  # noqa: F811
    vendor, sid = await _capped_pool(env, dup, rest_4243=50)
    # 4242 is also the vendor card of a vcc job: a buyer's card, whatever our records say
    jid = await _job(env, env.tenant_id, sid, card="", outcome="fulfilled", kind="vcc", days_ago=99)
    await _sql(env, "UPDATE procurement_jobs SET upstream_ref = '4242' WHERE id = :j", j=jid)
    # a capped card with no transaction and no job of ours: its history is unknown, never reset
    vendor.card_txns[4243] = []
    assert await cr.sweep_reusable_cards(dup.ctx, force=True) == 0
    vendor.card_txns[4243] = [_tx(50, now=datetime.now(timezone.utc))]
    vendor.usage_busy.add(4243)
    assert await cr.sweep_reusable_cards(dup.ctx, force=True) == 0
    vendor.usage_busy.discard(4243)
    await _sql(
        env,
        "UPDATE tenants SET funding_settings = CAST(:j AS jsonb) WHERE id = :t",
        j=json.dumps({"card_reuse_after_days": 0}), t=env.tenant_id,
    )  # fmt: skip
    assert await cr.sweep_reusable_cards(dup.ctx, force=True) == 0
    assert vendor.usage_resets == []
    await _sql(env, "UPDATE tenants SET funding_settings = NULL WHERE id = :t", t=env.tenant_id)
    assert await cr.sweep_reusable_cards(dup.ctx, force=True) == 1
    assert vendor.usage_resets == [{"card_ids": [4243], "scope": "all"}]
