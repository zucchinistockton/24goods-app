"""One vendor account check shared by everything that needs its answer (issues #191, #210).

The vendor's read takes 4-13 s. It used to start when the buyer tapped the last button, so the whole
wait sat in ``POST /orders``. Now the shop asks as soon as the buyer pastes the session, and the
order that follows takes the finished answer or joins the running check. The rules stay the same:
no order without a passed check, and a check that could not run refuses the order (fail closed).

What Redis holds for at most ``KEEP_S``: the procurement answer (outcome, reason key, masked
account, plan, upgrade quote) under an HMAC of tenant, buyer, product, variant and session. Never
the session.
A different buyer or a different session therefore never sees the answer. Only ``passed`` and
``blocked`` are kept: an answer that never came is asked again.
A Redis outage falls back to one direct check per request, as before.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.config import Settings
from app.modules.orders import reuse

log = logging.getLogger("app.orders.precheck")

PREFIX = "order:precheck:"
KEEP_S = 180  # well inside reuse.DIRECT_FRESH (5 min), the age up to which a check is trusted
CLAIM_S = 50  # longer than one check can run (procurement answers or times out within 40 s)
# How long a request waits. A slower check goes on in the background and the buyer's next try finds
# its answer, instead of a checkout that hangs for 40 s. The slowest one measured took 12.9 s.
WAIT_S = 20.0
POLL_S = 0.1
_PENDING = "pending"

Answer = dict[str, Any]
_tasks: set[asyncio.Task[Any]] = set()


def key(
    settings: Settings,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    product_id: uuid.UUID,
    variant_id: uuid.UUID | None,
    session: str,
) -> str | None:
    digest = reuse.digest(
        settings, ["precheck-v1", tenant_id, user_id, product_id, variant_id, session]
    )
    return PREFIX + digest if digest else None


def _load(raw: Any) -> Answer | None:
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


async def _run_and_keep(redis: Any, k: str | None, ask: Callable[[], Awaitable[Any]]) -> Any:
    out = None
    try:
        out = await ask()
        return out
    finally:
        if k is not None:
            try:
                if isinstance(out, dict) and out.get("status") in ("passed", "blocked"):
                    await redis.set(k, json.dumps(out), ex=KEEP_S)
                else:
                    await redis.delete(k)
            except Exception as exc:  # the claim expires by itself
                log.warning("precheck answer not kept (%s)", type(exc).__name__)


async def answer(
    redis: Any,
    k: str | None,
    ask: Callable[[], Awaitable[Answer | None]],
    before_ask: Callable[[], Awaitable[None]],
) -> tuple[Answer | None, str]:
    """``(answer or None, how)``; ``how`` is ``asked`` / ``joined`` / ``kept`` / ``slow``.

    ``before_ask`` runs only when this request really causes a vendor read (the rate limit); what it
    raises goes to the caller and leaves no claim behind."""
    deadline = time.monotonic() + WAIT_S
    how = "asked"
    while k is not None and redis is not None:
        try:
            raw = await redis.get(k)
            if raw is None:
                if await redis.set(k, _PENDING, nx=True, ex=CLAIM_S):
                    break  # ours to ask
                continue  # somebody claimed it in between: read again
        except Exception as exc:
            log.warning("precheck store unavailable (%s)", type(exc).__name__)
            k = None
            break
        text = raw.decode() if isinstance(raw, bytes) else str(raw)
        if text != _PENDING:
            kept = _load(text)
            if kept is not None:
                return kept, "joined" if how == "joined" else "kept"
            k = None  # unreadable: ask directly
            break
        how = "joined"
        if time.monotonic() >= deadline:
            return None, "slow"
        await asyncio.sleep(POLL_S)
    try:
        await before_ask()
    except BaseException:
        if k is not None:
            await redis.delete(k)
        raise
    # detached: a buyer who closes the page or a request that gives up does not waste the check
    task = asyncio.get_running_loop().create_task(_run_and_keep(redis, k, ask))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    left = max(deadline - time.monotonic(), 1.0)
    done, _ = await asyncio.wait({task}, timeout=left)
    if not done:
        return None, "slow"
    return task.result(), "asked"


async def forget(redis: Any, k: str | None) -> None:
    """The answer was used for an order: the next order with this session is checked afresh (the
    account may hold the plan by then)."""
    if k is None or redis is None:
        return
    try:
        await redis.delete(k)
    except Exception as exc:  # it expires by itself
        log.warning("precheck answer not removed (%s)", type(exc).__name__)


async def seen_before(redis: Any, k: str | None) -> bool:
    """True when this very session was already refused to this buyer a moment ago (they pasted the
    same text again, so the advice has to be different). Marks it for the next time."""
    if k is None or redis is None:
        return False
    try:
        return not await redis.set(f"{k}:told", "1", nx=True, ex=KEEP_S)
    except Exception:
        return False


async def drain() -> None:
    """Wait for running checks (tests, shutdown)."""
    while _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)
