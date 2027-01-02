"""How well each card range (BIN) works, and what that means for the next order (ADR-098, ADR-099).

Three sources say how likely a card of a range is to pay for a product (:meth:`RangeBook.chance`):

* the rate the suppliers publish (the setting ``bin_rates``) and the live one that Avanfinity's
  API reports; where both exist the lower one counts;
* our own orders: the supplier's list (``GET /gpt-direct/orders``, the latest 200);
* nothing at all: then the range is assumed to be worse than any range with a good rate.

Only failures that speak against the card are counted (:func:`against`). Some of them are the
buyer's account: the same account that is refused on two ranges is not the fault of either, and the
same account that pays with another range proves the fault of the first one.

A range that was refused waits: a day, a week after the second buyer in a row, 30 days from the
third on; one finished order clears it. A range with a good rate fails now and then, so its first
unproven failure does not stop it. Neither does a failure that may have another cause.

Nothing is stored: the same rows give the same answer after a restart. Pure functions, no I/O."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import blake2b
from typing import Any

from app.suppliers.zovocard import direct as dr

GOOD = 0.9  # expected success from which a range is used first
RATE_WEIGHT = 20  # a published rate counts like this many orders of our own
UNKNOWN_RATE, UNKNOWN_WEIGHT = 0.75, 5
ACCOUNT_WINDOW = timedelta(days=3)  # orders of one account this close together are one story
PAUSES = (timedelta(days=1), timedelta(days=7), timedelta(days=30))
# supplier codes (parts of them) that speak against the card that was used
_HARD = ("checkout_blocked", "declin")
_SOFT = ("unpaid", "bind_failed")


def blocked_card(code: Any) -> bool:
    """The payment page or the bank refused the card itself: another range may work at once."""
    c = str(code or "").strip().lower()
    return any(k in c for k in _HARD)


def against(code: Any) -> bool:
    c = str(code or "").strip().lower()
    return blocked_card(c) or any(k in c for k in _SOFT)


@dataclass(frozen=True)
class Order:
    """One row of the supplier's order list, reduced to what is needed here."""

    product: str
    card_id: str
    phase: str  # done | failed
    code: str
    at: datetime
    who: str  # the buyer's account, as a one-way mark that lives only in memory


@dataclass(frozen=True)
class RangeResult:
    ok: int = 0
    bad: int = 0  # buyers whose failure speaks against the card
    account: int = 0  # failures put down to the buyer's account, not counted in ``bad``
    streak: int = 0  # buyers in a row since the last finished order
    hard: bool = False  # ... one of them was a refusal of the card itself
    proven_bad: bool = False  # ... and one of them paid with another range
    last_bad: datetime | None = None
    last_ok: datetime | None = None
    last_code: str = ""

    def paused_until(self, good: bool = False) -> datetime | None:
        sure = self.proven_bad or (self.hard and not good)
        level = self.streak if sure else self.streak - 1
        if level < 1 or self.last_bad is None:
            return None
        return self.last_bad + PAUSES[min(level, len(PAUSES)) - 1]


@dataclass(frozen=True)
class RangeBook:
    """What is known about the ranges when a card is chosen for one order."""

    results: Mapping[tuple[str, str], RangeResult] = field(default_factory=dict)
    # product -> range -> published rate, 0 to 1
    rates: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    opened: Mapping[str, str] = field(default_factory=dict)  # range -> its newest card's date
    failed: frozenset[str] = frozenset()  # ranges that failed this very order already
    strict: bool = False  # never one of ``failed``, not even as a last resort
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def of(self, product: str, bin6: str) -> RangeResult:
        return self.results.get((product, bin6), RangeResult())

    def rate(self, product: str, bin6: str) -> float | None:
        return self.rates.get(product, {}).get(bin6)

    def chance(self, product: str, bin6: str) -> float:
        """The expected share of orders that go through: the published rate, corrected by our own
        orders the more of them there are."""
        r, rate = self.of(product, bin6), self.rate(product, bin6)
        prior, n = (UNKNOWN_RATE, UNKNOWN_WEIGHT) if rate is None else (rate, RATE_WEIGHT)
        return (r.ok + prior * n) / (r.ok + r.bad + n)

    def good(self, product: str, bin6: str) -> bool:
        return self.chance(product, bin6) >= GOOD

    def waits_until(self, product: str, bin6: str) -> datetime | None:
        until = self.of(product, bin6).paused_until(self.good(product, bin6))
        return until if until is not None and until > self.now else None

    def waits(self, product: str, bin6: str) -> bool:
        """The range is not used now as long as another one is left."""
        return bin6 in self.failed or self.waits_until(product, bin6) is not None

    def tier(self, product: str, bin6: str) -> int:
        """0 = a good range, 1 = another one, 2 = it waits. A card of a tier is used, or opened,
        before the next tier is looked at."""
        if self.waits(product, bin6):
            return 2
        return 0 if self.good(product, bin6) else 1


