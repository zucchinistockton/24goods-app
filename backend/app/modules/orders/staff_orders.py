"""Staff orders (issue #264, ADR-095): staff activate a product for a customer who paid elsewhere.

Everything a customer's order goes through stays: the account check before the order exists, the
sealed credential, the supplier task with its own retry rules, events and audit. Only the payment
differs: the money was received OUTSIDE the shop, so the order is settled at once on the channel
``offline`` with the amount staff name (0 = an own test or a gift).

Spending is bounded by four rules: one ``key`` is one order, for ever (its id derives from the key);
the same account and option twice within a day needs ``again``; hourly and daily limits; and the
staff are told about every order. Nothing here ever returns or logs the customer's credential.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from statistics import median
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import notify_tg
from app.core.audit import audit
from app.core.errors import Conflict, InvalidState, NotFound, Validation
from app.core.i18n import pick
from app.core.money import MoneyError, fmt, parse_amount
from app.core.ratelimit import enforce
from app.core.resources import Resources
from app.models import (
    Order,
    ProcurementJob,
    Product,
    ProductVariant,
    SupplierAccount,
    SupplierOffer,
    User,
)
from app.modules.catalog import variants
from app.modules.catalog.service import get_active_product
from app.modules.common.views import iso
from app.modules.orders import direct, service
from app.modules.payments.channels import OFFLINE
from app.modules.payments.settle import apply_sold, settle_member

log = logging.getLogger("app.orders.staff")

_NAMESPACE = uuid.UUID("0d6a1c52-51c8-4f0e-8a3e-7b1f5f2f9c64")
PER_HOUR, PER_DAY = (20, 3600), (60, 86400)
SAME_ACCOUNT_S = 24 * 3600
MAX_ACCOUNT_CHARS = 200_000
BUSY_S, WAIT_TURNS, WAIT_TURN_S = 90, 180, 0.25  # longer than an account check can take (40 s)
# what a customer has to give, by the product the supplier is asked for
NEEDS = {
    "telegram": "Telegram user name",
    "gpt": "ChatGPT session (the JSON of chatgpt.com/api/auth/session)",
    "gemini": "Google sign-in export (JSON of the cookie extension)",
    "claude": "Claude session key",
    "grok": "Grok session",
}
ENDED = frozenset({"delivered", "completed", "refunded", "cancelled", "expired"})


class CheckIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: uuid.UUID
    variant_id: uuid.UUID | None = None
    # never echoed: a validation error would otherwise carry it into an answer or a log
    account: str = Field(min_length=1, max_length=MAX_ACCOUNT_CHARS, repr=False)


class StaffOrderIn(CheckIn):
    key: str = Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")  # one key = one order
    received: str | None = Field(default=None, max_length=16)  # None = the shop's price
    method: str = Field(default="", max_length=40)  # how the customer paid, in words
    customer: str = Field(default="", max_length=80)
    note: str = Field(default="", max_length=200)
    again: bool = False  # the same account and option once more within a day

    @field_validator("method", "customer", "note")
    @classmethod
    def _one_line(cls, v: str) -> str:
        return " ".join(v.split())


def _amount(raw: str | None, price: int) -> int:
    if raw is None:
        return price
    if raw.strip() in ("0", "0.0", "0.00"):
        return 0
    try:
        return parse_amount(raw)
    except MoneyError as exc:
        raise Validation(f"received: {exc}", code="bad_amount") from None


async def _target(
    db: AsyncSession, staff: User, product_id: uuid.UUID, variant_id: uuid.UUID | None
) -> tuple[Product, ProductVariant | None]:
    product = await get_active_product(db, product_id)
    if product.delivery_mode != "upstream_direct":
        raise Validation(
            "Only products a supplier activates on the customer's account can be ordered here",
            code="not_direct",
        )
    return product, await variants.resolve(db, staff.tenant_id, product, variant_id)


async def products(db: AsyncSession, staff: User) -> list[dict[str, Any]]:
    """What can be ordered: each option with its price and what the customer has to give."""
    rows = (
        await db.execute(
            select(Product, ProductVariant, SupplierOffer.params, SupplierOffer.last_check_ok)
            .join(SupplierOffer, SupplierOffer.product_id == Product.id)
            .join(SupplierAccount, SupplierAccount.id == SupplierOffer.supplier_id)
            .outerjoin(ProductVariant, ProductVariant.id == SupplierOffer.variant_id)
            .where(
                Product.tenant_id == staff.tenant_id,
                Product.status == "active",
                Product.delivery_mode == "upstream_direct",
                SupplierOffer.kind == "direct",
                SupplierOffer.enabled.is_(True),
                SupplierAccount.enabled.is_(True),
            )
            .order_by(Product.category, Product.group_sort, Product.id, ProductVariant.sort)
        )
    ).all()
    out: dict[tuple[uuid.UUID, uuid.UUID | None], dict[str, Any]] = {}
    for p, v, params, ok in rows:
        if v is not None and v.status != "active":
            continue
        vendor = str((params or {}).get("product") or "")
        item = out.setdefault(
            (p.id, v.id if v else None),
            {
                "product_id": str(p.id),
                "variant_id": str(v.id) if v else None,
                "product": pick(p.title_i18n, "en"),
                "option": pick(v.name_i18n, "en") if v else None,
                "option_zh": pick(v.name_i18n, "zh-CN") if v else None,
                "price": fmt(v.price_minor if v else p.price_minor),
                "currency": p.currency,
                "needs": NEEDS.get(vendor, vendor),
                "half_price": str((params or {}).get("plan") or "").endswith("_half"),
                "available": False,
            },
        )
        item["available"] = item["available"] or ok is not False
    return list(out.values())


async def check(
    db: AsyncSession, res: Resources, staff: User, body: CheckIn, ip: str | None
) -> dict[str, Any]:
    """The supplier's free account check. Creates and pays nothing."""
    product, variant = await _target(db, staff, body.product_id, body.variant_id)
    price, currency = (variant or product).price_minor, product.currency
    await service.precheck_direct(
        db,
        res.settings,
        staff,
        product.id,
        variant.id if variant else None,
        body.account,
        ip=ip,
        cred_sealer=res.cred_sealer,
        redis=res.redis,
        procurement=res.procurement,
        storefront=None,
    )
    return {"status": "passed", "price": fmt(price), "currency": currency}


