"""Which source of a paid direct order goes first (ADR-096, ADR-097).

The configured priority is the base order. Two things move a source:

* **Behind the others** after :data:`STREAK_LIMIT` orders in a row that failed there without a
  charge, per supplier and vendor product. The streak has no time window: a shop with a few orders
  a day would never fill one. After the pause (:data:`PAUSES_S`) the source is back in its place,
  and one more failure sends it behind again, for longer, at most a day: the first choice is asked
  again at least daily. One finished order clears everything.
* **ZZSHU first** during a promotion in which its orders cost no points: the funding setting
  ``zzshu_first`` (``off``, ``on`` with an optional last day, or ``auto`` = while its last finished
  order cost nothing).

A source is never removed here: one that is behind still gets the order when nothing else is left.

A card whose checkout the vendor blocked is remembered per product and not used for it again
(:func:`block_card`).

State lives in Redis under ``rl:proc:*``; without Redis the configured order stands.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

log = logging.getLogger("app.procurement.routing")

STREAK_LIMIT = 3
STREAK_TTL_S = 60 * 86400
PAUSES_S = (6 * 3600, 12 * 3600, 86400)
CARD_BLOCKED = frozenset({"checkout_blocked"})  # vendor codes that speak against the card used
BLOCKED_TTL_S = 30 * 86400
BLOCKED_MAX = 50
PROMO_FRESH = timedelta(days=3)  # ``auto``: how long one free order proves a promotion


def product_of(params: Mapping[str, Any] | None) -> str:
    return str((params or {}).get("product") or "gpt")


def streak_key(supplier_id: uuid.UUID, product: str) -> str:
    return f"rl:proc:pcf:{supplier_id}:{product}"


def pause_key(supplier_id: uuid.UUID, product: str) -> str:
    return f"rl:proc:cool:{supplier_id}:{product}"


def blocked_key(supplier_id: uuid.UUID, product: str) -> str:
    return f"rl:proc:cardblock:{supplier_id}:{product}"


async def failed(redis: Any, supplier_id: uuid.UUID, product: str) -> tuple[int, int] | None:
    """One more order failed there. ``(failures in a row, pause in seconds)`` when this failure put
    the source behind the others, else None."""
    key, pause = streak_key(supplier_id, product), pause_key(supplier_id, product)
    try:
        n = int(await redis.incr(key))
        await redis.expire(key, STREAK_TTL_S)
        if n < STREAK_LIMIT:
            return None
        secs = PAUSES_S[min(n - STREAK_LIMIT, len(PAUSES_S) - 1)]
        fresh = await redis.get(pause) is None
        await redis.set(pause, str(n), ex=secs)
        return (n, secs) if fresh else None
    except Exception as exc:  # Redis down: nothing is moved, the switch itself still works
        log.warning("failure streak not counted error=%s", type(exc).__name__)
        return None


async def worked(redis: Any, supplier_id: uuid.UUID, product: str) -> bool:
    """An order was finished there. True when that ends a streak that had moved the source."""
    key = streak_key(supplier_id, product)
    try:
        was = int(await redis.get(key) or 0)
        await redis.delete(key, pause_key(supplier_id, product))
        return was >= STREAK_LIMIT
    except Exception as exc:
        log.warning("failure streak not cleared error=%s", type(exc).__name__)
        return False


async def blocked_cards(redis: Any, supplier_id: uuid.UUID, product: str) -> frozenset[str]:
    """Cards (vendor ids) whose checkout for ``product`` was blocked in the last 30 days."""
    try:
        raw = await redis.get(blocked_key(supplier_id, product))
    except Exception:
        return frozenset()
    text = raw.decode() if isinstance(raw, bytes) else str(raw or "")
    return frozenset(c for c in text.split(",") if c)


async def block_card(redis: Any, supplier_id: uuid.UUID, product: str, card_id: str) -> None:
    ids = [*sorted(await blocked_cards(redis, supplier_id, product) - {card_id}), card_id]
    try:
        key = blocked_key(supplier_id, product)
        await redis.set(key, ",".join(ids[-BLOCKED_MAX:]), ex=BLOCKED_TTL_S)
    except Exception as exc:
        log.warning("blocked card not kept error=%s", type(exc).__name__)


async def unblock_cards(
    redis: Any, supplier_id: uuid.UUID, product: str, cards: Iterable[str]
) -> None:
    """The cards were not the cause after all: they may pay for ``product`` again."""
    try:
        left = sorted(await blocked_cards(redis, supplier_id, product) - set(cards))
        key = blocked_key(supplier_id, product)
        if left:
            await redis.set(key, ",".join(left), ex=BLOCKED_TTL_S)
        else:
            await redis.delete(key)
    except Exception as exc:
        log.warning("blocked cards not released error=%s", type(exc).__name__)


async def behind(redis: Any, supplier_id: uuid.UUID, product: str) -> bool:
    try:
        return await redis.get(pause_key(supplier_id, product)) is not None
    except Exception:
        return False


def promotion(
    funding: Mapping[str, Any], supplier: Mapping[str, Any] | None, now: datetime | None = None
) -> bool:
    """Is ZZSHU to go first now? ``funding``: the tenant's funding settings; ``supplier``: the
    ``settings`` of the ZZSHU row, where the last finished order's points are kept."""
    now = now or datetime.now(timezone.utc)
    mode = funding.get("zzshu_first")
    if mode == "on":
        until = funding.get("zzshu_first_until")
        return not until or now.date().isoformat() <= str(until)
    if mode != "auto":
        return False
    s = supplier or {}
    try:
        at = datetime.fromisoformat(str(s.get("order_points_at")))
    except ValueError:
        return False
    at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    return s.get("order_points") == 0 and now - at <= PROMO_FRESH


async def arrange(redis: Any, rows: list[Any], first: Callable[[Any], bool]) -> list[Any]:
    """``rows`` (offers in configured order) as they are to be tried. Stable within each group."""
    rank: dict[tuple[uuid.UUID, str], int] = {}
    for r in rows:
        key = (r.supplier_id, product_of(r.params))
        if key not in rank:
            rank[key] = 2 if await behind(redis, *key) else 0 if first(r) else 1
    return sorted(rows, key=lambda r: rank[(r.supplier_id, product_of(r.params))])
