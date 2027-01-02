"""ADR-098, ADR-099: the card range of the next order follows the published rates and what worked,
failures of a buyer's account are not held against it, and blocked ranges are never used."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.core import funding as fs
from app.devtools.mock_zovocard import products_fixture
from app.devtools.mock_zzshu import MockZzshu
from app.procurement import binrates, routing
from app.suppliers import direct_progress as progress
from app.suppliers.avanfinity.chatgpt import bin_rates
from app.suppliers.base import FundingPolicy
from app.suppliers.zovocard import funding as fd
from app.suppliers.zovocard import ranges as rg
from app.suppliers.zovocard.supplier import parse_card_products
from tests.test_card_funding_unit import _card, _prod
from tests.test_procurement_card_modes import _audit, _funding
from tests.test_procurement_direct import _job, _settle, dup  # noqa: F401
from tests.test_procurement_vcc import _rows, _zovo
from tests.test_supplier_alerts import _run, sent  # noqa: F401
from tests.test_zzshu import _both, _order, _vendor, _wait

D = Decimal
NOW = datetime(2027, 1, 2, 17, 0, tzinfo=timezone.utc)
POL = FundingPolicy(
    auto_recharge=True, allowance=D(200), auto_open=True,
    bin_priority=fs.DEFAULT_BINS, blocked_bins=fs.BLOCKED_BINS,
    product_bins=fs.DEFAULT_PRODUCT_BINS,
    bin_rates=binrates.merge(fs.DEFAULT_RATES, {}),
)  # fmt: skip
AUTO = {"product": "gpt", "plan": "plus", "card_mode": "auto_existing"}


def _row(
    card: int, status: str, at: str, code: str = "", product: str = "gpt", who: str = ""
) -> dict:
    return {"id": 1, "card_id": card, "status": status, "created_at": at, "account_email": who,
            "last_error_code": code, "product": product}  # fmt: skip


def _book(*rows, bins, **kw) -> rg.RangeBook:
    kw = {"now": NOW, "rates": POL.bin_rates, **kw}
    return rg.RangeBook(rg.results(rg.parse_orders(list(rows)), bins), **kw)


# what the supplier's list says on 2027-01-02 about the cards the shop still has
HISTORY = [
    *[_row(1, "completed", f"2026-12-{d:02d}T08:00:00Z") for d in range(8, 31)],
    _row(1, "failed_precharge", "2026-12-12T07:00:30.264426Z", "unpaid_no_card_charge"),
    _row(1, "failed_precharge", "2026-12-10T12:03:28Z", "proxy_down"),
    *[_row(2, "completed", f"2026-12-0{d}T08:00:00Z") for d in (6, 7, 8)],
    _row(2, "failed_precharge", "2026-12-08T15:42:29Z", "native_captcha_failed_twice"),
    *[_row(3, "completed", f"2026-12-0{d}T09:00:00Z") for d in (1, 2, 4)],
    *[_row(4, "failed_precharge", f"{t}Z", "checkout_blocked")
      for t in ("2027-01-02T10:06:15", "2027-01-02T06:28:38", "2027-01-01T15:21:56")],
    *[_row(5, "failed_precharge", f"{t}Z", "checkout_blocked")
      for t in ("2027-01-01T04:25:49", "2026-12-31T10:53:06")],
    _row(5, "failed_precharge", "2026-12-30T16:10:44Z", "need_user_confirm", "gemini"),
    # one buyer, three ranges, 25 minutes
    _row(5, "failed_precharge", "2026-12-31T10:37:30Z", "bind_failed", "gemini", "A@x.test"),
    *[_row(c, "failed_precharge", f"2026-12-31T{t}:00Z", "reconciliation_unpaid_timeout", "gemini",
           "a@x.test") for c, t in ((6, "10:49"), (4, "11:01"))],
]  # fmt: skip
BINS = {"1": "532604", "2": "537872", "3": "537882", "4": "558325", "5": "545020", "6": "533347"}
SHOP = [_prod("A", "532604480"), _prod("B", "537872713"), _prod("C", "537882130"),
        _prod("D", "558325", low="20"), _prod("E", "545020", low="21"), _prod("F", "446619070"),
        _prod("G", "534934", low="20"), _prod("K", "537165", low="20")]  # fmt: skip


def _pick(book, products=SHOP, pol=POL, product="gpt", last=False):
    plan = fd.pick_open_product(products, D("15.5"), product, pol, D(140), book, last)
    return plan.product_code if plan else None


def test_the_results_of_the_first_days():
    book = _book(*HISTORY, bins=BINS)
    good, bad = book.of("gpt", "532604"), book.of("gpt", "558325")
    # the supplier's own network trouble says nothing about the card
    assert (good.ok, good.bad, good.streak) == (23, 1, 0) and book.good("gpt", "532604")
    assert book.of("gpt", "537872").bad == 0 and book.good("gpt", "537882")
    assert (bad.ok, bad.bad, bad.last_code) == (0, 3, "checkout_blocked")
    until = book.waits_until("gpt", "558325")
    assert until == datetime(2027, 2, 1, 10, 6, 15, tzinfo=timezone.utc)  # 30 days
    two = book.waits_until("gpt", "545020")
    assert two == datetime(2027, 1, 8, 4, 25, 49, tzinfo=timezone.utc)  # a week


def test_a_buyer_who_fails_on_several_ranges_is_not_held_against_them():
    book = _book(*HISTORY, bins=BINS)
    for b in ("545020", "533347", "558325"):
        r = book.of("gemini", b)
        assert (r.bad, r.account, r.streak) == (0, 1, 0) and not book.waits("gemini", b)
    # two refused cards in one order, both of good ranges
    one = [_row(c, "failed_precharge", f"2027-01-02T16:0{c}:00Z", "checkout_blocked", who="b")
           for c in (1, 3)]  # fmt: skip
    book = _book(*one, bins=BINS)
    assert not book.waits("gpt", "532604") and not book.waits("gpt", "537882")
    # a week apart it is no longer one story
    late = [{**one[0], "created_at": "2026-12-26T16:00:00Z"}, one[1]]
    assert _book(*late, bins=BINS).of("gpt", "537882").bad == 1


def test_a_buyer_who_pays_with_another_range_proves_the_fault_of_the_first():
    fail = _row(3, "failed_precharge", "2027-01-02T16:00:00Z", "checkout_blocked", who="c")
    paid = _row(1, "completed", "2027-01-02T16:02:00Z", who="c")
    book = _book(fail, bins=BINS)
    assert book.good("gpt", "537882") and not book.waits("gpt", "537882")  # 1 in 20 may fail
    book = _book(fail, paid, bins=BINS)
    assert book.waits_until("gpt", "537882") == datetime(2027, 1, 3, 16, tzinfo=timezone.utc)


def test_a_range_waits_longer_each_time_and_one_finished_order_clears_it():
    def until(*rows, b="446619", **kw):
        return _book(*rows, bins={"1": b}, **kw).waits_until("gpt", b)

    t = [f"2027-01-0{d}T10:00:00Z" for d in (1, 2, 3, 4)]
    ago = [datetime(2027, 1, d, 10, tzinfo=timezone.utc) for d in (1, 2, 3, 4)]
    fail = [_row(1, "failed_precharge", x, "checkout_blocked", who=x) for x in t]
    then = {"now": ago[0]}
    assert until(fail[0], **then) == ago[0] + timedelta(days=1)
    assert until(*fail[:2], **then) == ago[1] + timedelta(days=7)
    assert until(*fail[:3], **then) == ago[2] + timedelta(days=30)
    assert until(*fail, **then) == ago[3] + timedelta(days=30)
    assert until(*fail[:3], _row(1, "completed", t[3]), **then) is None
    # the same buyer again and again is one failure
    same = [{**f, "account_email": "one"} for f in fail[:3]]
    assert until(*same, **then) == ago[2] + timedelta(days=1)
    # a failure with other possible causes needs a second buyer, so does a range with a good rate
    soft = [_row(1, "failed_precharge", x, "reconciliation_unpaid_timeout") for x in t]
    assert until(soft[0], **then) is None
    assert until(*soft[:2], **then) == ago[1] + timedelta(days=1)
    assert until(fail[0], b="532604", **then) is None


def test_the_expected_success_joins_the_rate_and_our_own_orders():
    book = _book(*HISTORY, bins=BINS)
    assert round(book.chance("gpt", "532604"), 3) == round((23 + 19) / (24 + 20), 3)
    assert book.chance("gpt", "441370") == 0.85 and book.chance("gpt", "555659") == 0.75
    assert book.good("gemini", "537165") and not book.good("gemini", "537882")
    # our own orders outweigh a published rate in the end
    bad = [_row(2, "failed_precharge", f"2026-12-{d}T08:00:00Z", "card_declined", who=str(d))
           for d in range(20, 26)]  # fmt: skip
    assert not _book(*bad, _row(2, "completed", "2026-12-27T08:00:00Z"), bins=BINS).good(
        "gpt", "537872"
    )


def test_the_live_rate_counts_when_it_is_lower_and_has_enough_payments():
    live = {"gpt": {
        "537872": {"pct": 61.0, "n": 900}, "441370": {"pct": 100.0, "n": 44},
        "555659": {"pct": 83.3, "n": 18}, "446619": {"pct": 97.0, "n": 200}, "x": 1,
    }}  # fmt: skip
    got = binrates.merge(fs.DEFAULT_RATES, live)
    assert got["gpt"]["537872"] == 0.61 and got["gpt"]["441370"] == 0.85
    assert "555659" not in got["gpt"] and got["gpt"]["446619"] == 0.97
    assert got["gemini"]["537165"] == 0.95
    assert binrates.merge({}, {"gpt": "x"}) == {} == binrates.merge({}, {})
    book = _book(*HISTORY, bins=BINS, rates=got)
    assert not book.good("gpt", "537872") and book.good("gpt", "446619")


def test_unreadable_and_unfinished_rows_are_left_out():
    rows = [_row(1, "running", "2027-01-02T10:00:00Z"), _row(1, "completed", "yesterday"), "x",
            {"status": "completed"}, _row(0, "completed", "2027-01-02T10:00:00Z")]  # fmt: skip
    assert rg.parse_orders(rows) == [] and rg.parse_orders(None) == []


def test_blocked_ranges_are_never_used_not_even_as_the_last_resort():
    cards = [_card(4, "24", bin6="558325"), _card(5, "22", bin6="545020")]
    for product in ("gpt", "gemini", "claude"):
        assert fd.plan_cards(cards, D(15), product, POL, D(140), last_resort=True) == []
        assert _pick(None, SHOP[3:5], product=product, last=True) is None
    # also when a list still names them
    pol = replace(POL, bin_priority=("558325",), product_bins={"gemini": ("545020",)})
    assert _pick(None, SHOP[3:5], pol) is None and _pick(None, SHOP[3:5], pol, "gemini") is None


def test_ranges_that_work_take_turns():
    opened = {"532604": "2027-01-02T14:14", "537872": "2026-12-26", "537882": "2026-12-04"}
    got = []
    for day in range(3, 9):
        code = _pick(_book(*HISTORY, bins=BINS, opened=opened))
        got.append(code)
        opened[{"A": "532604", "B": "537872", "C": "537882"}[code]] = f"2027-01-0{day}"
    assert got == ["C", "B", "A", "C", "B", "A"]


def test_ranges_without_a_good_rate_come_after_the_others():
    # F (446619) has no rate, V (441370) 85 %, H (532604-like) good, U is on no list
    book = _book(*HISTORY, bins=BINS)
    v, u, noted = _prod("V", "441370"), _prod("U", "441357"), _prod("N", "474613")
    noted.not_for_gpt = True
    assert _pick(book, [u, SHOP[5], noted, v]) == "V"
    assert _pick(book, [u, SHOP[5], noted]) == "F"
    assert _pick(book, [u, noted]) == "N"  # both last: the named one first
    only = {"book": book, "good_only": True}
    got = fd.pick_open_product([u, noted, v, SHOP[5]], D("15.5"), "gpt", POL, D(140), **only)
    assert got is None
    hk = _prod("K", "532959")
    hk.issuing_area = "Hong Kong"
    assert _pick(book, [hk], last=True) is None  # ChatGPT blocks cards from there
    assert _pick(book, [hk], product="claude") == "K"


def test_google_orders_open_the_range_with_the_best_rate():
    book = _book(*HISTORY, bins=BINS)
    assert _pick(book, product="gemini") == "K"
    # a range with a rate for Google only, on no list, never pays ChatGPT
    card = [_card(7, "50", bin6="544923")]
    assert fd.plan_cards(card, D(15), "gpt", POL, D(140), last_resort=True) == []
    assert len(fd.plan_cards(card, D(15), "gemini", POL, D(140))) == 1


def test_without_results_the_owners_order_stands():
    assert _pick(rg.RangeBook()) == "A" and _pick(None) == "A"
    assert _pick(None, product="gemini") == "K"


def test_a_card_of_a_waiting_range_only_pays_when_nothing_else_is_left():
    fail = _row(9, "failed_precharge", "2027-01-02T16:00:00Z", "checkout_blocked")
    book = _book(*HISTORY, fail, bins={**BINS, "9": "446619"})
    cards = [_card(9, "50", bin6="446619"), _card(1, "0", bin6="532604")]

    def ids(last):
        return [
            p.card.id for p in fd.plan_cards(cards, D(15), "gpt", POL, D(140), None, book, last)
        ]

    assert ids(False) == [1] and ids(True) == [1, 9]
    # the range that failed this order: last, and out when the shop itself tries again
    book = rg.RangeBook(failed=frozenset({"446619"}), now=NOW)
    assert ids(False) == [1] and ids(True) == [1, 9]
    book = replace(book, strict=True)
    assert ids(True) == [1]


def test_the_suppliers_remark_about_chatgpt_is_read():
    row = products_fixture()[0]
    remark = {"474613": "可充 Claude不建议冲GPT。"}
    said, silent = parse_card_products([{**row, "bin_notes": remark}, {**row, "bin_notes": {}}])
    assert said.not_for_gpt and "Claude" in said.note and not silent.not_for_gpt


def test_the_settings():
    st = fs.normalize(None)
    assert st["bin_blocked"] == ["558325", "545020"] and st["bins_by_results"] is True
    used = {*st["bin_priority"], *st["bin_priority_by_product"]["gemini"]}
    assert not used & {*st["bin_blocked"], "486555", "446602"}
    assert fs.validate({"bin_blocked": []})["bin_blocked"] == []
    got = fs.validate({"bin_rates": {"gpt": {"532604": 97}, "gemini": {}}})["bin_rates"]
    assert got == {"gpt": {"532604": 97}} and fs.normalize({"bin_rates": got})["bin_rates"] == got
    for bad in (
        {"bin_blocked": ["5583"]}, {"bin_blocked": "558325"}, {"bins_by_results": 1},
        {"bin_rates": {"google": {"532604": 97}}}, {"bin_rates": {"gpt": {"5326": 97}}},
        {"bin_rates": {"gpt": {"532604": 101}}}, {"bin_rates": {"gpt": {"532604": "97"}}},
        {"bin_rates": []},
    ):  # fmt: skip
        with pytest.raises(ValueError):
            fs.validate(bad)


# ------------------------------------------------------------------ whole orders
def _catalogue(*bins: str) -> list[dict]:
    row = products_fixture()[0]
    return [{**row, "product_code": f"P{b}", "bin": b, "issuing_area": "US"} for b in bins]


def _ranged(*bins: str, bad=()):
    vendor = _vendor()
    vendor.cards.clear()
    vendor.products, vendor.bad_bins = _catalogue(*bins), set(bad)
    vendor.direct_fee_status = "released"  # a failed order holds nothing
    return vendor


def _paid_with(vendor) -> list[str]:
    return [str(vendor.cards[c]["card_number"])[:6] for c in vendor.direct_cards_sent]


async def test_a_blocked_card_is_followed_by_one_of_another_range(env, dup, sent):  # noqa: F811
    vendor = _ranged("532604", "537882", bad={"532604"})
    await _funding(env, auto_recharge=True)
    sid, _o = await _zovo(dup, vendor, AUTO)
    buyer, order = await _order(dup)
    await _wait(env, dup, order, buyer)
    job = await _job(dup, order)
    assert job.state == "fulfilled" and _paid_with(vendor) == ["532604", "537882"]
    first, second = vendor.direct_orders.values()
    assert first["client_request_id"] != second["client_request_id"]
    (over,) = progress.attempts(job.progress)
    assert over["by"] == "engine" and over["avoid"] is True
    # the order never left the supplier, so this is no mark against it
    assert await _audit(env, "procurement.precharge_failover") == []
    assert await dup.ctx.redis.get(f"rl:proc:pcf:{sid}:gpt") is None
    ((_sev, row, _b, _a),) = await _audit(env, "procurement.card_range_switched")
    assert (row["range"], row["code"], row["supplier"]) == (
        "532604",
        "checkout_blocked",
        "zovocard",
    )
    assert await _run(env) == 1
    (msg,) = [m for m in sent if m["event"] == "supplier"]
    assert (
        "ChatGPT refused a card of the range 532604" in msg["en"] and order["order_no"] in msg["en"]
    )
    assert await routing.blocked_cards(dup.ctx.redis, uuid.UUID(str(sid)), "gpt") == {
        str(vendor.direct_cards_sent[0])
    }
    assert "卡段 532604" in msg["zh"] and "{" not in msg["zh"]
    # the next order starts with the range that works
    buyer, order = await _order(dup)
    await _wait(env, dup, order, buyer)
    assert _paid_with(vendor)[2:] == ["537882"]


async def test_two_blocked_ranges_and_the_next_supplier_has_it(env, dup, sent):  # noqa: F811
    from tests.test_procurement_vcc import _sql

    vendor, zz = _ranged("532604", "537882", "446619", bad={"532604", "537882"}), MockZzshu()
    await _both(env, dup, vendor, zz)
    await _sql(
        env,
        "UPDATE supplier_offers SET params = params - 'card_id' || "
        "'{\"card_mode\": \"auto_existing\"}' WHERE params ->> 'card_id' IS NOT NULL",
    )
    buyer, order = await _order(dup)
    await _wait(env, dup, order, buyer)
    assert (await _job(dup, order)).state == "fulfilled" and zz.creates == 1
    assert _paid_with(vendor) == ["532604", "537882"]  # once more, never a third time
    (row,) = await _audit(env, "procurement.precharge_failover")
    assert row[1]["problem"] == "checkout_blocked" and row[1]["to"] == "zzshu"
    # the same buyer was refused on two ranges: neither the cards nor the ranges are blamed
    assert row[1]["two_cards"] is True
    sid = (await _rows(env, "SELECT id FROM suppliers WHERE adapter = 'zovocard'"))[0][0]
    assert await routing.blocked_cards(dup.ctx.redis, sid, "gpt") == frozenset()
    assert await _run(env) == 2
    last = [m for m in sent if m["event"] == "supplier"][-1]
    assert "two cards of different ranges" in last["en"] and "两张不同卡段" in last["zh"]


async def test_money_on_a_card_of_a_weak_range_waits_for_a_better_one(env, dup):  # noqa: F811
    vendor = _ranged("532604")
    vendor.add_funding_card(4301)
    vendor.cards[4301]["card_number"] = "4466190000004301"
    await _funding(env, auto_recharge=True)
    await _zovo(dup, vendor, AUTO)
    buyer, order = await _order(dup)
    await _wait(env, dup, order, buyer)
    assert _paid_with(vendor) == ["532604"]


async def test_a_card_of_a_weak_range_pays_when_nothing_better_can_be_opened(env, dup):  # noqa: F811
    vendor = _ranged("441357")  # on offer, but on no list
    vendor.add_funding_card(4301)
    vendor.cards[4301]["card_number"] = "4466190000004301"
    await _funding(env, auto_recharge=True)
    await _zovo(dup, vendor, AUTO)
    buyer, order = await _order(dup)
    await _wait(env, dup, order, buyer)
    assert _paid_with(vendor) == ["446619"] and vendor.card_opens == 0


def test_the_rates_of_the_other_supplier_are_joined_per_range():
    def row(bins, bps, n):
        return {"displayBins": bins, "openAiAuthorization": {"successRateBps": bps, "attempts": n}}

    got = bin_rates([
        row(["537872"], 9912, 48485), row(["537872"], None, 0), row(["446619"], 10000, 30),
        row(["446619"], 5000, 10), row(["555659"], 8333, 18), {"displayBins": ["1"]}, 7,
    ])  # fmt: skip
    assert got == {"537872": {"pct": 99.1, "n": 48485}, "446619": {"pct": 87.5, "n": 40},
                   "555659": {"pct": 83.3, "n": 18}}  # fmt: skip
    assert bin_rates(None) == {}


async def test_the_live_rates_are_read_and_kept(env, dup):  # noqa: F811
    from tests.test_avanfinity_chatgpt import FakeGpt, _add

    fake = FakeGpt()
    seen = {"successRateBps": 9912, "attempts": 48485, "selectionScoreBps": 10000}
    fake.card_rows = [fake.card("XL537872", "0.60", 1, displayBins=["537872"],
                                openAiAuthorization=seen)]  # fmt: skip
    await _add(dup, fake, priority=5)
    was = await binrates.refresh(dup.ctx, float("-inf"))
    got = await binrates.read(dup.ctx.redis, env.tenant_id)
    assert got["supplier"] == "avanfinity" and got["gpt"] == {"537872": {"pct": 99.1, "n": 48485}}
    calls = len(fake.calls)
    assert await binrates.refresh(dup.ctx, was) == was and len(fake.calls) == calls  # hourly


async def test_without_another_range_the_order_moves_on_at_once(env, dup):  # noqa: F811
    vendor = _ranged("532604", bad={"532604"})
    await _funding(env, auto_recharge=True)
    sid, _o = await _zovo(dup, vendor, AUTO)
    _b, order = await _order(dup)
    await _settle(dup, 8)
    job = await _job(dup, order)
    assert (job.state, job.error_code) == ("needs_manual", "no_source:no_other_range")
    assert _paid_with(vendor) == ["532604"] and vendor.card_opens == 1
    assert int(await dup.ctx.redis.get(f"rl:proc:pcf:{sid}:gpt")) == 1  # counted once


async def test_a_failure_of_the_account_changes_no_range(env, dup):  # noqa: F811
    vendor = _ranged("532604", "537882")
    vendor.direct_end, vendor.direct_fee_status = "failed_precharge", "released"
    vendor.direct_events = [
        {"id": "ev-1", "category": "failed", "public_code": "checkout_unusual_activity"}
    ]
    await _funding(env, auto_recharge=True)
    await _zovo(dup, vendor, AUTO)
    _b, order = await _order(dup)
    await _settle(dup, 6)
    assert _paid_with(vendor) == ["532604"] and (await _job(dup, order)).state == "needs_manual"


async def test_staff_see_every_range_with_its_results(env, dup):  # noqa: F811
    vendor = _ranged("532604", "537882", "446619", bad={"532604"})
    await _funding(env, auto_recharge=True)
    await _zovo(dup, vendor, AUTO)
    buyer, order = await _order(dup)
    await _wait(env, dup, order, buyer)
    url = "/api/v1/admin/procurement/cards/ranges"
    assert (await buyer.get(url)).status_code in (401, 403)
    staff, _ = await env.login("agent")
    r = await staff.get(url)
    assert r.status_code == 200, r.text
    data = r.json()
    rows = {r["range"]: r for r in data["ranges"]}
    assert data["by_results"] is True
    assert rows["558325"]["blocked"] and not rows["558325"]["offered"]
    assert "486555" not in rows and not rows["428852"]["offered"]  # has a rate, not on offer
    bad, good = (next(p for p in rows[b]["products"] if p["product"] == "gpt")
                 for b in ("532604", "537882"))  # fmt: skip
    assert (bad["ok"], bad["bad"], bad["last_code"]) == (0, 1, "checkout_blocked")
    assert bad["waits_until"] and good["ok"] == 1 and good["waits_until"] is None
    assert (good["rate"], good["good"]) == (95.0, True) and data["live"] == {}
    assert rows["446619"]["offered"] and rows["446619"]["products"] == []
    assert not any(str(c["card_number"]) in str(data) for c in vendor.cards.values())
    assert await _rows(env, "SELECT 1 FROM procurement_fundings WHERE kind = 'open'")
