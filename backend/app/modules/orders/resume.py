"""Lift the hold the procurement put on an order, so its job can run again."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit
from app.core.errors import InvalidState
from app.models import Order, ProcurementJob, User
from app.modules.orders.admin import _checkout_left_review, hold_reason, lock_for_release
from app.modules.orders.events import add_event, snapshot


async def resume_order(db: AsyncSession, job: ProcurementJob, actor: User, ip: str | None) -> Order:
    """The order must be ``paid`` for the engine and for delivery. A hold the procurement itself
    caused (``procurement_failed``) is lifted here; any other hold stays with its own flow. The
    caller holds the job lock (job set -> order is the lock order everywhere, L4)."""
    order = await lock_for_release(db, job.order_id, job.tenant_id)
    if order.status == "paid":
        return order
    if order.status != "manual_review":
        raise InvalidState(
            f"The order is {order.status}", code="order_not_open", extra={"status": order.status}
        )
    reason, _kind = await hold_reason(db, order)
    if reason != "procurement_failed":
        raise InvalidState("The order is held for another reason", code="order_held")
    before = snapshot(order)
    order.status = "paid"
    order.version += 1
    await add_event(
        db, order, "manual_review", "paid", actor_id=actor.id, reason="procurement_resumed"
    )
    await _checkout_left_review(db, order, actor, ip)
    await audit(
        db,
        tenant_id=order.tenant_id,
        action="order.procurement_resumed",
        actor_id=actor.id,
        actor_role=actor.role,
        target=f"order:{order.id}",
        before=before,
        after=snapshot(order),
        detail={"job_id": str(job.id)},
        ip=ip,
    )
    return order
