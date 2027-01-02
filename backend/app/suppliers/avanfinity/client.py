"""Avanfinity API client: transport and SMS (ADR-090; fields from its OpenAPI file 2026-11-01).

* ``{base}/sms/...`` with JSON, ``X-App-Id`` and ``X-App-Secret``. Failures are
  ``{"error", "errorCode", "requestId"}``; the machine code is kept, the text is
  only logged (cleaned).
* Buying takes a quote (60 s, free) and an order with an ``Idempotency-Key``. The wallet is charged
  when the order is accepted (``buying``); the phone number follows. A number that comes after we
  stopped waiting is given back by :meth:`unused` and the engine's stray pass.
* A number can be cancelled two minutes after it was assigned and only without a message.
* Country and service ids are the shop's own (the SMS-Activate numbering, ``dr`` = OpenAI).
* Bodies, phone numbers and codes are never logged.
* Production guard: quote / buy / cancel / finish need ``allow_production_writes``.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import httpx

from app.suppliers.base import Outcome, clean_detail
from app.suppliers.sms import Activation, Look, SmsError, iso_time, money
from app.suppliers.zovocard.client import ProductionWriteBlocked

log = logging.getLogger("app.suppliers.avanfinity")

PRODUCTION_BASE_URL = "https://www.avanfinity.com/api/v1"
MAX_BODY = 1024 * 1024
BUY_WINDOW_S = 25.0  # order + number; the buyer waits for the answer (75 s at the API)
BUY_TRIES = 3

_ID_RE = re.compile(r"[0-9a-fA-F-]{8,64}")
_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_DIGITS_RE = re.compile(r"(?<!\d)\d{4,8}(?!\d)")
_OPEN = frozenset({"buying", "waiting", "received", "needs_review"})
_CLOSED = frozenset({"finished", "refunded", "failed"})


@dataclass(frozen=True)
class AvanfinityConfig:
    base_url: str
    app_id: str
    app_secret: str = field(repr=False)
    env: str = "production"
    allow_production_writes: bool = False
    connect_timeout_s: float = 8.0
    read_timeout_s: float = 15.0
    poll_wait_s: float = 1.5

    def __post_init__(self) -> None:
        if self.env not in ("sandbox", "production"):
            raise ValueError("env must be sandbox or production")
        if not self.base_url.startswith(("https://", "http://")):
            raise ValueError("base_url must be an http(s) URL")
        if not self.app_id or not self.app_secret:
            raise ValueError("app_id and app_secret are required")


class AvanfinityClient:
    def __init__(self, cfg: AvanfinityConfig, http: httpx.AsyncClient | None = None) -> None:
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
    async def call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        write: bool = False,
        charges: bool = False,
        idem: str = "",
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """``data`` of the answer. ``charges``: an unknown result may have cost money."""
        data = await self._data(
            method,
            path,
            params=params,
            body=body,
            write=write,
            charges=charges,
            idem=idem,
            timeout=timeout,
        )
        if not isinstance(data, dict):
            unsure = Outcome.AMBIGUOUS if charges else Outcome.RETRYABLE
            raise SmsError("bad answer", outcome=unsure, error_code="bad_response")
        return data

    async def rows(self, path: str, *, params: dict[str, str] | None = None) -> list[Any]:
        """A read whose ``data`` is a list."""
        data = await self._data("GET", path, params=params)
        if not isinstance(data, list):
            raise SmsError("bad answer", outcome=Outcome.RETRYABLE, error_code="bad_response")
        return data

    async def _data(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        write: bool = False,
        charges: bool = False,
        idem: str = "",
        timeout: float | None = None,
    ) -> Any:
        if write and self.cfg.env == "production" and not self.cfg.allow_production_writes:
            raise ProductionWriteBlocked()
        headers = {
            "X-App-Id": self.cfg.app_id,
            "X-App-Secret": self.cfg.app_secret,
            "Accept": "application/json",
            "Accept-Language": "en",
        }
        if idem:
            headers["Idempotency-Key"] = idem
        unsure = Outcome.AMBIGUOUS if charges else Outcome.RETRYABLE
        try:
            r = await self._http.request(
                method,
                f"{self.base}{path}",
                params=params,
                json=body,
                headers=headers,
                timeout=httpx.USE_CLIENT_DEFAULT
                if timeout is None
                else httpx.Timeout(timeout, connect=self.cfg.connect_timeout_s),
            )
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
        if r.is_success:
            return j.get("data") if isinstance(j, dict) else None
        raw = j.get("errorCode") if isinstance(j, dict) else None
        kind = raw if isinstance(raw, str) and _CODE_RE.fullmatch(raw) else None
        code, outcome = _verdict(r.status_code, kind, unsure)
        what = re.sub(r"/([0-9a-fA-F-]{8,}|\d+)", "/{id}", path)
        why = _said(j.get("error")) if isinstance(j, dict) else ""
        log.info("avanfinity %s %s -> %s %s %s", method, what, r.status_code, kind, why)
        raise SmsError(code, outcome=outcome, status=r.status_code, error_code=code)

    @staticmethod
    def ext(upstream_id: str) -> str:
        """An order id, safe to put into a path."""
        return _ext(upstream_id)

    async def _order(self, upstream_id: str) -> dict[str, Any]:
        return await self.call("GET", f"/sms/orders/{_ext(upstream_id)}")

    # ------------------------------------------------------------------ reads
    async def balance(self) -> Decimal:
        """What can be spent: the provider's ``balance`` leaves out what it holds back."""
        j = await self.call("GET", "/balance")
        raw = str(j.get("balance") if j.get("balance") is not None else "")
        v = Decimal(0) if re.fullmatch(r"-\d+(\.\d+)?", raw) else money(raw or None)
        if v is None:
            raise SmsError("bad answer", outcome=Outcome.RETRYABLE, error_code="bad_response")
        return v

    async def offers(
        self, service: str, countries: list[int]
    ) -> dict[int, tuple[Decimal | None, int]]:
        j = await self.call("GET", "/sms/offers", params={"service": service})
        if service in (j.get("unavailableServices") or []):  # no price known is not "sold out"
            raise SmsError("no quotes", outcome=Outcome.RETRYABLE, error_code="no_quotes")
        out: dict[int, tuple[Decimal | None, int]] = {}
        rows = j.get("countries")
        for row in rows if isinstance(rows, list) else []:
            country = row.get("country") if isinstance(row, dict) else None
            count = row.get("count") if isinstance(row, dict) else None
            if country in countries and isinstance(count, int) and not row.get("durationHours"):
                out[country] = (money(row.get("price")), max(0, count))
        return out

    async def open_activations(self) -> tuple[list[Activation], bool]:
        """Nothing, and says so: the order list is a history of 20 per page without a filter. The
        engine then reads each waiting number by itself, one call per number."""
        return [], False

    async def look(self, upstream_id: str) -> Look:
        j = await self._order(upstream_id)
        codes = _codes(j)
        status = j.get("status")
        return Look(codes, True if status in _OPEN else False if status in _CLOSED else None)

    async def unused(self, older_than_s: float) -> list[str]:
        """Orders of this API key that could still be given back. ``older_than_s`` leaves out a
        purchase that is still running."""
        j = await self.call("GET", "/sms/orders", params={"page": "1"})
        rows = j.get("list")
        now = datetime.now(timezone.utc)
        out = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or row.get("canCancel") is not True or _codes(row):
                continue
            ext, at = str(row.get("id") or ""), iso_time(row.get("createdAt"))
            if _ID_RE.fullmatch(ext) and at and (now - at).total_seconds() >= older_than_s:
                out.append(ext)
        return out

    # ------------------------------------------------------------------ writes
    async def buy(
        self, *, service: str, country: int, max_price: Decimal, operator: str | None = None
    ) -> Activation:
        quote = await self.call(
            "POST", "/sms/quotes", body={"service": service, "country": country}, write=True
        )
        price, qid = money(quote.get("price")), str(quote.get("id") or "")
        if price is None or not _ID_RE.fullmatch(qid):
            raise SmsError("bad quote", outcome=Outcome.RETRYABLE, error_code="bad_response")
        if price > max_price:
            raise SmsError("price", outcome=Outcome.UNAVAILABLE, error_code="NO_NUMBERS")
        idem, started = uuid.uuid4().hex, time.monotonic()
        late = lambda: time.monotonic() - started > BUY_WINDOW_S  # noqa: E731
        for n in range(1, BUY_TRIES + 1):
            try:
                o = await self.call(
                    "POST",
                    "/sms/orders",
                    body={"quoteId": qid},
                    write=True,
                    charges=True,
                    idem=idem,
                )
                break
            except SmsError as exc:
                if exc.outcome is not Outcome.AMBIGUOUS or n == BUY_TRIES or late():
                    raise
                await asyncio.sleep(self.cfg.poll_wait_s * n)
        ext = str(o.get("id") or "")
        if not _ID_RE.fullmatch(ext):
            raise SmsError("bad buy answer", outcome=Outcome.AMBIGUOUS, error_code="bad_response")
        while True:
            if o.get("status") in ("refunded", "failed"):  # no number, the money is back
                raise SmsError("no number", outcome=Outcome.UNAVAILABLE, error_code="NO_NUMBERS")
            phone = re.sub(r"\D", "", str(o.get("phone") or ""))[:20]
            if len(phone) >= 6:
                break
            if late() or o.get("status") == "needs_review":
                raise SmsError("no number yet", outcome=Outcome.AMBIGUOUS, error_code="number_late")
            await asyncio.sleep(self.cfg.poll_wait_s)
            try:
                o = await self._order(ext)
            except SmsError as exc:  # the order stands: only the reading failed
                log.info("avanfinity order not read: %s", clean_detail(exc.reason))
        return Activation(
            upstream_id=ext,
            phone=phone,
            country=None,  # the engine keeps the country id of the route
            operator="",
            price=money(o.get("price")) or price,
            status=None,
            expires_at=iso_time(o.get("expiresAt")),
        )

    async def cancel(self, upstream_id: str) -> None:
        """Ask for the money back. Accepted is enough: the provider checks and refunds by itself."""
        path = f"/sms/orders/{_ext(upstream_id)}/cancel"
        try:
            j = await self.call("POST", path, write=True)
        except SmsError as exc:
            if exc.status != 409:
                raise
            j = await self._order(upstream_id)  # why not?
            if not _codes(j):
                status = j.get("status")
                if status in _CLOSED or status == "cancel_requested":
                    return
                if j.get("canCancel") is not True and _too_early(j):
                    raise SmsError(
                        "too early", outcome=Outcome.RETRYABLE, error_code="EARLY_CANCEL_DENIED"
                    ) from None
                raise
        if _codes(j):  # the code came in first: no refund, and it belongs to the buyer
            raise SmsError("HAS_CODE", outcome=Outcome.RETRYABLE, error_code="HAS_CODE")

    async def finish(self, upstream_id: str) -> None:
        await self.call("POST", f"/sms/orders/{_ext(upstream_id)}/finish", write=True)


