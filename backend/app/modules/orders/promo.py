"""A promo code on an order that is not paid yet (issue #257, ADR-092).

Before this, a buyer who forgot the code had to cancel the order and place it again. The rules are
those of a code given at order creation; the amount is computed here, never by the client.

Lock order: order -> promo row, as on settlement and cancellation. A code that is refused rolls
everything back, so the code the order had before stays.

A payment page opened for the old amount stays payable at the gateway. Paying it lands the order in
``manual_review`` (amount_changed), exactly as after a price change by staff: the buyer app says so
before it sends the code. While a payment's state is unknown the code is refused.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit
from app.core.errors import Conflict, InvalidState
from app.core.features import require_feature
from app.core.money import fmt
from app.core.resources import Resources
from app.core.scoped import get_scoped
from app.models import Message, Order, Payment, PaymentAttempt, Product, User
from app.modules.chat.messages import post_system
from app.modules.content.site import tenant_settings
from app.modules.orders import paychannels
from app.modules.orders.events import add_event, snapshot
from app.modules.payments import usdt as usdt_svc
from app.modules.payments.channels import channel_by_id, fee_whole, rate_for, split_amount
from app.modules.promo import service as promo_svc
from app.modules.promo.service import PromoError, PromoLine, accepts_code


async def _require_open(db: AsyncSession, order: Order) -> None:
    if order.status != "pending_payment":
        raise InvalidState("Order is not awaiting payment")
    if order.expires_at is not None and order.expires_at <= datetime.now(timezone.utc):
        raise InvalidState("Order has expired")
    if not accepts_code(order):
        raise PromoError("promo_not_for_order", "This order does not take a promo code")
    if await db.scalar(select(Payment.id).where(Payment.order_id == order.id)):
        raise InvalidState("A payment was already received for this order")
    unsure = await db.scalar(
        select(func.count(PaymentAttempt.id)).where(
            PaymentAttempt.tenant_id == order.tenant_id,
            PaymentAttempt.local_ref == order.order_no,
            PaymentAttempt.status.in_(("preparing", "unknown")),
        )
    )
    if unsure:
        raise Conflict("A payment of this order is being checked", code="promo_payment_open")


async def change_code(
    db: AsyncSession, res: Resources, order: Order, user: User, code: str | None, ip: str | None
) -> Message | None:
    """Put ``code`` on the order (locked by the caller), or take its code off with ``None``.
    Commits."""
    await _require_open(db, order)
    ts = await tenant_settings(db, order.tenant_id)
    old = {
        "old_subtotal_minor": order.subtotal_minor,
        "old_fee_minor": order.fee_minor,
        "old_fee_permille": order.fee_permille,
        "old_fee_waived": order.fee_waived,
        "old_discount_minor": order.discount_minor,
        "old_markup_minor": order.reseller_markup_minor,
        "old_promo": str(order.promo_code_id) if order.promo_code_id else None,
    }
    before, old_minor = snapshot(order), order.amount_minor
    had = order.promo_code_id is not None
    if not had and code is None:
        return None
    if had:
        await promo_svc.release(db, order_id=order.id, tenant_id=order.tenant_id, expect=True)
    ev = None
    product = await get_scoped(db, Product, order.product_id, order.tenant_id)
    if code is not None:
        require_feature(ts, "promo_codes")
        if product is None:
            raise PromoError("promo_not_applicable")
        ev = await promo_svc.evaluate(
            db,
            tenant_id=order.tenant_id,
            user=user,
            code=code,
            lines=[
                PromoLine(product.id, product.category, order.subtotal_minor, product.final_price)
            ],
            currency=order.currency,
            lock=True,
        )
    discount, waived = (ev.discount_minor, ev.no_fee) if ev is not None else (0, False)
    # a final-price product (ADR-093) has no fee with or without a code
    final = product.final_price if product is not None else False
    waived = waived or final or (old["old_fee_waived"] is True and not had)
    allow = await paychannels.for_orders(db, order.tenant_id, [order])
    cfg = channel_by_id(ts, order.channel, allow)  # the chosen channel's rate, else the first one's
    permille = rate_for(cfg.permille, waived)
    fee, total = split_amount(order.subtotal_minor, permille, discount, fee_whole(ts))
    order.discount_minor = discount
    order.promo_code_id = ev.promo.id if ev is not None else None
    order.fee_waived = waived
    order.fee_permille, order.fee_minor, order.amount_minor = permille, fee, total
    order.version += 1
    order.channel = None  # payment pages opened for the old amount no longer match
    if ev is not None:
        await promo_svc.reserve(db, ev, user, order_id=order.id, ip=ip)
    await add_event(
        db,
        order,
        order.status,
        order.status,
        actor_id=user.id,
        reason=f"{'promo_applied' if ev else 'promo_removed'} {fmt(old_minor)} -> {fmt(total)}",
    )
    detail: dict[str, Any] = {
        **old,
        "promo": str(ev.promo.id) if ev is not None else None,
        "new_discount_minor": discount,
        "fee_waived": waived,
    }
    await audit(
        db,
        tenant_id=order.tenant_id,
        action="order.promo_changed",
        actor_id=user.id,
        actor_role=user.role,
        target=f"order:{order.id}",
        before=before,
        after=snapshot(order),
        ip=ip,
        detail=detail,
    )
    msg = None
    if total != old_minor:
        msg = await post_system(
            db,
            tenant_id=order.tenant_id,
            conversation_id=order.conversation_id,
            event="price_changed",
            order_id=str(order.id),
            amount=fmt(total),
            old_amount=fmt(old_minor),
            currency=order.currency,
            version=order.version,
        )
    await usdt_svc.drop_attempt(res, order.order_no)
    await db.commit()
    return msg
