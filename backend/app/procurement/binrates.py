"""Live success rates per card range from a supplier's API (ADR-099).

Avanfinity reports for every card product how many of its customers' OpenAI payments of the last 30
days went through (``GET /products``, ``openAiAuthorization``). Ranges belong to the card network's
issuer, not to the supplier that sells them, so the numbers also tell how a ZovoCard card of the
same range is likely to do, long before our own few orders would show it. Read every hour, kept in
Redis for two days; without them the published rates in the settings are used."""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.procurement.context import ProcurementContext

log = logging.getLogger("app.procurement.binrates")

EVERY_S = 3600.0
KEEP_S = 2 * 86400
MIN_PAYMENTS = 20  # fewer say nothing


def key(tenant_id: uuid.UUID) -> str:
    return f"rl:proc:binrates:{tenant_id}"


async def refresh(ctx: ProcurementContext, last: float) -> float:
    """Read the rates again when an hour has passed since ``last`` (monotonic); the new ``last``."""
    from app.procurement.service import enabled_suppliers, make_supplier  # lazy: imports this one

    if time.monotonic() - last < EVERY_S:
        return last
    for ref in await enabled_suppliers(ctx):
        if ref.adapter != "avanfinity":
            continue
        try:
            supplier = make_supplier(ctx, ref)
            try:
                found = await supplier.bin_rates()  # type: ignore[attr-defined]
            finally:
                await supplier.aclose()
        except Exception as exc:  # the last rates stay, then the settings decide; again in an hour
            log.warning("live card rates of %s not read error=%s", ref.code, type(exc).__name__)
            continue
        doc = {"at": datetime.now(timezone.utc).isoformat(), "supplier": ref.code, "gpt": found}
        await ctx.redis.set(key(ref.tenant_id), json.dumps(doc), ex=KEEP_S)
    return time.monotonic()


async def read(redis: Any, tenant_id: uuid.UUID) -> dict[str, Any]:
    """``{at, supplier, gpt: {range: {pct, n}}}``, or empty when there is nothing readable."""
    try:
        doc = json.loads(await redis.get(key(tenant_id)) or "{}")
    except Exception as exc:  # Redis down or not ours: the settings decide
        log.warning("live card rates not read error=%s", type(exc).__name__)
        return {}
    return doc if isinstance(doc, dict) else {}


def merge(
    settings: Mapping[str, Mapping[str, int]], live: Mapping[str, Any]
) -> dict[str, dict[str, float]]:
    """Product -> range -> rate (0 to 1): the lower one of the setting and the live rate."""
    out = {p: {b: pct / 100 for b, pct in table.items()} for p, table in settings.items()}
    rows = live.get("gpt")
    for b, r in rows.items() if isinstance(rows, dict) else ():
        try:
            pct, n = float(r["pct"]) / 100, int(r["n"])
        except (KeyError, TypeError, ValueError):
            continue
        if n >= MIN_PAYMENTS and 0 <= pct <= 1:
            table = out.setdefault("gpt", {})
            table[b] = min(pct, table.get(b, 1.0))
    return out
