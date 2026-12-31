"""SMSPool API client (ADR-088; fields from the provider's OpenAPI file, checked live 2026-12-31).

* ``POST {base}/<path>`` with form fields and ``Authorization: Bearer <key>``: the key is never in a
  URL. Failures are ``{"success": 0, "type", "message"}``, some with HTTP 200.
* A purchase carries an ``Idempotency-Key``. After a timeout the same request is sent again with the
  same key and SMSPool answers with the first result, so one buy never rents two numbers.
* Prices are caps in USD; the provider rounds to cents, so a cap is rounded DOWN first.
* ``pricing_option`` 1 = the pool with the highest success rate below the cap (owner 2026-12-31:
  success first, then price).
* Only machine codes are kept from a failure; bodies, phone numbers and codes are never logged.
* Production guard: buy / cancel need ``allow_production_writes`` (like every supplier).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal
from typing import Any

import httpx

from app.suppliers.base import Outcome, clean_detail
from app.suppliers.sms import Activation, Look, SmsError, money
from app.suppliers.zovocard.client import ProductionWriteBlocked

log = logging.getLogger("app.suppliers.smspool")

PRODUCTION_BASE_URL = "https://api.smspool.net"
MAX_BODY = 1024 * 1024
BUY_RETRY_WINDOW_S = 25.0  # the buyer waits for the answer (75 s at the API)
BUY_TRIES = 3

# the shop's ids (HeroSMS) -> SMSPool's, both sides read from the live lists on 2026-12-31
COUNTRIES: dict[int, int] = {182: 157, 52: 52, 187: 1, 16: 2, 6: 9}  # JP TH US GB ID
SERVICES: dict[str, int] = {"dr": 671}  # OpenAI / ChatGPT

# provider error type -> the engine's code
_TYPES = {
    "OUT_OF_STOCK": "NO_NUMBERS",
    "PRICE_NOT_FOUND": "NO_NUMBERS",
    "BALANCE_ERROR": "NO_BALANCE",
    "INVALID_KEY": "BAD_KEY",
    "API_KEY_SCOPE": "BAD_KEY",
}
_TYPE_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,40}$")
_ID_RE = re.compile(r"[0-9A-Za-z_-]{1,64}")
_EARLY_RE = re.compile(r"cannot be cancell?ed yet", re.IGNORECASE)
# /sms/check status: 1 pending, 4 resend, 7 processing, 8 activating / 2 expired, 5 cancelled,
# 6 refunded / 3 completed (the only one with a code)
_WAITING = frozenset({1, 4, 7, 8})
_CLOSED = frozenset({2, 5, 6})


def _code(v: Any) -> str:
    """A code field: ``"0"`` (or nothing) means that none came yet."""
    s = str(v if v is not None else "").strip()
    return "" if s in ("", "0") else s[:64]


def _unix(v: Any) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(v), timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def error_type(j: Any) -> str | None:
    """The machine code of a failed answer. An order without a pool tries several: an empty wallet
    in one of them says more than "out of stock" in another."""
    if not isinstance(j, dict):
        return None
    found = [j.get("type")]
    pools = j.get("pools")
    if isinstance(pools, dict):
        found += [p.get("type") for p in pools.values() if isinstance(p, dict)]
    types = [t for t in found if isinstance(t, str) and _TYPE_RE.fullmatch(t)]
    if "BALANCE_ERROR" in types:
        return "BALANCE_ERROR"
    return types[0] if types else None


@dataclass(frozen=True)
class SmsPoolConfig:
    base_url: str
    api_key: str = field(repr=False)
    env: str = "production"
    allow_production_writes: bool = False
    connect_timeout_s: float = 8.0
    read_timeout_s: float = 20.0
    retry_wait_s: float = 1.0

    def __post_init__(self) -> None:
        if self.env not in ("sandbox", "production"):
            raise ValueError("env must be sandbox or production")
        if not self.base_url.startswith(("https://", "http://")):
            raise ValueError("base_url must be an http(s) URL")
        if not self.api_key:
            raise ValueError("api_key is required")


class SmsPoolClient:
    def __init__(self, cfg: SmsPoolConfig, http: httpx.AsyncClient | None = None) -> None:
        self.cfg = cfg
        self._own = http is None
        self._http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(cfg.read_timeout_s, connect=cfg.connect_timeout_s),
            follow_redirects=False,
            trust_env=False,
        )
        self.base = cfg.base_url.rstrip("/")

    async def aclose(self) -> None:
        if self._own:
            await self._http.aclose()

    # ------------------------------------------------------------------ transport
    async def _post(
        self, path: str, data: dict[str, str] | None = None, *, write: bool = False, idem: str = ""
    ) -> Any:
        if write and self.cfg.env == "production" and not self.cfg.allow_production_writes:
            raise ProductionWriteBlocked()
        headers = {"Authorization": f"Bearer {self.cfg.api_key}", "Accept": "application/json"}
        if idem:
            headers["Idempotency-Key"] = idem
        unsure = Outcome.AMBIGUOUS if write else Outcome.RETRYABLE
        try:
            r = await self._http.post(f"{self.base}{path}", data=data or {}, headers=headers)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:  # nothing was sent
            raise SmsError("network", outcome=Outcome.RETRYABLE, error_code="network") from exc
        except httpx.TimeoutException as exc:
            raise SmsError("timeout", outcome=unsure, error_code="timeout") from exc
        except httpx.HTTPError as exc:
            raise SmsError("network", outcome=unsure, error_code="network") from exc
        if len(r.content) > MAX_BODY:
            raise SmsError("body too large", outcome=unsure, error_code="too_large")
        try:
            j = r.json()
        except ValueError:
            j = None
        refused = isinstance(j, dict) and j.get("success", 1) in (0, "0")
        if r.is_success and not refused:
            if j is None:
                raise SmsError("bad answer", outcome=unsure, error_code="bad_response")
            return j
        kind = error_type(j)
        message = str(j.get("message") or "") if isinstance(j, dict) else ""
        if _EARLY_RE.search(message):
            code = "EARLY_CANCEL_DENIED"
        elif r.status_code == 429 or kind in ("RATE_LIMITED", "LIMIT_REACHED"):
            code = "RATE_LIMITED"
        else:
            code = _TYPES.get(kind or "", kind or f"http_{r.status_code}")
        log.info("smspool %s -> %s %s", path, r.status_code, code)
        if code == "BAD_KEY" or r.status_code in (401, 403):
            outcome = Outcome.FATAL
        elif code == "RATE_LIMITED":  # refused before anything happened
            outcome = Outcome.RETRYABLE
        elif r.status_code >= 500 or kind == "IDEMPOTENCY_IN_PROGRESS":
            outcome = unsure
        else:
            outcome = Outcome.UNAVAILABLE
        raise SmsError(code, outcome=outcome, status=r.status_code, error_code=code)

    # ------------------------------------------------------------------ reads
    async def balance(self) -> Decimal:
        j = await self._post("/request/balance")
        v = money(j.get("balance")) if isinstance(j, dict) else None
        if v is None:
            raise SmsError("bad answer", outcome=Outcome.RETRYABLE, error_code="bad_response")
        return v

    async def offers(
        self, service: str, countries: list[int]
    ) -> dict[int, tuple[Decimal | None, int]]:
        """``{country: (lowest price, listed count)}`` in one call. Listed counts are optimistic (a
        buy can still answer OUT_OF_STOCK), so they only rule a route OUT, never in."""
        sid = SERVICES.get(service)
        wanted = {COUNTRIES[c]: c for c in countries if c in COUNTRIES}
        if sid is None or not wanted:
            return {}
        j = await self._post("/request/success_rate", {"service": str(sid)})
        out: dict[int, tuple[Decimal | None, int]] = {}
        for row in j if isinstance(j, list) else []:
            ours = wanted.get(row.get("country_id")) if isinstance(row, dict) else None
            if ours is None:
                continue
            try:
                # not promised by the provider's documentation: unknown counts as "some"
                count = int(row.get("stock", 1))
            except (TypeError, ValueError):
                count = 1
            out[ours] = (money(row.get("low_price")) or money(row.get("price")), max(0, count))
        return out

    async def open_activations(self) -> tuple[list[Activation], bool]:
        """Every active order of the account with its code, in one call."""
        j = await self._post("/request/active")
        if isinstance(j, dict):  # PHP sends a list with gaps as an object
            j = [v for v in j.values() if isinstance(v, dict)]
        if not isinstance(j, list):
            raise SmsError("bad answer", outcome=Outcome.RETRYABLE, error_code="bad_response")
        out: list[Activation] = []
        for row in j:
            ext = str(row.get("order_code") or "") if isinstance(row, dict) else ""
            if not _ID_RE.fullmatch(ext):
                continue
            code = _code(row.get("code"))
            out.append(
                Activation(
                    upstream_id=ext,
                    phone=re.sub(r"\D", "", str(row.get("phonenumber") or ""))[:20],
                    country=None,
                    operator="",
                    price=money(row.get("cost")),
                    status=None,
                    expires_at=_unix(row.get("expiry")),
                    codes=(code,) if code else (),
                    # a text without a recognised code: the engine then reads this one number
                    otp_total=1 if code or _code(row.get("full_code")) else 0,
                )
            )
        return out, True

    async def look(self, upstream_id: str) -> Look:
        j = await self._post("/sms/check", {"orderid": _ext(upstream_id)})
        try:
            status = int(j.get("status")) if isinstance(j, dict) else 0
        except (TypeError, ValueError):
            status = 0
        if status == 3:
            full = str(j.get("full_sms") or "")
            m = re.search(r"\b\d{4,8}\b", full)
            # no code recognised by the provider or by us: the buyer gets the start of the text
            code = _code(j.get("sms")) or (m.group(0) if m else _code(full))
            return Look((code,) if code else ())
        return Look((), True if status in _WAITING else False if status in _CLOSED else None)

    # ------------------------------------------------------------------ writes
    async def buy(
        self, *, service: str, country: int, max_price: Decimal, operator: str | None = None
    ) -> Activation:
        cid, sid = COUNTRIES.get(country), SERVICES.get(service)
        if cid is None or sid is None:
            raise SmsError("NO_ROUTE", outcome=Outcome.UNAVAILABLE, error_code="NO_ROUTE")
        data = {
            "country": str(cid),
            "service": str(sid),
            "max_price": str(max_price.quantize(Decimal("0.01"), rounding=ROUND_DOWN)),
            "pricing_option": "1",
            "quantity": "1",
        }
        if operator:
            data["pool"] = operator
        idem, started = uuid.uuid4().hex, time.monotonic()
        for n in range(1, BUY_TRIES + 1):
            try:
                j = await self._post("/purchase/sms", data, write=True, idem=idem)
                break
            except SmsError as exc:
                late = time.monotonic() - started > BUY_RETRY_WINDOW_S
                if exc.outcome is not Outcome.AMBIGUOUS or n == BUY_TRIES or late:
                    raise
                await asyncio.sleep(self.cfg.retry_wait_s * n)
        orders = j.get("orders") if isinstance(j, dict) else None
        item = orders[0] if isinstance(orders, list) and orders else j
        a = _order(item) if isinstance(item, dict) else None
        if a is None:
            raise SmsError("bad buy answer", outcome=Outcome.AMBIGUOUS, error_code="bad_response")
        return a

    async def cancel(self, upstream_id: str) -> None:
        j = await self._post("/sms/cancel", {"orderid": _ext(upstream_id)}, write=True)
        if isinstance(j, dict) and j.get("action") == "archived":
            # the code came in first: no refund, and the code belongs to the buyer
            raise SmsError("HAS_CODE", outcome=Outcome.RETRYABLE, error_code="HAS_CODE")

    async def finish(self, upstream_id: str) -> None:
        """Nothing to do: an order with its code is closed, it leaves the list by itself."""


def _order(j: dict[str, Any]) -> Activation | None:
    ext = str(j.get("order_id") or j.get("orderid") or "")
    digits = lambda v: re.sub(r"\D", "", str(v or ""))  # noqa: E731
    phone, cc = digits(j.get("number")), digits(j.get("cc"))
    local = digits(j.get("phonenumber"))
    if not phone or (local and len(phone) < len(cc) + len(local)):
        phone = cc + local
    if not _ID_RE.fullmatch(ext) or len(phone) < 6:
        return None
    pool = j.get("pool")
    return Activation(
        upstream_id=ext,
        phone=phone[:20],
        country=None,  # the engine keeps the shop's own country id of the route
        operator=clean_detail(f"pool{pool}", 48) if pool not in (None, "") else "",
        price=money(j.get("cost")),
        status=None,
        expires_at=_unix(j.get("expiration")),
    )


def _ext(upstream_id: str) -> str:
    if not _ID_RE.fullmatch(upstream_id):
        raise SmsError("bad id", outcome=Outcome.FATAL, error_code="bad_id")
    return upstream_id
