"""Passkeys for staff (WebAuthn, ADR-084, docs/passkey-step-up.md).

The server stores a public key only, so neither a stolen password, nor a stolen TOTP secret, nor a
copy of the database signs anybody in, and the browser refuses to sign for another address.

* A challenge is random, lives 120 s in Redis, is read once and belongs to one purpose.
* RP ID = the exact host of ``public_base_url``; the origin is compared exactly. Neither comes from
  the request.
* The device must verify its user (PIN, fingerprint, face): asked for and checked here.

This does NOT stop somebody with root on this host (docs/passkey-step-up.md section 1).
The library is imported on first use: the delivery and procurement processes never need it.
"""

from __future__ import annotations

import base64
import json
import logging
import secrets
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from redis.asyncio import Redis
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import notify_tg, suspend
from app.core.audit import audit
from app.core.config import Settings
from app.core.errors import ApiError, Conflict, NotFound
from app.core.ratelimit import blocked, enforce, hit
from app.core.resources import Resources
from app.core.security import STAFF_ROLES
from app.models import AuditLog, Tenant, User, WebAuthnCredential
from app.modules.common.views import iso

log = logging.getLogger("app.auth.passkeys")

CHALLENGE_TTL_S = 120
MAX_PER_USER = 10
IP_FAILURES = (5, 60)  # the password step's limit, on the same key
OPTIONS_PER_IP = (30, 600)
KEY_TRANSPORTS = {"usb", "nfc", "ble", "smart-card"}  # a separate device, not this computer
TRANSPORTS = KEY_TRANSPORTS | {"internal", "hybrid", "cable"}


class PasskeyInvalid(ApiError):
    """The passkey was not accepted"""

    status, code = 401, "passkey_invalid"


class PasskeyRejected(ApiError):
    """A refused passkey inside a session. 422, not 401: the session itself is fine."""

    status, code = 422, "passkey_invalid"


class NotASecurityKey(ApiError):
    """Asked for a hardware key, but a computer, phone or cloud account answered"""

    status, code = 422, "passkey_not_key"


class PasskeyRequired(ApiError):
    """Staff sign in with a passkey"""

    status, code = 403, "passkey_required"


class PasskeySession(ApiError):
    """Sign in again, with a passkey"""

    status, code = 401, "passkey_required"


def rp(settings: Settings) -> tuple[str, str]:
    """(RP ID, expected origin), from configuration."""
    u = urlsplit(settings.passkey_origin or settings.public_base_url)
    port = f":{u.port}" if u.port and u.port != {"https": 443, "http": 80}.get(u.scheme) else ""
    return u.hostname or "", f"{u.scheme}://{u.hostname}{port}"


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def unb64(text: Any) -> bytes:
    if not isinstance(text, str) or len(text) > 4096:
        raise ValueError("not base64url")
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


# ------------------------------------------------------------------ challenges
async def new_challenge(
    redis: Redis, purpose: str, tenant_id: uuid.UUID, user_id: uuid.UUID | None = None
) -> tuple[str, bytes]:
    cid, challenge = secrets.token_urlsafe(24), secrets.token_bytes(32)
    data = {"tid": str(tenant_id), "uid": str(user_id or ""), "c": b64(challenge)}
    await redis.set(f"wa:{purpose}:{cid}", json.dumps(data), ex=CHALLENGE_TTL_S)
    return cid, challenge


async def take_challenge(
    redis: Redis, purpose: str, cid: str, tenant_id: uuid.UUID, user_id: uuid.UUID | None = None
) -> bytes | None:
    """The challenge, once, when purpose, tenant and user all match."""
    raw = await redis.getdel(f"wa:{purpose}:{cid}")
    if not raw:
        return None
    data = json.loads(raw)
    if data["tid"] != str(tenant_id) or data["uid"] != str(user_id or ""):
        return None
    return unb64(data["c"])


# ------------------------------------------------------------------ rows
def _live(tenant_id: uuid.UUID, user_id: uuid.UUID) -> tuple[Any, ...]:
    return (
        WebAuthnCredential.tenant_id == tenant_id,
        WebAuthnCredential.user_id == user_id,
        WebAuthnCredential.revoked_at.is_(None),
    )


async def active(db: AsyncSession, user: User) -> list[WebAuthnCredential]:
    q = select(WebAuthnCredential).where(*_live(user.tenant_id, user.id))
    return list(await db.scalars(q.order_by(WebAuthnCredential.created_at)))


def is_key(transports: list[str]) -> bool:
    return bool(KEY_TRANSPORTS & set(transports)) and "internal" not in transports


