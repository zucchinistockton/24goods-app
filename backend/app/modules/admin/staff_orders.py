"""``/admin/staff-orders`` (ADR-095): activate a product for a customer who paid outside the shop.

For admins in the console and for API tokens with the scope ``orders:place``.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.apitoken import require_scope
from app.core.deps import client_ip, get_db, get_res, require_admin
from app.core.errors import Forbidden
from app.core.ratelimit import enforce
from app.core.resources import Resources
from app.models import Tenant, User
from app.modules.auth import confirm
from app.modules.orders import staff_orders as svc
from app.modules.orders.service import broadcast_order

router = APIRouter(
    prefix="/admin/staff-orders",
    tags=["admin-staff-orders"],
    dependencies=[Depends(require_scope("orders:place"))],
)


async def platform_admin(
    admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)
) -> User:
    """An admin of the platform shop, signed in or through a token with the scope above."""
    if await db.scalar(select(Tenant.kind).where(Tenant.id == admin.tenant_id)) != "platform":
        raise Forbidden("Suppliers are managed by the platform")
    return admin


@router.get("/products")
async def orderable_products(
    admin: User = Depends(platform_admin), db: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    return {"items": await svc.products(db, admin)}


@router.post("/check")
async def check_account(
    body: svc.CheckIn,
    request: Request,
    admin: User = Depends(platform_admin),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> dict[str, Any]:
    await enforce(res.redis, "staff-order:check", str(admin.id), 30, 600)
    return await svc.check(db, res, admin, body, client_ip(request))


@router.post("")
async def place_staff_order(
    body: svc.StaffOrderIn,
    request: Request,
    response: Response,
    admin: User = Depends(platform_admin),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> dict[str, Any]:
    """201 = placed now, 200 = this key already has its order (nothing was done again)."""
    if getattr(request.state, "api_token", None) is None:  # a token was confirmed when it was made
        await confirm.require(
            request, db, res, admin, "order.staff_place",
            [
                confirm.line("product_id", body.product_id),
                confirm.line("variant_id", body.variant_id),
                confirm.line("received", body.received),
            ],
        )  # fmt: skip
    order, placed = await svc.place(db, res, admin, body, client_ip(request))
    if placed:
        response.status_code = 201
        await broadcast_order(res, db, order, [])
    return {"placed": placed, **await svc.status(db, admin, str(order.id))}


@router.get("")
async def staff_order_report(
    days: int = Query(default=30, ge=1, le=366),
    admin: User = Depends(platform_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    return await svc.report(db, admin, days)


@router.get("/{ref}")
async def staff_order(
    ref: str, admin: User = Depends(platform_admin), db: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    return await svc.status(db, admin, ref[:40])
