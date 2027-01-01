"""One open order per identical buy-now (issue #190).

On 2026-12-18 two buyers each created a second order for the same offer about 90 s after the
first: checkout felt stuck (issue #191), they went back and tapped Place Order again, and could then
have paid both. Now an identical buy-now while the first order is still unpaid returns THAT order
(idempotent re-entry, not a refusal: a buyer who went back still reaches a working pay page).

"Identical" is everything that shapes the order: tenant, buyer, storefront, product, variant, qty,
the normalised buyer input, the promo code, the support-sharing consent and, for a direct order,
the account session itself. A different account session or a different input is a different order
and is created as before. The key is an HMAC, so Redis never holds a session or an input in clear.

The list price is never reused silently: the list unit price at creation is stored next to the
order id and compared with today's (server-side) price; a change means a new order at the new price.
Other parts of the amount (a promo's discount, a direct upgrade quote) keep their value from when
the order was created; that amount is still the server's, and the order was payable anyway. A direct
order older than ``DIRECT_FRESH`` is handed back only after a fresh vendor pre-check.
Redis is only an index. The order is re-read under the buyer's tenant and identity and must still
be ``pending_payment`` with time left to pay; anything else creates a new order. A Redis outage
falls back to the old behaviour (a new order), never to an error.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models import Order, PromoCode, User

log = logging.getLogger("app.orders")

PREFIX = "order:open:"
# a reused order must leave the buyer time to pay; closer to expiry a fresh order is better
MIN_LEFT = timedelta(minutes=3)
# a direct order older than this is re-checked at the vendor before it is handed back
DIRECT_FRESH = timedelta(minutes=5)


def _secret(settings: Settings) -> bytes | None:
    try:
        return hashlib.sha256(b"order-reuse\x00" + settings.quote_key()).digest()
    except (ValueError, TypeError):
        return None


def digest(settings: Settings, parts: list[Any]) -> str | None:
    """HMAC of ``parts`` with the shop's own secret (``None`` without one): lets Redis be an index
    of things it must not hold in clear, such as an account session."""
    secret = _secret(settings)
    if secret is None:
        return None
    msg = "\x1f".join("" if p is None else str(p) for p in parts)
    return hmac.new(secret, msg.encode(), hashlib.sha256).hexdigest()


def key(settings: Settings, buyer: User, parts: list[Any]) -> str | None:
    """The Redis key for this exact buy-now, or ``None`` when reuse is off or has no secret."""
    if not settings.order_reuse_open:
        return None
    out = digest(settings, ["v1", buyer.tenant_id, buyer.id, *parts])
    return PREFIX + out if out else None


async def find(
    db: AsyncSession, redis: Any, k: str | None, buyer: User, unit_minor: int
) -> Order | None:
    """The buyer's still-payable order for this exact buy-now, if any."""
    if k is None or redis is None:
        return None
    try:
        raw = await redis.get(k)
    except Exception:  # an index outage must never block a purchase
        log.warning("order reuse lookup failed")
        return None
    if not raw:
        return None
    oid_s, _, unit_s = (raw.decode() if isinstance(raw, bytes) else str(raw)).partition("|")
    try:
        oid = uuid.UUID(oid_s)
    except ValueError:
        return None
    if unit_s != str(unit_minor):
        return None  # the price changed since: never reuse an order at the old price
    order = await db.scalar(
        select(Order).where(
            Order.id == oid,
            Order.tenant_id == buyer.tenant_id,  # tenant filter first, then identity
            Order.buyer_id == buyer.id,
        )
    )
    if order is None or order.status != "pending_payment":
        return None
    left = (order.expires_at - datetime.now(timezone.utc)) if order.expires_at else None
    if left is None or left < MIN_LEFT:
        return None
    return order


async def same_code(db: AsyncSession, order: Order, asked: str | None) -> bool:
    """The order still holds the promo code this buy-now asks for. A buy-now without a code may get
    an order that has one: the buyer added it there and pays less."""
    code = (asked or "").strip().upper()
    if not code:
        return True
    if order.promo_code_id is None:
        return False
    held = await db.scalar(
        select(PromoCode.code).where(
            PromoCode.id == order.promo_code_id, PromoCode.tenant_id == order.tenant_id
        )
    )
    return held == code


def stale_check(order: Order) -> bool:
    """True when a direct order is old enough that the vendor account must be checked again."""
    created = order.created_at
    return created is None or datetime.now(timezone.utc) - created >= DIRECT_FRESH


async def remember(redis: Any, k: str | None, order: Order, unit_minor: int) -> None:
    """Index the new order until it expires (best effort)."""
    if k is None or redis is None or order.expires_at is None:
        return
    ttl = int((order.expires_at - datetime.now(timezone.utc)).total_seconds())
    if ttl <= 0:
        return
    try:
        await redis.set(k, f"{order.id}|{unit_minor}", ex=ttl)
    except Exception:  # best effort
        log.warning("order reuse index write failed")
