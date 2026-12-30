"""A funding card at its use cap is usable again once it has rested (owner 2026-12-16, #172).

The vendor's ``card-rules`` cap how many orders one card pays (``light_max_uses`` 3 for GPT),
because many subscriptions on one card in a short time draw Stripe disputes. The owner's rule:
once NOTHING has charged a capped card for ``card_reuse_after_days`` (funding setting, default
40, 0 = never), reset its usage so the planner may pick it again. Every check must pass, cheapest
first:

1. the card is one of OUR funding cards (never a buyer's: ``vcc`` ids and masks, dedicated zzshu
   cards) and ACTIVE;
2. our jobs: no direct job sent on it (``card_id`` or ``used_card_id``) within the rest, and none
   still open;
3. the vendor's usage read says a capped tier of some product has ``remaining`` 0 and nothing is
   busy on it;
4. the vendor's own record: no transaction on the card (any merchant, any status: a declined
   attempt is a use too) within the rest PLUS one day, because the vendor writes local time
   without a zone (observed UTC+8). A row with no readable time, or a full first page whose
   oldest row is still inside the window, counts as "used recently".

Then ``reset-usage`` with ``scope=all`` for that ONE card, a ``procurement.card_usage_reset``
audit row (actor ``system``) and a log line; at most :data:`MAX_RESETS` per pass. A production
supplier needs ``APP_PROCUREMENT_ALLOW_PRODUCTION_WRITES`` (the console's resets need it too).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select

from app.core import funding as fs
from app.core.audit import audit
from app.core.db import tenant_session
from app.models import ProcurementJob
from app.procurement import topups
from app.procurement.cardpool import (
    ProductionWritesDisabled,
    SupplierDisabled,
    _buyer_cards,
    _client,
    _guard,
    funding_cards,
)
from app.procurement.context import ProcurementContext
from app.procurement.funding import funding_card_clash
from app.suppliers.zovocard import cardpool as cp

log = logging.getLogger("app.procurement.cardreuse")

MAX_RESETS = 10  # per supplier and pass: a bad reading can never free the whole pool at once
MAX_CARDS = 80
TX_PAGE = 20
ZONE_MARGIN = timedelta(days=1)
TERMINAL = ("fulfilled", "failed", "voided")
_TIME_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ")


def reuse_days(settings: Mapping[str, object]) -> int:
    try:
        n = int(settings.get("card_reuse_after_days", fs.REUSE_DAYS[0]))  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 0
    return n if 0 < n <= fs.REUSE_DAYS[2] else 0


def capped_products(rules: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """The products whose rule caps uses per card (a cap of 0 = unlimited, nothing to reset)."""
    out = []
    for product in fs.PRODUCT_BIN_KEYS:
        rule = rules.get(product) or {}
        if any(
            isinstance(rule.get(k), int) and not isinstance(rule.get(k), bool) and rule[k] > 0
            for k in ("light_max_uses", "pro20_max_uses")
        ):
            out.append(product)
    return out


def at_cap(usage: Mapping[str, Any]) -> bool:
    """A readable usage answer with a capped tier used up, and the card not busy right now."""
    if not usage.get("readable") or usage.get("busy") or usage.get("locked"):
        return False
    for tier in ("light", "pro20"):
        b = usage.get(tier) or {}
        cap, rem = b.get("cap"), b.get("remaining")
        if isinstance(cap, int) and cap > 0 and rem == 0:
            return True
    return False


def _when(v: Any) -> datetime | None:
    s = str(v or "").strip()
    for fmt in _TIME_FORMATS:
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def rested(rows: Any, now: datetime, days: int) -> tuple[bool, datetime | None]:
    """``(True, newest)`` when no transaction on the card falls inside ``days`` + the zone margin.
    ``newest`` is the latest transaction time seen (None = the card was never charged)."""
    if not isinstance(rows, list):
        return False, None
    cutoff = now - timedelta(days=days) - ZONE_MARGIN
    stamps: list[datetime] = []
    for r in rows:
        if not isinstance(r, Mapping):
            return False, None
        t = _when(r.get("auth_time")) or _when(r.get("create_time"))
        if t is None:
            return False, None  # an unreadable time is "recent"
        stamps.append(t)
    newest = max(stamps) if stamps else None
    if newest is not None and newest > cutoff:
        return False, newest
    if len(rows) >= TX_PAGE and (stamps != sorted(stamps, reverse=True) or min(stamps) > cutoff):
        return False, newest  # more pages, and the order does not prove they are older
    return True, newest


async def our_last_use(db: Any, tenant_id: uuid.UUID, card_id: int) -> tuple[datetime | None, int]:
    """The latest send of one of our direct jobs on the card, and how many are still open."""
    cid = str(card_id)
    row = (
        await db.execute(
            select(
                func.max(func.coalesce(ProcurementJob.first_sent_at, ProcurementJob.created_at)),
                func.count(ProcurementJob.id).filter(ProcurementJob.state.not_in(TERMINAL)),
            ).where(
                ProcurementJob.tenant_id == tenant_id,
                ProcurementJob.kind == "direct",
                (ProcurementJob.card_id == cid) | (ProcurementJob.used_card_id == cid),
            )
        )
    ).one()
    last = row[0]
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return last, int(row[1] or 0)


async def _capped_for(client: Any, card_id: int, products: Sequence[str]) -> list[str]:
    out = []
    for product in products:
        try:
            if at_cap(await cp.read_usage(client, card_id, product)):
                out.append(product)
        except Exception as exc:  # an unreadable product is simply not counted as capped
            log.debug("usage read failed card=%s error=%s", card_id, type(exc).__name__)
    return out


async def sweep_supplier(ctx: ProcurementContext, ref: Any, now: datetime) -> int:
    async with tenant_session(ctx.maker, ref.tenant_id) as db:
        days = reuse_days(await topups.settings_of(db, ref.tenant_id))
        await db.rollback()
    if days <= 0:
        return 0
    timeout = ctx.settings.probe_timeout_s
    _ref, supplier, client = await _client(ctx, ref.tenant_id, ref.id, write=True)
    try:
        _guard(ctx, ref.env, client)
        products = capped_products(await asyncio.wait_for(cp.read_rules(client), timeout))
        if not products:
            return 0
        ours, _ = await funding_cards(client, *(await _buyer_cards(ctx, ref.tenant_id)))
        cutoff = now - timedelta(days=days)
        done = 0
        for card in [c for c in ours if c.get("status") == "ACTIVE"][:MAX_CARDS]:
            if done >= MAX_RESETS:
                break
            cid = card["id"]
            async with tenant_session(ctx.maker, ref.tenant_id) as db:  # local checks first
                if await funding_card_clash(db, ref.tenant_id, ref.id, cid):
                    continue
                last_job, open_jobs = await our_last_use(db, ref.tenant_id, cid)
                await db.rollback()
            if open_jobs or (last_job is not None and last_job > cutoff):
                continue
            capped = await _capped_for(client, cid, products)
            if not capped:
                continue
            resp = await asyncio.wait_for(
                client.get(
                    f"/cards/{cid}/transactions",
                    params={"page": "1", "page_size": str(TX_PAGE), "sync": "1"},
                ),
                timeout,
            )
            ok, last_charge = rested(resp.data, now, days)
            if not ok or (last_charge is None and last_job is None):
                continue  # no date at all (the vendor list may be windowed): history unknown
            reset = await asyncio.wait_for(cp.reset_all_usage(client, cid), timeout)
            async with tenant_session(ctx.maker, ref.tenant_id) as db:
                await audit(
                    db,
                    tenant_id=ref.tenant_id,
                    action="procurement.card_usage_reset",
                    actor_id=None,
                    actor_role="system",
                    target="card_usage:all",
                    detail={
                        "scope": "all",
                        "reason": "rested",
                        "card_ids": [cid],
                        "last4": card.get("last4"),
                        "products_at_cap": capped,
                        "rest_days": days,
                        "last_charge": last_charge.isoformat() if last_charge else None,
                        "last_job": last_job.isoformat() if last_job else None,
                        "reset": reset,
                        "supplier_id": str(ref.id),
                        "env": ref.env,
                    },
                    severity="warning",
                )
                await db.commit()
            done += 1
            log.info("card usage reset after rest card=%s products=%s days=%s", cid, capped, days)
        return done
    finally:
        await supplier.aclose()


async def sweep_reusable_cards(ctx: ProcurementContext, *, force: bool = False) -> int:
    """One throttled pass over every enabled ZovoCard supplier; returns the cards reset. One
    failing supplier never stops the others."""
    from app.procurement.service import enabled_suppliers  # lazy: service imports cardpool

    mono = time.monotonic()
    interval = ctx.settings.card_reuse_sweep_interval_s
    if not force and ctx.reuse_swept_at is not None and mono - ctx.reuse_swept_at < interval:
        return 0
    ctx.reuse_swept_at = mono
    now = datetime.now(timezone.utc)
    done = 0
    for ref in await enabled_suppliers(ctx):
        if ref.adapter != "zovocard":
            continue
        try:
            done += await sweep_supplier(ctx, ref, now)
        except (ProductionWritesDisabled, SupplierDisabled):
            log.info("card reuse sweep skipped supplier=%s (writes not allowed)", ref.id)
        except Exception as exc:
            log.error("card reuse sweep failed supplier=%s error=%s", ref.id, type(exc).__name__)
    return done
