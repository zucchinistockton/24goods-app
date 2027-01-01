"""Staff orders on the server itself (ADR-095): ``python -m app.staff_order`` inside the API
container. One JSON request on stdin, one JSON answer on stdout, the same rules as
``/admin/staff-orders``. It needs no token: whoever can run it already controls the server.

    {"do": "products"}
    {"do": "check", "product_id": "...", "variant_id": "...", "account": "..."}
    {"do": "place", "product_id": "...", "variant_id": "...", "account": "...", "key": "..."}
    {"do": "status", "ref": "<order number>"}
    {"do": "report", "days": 30}
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select

from app.core import notify_tg
from app.core.config import get_settings
from app.core.db import tenant_session
from app.core.errors import ApiError
from app.core.resources import Resources, build_resources
from app.models import User
from app.modules.orders import staff_orders as svc

MAX_INPUT = 300_000


def _fail(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, **extra}}


async def answer(res: Resources, req: dict[str, Any]) -> dict[str, Any]:
    """The same envelope as the API: the result, or ``{"error": {"code", "message"}}``."""
    what, req = str(req.get("do") or ""), {k: v for k, v in req.items() if k != "do"}
    tid = await res.tenants.default_tenant()
    try:
        async with tenant_session(res.maker, tid) as db:
            admins = list(
                await db.scalars(
                    select(User)
                    .where(User.tenant_id == tid, User.role == "admin", User.status == "active")
                    .order_by(User.created_at)
                )
            )
            if not admins:
                return _fail("no_admin", "The shop has no active admin")
            staff = admins[0]
            if what == "products":
                return {"items": await svc.products(db, staff)}
            if what == "check":
                return await svc.check(db, res, staff, svc.CheckIn(**req), None)
            if what == "place":
                order, placed = await svc.place(db, res, staff, svc.StaffOrderIn(**req), None)
                return {"placed": placed, **await svc.status(db, staff, str(order.id))}
            if what == "status":
                return await svc.status(db, staff, str(req.get("ref") or "")[:40])
            if what == "report":
                return await svc.report(db, staff, min(max(int(req.get("days") or 30), 1), 366))
            return _fail("validation", "do: products, check, place, status or report")
    except ValidationError as exc:  # names the field, never its value
        first = exc.errors(include_input=False, include_url=False)[0]
        return _fail("validation", f"{'.'.join(map(str, first['loc']))}: {first['msg']}"[:200])
    except ApiError as exc:
        return _fail(exc.code, exc.message, **(exc.extra or {}))


async def run(raw: str) -> dict[str, Any]:
    try:
        req = json.loads(raw) if len(raw) <= MAX_INPUT else None
    except ValueError:
        req = None
    if not isinstance(req, dict):
        return _fail("validation", "one JSON object on stdin")
    res = build_resources(get_settings())
    try:
        out = await answer(res, req)
        await notify_tg.drain()
        return out
    finally:
        await res.close()


def main() -> int:
    with contextlib.suppress(OSError):  # short of memory: this process goes first, not the shop
        Path("/proc/self/oom_score_adj").write_text("1000")
    out = asyncio.run(run(sys.stdin.read(MAX_INPUT + 1)))
    print(json.dumps(out, ensure_ascii=False))
    return 1 if "error" in out else 0


if __name__ == "__main__":
    sys.exit(main())