def _said(text: Any) -> str:
    """The supplier's own explanation of a refusal, for our log only: no addresses, no long numbers
    or tokens, one short line."""
    s = re.sub(r"\S+@\S+", "<mail>", str(text or ""))
    s = re.sub(r"[A-Za-z0-9_+/=-]{24,}|\d{7,}", "<x>", s)
    return " ".join(s.split())[:200]


def _verdict(status: int, kind: str | None, unsure: Outcome) -> tuple[str, Outcome]:
    """The engine's code and outcome of a failed answer."""
    if kind == "API_DEPOSIT_REQUIRED":
        return "DEPOSIT_REQUIRED", Outcome.UNAVAILABLE
    if status == 401:
        return "BAD_KEY", Outcome.FATAL
    if status == 403:  # a missing permission of the key, or our address is not on its list
        return "NO_ACCESS", Outcome.FATAL
    if status == 429 or kind in ("RATE_LIMITED", "SMS_RATE_LIMITED"):
        return "RATE_LIMITED", Outcome.RETRYABLE
    # ``SMS_UNAVAILABLE`` (503) answers a quote for a country that is not sold (Japan, 2027-01-01).
    # It is about this route: read as "supplier down" it also stopped the other countries
    if kind == "SMS_OUT_OF_STOCK" or (kind == "SMS_UNAVAILABLE" and unsure is Outcome.RETRYABLE):
        return "NO_NUMBERS", Outcome.UNAVAILABLE
    if status == 402 or (kind and "BALANCE" in kind and "INSUFFICIENT" in kind):
        return "NO_BALANCE", Outcome.UNAVAILABLE
    if status >= 500 or status == 408:
        return kind or f"http_{status}", unsure
    return kind or f"http_{status}", Outcome.UNAVAILABLE


def _codes(order: dict[str, Any]) -> tuple[str, ...]:
    """Codes of the messages, oldest first. A message whose code the provider did not recognise
    gives the first 4-8 digits of its text, else the start of the text."""
    out: list[str] = []
    raw = order.get("messages")
    rows = [m for m in raw if isinstance(m, dict)] if isinstance(raw, list) else []
    for m in sorted(rows, key=lambda m: str(m.get("receivedAt") or "")):
        text = str(m.get("text") or "").strip()
        found = _DIGITS_RE.search(text)
        code = str(m.get("code") or "").strip() or (found.group(0) if found else text)
        if code:
            out.append(code[:64])
    return tuple(out)


def _too_early(order: dict[str, Any]) -> bool:
    """A number cannot be given back in its first two minutes, or before it was assigned."""
    at = iso_time(order.get("cancelAvailableAt"))
    if at is None:
        return order.get("status") in ("buying", "waiting")
    return at > datetime.now(timezone.utc)


def _ext(upstream_id: str) -> str:
    if not _ID_RE.fullmatch(upstream_id):
        raise SmsError("bad id", outcome=Outcome.FATAL, error_code="bad_id")
    return upstream_id