async def _own(db: AsyncSession, tenant_id: uuid.UUID, oid: uuid.UUID) -> Order | None:
    return await db.scalar(
        select(Order).where(Order.id == oid, Order.tenant_id == tenant_id).with_for_update()
    )


@asynccontextmanager
async def _one_at_a_time(redis: Any, oid: uuid.UUID) -> AsyncIterator[None]:
    """Two requests with one key at the same moment would wait for each other in the database (one
    holds the order's id, the other the audit log): the second one starts when the first is done
    and finds its order. Should the lock run out, the order's id still allows one order only."""
    key, mine = f"staff-order:key:{oid}", uuid.uuid4().hex
    for _ in range(WAIT_TURNS):
        if await redis.set(key, mine, ex=BUSY_S, nx=True):
            break
        await asyncio.sleep(WAIT_TURN_S)
    else:
        raise Conflict("This order is being placed right now: ask again", code="in_progress")
    try:
        yield
    finally:
        if await redis.get(key) == mine.encode():
            await redis.delete(key)


async def place(
    db: AsyncSession, res: Resources, staff: User, body: StaffOrderIn, ip: str | None
) -> tuple[Order, bool]:
    """Create and start the order; ``False`` = this key already has one (nothing was done)."""
    oid = uuid.uuid5(_NAMESPACE, f"{staff.tenant_id}:{body.key}")
    async with _one_at_a_time(res.redis, oid):
        return await _place(db, res, staff, body, ip, oid)


