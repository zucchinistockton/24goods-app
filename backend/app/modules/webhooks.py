"""Supplier webhooks (review-v12 §6). ``POST /api/v1/webhooks/zovocard``: no session, no CSRF.

Raw body (<= 64 KiB) -> HMAC-SHA256 over the raw bytes, constant-time compare against the
production and the sandbox signing secret (the match also tells which supplier account sent
it) -> masked whitelist payload -> ``INSERT ... ON CONFLICT DO NOTHING`` into supplier_events ->
``supplier.event`` outbox row -> 200 fast. A webhook never fulfils anything by itself: the
procurement engine re-queries the supplier first. The API holds only the webhook signing
secrets, never a supplier API secret. Bad signature: 401 with no detail.

SMSPool (ADR-088) and Avanfinity (ADR-094): the signing secret is saved in the console
(encrypted, like the mail password). An SMSPool event wakes procurement directly instead of through
the outbox.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from types import ModuleType
from typing import Any, NamedTuple

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import notify_tg, secretbox
from app.core.audit import audit
from app.core.deps import client_ip, get_db, get_res
from app.core.ratelimit import hit
from app.core.resources import Resources
from app.models import Order, Outbox, ProcurementJob, SupplierAccount, SupplierWebhookEvent, Tenant
from app.modules.realtime.publish import publish, staff_channel
from app.suppliers.avanfinity import webhook as avan_hook
from app.suppliers.base import WebhookRejected
from app.suppliers.smspool import webhook as pool_hook
from app.suppliers.vmcardio import webhook as vm_hook
from app.suppliers.zovocard.webhook import MAX_BODY, normalise, verify_signature

log = logging.getLogger("app.webhooks")

router = APIRouter(prefix="/webhooks", tags=["webhooks"])
ZOVOCARD_PATH = "/api/v1/webhooks/zovocard"
VMCARDIO_PATH = "/api/v1/webhooks/vmcardio"


class ConsoleHook(NamedTuple):
    """A webhook whose signing secret is saved on the Suppliers page."""

    path: str
    secret: str  # its name in tenant_secrets
    module: ModuleType  # SECRET_RE, TEST, MAX_BODY, verify_signature, normalise


CONSOLE_HOOKS = {
    "smspool": ConsoleHook("/api/v1/webhooks/smspool", "smspool_webhook_secret", pool_hook),
    "avanfinity": ConsoleHook(
        "/api/v1/webhooks/avanfinity", "avanfinity_webhook_secret", avan_hook
    ),
}
PUSH_TIMEOUT_S = 2.0  # SMSPool waits five seconds for our answer
PER_IP_PER_MIN = 300
GLOBAL_PER_MIN = 600  # vmcardio: every address together

# ZovoCard direct order waiting for the operator's Stripe verification (vendor §6.21: 180 s,
# at most two tries). Terminal vendor statuses never alert (nothing left to complete).
VERIFY_WINDOW_S = 180
VERIFY_DEDUP_S = 900
_VERIFY_TERMINAL = frozenset(
    {"completed", "failed", "failed_precharge", "cancelled", "declined", "expired", "rejected"}
)


def needs_verification(kind: str, payload: Mapping[str, Any]) -> bool:
    """A NEW ``gpt_direct.*`` event that asks a human to finish the Stripe check now."""
    if not kind.startswith("gpt_direct."):
        return False
    if payload.get("stage") != "native_captcha" and payload.get("captcha_kind") != "stripe_3ds":
        return False
    if payload.get("captcha_state") == "solving":
        return False
    return str(payload.get("status") or "").lower() not in _VERIFY_TERMINAL


def verify_deadline(expires_at: Any, now: datetime | None = None) -> tuple[int, datetime]:
    """(seconds left, deadline) from the vendor's RFC 3339 time; ``now + 180 s`` when absent or
    unparseable; never negative."""
    now = now or datetime.now(timezone.utc)
    deadline = now + timedelta(seconds=VERIFY_WINDOW_S)
    if isinstance(expires_at, str) and expires_at:
        try:
            parsed = datetime.fromisoformat(expires_at.strip().replace("Z", "+00:00"))
            deadline = parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    deadline = deadline.astimezone(timezone.utc)
    return max(0, int((deadline - now).total_seconds())), deadline


async def _our_order_no(
    db: AsyncSession, tenant_id: uuid.UUID, vendor_order_id: str, client_request_id: str | None
) -> str | None:
    """The order number of OUR job for this vendor order, tenant-filtered (None: not ours)."""
    conds = [ProcurementJob.upstream_ref == vendor_order_id]
    if client_request_id:
        conds.append(ProcurementJob.client_request_id == client_request_id)
    for cond in conds:
        no = await db.scalar(
            select(Order.order_no)
            .join(ProcurementJob, ProcurementJob.order_id == Order.id)
            .where(
                ProcurementJob.tenant_id == tenant_id,
                Order.tenant_id == tenant_id,
                cond,
            )
            .limit(1)
        )
        if no:
            return str(no)
    return None


async def alert_direct_verify(
    db: AsyncSession, res: Resources, tenant_id: uuid.UUID, payload: Mapping[str, Any]
) -> None:
    """Telegram + staff realtime alert for one verification event. Best effort: never raises."""
    try:
        vendor_id = str(payload.get("order_id") or payload.get("cdk_id") or "")[:64]
        expires = payload.get("captcha_expires_at")
        crid = payload.get("client_request_id")
        order_no = await _our_order_no(
            db, tenant_id, vendor_id, crid if isinstance(crid, str) and crid else None
        )
        secs, deadline = verify_deadline(expires)
        who: notify_tg.Line = (
            notify_tg.T("order.no", no=order_no)
            if order_no
            else notify_tg.T("verify.vendor_order", id=vendor_id or "?")
        )
        notify_tg.notify_bg(
            res,
            tenant_id,
            "direct_verify",
            [
                who,
                notify_tg.T("verify.deadline", secs=secs, time=deadline.strftime("%H:%M:%S")),
                notify_tg.T("verify.action"),
            ],
            link=notify_tg.admin_link(res, "orders"),
            once=(f"direct_verify:{vendor_id}:{expires or ''}", VERIFY_DEDUP_S),
            label=notify_tg.T("label.urgent_direct_verify"),
        )
        await publish(
            res.redis,
            staff_channel(tenant_id),
            "attention",
            {
                "kind": "direct_verify",
                "order_no": order_no,
                "vendor_order_id": vendor_id,
                "expires_at": deadline.strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        )
    except Exception as exc:  # an alert must never fail the webhook reply
        log.warning("direct verify alert skipped (%s)", type(exc).__name__)


@router.post("/zovocard", response_model=None)
async def zovocard_webhook(
    request: Request, db: AsyncSession = Depends(get_db), res: Resources = Depends(get_res)
) -> Response:
    allowed, _ = await hit(
        res.redis, "webhook:zovocard", client_ip(request) or "-", PER_IP_PER_MIN, 60
    )
    if not allowed:
        return Response(status_code=429)
    declared = request.headers.get("content-length", "0")
    if not declared.isdigit() or int(declared) > MAX_BODY:
        return Response(status_code=413)
    raw = await request.body()
    if len(raw) > MAX_BODY:
        return Response(status_code=413)
    s = res.settings
    env = None
    secret = ""
    # one setting may hold several comma-separated keys: the vendor signs the general callback and
    # each API-key subscription with different secrets. Every candidate is compared in constant
    # time; the FIRST key of the environment stays the dedup key material, whichever one signed.
    for name, value in (
        ("production", s.zovocard_webhook_secret),
        ("sandbox", s.zovocard_sandbox_webhook_secret),
    ):
        secrets = [x.strip() for x in value.split(",") if x.strip()]
        if any([verify_signature(raw, request.headers, sec) for sec in secrets]):
            env, secret = name, secrets[0]
            break
    if env is None:
        log.warning("zovocard webhook: bad signature")
        return Response(status_code=401)
    try:
        data = json.loads(raw)
        items = data if isinstance(data, list) else [data]
        if not items or len(items) > 50 or not all(isinstance(i, dict) for i in items):
            raise WebhookRejected("malformed")
        events = [normalise(i, secret) for i in items]
    except (ValueError, UnicodeDecodeError, RecursionError, WebhookRejected):
        return Response(status_code=400)
    tenant = await db.scalar(
        select(Tenant.id).where(Tenant.id == request.state.tenant_id, Tenant.kind == "platform")
    )
    supplier_id = (
        await db.scalar(
            select(SupplierAccount.id).where(
                SupplierAccount.tenant_id == tenant,
                SupplierAccount.code == "zovocard",
                SupplierAccount.env == env,
            )
        )
        if tenant is not None
        else None
    )
    if tenant is None or supplier_id is None:
        # signed but no matching account here: acknowledge (stop retries), keep nothing
        log.warning("zovocard webhook: no %s supplier account on this tenant", env)
        return Response(status_code=200)
    new = 0
    verify: list[Mapping[str, Any]] = []
    # 3-D Secure one-time codes are no longer forwarded to buyers (owner decision 2026-11-17):
    # the raw code is not even read; the event is stored with its whitelisted, OTP-free payload
    for ev in events:
        eid = uuid.uuid4()
        inserted = await db.scalar(
            pg_insert(SupplierWebhookEvent)
            .values(
                id=eid,
                tenant_id=tenant,
                supplier_id=supplier_id,
                dedup_key=ev.dedup_key,
                kind=ev.kind,
                payload=dict(ev.payload),
            )
            .on_conflict_do_nothing(index_elements=["supplier_id", "dedup_key"])
            .returning(SupplierWebhookEvent.id)
        )
        if inserted is None:
            continue  # duplicate delivery (at-least-once): already queued once
        new += 1
        if needs_verification(ev.kind, ev.payload):
            verify.append(dict(ev.payload))
        db.add(
            Outbox(
                tenant_id=tenant,
                topic="supplier.event",
                key=f"supplier_event:{eid}",
                payload={"event_id": str(eid), "supplier_id": str(supplier_id)},
            )
        )
    if new:
        await audit(
            db,
            tenant_id=tenant,
            action="supplier.webhook_received",
            target=f"supplier:{supplier_id}",
            detail={"events": new, "kinds": sorted({e.kind for e in events})[:10]},
        )
    await db.commit()
    for payload in verify[:5]:  # a flood of events cannot become a flood of alerts
        await alert_direct_verify(db, res, tenant, payload)
    return Response(status_code=200)


async def _read_body(request: Request, limit: int) -> bytes | None:
    """The raw body, or None when it is larger than ``limit``."""
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > limit):
        return None
    # a chunked body has no declared length: read with a hard limit of our own
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/vmcardio", response_model=None)
async def vmcardio_webhook(
    request: Request, db: AsyncSession = Depends(get_db), res: Resources = Depends(get_res)
) -> Response:
    """ADR-055: a vmcardio card transaction. Only a hint: stored (whitelisted, no card number, size
    limited) for the staff timeline / ops review, never read by the engine and never changing
    money or order state. ``X-VM-SIGN`` is verified when ``APP_VMCARDIO_WEBHOOK_PUBLIC_KEY`` is
    set (bad signature: 401). Without a key production refuses (401) until it is set; dev / test
    store the event as unverified."""
    allowed, _ = await hit(
        res.redis, "webhook:vmcardio", client_ip(request) or "-", PER_IP_PER_MIN, 60
    )
    if allowed:  # one global cap on top of the per-IP one (a forged flood from many addresses)
        allowed, _ = await hit(res.redis, "webhook:vmcardio:all", "-", GLOBAL_PER_MIN, 60)
    if not allowed:
        return Response(status_code=429)
    raw = await _read_body(request, vm_hook.MAX_BODY)
    if raw is None:
        return Response(status_code=413)
    key = vm_hook.load_public_key(res.settings.vmcardio_webhook_public_key)
    if res.settings.vmcardio_webhook_public_key.strip() and key is None:
        log.error("vmcardio webhook: the configured public key is unreadable")
        return Response(status_code=503)  # never downgrade to "unverified" on a broken key
    if key is None and res.settings.is_prod:
        log.warning("vmcardio webhook refused: no public key configured")
        return Response(status_code=401)
    verified = key is not None
    if key is not None and not vm_hook.verify_signature(raw, request.headers, key):
        log.warning("vmcardio webhook: bad signature")
        return Response(status_code=401)
    try:
        data = json.loads(raw)
        dedup, payload = vm_hook.normalise(data, verified=verified)
    except (ValueError, UnicodeDecodeError, RecursionError, WebhookRejected):
        return Response(status_code=400)
    tenant = await db.scalar(
        select(Tenant.id).where(Tenant.id == request.state.tenant_id, Tenant.kind == "platform")
    )
    supplier_id = (
        await db.scalar(
            select(SupplierAccount.id)
            .where(
                SupplierAccount.tenant_id == tenant,
                SupplierAccount.adapter == "vmcardio",
                SupplierAccount.enabled.is_(True),
            )
            .order_by(SupplierAccount.env.desc(), SupplierAccount.created_at)  # production first
            .limit(1)
        )
        if tenant is not None
        else None
    )
    ok = {"code": 0, "msg": "ok"}
    if tenant is None or supplier_id is None:
        log.warning("vmcardio webhook: no vmcardio supplier account on this tenant")
        return JSONResponse(ok)
    inserted = await db.scalar(
        pg_insert(SupplierWebhookEvent)
        .values(
            id=uuid.uuid4(),
            tenant_id=tenant,
            supplier_id=supplier_id,
            dedup_key=dedup,
            kind=vm_hook.KIND,
            payload=payload,
            processed_at=func.now(),  # a hint: no outbox row, nothing consumes it
        )
        .on_conflict_do_nothing(index_elements=["supplier_id", "dedup_key"])
        .returning(SupplierWebhookEvent.id)
    )
    if inserted is not None and verified:  # an unverified (forgeable) event writes no audit row
        await audit(
            db,
            tenant_id=tenant,
            action="supplier.webhook_received",
            target=f"supplier:{supplier_id}",
            detail={"events": 1, "kinds": [vm_hook.KIND], "verified": verified},
        )
    await db.commit()
    return JSONResponse(ok)


async def _signed(
    request: Request,
    db: AsyncSession,
    res: Resources,
    adapter: str,
) -> Response | tuple[uuid.UUID, uuid.UUID, Any]:
    """SMSPool and Avanfinity: rate limit, size, signature with the secret saved in the console, and
    the supplier of this shop. An answer, or (tenant, supplier, event)."""
    hook, secret_name = CONSOLE_HOOKS[adapter].module, CONSOLE_HOOKS[adapter].secret
    allowed, _ = await hit(
        res.redis, f"webhook:{adapter}", client_ip(request) or "-", PER_IP_PER_MIN, 60
    )
    if allowed:
        allowed, _ = await hit(res.redis, f"webhook:{adapter}:all", "-", GLOBAL_PER_MIN, 60)
    if not allowed:
        return Response(status_code=429)
    raw = await _read_body(request, hook.MAX_BODY)
    if raw is None:
        return Response(status_code=413)
    tenant = await db.scalar(
        select(Tenant.id).where(Tenant.id == request.state.tenant_id, Tenant.kind == "platform")
    )
    secret = await secretbox.get_secret(db, res.settings, tenant, secret_name) if tenant else None
    if tenant is None or not secret:
        log.warning("%s webhook refused: no signing secret saved", adapter)
        return Response(status_code=503)
    if not hook.verify_signature(raw, request.headers, secret):
        log.warning("%s webhook: bad signature", adapter)
        return Response(status_code=401)
    try:
        ev = hook.normalise(json.loads(raw))
    except (ValueError, UnicodeDecodeError, RecursionError, WebhookRejected):
        return Response(status_code=400)
    supplier_id = await db.scalar(
        select(SupplierAccount.id)
        .where(SupplierAccount.tenant_id == tenant, SupplierAccount.adapter == adapter)
        .order_by(SupplierAccount.enabled.desc(), SupplierAccount.env, SupplierAccount.created_at)
        .limit(1)
    )
    if supplier_id is None:
        log.warning("%s webhook: no such supplier on this tenant", adapter)
        return Response(status_code=200)
    return tenant, supplier_id, ev


@router.post("/smspool", response_model=None)
async def smspool_webhook(
    request: Request, db: AsyncSession = Depends(get_db), res: Resources = Depends(get_res)
) -> Response:
    """ADR-088: SMSPool tells us that a number of ours got its code. The code in the body is dropped
    here unread: this process only names the number to procurement, which reads the code from
    SMSPool itself and seals it. So a forged or repeated message can deliver nothing.

    Every event is stored once (id, kind, order id at the supplier). After the signature we always
    answer 200: SMSPool switches a webhook off after 100 lost messages, and the poll reads every
    number anyway."""
    got = await _signed(request, db, res, "smspool")
    if isinstance(got, Response):
        return got
    tenant, supplier_id, ev = got
    payload = {"order_code": ev.order_code, "status": ev.status}
    inserted = await db.scalar(
        pg_insert(SupplierWebhookEvent)
        .values(
            id=uuid.uuid4(),
            tenant_id=tenant,
            supplier_id=supplier_id,
            dedup_key=ev.event_id,
            kind=ev.kind,
            payload={k: v for k, v in payload.items() if v is not None},
            processed_at=func.now(),  # no outbox row: procurement is told below
        )
        .on_conflict_do_nothing(index_elements=["supplier_id", "dedup_key"])
        .returning(SupplierWebhookEvent.id)
    )
    await db.commit()
    if inserted is not None and ev.order_code:
        await _tell_procurement(res, tenant, supplier_id, ev.order_code)
    return Response(status_code=200)


@router.post("/avanfinity", response_model=None)
async def avanfinity_webhook(
    request: Request, db: AsyncSession = Depends(get_db), res: Resources = Depends(get_res)
) -> Response:
    """ADR-094: cards, money, deposits and OpenAI orders at Avanfinity. An event is a hint: it is
    stored once, and one about our cards or an order makes procurement ask Avanfinity again at once.
    It never delivers, pays or books anything."""
    got = await _signed(request, db, res, "avanfinity")
    if isinstance(got, Response):
        return got
    tenant, supplier_id, ev = got
    eid, wakes = uuid.uuid4(), avan_hook.wakes(ev)
    inserted = await db.scalar(
        pg_insert(SupplierWebhookEvent)
        .values(
            id=eid,
            tenant_id=tenant,
            supplier_id=supplier_id,
            dedup_key=ev.event_id,
            kind=ev.kind,
            payload=ev.payload,
            processed_at=None if wakes else func.now(),
        )
        .on_conflict_do_nothing(index_elements=["supplier_id", "dedup_key"])
        .returning(SupplierWebhookEvent.id)
    )
    if inserted is not None and wakes:
        db.add(
            Outbox(
                tenant_id=tenant,
                topic="supplier.event",
                key=f"supplier_event:{eid}",
                payload={"event_id": str(eid), "supplier_id": str(supplier_id)},
            )
        )
    await db.commit()
    return Response(status_code=200)


async def _tell_procurement(
    res: Resources, tenant: uuid.UUID, supplier_id: uuid.UUID, upstream_id: str
) -> None:
    """Best effort: when procurement is away, its poll finds the code after the restart."""
    token = res.settings.procurement_token
    if res.procurement is None or len(token) < 32:
        return
    try:
        r = await res.procurement.post(
            "/internal/sms/push",
            json={
                "tenant_id": str(tenant),
                "supplier_id": str(supplier_id),
                "upstream_id": upstream_id,
            },
            headers={"X-Internal-Token": token},
            timeout=PUSH_TIMEOUT_S,
        )
        if r.status_code != 202:
            log.warning("smspool webhook: procurement answered %s", r.status_code)
    except httpx.HTTPError as exc:
        log.warning("smspool webhook: procurement not reached (%s)", type(exc).__name__)
