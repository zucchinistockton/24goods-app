"""What staff handed over for a manual order, every version of it (issue #259, ADR-093).

The order row keeps the current text and its first file (older clients read them there); the table
``order_deliveries`` keeps every version with all its files and is append-only. Staff update a
delivery by adding a version: the buyer sees the newest one and can still open the earlier ones.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit
from app.core.errors import InvalidState, NotFound, Validation
from app.models import Attachment, Message, Order, OrderDelivery, User
from app.modules.chat.messages import post_system
from app.modules.common.sitedefaults import add_months
from app.modules.common.views import attachment_view, iso
from app.modules.orders.events import add_event, snapshot

MAX_FILES = 10
DONE = ("delivered", "completed")


async def _versions(db: AsyncSession, order_ids: Iterable[uuid.UUID]) -> list[OrderDelivery]:
    return list(
        await db.scalars(
            select(OrderDelivery)
            .where(OrderDelivery.order_id.in_(list(order_ids)))
            .order_by(OrderDelivery.order_id, OrderDelivery.version.desc())
        )
    )


async def take_files(
    db: AsyncSession, order: Order, file_ids: Sequence[uuid.UUID], staff: User
) -> list[uuid.UUID]:
    """The files of a new version, in order. Only files the acting staff member uploaded or files
    an earlier version of this order already had: never a buyer's private chat upload (that would
    hand it to another buyer through the order), not even for admins."""
    ids = list(dict.fromkeys(file_ids))
    if len(ids) > MAX_FILES:
        raise Validation(f"at most {MAX_FILES} files")
    if not ids:
        return []
    had = {i for d in await _versions(db, [order.id]) for i in d.file_ids}
    rows = {
        a.id: a
        for a in await db.scalars(
            select(Attachment).where(
                Attachment.id.in_(ids), Attachment.tenant_id == order.tenant_id
            )
        )
    }
    for i in ids:
        a = rows.get(i)
        own = (
            a is not None and a.owner_id == staff.id and a.purpose in ("chat", "delivery")
        ) or i in had
        if a is None or a.deleted_at is not None or not own:
            raise NotFound("Attachment not found")
        a.purpose = "delivery"
    return ids


async def add_version(
    db: AsyncSession,
    order: Order,
    text: str | None,
    file_ids: list[uuid.UUID],
    staff: User,
    *,
    at: datetime | None = None,
) -> int:
    """Store the next version and make it the order's current delivery. The caller holds the order
    lock and commits."""
    body = (text or "").strip() or None
    if body is None and not file_ids:
        raise Validation("a delivery needs a text or a file", code="delivery_empty")
    versions = await _versions(db, [order.id])
    no = versions[0].version + 1 if versions else 1
    db.add(
        OrderDelivery(
            tenant_id=order.tenant_id,
            order_id=order.id,
            version=no,
            text=body,
            file_ids=file_ids,
            created_by=staff.id,
            created_at=at or datetime.now(timezone.utc),
        )
    )
    order.manual_delivery_text = body
    order.manual_delivery_attachment_id = file_ids[0] if file_ids else None
    return no


async def current_files(db: AsyncSession, order: Order) -> list[uuid.UUID]:
    versions = await _versions(db, [order.id])
    if versions:
        return list(versions[0].file_ids)
    return [order.manual_delivery_attachment_id] if order.manual_delivery_attachment_id else []


async def update(
    db: AsyncSession,
    order: Order,
    text: str | None,
    file_ids: Sequence[uuid.UUID],
    staff: User,
    ip: str | None,
) -> Message | None:
    """Staff change what was delivered; ``order`` is locked by the caller. Commits."""
    if order.kind != "goods" or order.delivery_mode != "manual" or order.status not in DONE:
        raise InvalidState("Only a delivered manual order can be updated")
    before = snapshot(order)
    files = await take_files(db, order, file_ids, staff)
    no = await add_version(db, order, text, files, staff)
    order.version += 1
    await add_event(
        db, order, order.status, order.status, actor_id=staff.id, reason=f"delivery_updated v{no}"
    )
    await audit(
        db,
        tenant_id=order.tenant_id,
        action="order.delivery_updated",
        actor_id=staff.id,
        actor_role=staff.role,
        target=f"order:{order.id}",
        before=before,
        after=snapshot(order),
        ip=ip,
        # never the text: it can hold a login
        detail={"version": no, "chars": len(text or ""), "files": len(files)},
    )
    msg = await post_system(
        db,
        tenant_id=order.tenant_id,
        conversation_id=order.conversation_id,
        event="delivery_updated",
        order_id=str(order.id),
    )
    await db.commit()
    return msg


def period_end(start: datetime, hours: int | None, months: int | None) -> datetime | None:
    """The end of an after-sales period chosen by staff; 0 hours = no after-sales service."""
    if months is not None:
        return add_months(start, months)
    return start + timedelta(hours=hours) if hours else None


def remember_period(order: Order, hours: int | None, months: int | None) -> None:
    """Keep the chosen period with the order's terms: everything else reads it there. An order from
    before the terms (v8) stays without them: half a set would hide the product's own."""
    if order.terms is None:
        return
    order.terms = {
        **order.terms,
        "after_sales_hours": None if months is not None else hours,
        "after_sales_months": months,
    }


