from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import Page, client_ip, current_user, get_db, get_lang, get_page, get_res
from app.core.errors import ApiError, NotFound
from app.core.ratelimit import enforce
from app.core.resources import Resources
from app.core.storefront import Storefront, get_storefront
from app.models import User
from app.modules.challenges import service as challenge_service
from app.modules.common import turnstile_hook
from app.modules.content.site import tenant_settings
from app.modules.orders import cancel as cancel_svc
from app.modules.orders import direct as direct_svc
from app.modules.orders import edits as edits_svc
from app.modules.orders import expedite as expedite_svc
from app.modules.orders import promo as promo_change
from app.modules.orders import service
from app.modules.orders import sms as sms_svc
from app.modules.orders.riskctl import guard_order_create
from app.modules.orders.schemas import (
    BuyerCancelIn,
    BuyNowIn,
    DirectPrecheckIn,
    DirectSessionIn,
    InputIn,
    PayIn,
    PromoCodeIn,
)

router = APIRouter(prefix="/orders", tags=["orders"])

PRECHECKS = (20, 600)  # requests; the vendor reads they may cause are limited in direct.preflight
PRECHECKS_PER_IP = (60, 600)
ORDER_ACTIONS = (20, 60)  # per user per minute: buy-now, pay, quote-accept


@asynccontextmanager
async def _watch_refusals(res: Resources, user: User) -> AsyncIterator[None]:
    """Issue #210: a buyer refused again and again by the account check used to be invisible."""
    tenant_id, user_id = user.tenant_id, user.id
    who = user.email or ""
    try:
        yield
    except ApiError as exc:
        await direct_svc.note_refusal(res, tenant_id, user_id, who, exc.code)
        raise


@router.post("/direct-precheck")
async def direct_precheck(
    body: DirectPrecheckIn,
    request: Request,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
    sf: Storefront | None = Depends(get_storefront),
) -> dict:
    """Start the account check while the buyer still reads the page (issue #191). Creates nothing;
    answers ``passed`` or the refusal that placing the order would give."""
    await enforce(res.redis, "order:precheck", str(user.id), *PRECHECKS)
    ip = client_ip(request)
    if ip:  # like order creation: many accounts at one address must not use up the vendor budget
        await enforce(res.redis, "order:precheck:ip", ip, *PRECHECKS_PER_IP)
    async with _watch_refusals(res, user):
        await service.precheck_direct(
            db,
            res.settings,
            user,
            body.product_id,
            body.variant_id,
            body.session,
            ip=ip,
            cred_sealer=res.cred_sealer,
            redis=res.redis,
            procurement=res.procurement,
            storefront=sf,
        )
    return {"status": "passed"}


@router.post("")
async def buy_now(
    body: BuyNowIn,
    request: Request,
    lang: str = Depends(get_lang),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
    sf: Storefront | None = Depends(get_storefront),
) -> dict:
    await guard_order_create(res, db, user, client_ip(request))
    async with _watch_refusals(res, user):
        order, msg = await service.buy_now(
            db,
            res.settings,
            user,
            body.product_id,
            body.qty,
            client_ip(request),
            body.src,
            body.buyer_input,
            promo_code=body.promo_code,
            storefront=sf,
            variant_id=body.variant_id,
            session=body.session,
            cred_sealer=res.cred_sealer,
            redis=res.redis,
            half_check_id=body.half_check_id,
            half_check_confirm=body.half_check_confirm,
            procurement=res.procurement,
            share_session=body.share_session,
            preorder_ack=body.preorder_ack,
        )
    code = getattr(order, "access_code_plain", None)  # shown exactly once
    reused = bool(getattr(order, "reused", False))  # #190: the buyer's open identical order
    if not reused:
        await service.broadcast_order(res, db, order, [msg])
    view = await service.one_view(db, order, user.id, lang)
    view["access_code"] = code
    view["reused"] = reused
    return view


