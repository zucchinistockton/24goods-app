"""SMSPool webhook (ADR-088, provider guide "How to setup webhooks for SMSPool", version 2.0).

``X-SMSPool-Signature: t=<unix time>,v1=<hex>`` where v1 = HMAC-SHA256 over ``<t>.<raw body>`` with
the whole signing secret (``whsec_...``). A signature older or newer than five minutes is refused.
The body of ``order.code`` carries the code in plaintext: :func:`normalise` drops it together with
the phone number, and nothing else of the body is kept.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from app.suppliers.base import WebhookRejected, clean_detail

MAX_BODY = 16 * 1024
TOLERANCE_S = 300
SECRET_RE = re.compile(r"^whsec_[0-9A-Za-z_-]{16,200}$")
TEST = "webhook.test"
# the events that name a number of ours; every other one is recorded and ignored
ORDER_EVENTS = frozenset({"order.code", "order.status"})
_EVENT_ID = re.compile(r"[0-9A-Za-z_.:-]{8,100}")
_ORDER = re.compile(r"[0-9A-Za-z_-]{1,64}")


@dataclass(frozen=True)
class PoolEvent:
    event_id: str
    kind: str
    order_code: str | None
    status: str | None


def verify_signature(
    raw: bytes, headers: Mapping[str, str], secret: str, now: float | None = None
) -> bool:
    if not secret:
        return False
    stamp, given = "", []
    for part in (headers.get("x-smspool-signature") or "")[:1024].split(","):
        key, _, value = part.strip().partition("=")
        if key == "t":
            stamp = value
        elif key == "v1":
            given.append(value)
    if not re.fullmatch(r"[0-9]{9,12}", stamp):
        return False
    if abs((time.time() if now is None else now) - int(stamp)) > TOLERANCE_S:
        return False
    want = hmac.new(secret.encode(), stamp.encode() + b"." + raw, hashlib.sha256).hexdigest()
    # every candidate is compared, in constant time
    return any([hmac.compare_digest(want.encode(), g.encode()) for g in given])


def normalise(data: Any) -> PoolEvent:
    if not isinstance(data, dict):
        raise WebhookRejected("malformed")
    kind, eid = data.get("event"), data.get("event_id")
    if not isinstance(kind, str) or not kind or not isinstance(eid, str):
        raise WebhookRejected("malformed")
    if not _EVENT_ID.fullmatch(eid):
        raise WebhookRejected("malformed")
    order = status = None
    if kind in ORDER_EVENTS:
        order = str(data.get("order_code") or data.get("orderid") or "")
        if not _ORDER.fullmatch(order):
            raise WebhookRejected("malformed")
        status = clean_detail(data["status"], 32) if data.get("status") else None
    return PoolEvent(eid, clean_detail(kind, 48), order, status)