def parse_orders(rows: Any) -> list[Order]:
    """The supplier's order rows; anything unreadable or unfinished is left out."""
    out: list[Order] = []
    for i, o in enumerate(rows if isinstance(rows, list) else []):
        if not isinstance(o, Mapping):
            continue
        cid, _ = dr.order_card(o)
        phase = dr.order_phase(o.get("status"))
        try:
            at = datetime.fromisoformat(str(o.get("created_at")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if cid is None or not cid.isdigit() or phase == "pending":
            continue
        code = re.sub(r"[^a-z0-9_]", "", str(o.get("last_error_code") or "").lower())[:48]
        at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
        # (our request id starts with the job, whatever the attempt: the same buyer too)
        job = str(o.get("client_request_id") or f"row-{i}")[:34]
        who = str(o.get("account_email") or job).strip().lower()
        mark = blake2b(who.encode(), digest_size=8).hexdigest()
        out.append(Order(str(o.get("product") or "gpt")[:16], cid, phase, code, at, mark))
    return out


def results(orders: Iterable[Order], bins: Mapping[str, str]) -> dict[tuple[str, str], RangeResult]:
    """``{(product, range): result}``. ``bins``: card id -> range (the order names only the id)."""
    known = [(o, bins[o.card_id]) for o in orders if bins.get(o.card_id)]
    known.sort(key=lambda x: x[0].at, reverse=True)
    buyers: dict[tuple[str, str], list[tuple[Order, str]]] = {}
    for o, bin6 in known:
        buyers.setdefault((o.product, o.who), []).append((o, bin6))

    def elsewhere(o: Order, bin6: str) -> str:
        """What the same buyer's orders with other ranges say: paid | refused | nothing."""
        near = [x for x, b in buyers[o.product, o.who]
                if b != bin6 and abs(x.at - o.at) <= ACCOUNT_WINDOW]  # fmt: skip
        if any(x.phase == "done" for x in near):
            return "paid"
        return "refused" if any(against(x.code) for x in near if x.phase == "failed") else "nothing"

    grouped: dict[tuple[str, str], list[Order]] = {}
    for o, bin6 in known:
        grouped.setdefault((o.product, bin6), []).append(o)
    out: dict[tuple[str, str], RangeResult] = {}
    for (product, bin6), mine in grouped.items():
        good = [o for o in mine if o.phase == "done"]
        bad = [o for o in mine if o.phase == "failed" and against(o.code)]
        others = {id(o): elsewhere(o, bin6) for o in bad}
        theirs = [o for o in bad if others[id(o)] != "refused"]
        last_ok = good[0].at if good else None
        row = [o for o in theirs if last_ok is None or o.at > last_ok]
        out[product, bin6] = RangeResult(
            ok=len(good),
            bad=len({o.who for o in theirs}),
            account=len(bad) - len(theirs),
            streak=len({o.who for o in row}),
            hard=any(blocked_card(o.code) for o in row),
            proven_bad=any(others[id(o)] == "paid" for o in row),
            last_bad=theirs[0].at if theirs else None,
            last_ok=last_ok,
            last_code=theirs[0].code if theirs else "",
        )
    return out


def newest(cards: Iterable[Any]) -> dict[str, str]:
    """Range -> when its newest card was opened (the supplier's ISO text, which sorts by time)."""
    out: dict[str, str] = {}
    for c in cards:
        if c.bin6 and c.created > out.get(c.bin6, ""):
            out[c.bin6] = c.created
    return out
