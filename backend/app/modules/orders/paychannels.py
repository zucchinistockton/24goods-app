"""Which payment channels an order or checkout may use (issue #132 §1, ADR-063).

A product may narrow the shop's enabled channels to a list (``products.pay_channels``; ``NULL`` =
no restriction). An order inherits its product's list, a checkout the intersection of its
members' lists. Staff may narrow one order further (``orders.pay_channels``, ADR-092). The product's
list is read at pay time: staff changing it also governs unpaid orders.
Every payment-initiation path calls :func:`require` with :func:`for_products` /
:func:`for_target`, so a request that skips the buyer UI's filtering is refused just the same.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ChannelConflictInCart, ChannelNotAllowed
from app.models import Order, Product
from app.modules.payments.channels import highest_rate, intersect


async def for_products(
    db: AsyncSession, tenant_id: uuid.UUID, product_ids: Iterable[uuid.UUID | None]
) -> frozenset[str] | None:
    """The channels all these products allow; ``None`` = none of them restricts."""
    ids = {pid for pid in product_ids if pid is not None}
    if not ids:
        return None
    rows = await db.scalars(
        select(Product.pay_channels).where(Product.id.in_(ids), Product.tenant_id == tenant_id)
    )
    return intersect(rows)


async def for_orders(
    db: AsyncSession, tenant_id: uuid.UUID, orders: Iterable[Order]
) -> frozenset[str] | None:
    """The channels all these orders allow: their products' lists and their own (ADR-092)."""
    rows = list(orders)
    base = await for_products(db, tenant_id, [o.product_id for o in rows])
    return intersect([base, *(o.pay_channels for o in rows)])


async def for_target(
    db: AsyncSession, tenant_id: uuid.UUID, target: str, ident: uuid.UUID
) -> frozenset[str] | None:
    """The allow-list of an order (``target="order"``) or a checkout's members."""
    col = Order.checkout_id if target == "checkout" else Order.id
    rows = await db.scalars(select(Order).where(col == ident, Order.tenant_id == tenant_id))
    return await for_orders(db, tenant_id, rows)


def narrow(
    settings: dict[str, Any] | None, product: frozenset[str] | None, wanted: list[str] | None
) -> tuple[list[str] | None, int]:
    """A limit set by staff for one order or offer (ADR-092): ``(the list to store, the highest fee
    rate among what is left)``. It can only narrow the product's list; 422 when nothing that is
    switched on would be left, because then nobody could pay."""
    chosen = sorted(set(wanted)) if wanted else None
    rate = highest_rate(settings, intersect([product, chosen]))
    if rate is None:
        raise ChannelConflictInCart("No payment method would be left", code="no_channel_left")
    return chosen, rate


def require_common(allow: frozenset[str] | None) -> None:
    """Refuse items that share no payment channel (422): they are checked out separately."""
    if allow is not None and not allow:
        raise ChannelConflictInCart(
            "These items have no payment method in common; check them out separately"
        )


def require(channel: str, allow: frozenset[str] | None) -> None:
    """Refuse a channel the item(s) do not allow (422)."""
    require_common(allow)
    if allow is None or channel in allow:
        return
    raise ChannelNotAllowed(
        "This item cannot be paid with this payment method",
        extra={"allowed": ",".join(sorted(allow))},
    )
