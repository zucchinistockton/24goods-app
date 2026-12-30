"""Staff alert when sign-in is under attack (owner 2026-12-16, issue #172).

Seven days of production logs (2026-12-09 to 12-16) held 1,837 rejected sign-ins and 699 limiter
refusals against 11 successful ones, and nobody was told. The limiter in ``service.login`` already
slows each IP, account and IP+account pair down; this tells the staff that it is happening, on the
same Telegram path as the disk alert (event ``payment_review``, an urgent label), so it reaches the
phones that already get the other urgent alerts.

Every refused sign-in counts (wrong password, unknown account, limiter refusal, and the
``pow_required`` challenge the route raises from the fourth failure on), in fixed windows
of :data:`WINDOW_S`. Two signals, each raised when a window's count reaches its threshold and at
most once per :data:`ALERT_EVERY_S`:

* one source: :data:`IP_ALERT` refusals from one IP (a single machine hammering);
* the whole shop: :data:`TENANT_ALERT` refusals from any IPs (spread out: a few tries per IP).

The one-source signal also **locks that source out for a while** (R1, owner 2026-12-17): see
:func:`_auto_block`. The shop-wide signal never blocks anything -- a spread-out attack has no one
source to lock out, and blocking on it would punish whichever address happened to come last.

Best effort: never raises and never delays the response (``notify_bg`` sends in the background).
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from app.core import ipblock, notify_tg
from app.core.audit import audit
from app.core.db import tenant_session
from app.core.resources import Resources
from app.core.settings_v5 import ip_in_nets
from app.models import BlockedIP

log = logging.getLogger("app.auth.attack")

WINDOW_S = 600
IP_ALERT = 20
TENANT_ALERT = 60
ALERT_EVERY_S = 3600

#: how a lockout row is recognised again later (together with ``created_by IS NULL``); a block a
#: human made is never extended, replaced or shortened here
AUTO_NOTE = "auto: sign-in failures"
#: below this count there is nothing to decide, so the sign-in path does not even read the config
#: (``security.login_lockout_threshold`` cannot be set lower, see ``_INT_BOUNDS``)
LOCKOUT_FLOOR = 5
#: cap on the doubling exponent, so a long-running source cannot ask for a 2**n-minute block
MAX_DOUBLINGS = 16


async def _count(res: Resources, key: str) -> int:
    k = f"atk:{key}:{int(time.time()) // WINDOW_S}"
    async with res.redis.pipeline(transaction=True) as pipe:
        pipe.incr(k)
        pipe.expire(k, WINDOW_S + 1)
        n, _ = await pipe.execute()
    return int(n)


async def on_denied(res: Resources, tenant_id: uuid.UUID, ip: str | None) -> tuple[str, ...]:
    """Count one refused sign-in. Returns the alerts raised by it (``"ip"``, ``"shop"``)."""
    source = ip or "-"
    try:
        per_ip = await _count(res, f"ip:{tenant_id}:{source}")
        per_shop = await _count(res, f"all:{tenant_id}")
    except Exception as exc:  # Redis down: the sign-in answer must not change
        log.warning("login attack counter skipped (%s)", type(exc).__name__)
        return ()
    minutes = str(WINDOW_S // 60)
    raised: list[str] = []
    locked: int | None = None
    if ip and per_ip >= LOCKOUT_FLOOR:
        try:
            locked = await _auto_block(res, tenant_id, ip, per_ip)
        except Exception as exc:  # a lockout must never cost the sign-in its answer
            log.warning("sign-in lockout skipped (%s)", type(exc).__name__)
    # ``==``: each refusal adds exactly one, so a window crosses a threshold exactly once
    if per_ip == IP_ALERT or locked is not None:
        raised.append("ip")
        lines = [
            notify_tg.T("security.login_attack_ip", ip=source, count=str(per_ip), minutes=minutes)
        ]
        if locked is not None:
            lines.append(notify_tg.T("security.login_attack_blocked", minutes=str(locked)))
        _send(
            res,
            tenant_id,
            lines,
            # a lockout gets its own throttle key: it must still be announced when a plain alert
            # for the same source already went out earlier in the hour
            once=f"login_attack_{'block' if locked is not None else 'ip'}:{source}",
        )
    if per_shop == TENANT_ALERT:
        raised.append("shop")
        _send(
            res,
            tenant_id,
            [notify_tg.T("security.login_attack_all", count=str(per_shop), minutes=minutes)],
            once="login_attack_all",
        )
    return tuple(raised)


async def _auto_block(res: Resources, tenant_id: uuid.UUID, ip: str, per_ip: int) -> int | None:
    """Lock one source out after ``login_lockout_threshold`` refusals. Returns the minutes, else
    ``None`` when nothing was blocked.

    The block is an ordinary row in the tenant's blocked-IP list with an expiry, so it lifts
    itself, staff see it next to the manual ones and can remove it early. A repeat inside
    ``login_lockout_max_minutes`` doubles the next block up to that ceiling.

    Never blocked: an address on ``security.staff_ip_allowlist`` (the same list that wins in
    :func:`app.core.ipblock.is_blocked`, so blocking it would be a no-op that only hides the
    attack), and an address a human already blocked -- that row is left exactly as it is.
    """
    net = ipblock.parse_block_net(ip)
    if net is None:
        return None
    cfg = await ipblock.raw_cfg(res, tenant_id)
    lock = ipblock.lockout(cfg)
    if not lock["login_lockout_enabled"] or per_ip != lock["login_lockout_threshold"]:
        return None
    if ip_in_nets(ip, ipblock.staff_nets(cfg)):
        log.info("sign-in lockout not applied: source is on the staff allowlist")
        return None

    ceiling = max(int(lock["login_lockout_max_minutes"]), 1)
    key = f"atk:lock:{tenant_id}:{ip}"
    repeat = int(await res.redis.incr(key))
    await res.redis.expire(key, ceiling * 60)
    minutes = min(int(lock["login_lockout_minutes"]) * 2 ** min(repeat - 1, MAX_DOUBLINGS), ceiling)
    cidr = str(net)
    until = datetime.now(timezone.utc) + timedelta(minutes=minutes)

    async with tenant_session(res.maker, tenant_id) as s:
        existing = await s.scalar(
            select(BlockedIP).where(BlockedIP.tenant_id == tenant_id, BlockedIP.cidr == cidr)
        )
        if existing is not None and not is_auto(existing):
            return None  # a human's block: already in force, and not ours to change
        if existing is None:
            count = await s.scalar(
                select(func.count()).select_from(BlockedIP).where(BlockedIP.tenant_id == tenant_id)
            )
            if (count or 0) >= ipblock.MAX_BLOCKS:  # enforcement reads at most MAX_BLOCKS rows
                log.warning("sign-in lockout skipped: the blocked-IP list is full")
                return None
        else:
            # ``app_api`` holds SELECT/INSERT/DELETE on blocked_ips and no UPDATE (migration
            # 0006), so an earlier automatic row is replaced rather than extended in place
            await s.delete(existing)
            await s.flush()
        row = BlockedIP(
            tenant_id=tenant_id, cidr=cidr, note=AUTO_NOTE, expires_at=until, created_by=None
        )
        s.add(row)
        await s.flush()
        await audit(
            s,
            tenant_id=tenant_id,
            action="blocked_ip.auto_add",
            actor_role="system",
            target=f"blocked_ip:{row.id}",
            after={"cidr": cidr, "note": AUTO_NOTE, "expires_at": until.isoformat()},
            ip=ip,
            detail={"refusals": per_ip, "minutes": minutes, "repeat": repeat},
            severity="warning",
        )
        await s.commit()
    await ipblock.refresh(res, tenant_id)  # the middleware's copy, inside its few-second cache
    log.warning("sign-in lockout applied for %s min (repeat %s)", minutes, repeat)
    return minutes


def is_auto(row: BlockedIP) -> bool:
    """A row this module wrote: no actor, and the note it always writes."""
    return row.created_by is None and (row.note or "") == AUTO_NOTE


def _send(res: Resources, tenant_id: uuid.UUID, lines: list[notify_tg.T], *, once: str) -> None:
    log.warning("sign-in attack alert: %s", once.split(":", 1)[0])
    notify_tg.notify_bg(
        res,
        tenant_id,
        "payment_review",
        [*lines, notify_tg.T("security.login_attack_hint")],
        once=(once, ALERT_EVERY_S),
        label=notify_tg.T("label.urgent_login_attack"),
    )
