"""Our account at card.zzshu.pro: points, past orders, recharge (ADR-096).

* ``GET /admin/procurement/zzshu``: platform staff. Points left, what past orders cost, the masked
  API key and our order history there (no buyer e-mail, card numbers by their last four digits).
* ``POST /admin/procurement/zzshu/recharge``: platform administrators in a session, confirmed with a
  passkey or code. Moves the points of a bought card key (``BIND-...``) into our API key. The card
  key is worth money: never stored, logged, audited or returned in full.

The promotion switch (``zzshu_first``) is one of the funding settings
(:mod:`app.modules.admin.procurement_funding`).
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit
from app.core.deps import client_ip, get_db, get_res
from app.core.errors import InvalidState, NotFound
from app.core.ratelimit import enforce
from app.core.resources import Resources
from app.models import SupplierAccount, User
from app.modules.admin.procurement_cards import _ask, platform_admin_session, platform_staff
from app.modules.auth import confirm

router = APIRouter(prefix="/admin/procurement/zzshu", tags=["admin"])


async def _supplier(db: AsyncSession, tid: uuid.UUID) -> SupplierAccount:
    row = await db.scalar(
        select(SupplierAccount)
        .where(SupplierAccount.tenant_id == tid, SupplierAccount.adapter == "zzshu")
        .order_by(SupplierAccount.enabled.desc(), SupplierAccount.priority)
        .limit(1)
    )
    if row is None:
        raise NotFound("No zzshu supplier")
    return row


@router.get("")
async def account(
    page: int = Query(1, ge=1, le=500),
    staff: User = Depends(platform_staff),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> dict[str, Any]:
    await enforce(res.redis, "procurement:zzshu", str(staff.id), 60, 600)
    tid = staff.tenant_id
    sid = (await _supplier(db, tid)).id
    await db.rollback()  # no connection held during the supplier read
    out = await _ask(
        res,
        "/internal/zzshu/account",
        {"tenant_id": str(tid), "supplier_id": str(sid), "page": page},
    )
    kept = (await _supplier(db, tid)).settings or {}  # (written by the read above)
    return {
        **out,
        "last_cost": kept.get("order_points"),
        "last_cost_at": kept.get("order_points_at"),
    }


class RechargeIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    code: str = Field(pattern=r"^[A-Za-z0-9_-]{6,80}$", repr=False)


@router.post("/recharge")
async def recharge(
    body: RechargeIn,
    request: Request,
    admin: User = Depends(platform_admin_session),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> dict[str, Any]:
    await enforce(res.redis, "procurement:zzshu-write", str(admin.id), 10, 3600)
    masked = f"…{body.code[-4:]}"
    await confirm.require(
        request, db, res, admin, "zzshu.recharge", [confirm.line("card_key", masked)], force=True
    )
    tid, uid, role = admin.tenant_id, admin.id, admin.role
    sid = (await _supplier(db, tid)).id
    await db.rollback()
    out = await _ask(
        res,
        "/internal/zzshu/recharge",
        {"tenant_id": str(tid), "supplier_id": str(sid), "code": body.code},
    )
    refused = out.get("refused")
    await audit(
        db,
        tenant_id=tid,
        action="procurement.zzshu_recharge",
        actor_id=uid,
        actor_role=role,
        target=f"supplier:{sid}",
        after={"points": out.get("points")},
        ip=client_ip(request),
        detail={"card_key": masked, "added": out.get("added"), "refused": refused},
        severity="warning",
    )
    await db.commit()
    if refused == "unclear":
        raise InvalidState(
            "The answer was lost: compare the points before you try again", code="recharge_unclear"
        )
    if refused:
        raise InvalidState("ZZSHU did not accept this card key", code="recharge_refused")
    return {"added": out.get("added"), "points": out.get("points")}