async def set_period(
    db: AsyncSession,
    order: Order,
    hours: int | None,
    months: int | None,
    staff: User,
    ip: str | None,
) -> None:
    """Change the after-sales period of a delivered order, counted from its delivery. Commits."""
    if order.kind != "goods" or order.status not in DONE or order.delivered_at is None:
        raise InvalidState("Only a delivered order has an after-sales period")
    before, old = snapshot(order), order.after_sales_until
    order.after_sales_until = period_end(order.delivered_at, hours, months)
    remember_period(order, hours, months)
    order.version += 1
    await add_event(
        db, order, order.status, order.status, actor_id=staff.id, reason="after_sales_period"
    )
    await audit(
        db,
        tenant_id=order.tenant_id,
        action="order.after_sales_period",
        actor_id=staff.id,
        actor_role=staff.role,
        target=f"order:{order.id}",
        before=before,
        after=snapshot(order),
        ip=ip,
        detail={
            "old_until": iso(old),
            "new_until": iso(order.after_sales_until),
            "hours": hours,
            "months": months,
        },
    )
    await db.commit()


async def views(db: AsyncSession, orders: Sequence[Order]) -> dict[uuid.UUID, dict[str, Any]]:
    """``manual_delivery`` of each order that has one. The earlier versions come only with a single
    order (its page), a list carries the newest version."""
    have = [
        o
        for o in orders
        if o.delivery_mode == "manual"
        and (o.manual_delivery_text or o.manual_delivery_attachment_id)
    ]
    if not have:
        return {}
    rows: dict[uuid.UUID, list[OrderDelivery]] = {}
    for d in await _versions(db, [o.id for o in have]):
        rows.setdefault(d.order_id, []).append(d)
    ids = {i for ds in rows.values() for d in ds for i in d.file_ids}
    ids |= {o.manual_delivery_attachment_id for o in have if o.manual_delivery_attachment_id}
    atts = (
        {a.id: a for a in await db.scalars(select(Attachment).where(Attachment.id.in_(ids)))}
        if ids
        else {}
    )

    def files(file_ids: Sequence[uuid.UUID]) -> list[dict[str, Any]]:
        found = (attachment_view(atts.get(i)) for i in file_ids)
        return [v for v in found if v is not None]

    out: dict[uuid.UUID, dict[str, Any]] = {}
    for o in have:
        versions = rows.get(o.id, [])
        first = o.manual_delivery_attachment_id
        now = files(versions[0].file_ids if versions else [first] if first else [])
        out[o.id] = {
            "text": o.manual_delivery_text,
            "attachment": attachment_view(atts.get(first)) if first else None,
            "files": now,
            "version": versions[0].version if versions else 1,
            # set once there is a newer version than the first one
            "updated_at": iso(versions[0].created_at) if len(versions) > 1 else None,
            "history": [
                {
                    "version": d.version,
                    "text": d.text,
                    "files": files(d.file_ids),
                    "created_at": iso(d.created_at),
                }
                for d in versions[1:]
            ]
            if len(orders) == 1
            else [],
        }
    return out