def view(row: WebAuthnCredential) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "name": row.name,
        "synced": row.backup_eligible,  # may be copied to a cloud account
        "security_key": is_key(row.transports) and not row.backup_eligible,
        "created_at": iso(row.created_at),
        "last_used_at": iso(row.last_used_at),
        "last_used_ip": row.last_used_ip,
    }


async def required(db: AsyncSession, tenant_id: uuid.UUID) -> bool:
    """Whether staff of this tenant may only sign in with a passkey."""
    flag = Tenant.settings["security"]["staff_passkey_required"].as_boolean()
    return bool(await db.scalar(select(flag).where(Tenant.id == tenant_id)))


async def status(db: AsyncSession, user: User) -> dict[str, Any]:
    return {
        "items": [view(r) for r in await active(db, user)],
        "required": await required(db, user.tenant_id),
    }


# ------------------------------------------------------------------ signatures
def _descriptors(rows: list[WebAuthnCredential]) -> list[Any]:
    from webauthn.helpers.structs import AuthenticatorTransport, PublicKeyCredentialDescriptor

    return [
        PublicKeyCredentialDescriptor(
            id=r.credential_id,
            transports=[AuthenticatorTransport(t) for t in r.transports if t in TRANSPORTS] or None,
        )
        for r in rows
    ]


