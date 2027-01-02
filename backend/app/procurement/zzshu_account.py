"""Our account at card.zzshu.pro for the console (ADR-096): points, past orders, recharge.

Only this process holds the API key; the console gets a masked form. Points are bought as a card
key (``BIND-...``) from the vendor and moved into our API key here, so the key never changes.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Any

from app.procurement.context import ProcurementContext
from app.procurement.service import SupplierNotFound, load_ref, make_supplier, record_points
from app.suppliers.base import Outcome, SupplierError
from app.suppliers.zovocard.client import ProductionWriteBlocked

CODE_RE = re.compile(r"^[A-Za-z0-9_-]{6,80}$")
PAGE = 20
BEIJING = timezone(timedelta(hours=8))


class RechargeRefused(Exception):
    """The vendor did not take the card key: nothing moved."""


class RechargeUnclear(Exception):
    """The answer was lost: the points may have moved. Never repeated by itself."""


async def _open(ctx: ProcurementContext, tenant_id: uuid.UUID, supplier_id: uuid.UUID) -> Any:
    ref = await load_ref(ctx, tenant_id, supplier_id)
    if ref.adapter != "zzshu":
        raise SupplierNotFound
    return ref, make_supplier(ctx, ref)


def _time(stamp: str | None) -> datetime | None:
    """The vendor writes Beijing time without saying so."""
    try:
        at = datetime.fromisoformat(stamp or "")
    except ValueError:
        return None
    return (at if at.tzinfo else at.replace(tzinfo=BEIJING)).astimezone(timezone.utc)


async def overview(
    ctx: ProcurementContext, tenant_id: uuid.UUID, supplier_id: uuid.UUID, page: int = 1
) -> dict[str, Any]:
    ref, supplier = await _open(ctx, tenant_id, supplier_id)
    try:
        limit = ctx.settings.probe_timeout_s
        points = await asyncio.wait_for(supplier.points(fresh=True), limit)
        h = await asyncio.wait_for(supplier.history(page, PAGE), limit)
        key = supplier.key_mask
    finally:
        await supplier.aclose()
    last = next((r for r in h.rows if r.status == "success" and r.points is not None), None)
    at = _time(last.at) if last else None
    if page == 1 and last is not None and last.points is not None and at is not None:
        await record_points(ctx, ref, points, (last.points, at))
    else:
        await record_points(ctx, ref, points)
    return {
        "points": points,
        "used": h.used,
        "max_uses": h.max_uses,
        "key": key,
        "total": h.total,
        "page": page,
        "page_size": PAGE,
        "orders": [asdict(r) for r in h.rows],
    }


async def recharge(
    ctx: ProcurementContext, tenant_id: uuid.UUID, supplier_id: uuid.UUID, code: str
) -> dict[str, Any]:
    if not CODE_RE.fullmatch(code):
        raise RechargeRefused
    ref, supplier = await _open(ctx, tenant_id, supplier_id)
    try:
        try:
            done = await supplier.recharge(code)
        except SupplierError as exc:
            if exc.outcome is Outcome.AMBIGUOUS:
                raise RechargeUnclear from None
            if (
                exc.outcome is Outcome.RETRYABLE
                or exc.supplier_stop
                or isinstance(exc, ProductionWriteBlocked)
            ):
                raise  # not reached / busy / our own key is refused / writes are switched off
            raise RechargeRefused from None
        try:
            left = await supplier.points(fresh=True)
        except SupplierError:
            left = done.remaining
    finally:
        await supplier.aclose()
    if left is not None:
        await record_points(ctx, ref, left)
    return {"added": done.points, "points": left}
