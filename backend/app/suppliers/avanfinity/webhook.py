"""Avanfinity webhook (ADR-094, provider specification 2026-11-01, "receiveAvanfinityWebhook").

``X-Avanfinity-Signature: v1=<hex>`` = HMAC-SHA256 over ``<timestamp>.<raw body>`` with the webhook
secret of the API key (``whsec_`` and 64 hex digits), the timestamp in its own header. Older or
newer than five minutes is refused. Events exist for cards, money, wallet, deposits and OpenAI
orders; there is none for SMS codes or Telegram gifts.

:func:`normalise` keeps ids and states only. An OpenAI event carries a snapshot of the order with
billing links: dropped here, like amounts and merchants.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from app.suppliers.base import WebhookRejected, clean_detail

MAX_BODY = 64 * 1024
TOLERANCE_S = 300
SECRET_RE = re.compile(r"^whsec_[0-9a-f]{64}$")
TEST = "webhook.test"
DIRECT = "openai.direct."
# money on our cards moved: an order that waits for its payment may have gone on
MONEY = ("card.", "money.operation.")
_EVENT_ID = re.compile(r"[0-9A-Za-z_.:-]{8,100}")
_KIND = re.compile(r"[a-z_]+(\.[a-z_]+){1,3}")
_ID = re.compile(r"[0-9A-Za-z_-]{1,64}")
# what is kept of ``data.object``: our name -> theirs
_KEEP = {"order_id": "orderId", "card_id": "cardId", "operation": "operationType"}


@dataclass(frozen=True)
class AvanEvent:
    event_id: str
    kind: str
    payload: dict[str, str] = field(default_factory=dict)


def verify_signature(
    raw: bytes, headers: Mapping[str, str], secret: str, now: float | None = None
) -> bool:
    stamp = headers.get("x-avanfinity-webhook-timestamp") or ""
    given = headers.get("x-avanfinity-signature") or ""
    if not secret or not re.fullmatch(r"[0-9]{9,12}", stamp) or not given.startswith("v1="):
        return False
    if abs((time.time() if now is None else now) - int(stamp)) > TOLERANCE_S:
        return False
    want = hmac.new(secret.encode(), stamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want.encode(), given[3:].encode())


def normalise(data: Any) -> AvanEvent:
    """The id counts from the signed body, not from the unsigned header."""
    if not isinstance(data, dict):
        raise WebhookRejected("malformed")
    kind, eid, body = data.get("type"), data.get("id"), data.get("data")
    if not isinstance(kind, str) or len(kind) > 48 or not _KIND.fullmatch(kind):
        raise WebhookRejected("malformed")
    if not isinstance(eid, str) or not _EVENT_ID.fullmatch(eid):
        raise WebhookRejected("malformed")
    obj = body.get("object") if isinstance(body, dict) else None
    if not isinstance(obj, dict):
        raise WebhookRejected("malformed")
    kept = {k: str(obj[v]) for k, v in _KEEP.items() if isinstance(obj.get(v), str | int)}
    payload = {k: v for k, v in kept.items() if _ID.fullmatch(v)}
    state = obj.get("status") or obj.get("toStatus")
    if isinstance(state, str) and state:
        payload["status"] = clean_detail(state, 32)
    return AvanEvent(eid, kind, payload)


def wakes(ev: AvanEvent) -> bool:
    """Is this worth a look at the open orders?"""
    return ev.kind.startswith(MONEY) or (ev.kind.startswith(DIRECT) and "order_id" in ev.payload)