@router.get("")
async def list_orders(
    page: Page = Depends(get_page),
    lang: str = Depends(get_lang),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    return await service.list_own(db, user, page, lang)


@router.get("/{ref}")
async def get_order(
    ref: str,
    lang: str = Depends(get_lang),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    order = await service.get_owned(db, ref, user)
    view = await service.one_view(db, order, user.id, lang)
    await service.attach_service(db, user, [view])
    return view


@router.post("/{ref}/access-code", response_model=None)
async def rotate_access_code(
    ref: str,
    request: Request,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> JSONResponse:
    """Replace the order's access code (the old one stops working) and return the new one once."""
    await enforce(res.redis, "order:accesscode", str(user.id), 10, 3600)
    code = await service.rotate_access_code(db, res.settings, ref, user, client_ip(request))
    return JSONResponse(
        {"access_code": code}, headers={"Cache-Control": "no-store", "Pragma": "no-cache"}
    )


@router.post("/{ref}/pay")
async def pay(
    ref: str,
    body: PayIn,
    request: Request,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> dict:
    await enforce(res.redis, "order:pay", str(user.id), *ORDER_ACTIONS)

    async def initiate(expected: str | None) -> str:
        return await service.pay_url(
            db, res, ref, user, body.channel, ip=client_ip(request), expected_binding=expected
        )

    return {
        "pay_url": await challenge_service.pay(request, res, db, user, "order", ref, body, initiate)
    }


@router.post("/{ref}/promo")
async def apply_promo(
    ref: str,
    body: PromoCodeIn,
    request: Request,
    lang: str = Depends(get_lang),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> dict:
    """Put a promo code on the buyer's own unpaid order (ADR-092). The same limits as the preview
    at checkout: codes cannot be guessed faster here."""
    await enforce(res.redis, "promo:validate", str(user.id), 20, 60)
    shop = await tenant_settings(db, user.tenant_id)
    await turnstile_hook.check(request, shop, "promo_validate", body.turnstile_token)
    order = await service.get_owned(db, ref, user, lock=True)
    msg = await promo_change.change_code(db, res, order, user, body.code, client_ip(request))
    await service.broadcast_order(res, db, order, [msg])
    return await service.one_view(db, order, user.id, lang)


@router.delete("/{ref}/promo")
async def remove_promo(
    ref: str,
    request: Request,
    lang: str = Depends(get_lang),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> dict:
    await enforce(res.redis, "order:promo", str(user.id), *ORDER_ACTIONS)
    order = await service.get_owned(db, ref, user, lock=True)
    msg = await promo_change.change_code(db, res, order, user, None, client_ip(request))
    await service.broadcast_order(res, db, order, [msg])
    return await service.one_view(db, order, user.id, lang)


@router.post("/{ref}/reveal", response_model=None)
async def reveal(
    ref: str,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> JSONResponse:
    order = await service.get_owned(db, ref, user)
    await db.commit()  # end the read transaction before the cross-service call
    cards = await service.reveal(res, order, user)
    return JSONResponse(
        {"secrets": [c["code"] for c in cards], "cards": cards},
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


@router.put("/{ref}/cards/{card_id}/edit")
async def save_account_edit(
    ref: str,
    card_id: uuid.UUID,
    body: edits_svc.EditIn,
    request: Request,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> dict:
    """The buyer noted a new password, 2FA key or remark for a delivered account (ADR-089)."""
    await enforce(res.redis, "order:account-edit", str(user.id), 60, 3600)
    order = await service.get_owned(db, ref, user)
    return await edits_svc.save(db, res, order, user, card_id, body, client_ip(request))


@router.get("/{ref}/card-otp", response_model=None)
async def card_otp_codes(
    ref: str,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> JSONResponse:
    """Always empty (owner decision 2026-11-17: no 3DS code reaches a buyer). Kept so old clients
    do not break."""
    await enforce(res.redis, "order:card-otp", str(user.id), 60, 60)
    order = await service.get_owned(db, ref, user)
    await db.commit()
    if order.delivery_mode != "upstream_vcc":
        raise NotFound("Order not found")
    # owner decision 2026-11-17: no 3DS code ever reaches a buyer; the route stays (empty) so old
    # clients do not break
    return JSONResponse({"items": []}, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@router.get("/{ref}/sms", response_model=None)
async def sms_info(
    ref: str,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> JSONResponse:
    """The buyer's own SMS-code order (ADR-057): session state and the current number. The code
    itself is read through reveal once the order is delivered."""
    await enforce(res.redis, "order:sms-info", str(user.id), 90, 60)
    order = await service.get_owned(db, ref, user)
    view = await sms_svc.buyer_view(db, order)
    await db.commit()
    return JSONResponse(view, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@router.post("/{ref}/sms/number", response_model=None)
async def sms_number(
    ref: str,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> JSONResponse:
    """Get the first number, or another one (owner only; a paid SMS-code order)."""
    await enforce(res.redis, "order:sms-number", str(user.id), 12, 600)
    order = await service.get_owned(db, ref, user)
    await db.commit()  # end the read transaction before the cross-service call
    await sms_svc.next_number(res.procurement, res.settings.procurement_token, order)
    view = await sms_svc.buyer_view(db, order)
    await db.commit()
    return JSONResponse(view, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@router.get("/{ref}/direct", response_model=None)
async def direct_info(
    ref: str,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> JSONResponse:
    """The buyer's own ``upstream_direct`` order: the masked account and the plan only (never the
    session). 404 for anyone else's order and for any other delivery mode."""
    await enforce(res.redis, "order:direct-info", str(user.id), 60, 60)
    order = await service.get_owned(db, ref, user)
    view = await direct_svc.owner_info(db, order)
    await db.commit()
    return JSONResponse(view, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@router.post("/{ref}/direct-session")
async def direct_session(
    ref: str,
    body: DirectSessionIn,
    request: Request,
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> dict:
    """Replace an account session that expired or was rejected (owner only; the order must be
    ``paid`` / ``manual_review``). ``started``: the order runs again right away (issue #237);
    otherwise the session is kept and staff retry the job."""
    await enforce(res.redis, "order:direct-session", str(user.id), 5, 3600)
    order = await service.get_owned(db, ref, user)
    started = await direct_svc.resupply(
        db,
        res.cred_sealer,
        order,
        body.session,
        buyer=user,
        ip=client_ip(request),
        procurement=res.procurement,
        token=res.settings.procurement_token,
        redis=res.redis,
        share=body.share_session,
    )
    await db.commit()
    if started:
        await service.broadcast_order(res, db, await service.get_owned(db, ref, user))
    return {"ok": True, "started": started}


@router.post("/{ref}/confirm")
async def confirm(
    ref: str,
    request: Request,
    lang: str = Depends(get_lang),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> dict:
    order, msg = await service.confirm(db, ref, user, client_ip(request))
    await service.broadcast_order(res, db, order, [msg])
    return await service.one_view(db, order, user.id, lang)


@router.post("/{ref}/cancel")
async def cancel(
    ref: str,
    request: Request,
    body: BuyerCancelIn | None = None,
    lang: str = Depends(get_lang),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> dict:
    """Buyer cancels a pending order; inside a checkout this cancels the whole checkout."""
    uid = user.id  # the re-query path rolls back, which expires ORM instances
    await enforce(res.redis, "order:cancel", str(uid), *ORDER_ACTIONS)
    order = await service.get_owned(db, ref, user)
    await cancel_svc.cancel_group(
        db,
        res,
        order_id=order.id,
        actor=user,
        by="buyer",
        reason=body.reason if body else None,
        ip=client_ip(request),
    )
    await db.refresh(order)
    return await service.one_view(db, order, uid, lang)


@router.post("/{ref}/expedite")
async def expedite(
    ref: str,
    request: Request,
    lang: str = Depends(get_lang),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> dict:
    """Buyer nudges the seller about a paid manual order (30 min cooldown, max 3)."""
    await enforce(res.redis, "order:expedite", str(user.id), *ORDER_ACTIONS)
    uid = user.id
    order, msg = await expedite_svc.expedite(db, ref, user, client_ip(request))
    await db.commit()
    await service.broadcast_order(res, db, order, [msg] if msg else None)
    expedite_svc.alert_staff(res, order, str(await expedite_svc.count(db, order)))
    return await service.one_view(db, order, uid, lang)


@router.patch("/{ref}/input")
async def update_input(
    ref: str,
    body: InputIn,
    request: Request,
    lang: str = Depends(get_lang),
    user: User = Depends(current_user),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> dict:
    await enforce(res.redis, "order:input", str(user.id), *ORDER_ACTIONS)
    order, msg = await service.update_input(db, ref, user, body.buyer_input, client_ip(request))
    await service.broadcast_order(res, db, order, [msg])
    return await service.one_view(db, order, user.id, lang)