def request_options(
    settings: Settings, challenge: bytes, rows: list[WebAuthnCredential]
) -> dict[str, Any]:
    from webauthn import generate_authentication_options, options_to_json
    from webauthn.helpers.structs import UserVerificationRequirement

    out = generate_authentication_options(
        rp_id=rp(settings)[0],
        challenge=challenge,
        timeout=CHALLENGE_TTL_S * 1000,
        allow_credentials=_descriptors(rows),
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    return json.loads(options_to_json(out))


async def verify(
    db: AsyncSession,
    settings: Settings,
    row: WebAuthnCredential,
    credential: dict[str, Any],
    challenge: bytes,
    ip: str | None,
) -> bool:
    """Check one signature and move the counter forward. The caller commits."""
    from webauthn import verify_authentication_response
    from webauthn.helpers.exceptions import WebAuthnException

    rp_id, origin = rp(settings)
    try:
        done = verify_authentication_response(
            credential=credential,
            expected_challenge=challenge,
            expected_rp_id=rp_id,
            expected_origin=origin,
            credential_public_key=row.public_key,
            credential_current_sign_count=row.sign_count,  # a counter that goes back is refused
            require_user_verification=True,
        )
    except (WebAuthnException, ValueError, KeyError, TypeError) as exc:
        log.warning("passkey refused (%s)", type(exc).__name__)
        return False
    moved = await db.execute(
        update(WebAuthnCredential)
        .where(
            WebAuthnCredential.id == row.id,
            WebAuthnCredential.sign_count == row.sign_count,  # two parallel uses: one wins
            WebAuthnCredential.revoked_at.is_(None),
        )
        .values(
            sign_count=done.new_sign_count,
            last_used_at=datetime.now(timezone.utc),
            last_used_ip=(ip or "")[:64] or None,
        )
    )
    return moved.rowcount == 1  # type: ignore[attr-defined]


# ------------------------------------------------------------------ sign-in
async def login_options(
    redis: Redis, settings: Settings, tenant_id: uuid.UUID, ip: str | None
) -> dict[str, Any]:
    """No account is named, so the answer says nothing about which accounts exist."""
    await enforce(redis, "passkey:options", ip or "-", *OPTIONS_PER_IP)
    cid, challenge = await new_challenge(redis, "login", tenant_id)
    return {"challenge_id": cid, "options": request_options(settings, challenge, [])}


async def login(
    db: AsyncSession,
    res: Resources,
    tenant_id: uuid.UUID,
    challenge_id: str,
    credential: dict[str, Any],
    ip: str | None,
) -> User:
    await blocked(res.redis, "loginfail:ip", ip or "-", *IP_FAILURES)
    challenge = await take_challenge(res.redis, "login", challenge_id, tenant_id)
    row = user = None
    try:
        raw_id = unb64(credential.get("rawId"))
    except ValueError:
        raw_id = b""
    if challenge is not None and raw_id:
        row = await db.scalar(
            select(WebAuthnCredential).where(
                WebAuthnCredential.credential_id == raw_id,
                WebAuthnCredential.tenant_id == tenant_id,
                WebAuthnCredential.revoked_at.is_(None),
            )
        )
    if row is not None:
        user = await db.scalar(
            select(User).where(User.id == row.user_id, User.tenant_id == tenant_id)
        )
    ok = (
        challenge is not None
        and row is not None
        and user is not None
        and user.status == "active"
        and user.role in STAFF_ROLES
        and await verify(db, res.settings, row, credential, challenge, ip)
    )
    if not ok or user is None or row is None:
        await hit(res.redis, "loginfail:ip", ip or "-", *IP_FAILURES)
        uid = user.id if user is not None else None
        await db.rollback()
        await audit(
            db,
            tenant_id=tenant_id,
            action="auth.passkey_failed",
            actor_id=uid,
            target=f"user:{uid}" if uid else None,
            ip=ip,
            severity="warning",
        )
        await db.commit()
        if uid is not None:  # a real passkey with a wrong signature or counter is never routine
            security_alert(
                res, tenant_id, "security.passkey_refused", once=f"passkey_refused:{uid}", ip=ip
            )
        raise PasskeyInvalid("The passkey was not accepted")
    await suspend.enforce(db, user)
    user.last_login_at = datetime.now(timezone.utc)
    await audit(
        db,
        tenant_id=tenant_id,
        action="auth.login",
        actor_id=user.id,
        actor_role=user.role,
        target=f"user:{user.id}",
        ip=ip,
        detail={"second_factor": "passkey", "passkey": str(row.id)},
    )
    await db.commit()
    return user


async def refuse_weak(
    db: AsyncSession, res: Resources, user: User, ip: str | None, *, method: str
) -> None:
    """Staff + "passkey required" + any other way in: refuse, record, alert."""
    if user.role not in STAFF_ROLES or not await required(db, user.tenant_id):
        return
    uid, tid, role = user.id, user.tenant_id, user.role
    await db.rollback()
    await audit(
        db,
        tenant_id=tid,
        action="auth.passkey_required",
        actor_id=uid,
        actor_role=role,
        target=f"user:{uid}",
        ip=ip,
        detail={"method": method},
        severity="critical",
    )
    await db.commit()
    security_alert(res, tid, "security.weak_signin_refused", once=f"weak:{uid}", ip=ip)
    raise PasskeyRequired("Staff sign in with a passkey")


# ------------------------------------------------------------------ own passkeys
async def register_options(
    db: AsyncSession, res: Resources, user: User, rp_name: str, *, security_key: bool = False
) -> dict[str, Any]:
    """Creation options. The caller has proven the user (password and code, or a passkey).

    ``security_key``: the browser may offer only a separate device. Without it Chrome likes to
    save the passkey in the Google account of the profile instead of on the key.
    """
    from webauthn import generate_registration_options, options_to_json
    from webauthn.helpers.structs import (
        AuthenticatorAttachment,
        AuthenticatorSelectionCriteria,
        PublicKeyCredentialHint,
        ResidentKeyRequirement,
        UserVerificationRequirement,
    )

    rows = await active(db, user)
    if len(rows) >= MAX_PER_USER:
        raise Conflict("Too many passkeys: remove one first", code="passkey_limit")
    purpose = "register-key" if security_key else "register"
    cid, challenge = await new_challenge(res.redis, purpose, user.tenant_id, user.id)
    out = generate_registration_options(
        rp_id=rp(res.settings)[0],
        rp_name=rp_name,
        user_id=user.id.bytes,
        user_name=user.email,
        user_display_name=user.display_name or user.email,
        challenge=challenge,
        timeout=CHALLENGE_TTL_S * 1000,
        authenticator_selection=AuthenticatorSelectionCriteria(
            authenticator_attachment=(
                AuthenticatorAttachment.CROSS_PLATFORM if security_key else None
            ),
            resident_key=ResidentKeyRequirement.REQUIRED,  # sign-in names no account
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=_descriptors(rows),
        hints=[PublicKeyCredentialHint.SECURITY_KEY] if security_key else None,
    )
    return {"challenge_id": cid, "options": json.loads(options_to_json(out))}


async def register(
    db: AsyncSession,
    res: Resources,
    user: User,
    challenge_id: str,
    credential: dict[str, Any],
    name: str,
    ip: str | None,
) -> WebAuthnCredential:
    from webauthn import verify_registration_response
    from webauthn.helpers.exceptions import WebAuthnException
    from webauthn.helpers.structs import CredentialDeviceType

    want_key = False
    challenge = await take_challenge(res.redis, "register", challenge_id, user.tenant_id, user.id)
    if challenge is None:
        challenge = await take_challenge(
            res.redis, "register-key", challenge_id, user.tenant_id, user.id
        )
        want_key = challenge is not None
    if challenge is None:
        raise PasskeyRejected("This took too long: start again")
    rp_id, origin = rp(res.settings)
    try:
        done = verify_registration_response(
            credential=credential,
            expected_challenge=challenge,
            expected_rp_id=rp_id,
            expected_origin=origin,
            require_user_verification=True,
        )
    except (WebAuthnException, ValueError, KeyError, TypeError) as exc:
        log.warning("passkey registration refused (%s)", type(exc).__name__)
        raise PasskeyRejected("The passkey was not accepted") from None
    said = credential["response"].get("transports")
    said = said if isinstance(said, list) else []
    transports = sorted(TRANSPORTS & {t for t in said if isinstance(t, str)})
    synced = done.credential_device_type == CredentialDeviceType.MULTI_DEVICE
    # The device's own word (no attestation is asked for): this catches a wrong click, not a lie.
    # The person registering is already proven, so there is nobody here to deceive but themselves.
    if want_key and (synced or (transports and not is_key(transports))):
        raise NotASecurityKey("That was not a security key")
    row = WebAuthnCredential(
        tenant_id=user.tenant_id,
        user_id=user.id,
        credential_id=done.credential_id,
        public_key=done.credential_public_key,
        sign_count=done.sign_count,
        aaguid=done.aaguid[:36],
        backup_eligible=synced,
        transports=transports,
        name=name,
    )
    db.add(row)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise Conflict("This passkey is already registered", code="passkey_exists") from None
    await audit(
        db,
        tenant_id=user.tenant_id,
        action="auth.passkey_added",
        actor_id=user.id,
        actor_role=user.role,
        target=f"passkey:{row.id}",
        after={"name": name, "synced": row.backup_eligible},
        ip=ip,
        severity="warning",
    )
    await db.commit()
    await db.refresh(row)
    security_alert(res, user.tenant_id, "security.passkey_added", ip=ip, name=name)
    return row


async def own(db: AsyncSession, user: User, pid: uuid.UUID) -> WebAuthnCredential:
    row = await db.scalar(
        select(WebAuthnCredential).where(
            WebAuthnCredential.id == pid, *_live(user.tenant_id, user.id)
        )
    )
    if row is None:
        raise NotFound("Passkey not found")
    return row


async def remove(
    db: AsyncSession, res: Resources, user: User, row: WebAuthnCredential, ip: str | None
) -> None:
    row.revoked_at = datetime.now(timezone.utc)
    await audit(
        db,
        tenant_id=user.tenant_id,
        action="auth.passkey_removed",
        actor_id=user.id,
        actor_role=user.role,
        target=f"passkey:{row.id}",
        before={"name": row.name},
        ip=ip,
        severity="warning",
    )
    await db.commit()
    security_alert(res, user.tenant_id, "security.passkey_removed", ip=ip, name=row.name)


async def not_ready(db: AsyncSession, user: User) -> str | None:
    """Why "passkey required" cannot be switched on yet, or None. Both keys of the person who
    switches it on must have worked once, and no colleague may be locked out."""
    if sum(r.last_used_at is not None for r in await active(db, user)) < 2:
        return "passkey_need_two"
    has_key = (
        select(WebAuthnCredential.id)
        .where(WebAuthnCredential.user_id == User.id, WebAuthnCredential.revoked_at.is_(None))
        .exists()
    )
    without = await db.scalar(
        select(func.count())
        .select_from(User)
        .where(
            User.tenant_id == user.tenant_id,
            User.role.in_(STAFF_ROLES),
            User.status == "active",
            ~has_key,
        )
    )
    return "passkey_staff_without" if without else None


# ------------------------------------------------------------------ alerts
def security_alert(
    res: Resources,
    tenant_id: uuid.UUID,
    key: str,
    *,
    once: str | None = None,
    ip: str | None = None,
    **params: str,
) -> None:
    notify_tg.notify_bg(
        res,
        tenant_id,
        "payment_review",
        [notify_tg.T(key, ip=ip or "-", **params)],
        link=notify_tg.admin_link(res, "audit"),
        once=(once, 600) if once else None,
        label=notify_tg.T("label.security"),
    )


async def staff_signed_in(
    db: AsyncSession, res: Resources, user: User, method: str, ip: str | None
) -> None:
    """Every staff sign-in is announced; a first-time address is named as such."""
    before = await db.scalar(
        select(func.count())
        .select_from(AuditLog)
        .where(
            AuditLog.tenant_id == user.tenant_id,
            AuditLog.actor_id == user.id,
            AuditLog.action == "auth.login",
            AuditLog.ip == ip,
        )
    )
    known = (before or 0) > 1  # the sign-in itself is already in the log
    security_alert(
        res,
        user.tenant_id,
        "security.staff_signin" if known else "security.staff_signin_new",
        ip=ip,
        who=notify_tg.mask_email(user.email),
        method=method,
    )
