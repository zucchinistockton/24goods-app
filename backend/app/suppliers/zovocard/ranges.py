"""How well each card range (BIN) works, and what that means for the next order (ADR-098).

Until 2027-01-02 the order of the ranges was a fixed list: a range whose cards ChatGPT's checkout
had started to block was used again for the next order. Now the supplier's own order list
(``GET /gpt-direct/orders``, the latest 200) says which range worked for which product:

* a failure that speaks against the card (:func:`against`) makes the range wait: a day after the
  first, a week after the second in a row, 30 days from the third on. One finished order clears it.
  A failure that may have another cause (no charge seen, a card that could not be connected) counts
  from the second in a row. Everything else (the buyer's account, a captcha, the supplier's network)
  says nothing about the range and is not counted;
* a range with :data:`PROVEN_OK` finished orders and 90 % success is *proven*.

Nothing is stored: the same rows give the same answer after a restart. Pure functions, no I/O."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from app.suppliers.zovocard import direct as dr

PROVEN_OK = 3
PROVEN_RATE = 0.9
WEAK_RATE = 0.8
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


@dataclass(frozen=True)
class RangeResult:
    ok: int = 0
    bad: int = 0  # failures that speak against the card
    streak: int = 0  # ... in a row since the last finished order
    hard: bool = False  # one of them was a refusal of the card itself
    last_bad: datetime | None = None
    last_ok: datetime | None = None
    last_code: str = ""

    @property
    def rate(self) -> float:
        return self.ok / (self.ok + self.bad) if self.ok + self.bad else 0.0

    @property
    def proven(self) -> bool:
        return self.ok >= PROVEN_OK and self.rate >= PROVEN_RATE

    @property
    def weak(self) -> bool:
        return self.ok + self.bad >= PROVEN_OK and self.rate < WEAK_RATE

    @property
    def paused_until(self) -> datetime | None:
        level = self.streak if self.hard else self.streak - 1
        if level < 1 or self.last_bad is None:
            return None
        return self.last_bad + PAUSES[min(level, len(PAUSES)) - 1]


@dataclass(frozen=True)
class RangeBook:
    """What is known about the ranges when a card is chosen for one order."""

    results: Mapping[tuple[str, str], RangeResult] = field(default_factory=dict)
    opened: Mapping[str, str] = field(default_factory=dict)  # range -> its newest card's date
    failed: frozenset[str] = frozenset()  # ranges that failed this very order already
    strict: bool = False  # never one of ``failed``, not even as a last resort
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def of(self, product: str, bin6: str) -> RangeResult:
        return self.results.get((product, bin6), RangeResult())

    def waits(self, product: str, bin6: str) -> bool:
        """The range is not used now as long as another one is left."""
        until = self.of(product, bin6).paused_until
        return bin6 in self.failed or (until is not None and until > self.now)

    def any_waits(self, product: str) -> bool:
        return bool(self.failed) or any(self.waits(x, b) for x, b in self.results if x == product)


def parse_orders(rows: Any) -> list[Order]:
    """The supplier's order rows; anything unreadable or unfinished is left out."""
    out: list[Order] = []
    for o in rows if isinstance(rows, list) else []:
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
        out.append(Order(str(o.get("product") or "gpt")[:16], cid, phase, code, at))
    return out


def results(orders: Iterable[Order], bins: Mapping[str, str]) -> dict[tuple[str, str], RangeResult]:
    """``{(product, range): result}``. ``bins``: card id -> range (the order names only the id)."""
    grouped: dict[tuple[str, str], list[Order]] = {}
    for o in orders:
        if bin6 := bins.get(o.card_id):
            grouped.setdefault((o.product, bin6), []).append(o)
    out: dict[tuple[str, str], RangeResult] = {}
    for key, mine in grouped.items():
        mine.sort(key=lambda o: o.at, reverse=True)
        good = [o for o in mine if o.phase == "done"]
        bad = [o for o in mine if o.phase == "failed" and against(o.code)]
        last_ok = good[0].at if good else None
        row = [o for o in bad if last_ok is None or o.at > last_ok]
        out[key] = RangeResult(
            ok=len(good),
            bad=len(bad),
            streak=len(row),
            hard=any(blocked_card(o.code) for o in row),
            last_bad=bad[0].at if bad else None,
            last_ok=last_ok,
            last_code=bad[0].code if bad else "",
        )
    return out


def newest(cards: Iterable[Any]) -> dict[str, str]:
    """Range -> when its newest card was opened (the supplier's ISO text, which sorts by time)."""
    out: dict[str, str] = {}
    for c in cards:
        if c.bin6 and c.created > out.get(c.bin6, ""):
            out[c.bin6] = c.created
    return out
