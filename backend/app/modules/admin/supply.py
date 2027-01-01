"""Who supplies what, and changing the main supplier (ADR-090, issue #253).

* ``GET  /admin/supply``: per product, which suppliers can serve it and for how many of its options
  each one is the main supplier now. SMS products count as one option.
* ``POST /admin/supply/main``: put one supplier first for the named products, or wherever it is set
  up. The others keep their order behind it, so the old main supplier becomes the backup. Nothing
  is added, enabled or priced here: an option without an enabled source of that supplier stays as it
  is. Running orders keep the supplier they were given to.

Administrators of the platform in a session, like the sources themselves. Audited per product.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit
from app.core.deps import client_ip, get_db, get_res
from app.core.errors import InvalidState, NotFound
from app.core.ratelimit import enforce
from app.core.resources import Resources
from app.models import Product, ProductVariant, SmsProduct, SupplierAccount, SupplierOffer, User
from app.modules.admin.suppliers import platform_admin

router = APIRouter(prefix="/admin/supply", tags=["admin"])

SHOWN = ("active", "draft")  # product states that are listed and changed
Target = tuple[uuid.UUID, uuid.UUID | None]  # product, variant


class MainIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    supplier_id: uuid.UUID
    # None = every product this supplier is already set up for
    product_ids: list[uuid.UUID] | None = Field(default=None, min_length=1, max_length=200)


async def _offers(
    db: AsyncSession, tid: uuid.UUID, products: list[uuid.UUID] | None = None, *, lock: bool = False
) -> dict[Target, list[SupplierOffer]]:
    """Sources per option in the order procurement tries them (archived options left out)."""
    stmt = (
        select(SupplierOffer)
        .join(SupplierAccount, SupplierAccount.id == SupplierOffer.supplier_id)
        .join(Product, Product.id == SupplierOffer.product_id)
        .outerjoin(ProductVariant, ProductVariant.id == SupplierOffer.variant_id)
        .where(
            SupplierOffer.tenant_id == tid,
            Product.tenant_id == tid,
            Product.status.in_(SHOWN),
            ProductVariant.id.is_(None) | (ProductVariant.status != "archived"),
        )
        .order_by(SupplierOffer.priority, SupplierAccount.priority, SupplierOffer.created_at)
    )
    if products is not None:
        stmt = stmt.where(SupplierOffer.product_id.in_(products))
    if lock:
        stmt = stmt.with_for_update(of=SupplierOffer)
    out: dict[Target, list[SupplierOffer]] = {}
    for o in await db.scalars(stmt):
        out.setdefault((o.product_id, o.variant_id), []).append(o)
    return out


async def _sms(
    db: AsyncSession, tid: uuid.UUID, products: list[uuid.UUID] | None = None, *, lock: bool = False
) -> list[SmsProduct]:
    stmt = (
        select(SmsProduct)
        .join(Product, Product.id == SmsProduct.product_id)
        .where(
            SmsProduct.tenant_id == tid,
            Product.status.in_(SHOWN),
            Product.delivery_mode == "upstream_sms",
            SmsProduct.supplier_id.is_not(None),
        )
    )
    if products is not None:
        stmt = stmt.where(SmsProduct.product_id.in_(products))
    if lock:
        stmt = stmt.with_for_update(of=SmsProduct)
    return list(await db.scalars(stmt))


async def _overview(db: AsyncSession, tid: uuid.UUID) -> dict[str, Any]:
    chains: dict[uuid.UUID, list[list[uuid.UUID]]] = {}  # product -> one chain per option
    for (pid, _), offers in (await _offers(db, tid)).items():
        on = list(dict.fromkeys(o.supplier_id for o in offers if o.enabled))
        if on:
            chains.setdefault(pid, []).append(on)
    for cfg in await _sms(db, tid):
        ids = [i for i in (cfg.supplier_id, cfg.backup_supplier_id) if i is not None]
        chains.setdefault(cfg.product_id, []).append(ids)
    rows = await db.scalars(
        select(SupplierAccount)
        .where(SupplierAccount.tenant_id == tid)
        .order_by(SupplierAccount.priority, SupplierAccount.created_at)
    )
    suppliers = {s.id: s for s in rows}
    products = (
        list(
            await db.scalars(
                select(Product)
                .where(Product.tenant_id == tid, Product.id.in_(list(chains)))
                .order_by(Product.status, Product.group_sort, Product.created_at, Product.id)
            )
        )
        if chains
        else []
    )
    items = []
    for p in products:
        mine = chains[p.id]
        items.append(
            {
                "product_id": str(p.id),
                "title_i18n": p.title_i18n,
                "status": p.status,
                "kind": "sms" if p.delivery_mode == "upstream_sms" else "source",
                "options": len(mine),
                "suppliers": [
                    {
                        "supplier_id": str(sid),
                        "main": sum(c[0] == sid for c in mine),
                        "available": sum(sid in c for c in mine),
                    }
                    for sid in suppliers
                    if any(sid in c for c in mine)
                ],
            }
        )
    used = {s["supplier_id"] for i in items for s in i["suppliers"]}
    return {
        "items": items,
        "suppliers": [
            {
                "id": str(s.id),
                "code": s.code,
                "label": s.label,
                "env": s.env,
                "enabled": s.enabled,
                "paused": s.breaker_open,
                "health": s.health,
            }
            for s in suppliers.values()
            if str(s.id) in used
        ],
    }


@router.get("")
async def overview(
    admin: User = Depends(platform_admin), db: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    return await _overview(db, admin.tenant_id)


@router.post("/main")
async def make_main(
    body: MainIn,
    request: Request,
    admin: User = Depends(platform_admin),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> dict[str, Any]:
    await enforce(res.redis, "procurement:sources", str(admin.id), 60, 3600)
    tid = admin.tenant_id
    sup = await db.scalar(
        select(SupplierAccount).where(
            SupplierAccount.tenant_id == tid, SupplierAccount.id == body.supplier_id
        )
    )
    if sup is None:
        raise NotFound("Supplier not found")
    if not sup.enabled:  # procurement skips it, so the switch would change nothing
        raise InvalidState("Switch this supplier on first", code="supplier_off")

    async def note(pid: uuid.UUID, before: dict[str, Any], after: dict[str, Any], n: int) -> None:
        await audit(
            db,
            tenant_id=tid,
            action="procurement.main_supplier_changed",
            actor_id=admin.id,
            actor_role=admin.role,
            target=f"product:{pid}",
            before=before,
            after=after,
            detail={"supplier": sup.code, "options": n},
            ip=client_ip(request),
        )

    changed = 0
    moved: dict[uuid.UUID, tuple[dict[str, int], dict[str, int], int]] = {}
    for (pid, _), offers in (await _offers(db, tid, body.product_ids, lock=True)).items():
        on = [o for o in offers if o.enabled]
        if not any(o.supplier_id == sup.id for o in on) or on[0].supplier_id == sup.id:
            continue
        first = [o for o in offers if o.supplier_id == sup.id and o.enabled]
        rest = [o for o in offers if o not in first]
        before, after, n = moved.get(pid, ({}, {}, 0))
        for pos, o in enumerate([*first, *rest], start=1):
            before[str(o.id)] = o.priority
            o.priority = after[str(o.id)] = pos * 10
        moved[pid] = (before, after, n + 1)
        changed += 1
    for pid, (before, after, n) in moved.items():
        await note(pid, before, after, n)
    for cfg in await _sms(db, tid, body.product_ids, lock=True):
        if cfg.backup_supplier_id != sup.id:
            continue
        old = cfg.supplier_id
        cfg.supplier_id, cfg.backup_supplier_id = sup.id, old
        cfg.updated_at = datetime.now(timezone.utc)
        ids = ("supplier_id", "backup_supplier_id")
        await note(
            cfg.product_id,
            dict(zip(ids, (str(old), str(sup.id)), strict=True)),
            dict(zip(ids, (str(sup.id), str(old)), strict=True)),
            1,
        )
        changed += 1
    await db.commit()
    return {"changed": changed, **await _overview(db, tid)}