async def _place(
    db: AsyncSession,
    res: Resources,
    staff: User,
    body: StaffOrderIn,
    ip: str | None,
    oid: uuid.UUID,
) -> tuple[Order, bool]:
    tid, staff_id = staff.tenant_id, staff.id
    order = await _own(db, tid, oid)
    if order is not None and order.status != "pending_payment":
        return order, False
    product, variant = await _target(db, staff, body.product_id, body.variant_id)
    vid = variant.id if variant else None
    received = _amount(body.received, (variant or product).price_minor)
    if order is not None and (order.product_id, order.variant_id) != (product.id, vid):
        raise Conflict("This key belongs to another order", code="key_used")
    if order is None:
        await enforce(res.redis, "staff-order:hour", str(tid), *PER_HOUR)
        await enforce(res.redis, "staff-order:day", str(tid), *PER_DAY)
        seal = await direct.prepare(
            db,
            res.cred_sealer,
            res.redis,
            res.settings.env == "prod",
            product_id=product.id,
            variant_id=vid,
            qty=1,
            session=body.account,
            buyer=staff,
            ip=ip,
        )
        who = seal.email_masked or hashlib.sha256(seal.text.encode()).hexdigest()
        mark = hmac.new(
            res.settings.lookup_secret(),
            f"staff-order|{tid}|{product.id}|{vid}|{who.lower()}".encode(),
            hashlib.sha256,
        ).hexdigest()
        guard = f"staff-order:same:{mark}"
        fresh = await res.redis.set(guard, body.key, ex=SAME_ACCOUNT_S, nx=True)
        if not fresh and not body.again and await res.redis.get(guard) != body.key.encode():
            raise Conflict(
                "This account got the same option within a day: confirm with again",
                code="same_account_recently",
            )
        try:
            order, _ = await service.buy_now(
                db,
                res.settings,
                staff,
                product.id,
                1,
                ip,
                variant_id=vid,
                session=body.account,
                cred_sealer=res.cred_sealer,
                redis=res.redis,
                procurement=res.procurement,
                order_id=oid,
            )
        except IntegrityError:  # the same key at the same moment: that request made the order
            await db.rollback()
            staff = await db.scalar(select(User).where(User.id == staff_id, User.tenant_id == tid))
        except BaseException:
            if fresh:
                await res.redis.delete(guard)
            raise
        order = await _own(db, tid, oid)
        if order is None or order.status != "pending_payment":
            if order is None:
                raise InvalidState("The order was not created", code="not_created")
            return order, False
    await _settle(db, res, staff, order, received, body, ip)
    return order, True


async def _settle(
    db: AsyncSession,
    res: Resources,
    staff: User,
    order: Order,
    received: int,
    body: StaffOrderIn,
    ip: str | None,
) -> None:
    """MONEY: the order takes the amount that was received outside the shop, without a fee."""
    listed = order.subtotal_minor
    order.channel = OFFLINE
    order.amount_minor = order.subtotal_minor = received
    order.fee_minor = order.fee_permille = order.discount_minor = 0
    order.fee_waived = order.price_agreed = True
    about = {"by": staff.display_name or staff.email, "method": body.method,
             "customer": body.customer, "note": body.note}  # fmt: skip
    order.terms = {**(order.terms or {}), "staff": {k: v for k, v in about.items() if v}}
    sold: dict[uuid.UUID, int] = {}
    await settle_member(
        db, res.settings, order, late=False, trade_no=f"staff {body.method}".strip(), ip=ip,
        sold=sold, channel=OFFLINE,
    )  # fmt: skip
    if received:  # an own test is no sale
        await apply_sold(db, sold)
    await audit(
        db,
        tenant_id=order.tenant_id,
        action="order.staff_placed",
        actor_id=staff.id,
        actor_role=staff.role,
        target=f"order:{order.id}",
        detail={
            "order_no": order.order_no,
            "received_minor": received,
            "list_price_minor": listed,
            "method": body.method or None,
            "again": body.again,
        },
        ip=ip,
    )
    await db.commit()
    notify_tg.order_event(
        res,
        order,
        "order_paid",
        [notify_tg.T("order.staff", amount=f"{fmt(received)} {order.currency}", by=about["by"])],
    )


