"""Bank-style confirmation of one sensitive request (ADR-084, docs/passkey-step-up.md section 4).

The console sends its normal request. The handler validates it and then calls :func:`require`
BEFORE it changes anything:

1. without ``X-Confirmation`` the answer is ``428 confirmation_required`` with an id and a summary
   written by the server (old value -> new value);
2. the console shows the summary, the person confirms, and the console repeats the SAME request
   with ``X-Confirmation: <id>.<base64url(JSON proof)>``.

A confirmation belongs to one method, path, query, raw body, user, tenant and session, works once
and for 120 seconds. An account with a passkey confirms with it; until it has one, a fresh
authenticator code is accepted. API tokens can never confirm.

Always on in production; elsewhere ``APP_CONFIRM_SENSITIVE=true`` switches it on.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from typing import Any

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import notify_tg
from app.core.audit import audit
from app.core.deps import client_ip
from app.core.errors import ApiError, Forbidden
from app.core.ratelimit import enforce
from app.core.resources import Resources
from app.models import User, WebAuthnCredential
from app.modules.auth import passkeys, twofactor

HEADER = "x-confirmation"
TTL_S = 120
ASKS = (120, 3600)
MAX_VALUE = 300

Line = dict[str, Any]


class ConfirmationRequired(ApiError):
    """Confirm this change"""

    status, code = 428, "confirmation_required"


class ConfirmationMismatch(ApiError):
    """The confirmation does not belong to this request, was used before, or is too old"""

    status, code = 409, "confirmation_mismatch"


def line(field: str, new: Any = None, old: Any = None) -> Line:
    """One row of the summary. Values are shown in full; never pass a secret."""

    def text(v: Any) -> str | None:
        if v is None:
            return None
        if isinstance(v, bool):
            return "on" if v else "off"
        out = ", ".join(map(str, v)) if isinstance(v, (list, tuple)) else str(v)
        return out if len(out) <= MAX_VALUE else out[:MAX_VALUE] + "…"

    return {"field": field, "old": text(old), "new": text(new)}


def enabled(res: Resources) -> bool:
    return res.settings.is_prod or res.settings.confirm_sensitive


async def _digest(request: Request, res: Resources, action: str) -> str:
    # keyed: a body may hold a password, and this value lies in Redis for two minutes
    h = hmac.new(res.settings.settings_secret(), b"confirm/v1", hashlib.sha256)
    for part in (
        action.encode(),
        request.method.encode(),
        request.url.path.encode(),
        request.url.query.encode(),
        await request.body(),
    ):
        h.update(len(part).to_bytes(8, "big") + part)
    return h.hexdigest()


def _session(request: Request, res: Resources) -> str:
    token = res.sessions.token_from(request.cookies)
    if getattr(request.state, "api_token", None) is not None or not token:
        raise Forbidden("This change needs a person: sign in to the console", code="token_scope")
    return hashlib.sha256(b"confirm|" + token.encode()).hexdigest()


async def require(
    request: Request,
    db: AsyncSession,
    res: Resources,
    user: User,
    action: str,
    lines: list[Line],
    *,
    force: bool = False,
) -> None:
    """Return only when this exact request is confirmed. Call it before any change."""
    if not (force or enabled(res)):
        return
    sess = _session(request, res)
    digest = await _digest(request, res, action)
    keys = await passkeys.active(db, user)
    header = request.headers.get(HEADER)
    if not header:
        await _ask(res, db, user, action, lines, sess, digest, keys)
    cid, _, packed = (header or "").partition(".")
    raw = await res.redis.getdel(f"confirm:{cid}") if cid else None
    saved = json.loads(raw) if raw else {}
    expected = {"uid": str(user.id), "tid": str(user.tenant_id), "sess": sess, "digest": digest}
    if not saved or any(not hmac.compare_digest(saved[k], v) for k, v in expected.items()):
        raise ConfirmationMismatch("Confirm this change again")
    try:
        proof = json.loads(passkeys.unb64(packed))
        assert isinstance(proof, dict)
    except (ValueError, AssertionError):
        raise ConfirmationMismatch("Confirm this change again") from None
    ip = client_ip(request)
    detail: dict[str, Any] = {"action": action, "confirmation": cid[:8]}
    if keys:
        cred = proof.get("passkey")
        key = None
        if isinstance(cred, dict):
            try:
                raw_id = passkeys.unb64(cred.get("rawId"))
            except ValueError:
                raw_id = b""
            key = next((k for k in keys if k.credential_id == raw_id), None)
        if key is None or not await passkeys.verify(
            db, res.settings, key, cred, passkeys.unb64(saved["challenge"]), ip
        ):
            passkeys.security_alert(
                res,
                user.tenant_id,
                "security.confirm_refused",
                once=f"confirm_refused:{user.id}",
                ip=ip,
                action=action,
            )
            raise passkeys.PasskeyRejected("The passkey was not accepted")
        detail |= {"method": "passkey", "passkey": str(key.id)}
    else:
        await twofactor.step_up(db, res.redis, res.settings, user, str(proof.get("code") or ""), ip)
        detail["method"] = "totp"
    await audit(
        db,
        tenant_id=user.tenant_id,
        action="security.confirmed",
        actor_id=user.id,
        actor_role=user.role,
        target=f"{request.method} {request.url.path}"[:128],
        ip=ip,
        detail={**detail, "summary": lines},
        severity="warning",
    )  # committed together with the change itself
    request.state.confirmed = action
    notify_tg.notify_bg(
        res,
        user.tenant_id,
        "payment_review",
        [
            notify_tg.T("security.confirmed", action=action, ip=ip or "-"),
            *(
                notify_tg.T(
                    "security.confirmed_line",
                    field=ln["field"],
                    old=ln["old"] or "-",
                    new=ln["new"] or "-",
                )
                for ln in lines[:8]
            ),
        ],
        link=notify_tg.admin_link(res, "audit"),
        label=notify_tg.T("label.security"),
    )


async def _ask(
    res: Resources,
    db: AsyncSession,
    user: User,
    action: str,
    lines: list[Line],
    sess: str,
    digest: str,
    keys: list[WebAuthnCredential],
) -> None:
    await enforce(res.redis, "confirm:ask", str(user.id), *ASKS)
    if not keys and not await twofactor.enabled(db, user):
        raise Forbidden(
            "Add a passkey or turn on two-factor login first", code="second_factor_needed"
        )
    cid, challenge = secrets.token_urlsafe(24), secrets.token_bytes(32)
    saved = {
        "uid": str(user.id),
        "tid": str(user.tenant_id),
        "sess": sess,
        "digest": digest,
        "challenge": passkeys.b64(challenge),
    }
    await res.redis.set(f"confirm:{cid}", json.dumps(saved), ex=TTL_S)
    raise ConfirmationRequired(
        "Confirm this change",
        extra={
            "confirmation": {
                "id": cid,
                "action": action,
                "lines": lines,
                "method": "passkey" if keys else "totp",
                "options": passkeys.request_options(res.settings, challenge, keys)
                if keys
                else None,
                "expires_in": TTL_S,
            }
        },
    )
