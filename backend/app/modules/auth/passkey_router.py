"""Passkey sign-in (``/auth/passkey``) and a staff member's own passkeys (``/me/passkeys``)."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit
from app.core.deps import (
    client_ip,
    forbid_custom_host,
    get_db,
    get_res,
    get_tenant_id,
    require_admin,
    require_staff,
)
from app.core.errors import Conflict, Forbidden
from app.core.ratelimit import enforce
from app.core.resources import Resources
from app.core.security import STAFF_ROLES, verify_password
from app.core.settings_v5 import merge
from app.models import Tenant, User
from app.modules.auth import confirm, passkeys, twofactor
from app.modules.auth.router import _login_event, _start_session

router = APIRouter(tags=["passkeys"])
MAX_CREDENTIAL_KEYS = 12


class CredentialIn(BaseModel):
    challenge_id: str = Field(min_length=16, max_length=64)
    credential: dict[str, Any] = Field(max_length=MAX_CREDENTIAL_KEYS)


class NameIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)

    @field_validator("name")
    @classmethod
    def _n(cls, v: str) -> str:
        v = "".join(c for c in v if c.isprintable()).strip()
        if not v:
            raise ValueError("name required")
        return v


class RegisterIn(CredentialIn, NameIn):
    pass


class ProofIn(BaseModel):
    """Only for the first passkey; later ones are confirmed with an existing passkey."""

    password: str | None = Field(None, max_length=128, repr=False)
    code: str | None = Field(None, max_length=16, repr=False)
    security_key: bool = False  # only a separate hardware key, not this computer


class RequiredIn(BaseModel):
    required: bool


def _no_store(body: dict[str, Any]) -> JSONResponse:
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


@router.post("/auth/passkey/options")
async def login_options(
    request: Request,
    tenant_id: uuid.UUID = Depends(get_tenant_id),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> JSONResponse:
    await forbid_custom_host(request, db, tenant_id)
    return _no_store(
        await passkeys.login_options(res.redis, res.settings, tenant_id, client_ip(request))
    )


@router.post("/auth/passkey/login")
async def login(
    body: CredentialIn,
    request: Request,
    tenant_id: uuid.UUID = Depends(get_tenant_id),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> JSONResponse:
    await forbid_custom_host(request, db, tenant_id)
    user = await passkeys.login(
        db, res, tenant_id, body.challenge_id, body.credential, client_ip(request)
    )
    await _login_event(request, db, res, tenant_id, user, "authenticated_passkey")
    return await _start_session(request, res, user, db=db, amr="passkey")


@router.get("/me/passkeys")
async def list_passkeys(
    user: User = Depends(require_staff), db: AsyncSession = Depends(get_db)
) -> dict[str, Any]:
    return await passkeys.status(db, user)


@router.post("/me/passkeys/options")
async def register_options(
    body: ProofIn,
    request: Request,
    user: User = Depends(require_staff),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> JSONResponse:
    await enforce(res.redis, "passkey:register", str(user.id), 20, 3600)
    if await passkeys.active(db, user):
        await confirm.require(request, db, res, user, "passkey.add", [], force=True)
    else:
        ok, _ = await verify_password(user.pw_hash, body.password or "")
        if not ok:
            raise twofactor.TwoFactorPassword("Password is incorrect")
        if await twofactor.enabled(db, user):
            await twofactor.step_up(
                db, res.redis, res.settings, user, body.code or "", client_ip(request)
            )
    out = await passkeys.register_options(
        db, res, user, res.settings.brand_name, security_key=body.security_key
    )
    await db.commit()  # the code or signature above is spent
    return _no_store(out)


@router.post("/me/passkeys", status_code=201)
async def register(
    body: RegisterIn,
    request: Request,
    user: User = Depends(require_staff),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> dict[str, Any]:
    row = await passkeys.register(
        db, res, user, body.challenge_id, body.credential, body.name, client_ip(request)
    )
    return passkeys.view(row)


@router.put("/me/passkeys/required")
async def set_required(
    body: RequiredIn,
    request: Request,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> dict[str, Any]:
    """Refuse every other way in for staff. Older staff sessions without a passkey end."""
    if not await passkeys.active(db, admin):
        raise Conflict("Two working passkeys are needed", code="passkey_need_two")
    if body.required and (problem := await passkeys.not_ready(db, admin)) is not None:
        raise Conflict("Not every requirement is met", code=problem)
    old = await passkeys.required(db, admin.tenant_id)
    await confirm.require(
        request, db, res, admin, "passkey.required",
        [confirm.line("staff_passkey_required", body.required, old)], force=True,
    )  # fmt: skip
    tid, uid = admin.tenant_id, admin.id
    tenant = await db.scalar(select(Tenant).where(Tenant.id == tid).with_for_update())
    assert tenant is not None
    new = dict(tenant.settings or {})
    new["security"] = merge(new, "security", {"staff_passkey_required": body.required})
    tenant.settings = new
    await audit(
        db,
        tenant_id=tid,
        action="security.passkey_required",
        actor_id=uid,
        actor_role=admin.role,
        before={"required": old},
        after={"required": body.required},
        ip=client_ip(request),
        severity="critical",
    )
    staff = list(
        await db.scalars(select(User.id).where(User.tenant_id == tid, User.role.in_(STAFF_ROLES)))
    )
    await db.commit()
    if body.required:
        for sid in staff:
            await res.sessions.revoke_weak_sessions(sid)
    return {"required": body.required}


@router.patch("/me/passkeys/{pid}")
async def rename(
    pid: uuid.UUID,
    body: NameIn,
    user: User = Depends(require_staff),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    row = await passkeys.own(db, user, pid)
    row.name = body.name
    await db.commit()
    return passkeys.view(row)


@router.delete("/me/passkeys/{pid}", status_code=204)
async def remove(
    pid: uuid.UUID,
    request: Request,
    user: User = Depends(require_staff),
    db: AsyncSession = Depends(get_db),
    res: Resources = Depends(get_res),
) -> Response:
    row = await passkeys.own(db, user, pid)
    if await passkeys.required(db, user.tenant_id) and len(await passkeys.active(db, user)) <= 2:
        raise Forbidden("Add another passkey before removing this one", code="passkey_need_two")
    await confirm.require(
        request, db, res, user, "passkey.remove", [confirm.line("name", None, row.name)],
        force=True,
    )  # fmt: skip
    await passkeys.remove(db, res, user, row, client_ip(request))
    return Response(status_code=204)