def _view(
    o: Order, job: ProcurementJob | None, supplier: str | None, names: dict[str, Any]
) -> dict[str, Any]:
    about = (o.terms or {}).get("staff") or {}
    end = o.delivered_at
    return {
        "order_id": str(o.id),
        "order_no": o.order_no,
        "status": o.status,
        "done": o.status in ENDED,
        "activated": o.status in ("delivered", "completed"),
        # a person has to look: the order is held or its supplier task failed
        "needs_staff": o.status == "manual_review" or (job is not None and job.state == "failed"),
        "product": names.get("product") or o.title,
        "option": names.get("option") or o.variant_name,
        "received": fmt(o.amount_minor),
        "currency": o.currency,
        **{k: about.get(k) for k in ("by", "method", "customer", "note")},
        "created_at": iso(o.created_at),
        "delivered_at": iso(end),
        "seconds": int((end - o.paid_at).total_seconds()) if end and o.paid_at else None,
        "account": job.account_mask if job else None,
        "supplier": supplier,
        "task": {
            "state": job.state,
            "reason": job.error_code,
            "supplier_status": job.upstream_status,
            "attempts": job.attempts,
            "cost": f"{job.cost:f}" if job.cost is not None else None,
            "cost_currency": job.currency,
        }
        if job
        else None,
    }


async def _views(db: AsyncSession, tid: uuid.UUID, orders: list[Order]) -> list[dict[str, Any]]:
    if not orders:
        return []
    jobs: dict[uuid.UUID, tuple[ProcurementJob, str | None]] = {}
    for j, code in await db.execute(
        select(ProcurementJob, SupplierAccount.code)
        .outerjoin(SupplierAccount, SupplierAccount.id == ProcurementJob.supplier_id)
        .where(ProcurementJob.tenant_id == tid, ProcurementJob.order_id.in_([o.id for o in orders]))
        .order_by(ProcurementJob.created_at)
    ):
        jobs[j.order_id] = (j, code)  # the newest task counts
    titles = {
        pid: pick(t, "en")
        for pid, t in await db.execute(
            select(Product.id, Product.title_i18n).where(
                Product.tenant_id == tid, Product.id.in_({o.product_id for o in orders})
            )
        )
    }
    return [
        _view(o, *jobs.get(o.id, (None, None)), {"product": titles.get(o.product_id)})
        for o in orders
    ]


async def status(db: AsyncSession, staff: User, ref: str) -> dict[str, Any]:
    """One staff order, by its id or number."""
    try:
        match = Order.id == uuid.UUID(ref)
    except ValueError:
        match = Order.order_no == ref.strip().upper()
    o = await db.scalar(
        select(Order).where(match, Order.tenant_id == staff.tenant_id, Order.channel == OFFLINE)
    )
    if o is None:
        raise NotFound("Order not found")
    return (await _views(db, staff.tenant_id, [o]))[0]


async def report(db: AsyncSession, staff: User, days: int) -> dict[str, Any]:
    """The staff orders of the last days, and per option and supplier how they went."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = list(
        await db.scalars(
            select(Order)
            .where(
                Order.tenant_id == staff.tenant_id,
                Order.channel == OFFLINE,
                Order.created_at >= since,
            )
            .order_by(Order.created_at.desc())
            .limit(500)
        )
    )
    items = await _views(db, staff.tenant_id, rows)
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for i in items:
        groups.setdefault((i["product"], i["option"], i["supplier"]), []).append(i)
    summary = []
    for (product, option, supplier), g in groups.items():
        took = [i["seconds"] for i in g if i["activated"] and i["seconds"] is not None]
        costs: dict[str, Decimal] = {}
        reasons: dict[str, int] = {}
        for i in g:
            t = i["task"] or {}
            if t.get("cost") is not None:
                cur = t["cost_currency"] or "?"
                costs[cur] = costs.get(cur, Decimal(0)) + Decimal(t["cost"])
            if i["needs_staff"] and t.get("reason"):
                reasons[t["reason"]] = reasons.get(t["reason"], 0) + 1
        summary.append(
            {
                "product": product,
                "option": option,
                "supplier": supplier,
                "orders": len(g),
                "activated": sum(1 for i in g if i["activated"]),
                "needs_staff": sum(1 for i in g if i["needs_staff"]),
                "median_seconds": int(median(took)) if took else None,
                "cost": {k: f"{v:f}" for k, v in costs.items()},
                "received": fmt(sum(round(Decimal(i["received"]) * 100) for i in g)),
                "reasons": reasons,
            }
        )
    return {"days": days, "summary": summary, "items": items}
