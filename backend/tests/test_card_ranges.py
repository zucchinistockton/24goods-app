"""ADR-098: the card range of the next order follows what worked; blocked ranges are never used."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.core import funding as fs
from app.devtools.mock_zovocard import products_fixture
from app.devtools.mock_zzshu import MockZzshu
from app.suppliers import direct_progress as progress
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
)  # fmt: skip
AUTO = {"product": "gpt", "plan": "plus", "card_mode": "auto_existing"}


def _row(card: int, status: str, at: str, code: str = "", product: str = "gpt") -> dict:
    return {"id": 1, "card_id": card, "status": status, "created_at": at,
            "last_error_code": code, "product": product}  # fmt: skip


def _book(*rows, bins, **kw) -> rg.RangeBook:
    return rg.RangeBook(rg.results(rg.parse_orders(list(rows)), bins), now=NOW, **kw)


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
    _row(5, "failed_precharge", "2026-12-31T10:37:30Z", "bind_failed", "gemini"),
]  # fmt: skip
BINS = {"1": "532604", "2": "537872", "3": "537882", "4": "558325", "5": "545020"}
SHOP = [_prod("A", "532604480"), _prod("B", "537872713"), _prod("C", "537882130"),
        _prod("D", "558325", low="20"), _prod("E", "545020", low="21"), _prod("F", "446619070"),
        _prod("G", "534934", low="20")]  # fmt: skip


def _pick(book, products=SHOP, pol=POL, product="gpt", last=False):
    plan = fd.pick_open_product(products, D("15.5"), product, pol, D(140), book, last)
    return plan.product_code if plan else None


def test_the_results_of_the_first_days():
    book = _book(*HISTORY, bins=BINS)
    good, bad = book.of("gpt", "532604"), book.of("gpt", "558325")
    # the supplier's own network trouble says nothing about the card
    assert (good.ok, good.bad, good.streak, good.proven) == (23, 1, 0, True)
    assert book.of("gpt", "537872").bad == 0 and book.of("gpt", "537882").proven
    assert (bad.ok, bad.bad, bad.last_code) == (0, 3, "checkout_blocked") and bad.weak
    assert bad.paused_until == datetime(2027, 2, 1, 10, 6, 15, tzinfo=timezone.utc)  # 30 days
    two = book.of("gpt", "545020").paused_until
    assert two == datetime(2027, 1, 8, 4, 25, 49, tzinfo=timezone.utc)  # a week
    # one card that could not be connected is no proof yet; the buyer's own profile never is
    assert book.of("gemini", "545020").bad == 1 and not book.waits("gemini", "545020")


def test_a_range_waits_longer_each_time_and_one_finished_order_clears_it():
    def until(*rows):
        return _book(*rows, bins={"1": "532604"}).of("gpt", "532604").paused_until

    t = [f"2027-01-0{d}T10:00:00Z" for d in (1, 2, 3, 4)]
    ago = [datetime(2027, 1, d, 10, tzinfo=timezone.utc) for d in (1, 2, 3, 4)]
    fail = [_row(1, "failed_precharge", x, "checkout_blocked") for x in t]
    assert until(fail[0]) == ago[0] + timedelta(days=1)
    assert until(*fail[:2]) == ago[1] + timedelta(days=7)
    assert until(*fail[:3]) == ago[2] + timedelta(days=30) == until(*fail) - timedelta(days=1)
    assert until(*fail[:3], _row(1, "completed", t[3])) is None
    # a failure with other possible causes needs a second one
    soft = [_row(1, "failed_precharge", x, "reconciliation_unpaid_timeout") for x in t]
    assert until(soft[0]) is None and until(*soft[:2]) == ago[1] + timedelta(days=1)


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


def test_the_recommended_ranges_go_first_as_soon_as_they_are_offered():
    book = _book(*HISTORY, bins=BINS)
    visa = [_prod("V2", "446602"), _prod("V1", "486555"), *SHOP]
    assert _pick(book, visa) == "V1"
    # V1 was blocked once: it waits, the next one on the list is tried, then the proven ones
    bins = {**BINS, "6": "486555"}
    fail = _row(6, "failed_precharge", "2027-01-02T16:00:00Z", "checkout_blocked")
    book = _book(*HISTORY, fail, bins=bins)
    assert _pick(book, visa) == "V2" and _pick(book, [visa[1], *SHOP]) in "ABC"
    assert _pick(book, [visa[1]]) is None and _pick(book, [visa[1]], last=True) == "V1"


def test_weak_unlisted_and_advised_against_ranges_come_after_the_others():
    # F (446619) is on the list and untested, H is on no list, X has failed more than it worked
    rows = [_row(7, s, f"2026-12-0{i}T10:00:00Z", c) for i, (s, c) in enumerate(
        [("failed_precharge", "card_declined"), ("completed", ""), ("completed", ""),
         ("failed_precharge", "checkout_blocked"), ("completed", "")], 1)]  # fmt: skip
    book = _book(*HISTORY, *rows, bins={**BINS, "7": "428852"})
    weak, other = _prod("X", "428852"), _prod("H", "555659")
    noted = _prod("N", "474613")
    noted.not_for_gpt = True
    assert _pick(book, [other, weak, noted, SHOP[5]]) == "F"
    assert _pick(book, [other, weak, noted]) == "X"
    assert _pick(book, [other, noted]) == "N"  # both last: the listed one first
    hk = _prod("K", "532959")
    hk.issuing_area = "Hong Kong"
    assert _pick(book, [hk], last=True) is None  # ChatGPT blocks cards from there
    assert _pick(book, [hk], product="claude") == "K"


def test_without_results_the_owners_order_stands():
    assert _pick(rg.RangeBook()) == "A" and _pick(None) == "A"
    assert _pick(None, product="gemini") == "G"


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
    assert ids(True) == [1] and book.any_waits("gpt")


def test_the_suppliers_remark_about_chatgpt_is_read():
    row = products_fixture()[0]
    remark = {"474613": "可充 Claude不建议冲GPT。"}
    said, silent = parse_card_products([{**row, "bin_notes": remark}, {**row, "bin_notes": {}}])
    assert said.not_for_gpt and "Claude" in said.note and not silent.not_for_gpt


def test_the_settings():
    st = fs.normalize(None)
    assert st["bin_blocked"] == ["558325", "545020"] and st["bins_by_results"] is True
    assert st["bin_priority"][:3] == ["486555", "446602", "532604"]
    assert not {*st["bin_blocked"]} & {
        *st["bin_priority"],
        *st["bin_priority_by_product"]["gemini"],
    }
    assert fs.validate({"bin_blocked": []})["bin_blocked"] == []
    for bad in ({"bin_blocked": ["5583"]}, {"bin_blocked": "558325"}, {"bins_by_results": 1}):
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
    assert "卡段 532604" in msg["zh"] and "{" not in msg["zh"]
    # the next order starts with the range that works
    buyer, order = await _order(dup)
    await _wait(env, dup, order, buyer)
    assert _paid_with(vendor)[2:] == ["537882"]


async def test_two_blocked_ranges_and_the_next_supplier_has_it(env, dup):  # noqa: F811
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
    # ZZSHU's own new card is of a range that did not fail today
    assert zz.seen_cards[0]["cardNumber"].startswith("446619")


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
    assert rows["486555"]["listed"] and not rows["486555"]["offered"]
    (bad,), (good,) = rows["532604"]["results"], rows["537882"]["results"]
    assert (bad["ok"], bad["bad"], bad["last_code"]) == (0, 1, "checkout_blocked")
    assert bad["waits_until"] and good["ok"] == 1 and good["waits_until"] is None
    assert rows["446619"]["offered"] and rows["446619"]["results"] == []
    assert not any(str(c["card_number"]) in str(data) for c in vendor.cards.values())
    assert await _rows(env, "SELECT 1 FROM procurement_fundings WHERE kind = 'open'")
