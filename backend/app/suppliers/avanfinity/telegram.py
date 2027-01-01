"""Telegram Premium through Avanfinity (ADR-091): a gift to the buyer's Telegram user name.

Two amounts are paid: Telegram's own price, from a card of OURS at Avanfinity (``card_id`` of the
source), and a small service fee from the wallet. So an order takes three steps, and only the last
one pays Telegram:

1. ``prepare``: checks the user name and answers Telegram's price (free, valid for 30 minutes). Its
   request id derives from the job's key, so a repeated pass finds the same quote.
2. the card is topped up from the wallet when it holds too little (same key on a repeat).
3. ``confirm`` with exactly the quoted amounts. The provider pays an order at most once; an answer
   that got lost is settled by READING that order, never by a second one.

The order id goes to the job only with step 3: a job with an id may have been charged.
Telegram sends no webhook event here, so the engine polls.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal
from typing import Any

from app.suppliers import direct_progress as progress
from app.suppliers.avanfinity.client import AvanfinityClient
from app.suppliers.base import (
    Availability,
    JobSpec,
    Money,
    OfferSpec,
    Outcome,
    Result,
    SupplierError,
    clean_detail,
)
from app.suppliers.direct_credential import TELEGRAM, CredentialError, validate_credential
from app.suppliers.sms import iso_time, money
from app.suppliers.zovocard.direct import COST_UNKNOWN, FUNDS_INSUFFICIENT, MAX_CARD_ID

PLANS = {"premium_3m": 3, "premium_6m": 6, "premium_12m": 12}
QUOTE_MAX_AGE_S = 25 * 60  # the provider's limit is 30 minutes
QUOTE_TRIES = 6  # quotes one job key may take, one after the other ran out
SETTLE_S = 20.0  # how long one pass waits for a quote that is still being made
PREPARE_TIMEOUT_S = 35.0
# the check before payment: both together stay below the 40 s the checkout waits for an answer
CHECK_TIMEOUT_S, CHECK_SETTLE_S = 20.0, 12.0
# loaded on top of the price: a fee of the issuer for a foreign merchant. What is left stays on
# the card for the next order
BUFFER_RATE, BUFFER_USD = Decimal("0.05"), Decimal("0.50")
CENT = Decimal("0.01")
_NAMESPACE = uuid.UUID("5b0c8a52-3f0e-4b43-9b0e-2f1c7d9a6e11")
_RUNNING = frozenset({"processing", "paid_pending_delivery", "review_required", "requires_action"})
_REFUSED = frozenset({"ineligible", "failed_precharge", "cancelled"})
_VIEW = {"completed": "completed", "paid_pending_delivery": "plus_paid", "ineligible": "failed"}


@dataclass(frozen=True)
class TelegramSpec:
    plan: str
    card_id: int


def telegram_spec(offer: OfferSpec) -> TelegramSpec | None:
    """A Telegram source, checked before any call (None = invalid): a known plan and our card."""
    p = offer.params
    if offer.kind != "direct" or set(p) - {"product", "plan", "card_id"}:
        return None
    plan, card = p.get("plan"), p.get("card_id")
    if p.get("product") != TELEGRAM or not isinstance(plan, str) or plan not in PLANS:
        return None
    if not isinstance(card, int) or isinstance(card, bool) or not 0 < card <= MAX_CARD_ID:
        return None
    return TelegramSpec(plan, card)


@dataclass(frozen=True)
class NameCheck:
    """Outcome of :meth:`TelegramOrders.check` (read by ``app.procurement.preflight``)."""

    status: str  # passed | blocked | unavailable
    reason: str = ""
    account_mask: str | None = None
    current_plan: str | None = None
    detail: str = ""


def _usd(order: Mapping[str, Any]) -> Decimal | None:
    """Telegram's price in USD: the amount itself, or the provider's estimate for a quote in
    another currency."""
    minor = order.get("amountMinor")
    if not isinstance(minor, int) or isinstance(minor, bool) or minor <= 0:
        return None
    if order.get("currency") == "usd":
        return Decimal(minor) / 100
    est = money(order.get("estimatedUsd"))
    return est if est is not None and est > 0 else None


def load_usd(price: Decimal) -> Decimal:
    """What the card must hold before the order is confirmed."""
    return (price * (1 + BUFFER_RATE) + BUFFER_USD).quantize(CENT, rounding=ROUND_CEILING)


def _topup(card: Mapping[str, Any], need: Decimal) -> Decimal | None:
    """USD to load (0 = the card holds enough); None = unreadable. The issuer has a minimum."""
    have = money(card.get("availableAmount"))
    if have is None:
        return None
    if have >= need:
        return Decimal(0)
    least = money(card.get("minAmount")) or Decimal(0)
    return max((need - have).quantize(CENT, rounding=ROUND_CEILING), least)


class TelegramOrders:
    def __init__(self, client: AvanfinityClient) -> None:
        self.client = client

    # ------------------------------------------------------------------ reads
    async def availability(self, offer: OfferSpec) -> Availability:
        """Fail closed: the plan is on sale, our card works, and card + wallet cover the cost."""
        now = datetime.now(timezone.utc)
        spec = telegram_spec(offer)
        if spec is None:
            return Availability(False, "invalid_offer", checked_at=now)
        cost = offer.cost_usd
        if cost is None or cost <= 0:
            return Availability(False, COST_UNKNOWN, checked_at=now)
        try:
            plans, card, wallet = await asyncio.gather(
                self.client.call("GET", "/tg-direct/plans"),
                self.client.call("GET", f"/cards/{spec.card_id}"),
                self.client.balance(),
            )
        except SupplierError as exc:
            return Availability(False, exc.reason, checked_at=now)
        rows = plans.get("plans")
        row = next(
            (
                r
                for r in (rows if isinstance(rows, list) else [])
                if isinstance(r, dict) and r.get("key") == spec.plan
            ),
            None,
        )
        if plans.get("paymentsEnabled") is not True or not row or row.get("enabled") is not True:
            return Availability(False, "not_purchasable", checked_at=now)
        if card.get("status") != "ACTIVE":
            return Availability(False, "card_not_active", checked_at=now)
        topup = _topup(card, load_usd(cost))
        fee, rate = money(row.get("serviceFee")), money(card.get("rechargeRate"))
        if topup is None or fee is None:
            return Availability(False, "bad_response", checked_at=now)
        if wallet < fee + topup * (1 + (rate or Decimal(0))):
            return Availability(False, FUNDS_INSUFFICIENT, checked_at=now)
        return Availability(True, cost_estimate=Money(cost, "USD"), checked_at=now)

    async def check(self, offer: OfferSpec, credential: str) -> NameCheck:
        """Before payment: does Telegram know the name, and can it take the gift? A real quote is
        asked; nothing is paid and it runs out by itself."""
        spec = telegram_spec(offer)
        name = _name(credential)
        if spec is None or name is None:
            return NameCheck("unavailable", "invalid_offer")
        try:
            order = await self._quote(spec, name, uuid.uuid4().hex, CHECK_TIMEOUT_S, CHECK_SETTLE_S)
        except SupplierError as exc:
            code = clean_detail(exc.reason)
            # the provider has no documented code for an unknown name: a 400 / 404 / 422 that is
            # not about our card or wallet is about the name
            ours = any(w in code.upper() for w in ("CARD", "BALANCE", "IDEMPOTENCY", "FUNDS"))
            if exc.status in (400, 404, 422) and not ours:
                return NameCheck("blocked", "recipient_refused", f"@{name}", detail=code)
            return NameCheck("unavailable", code)
        if order.get("status") == "prepared" and _usd(order) is not None:
            return NameCheck("passed", account_mask=f"@{name}")
        if order.get("status") == "ineligible":
            detail = clean_detail(order.get("errorCode") or "ineligible")
            return NameCheck("blocked", "recipient_refused", f"@{name}", detail=detail)
        state = order.get("status")
        why = order.get("errorCode") or (state if state != "prepared" else None) or "no_quote"
        return NameCheck("unavailable", clean_detail(why))

    async def query(self, job: JobSpec) -> Result:
        spec = telegram_spec(job.offer)
        if spec is None:
            return Result(Outcome.FATAL, error_code="invalid_offer")
        if not job.upstream_ref:
            # the id is recorded with the confirmation: resend under the same key. The same request
            # id then finds the quote, and an order that was paid after all is only read
            return Result(Outcome.UNAVAILABLE, error_code="not_recorded")
        try:
            order = await self._read(job.upstream_ref)
        except SupplierError as exc:
            return Result.from_error(exc, upstream_ref=job.upstream_ref)
        return self._result(order, spec, job.account_mask, job.upstream_ref)

    # ------------------------------------------------------------------ writes
    async def submit(self, job: JobSpec) -> Result:
        spec, bound = telegram_spec(job.offer), job.cost_bound
        if spec is None:
            return Result(Outcome.FATAL, error_code="invalid_offer")
        if bound is None or bound.amount <= 0:
            return Result(Outcome.FATAL, error_code=COST_UNKNOWN)
        name, ref = None, job.upstream_ref
        try:
            if ref:
                order = await self._read(ref)
            else:
                name = _name(job.credential)
                if name is None:
                    return Result(Outcome.FATAL, error_code="credential_unreadable")
                found = await self._find_quote(spec, name, job.idempotency_key)
                if found is None:
                    return Result(Outcome.FATAL, error_code="quote_expired")
                order = found
        except SupplierError as exc:
            # a quote costs nothing: whatever went wrong, nothing was paid in this step
            if exc.outcome is Outcome.UNAVAILABLE:
                return Result(Outcome.FATAL, error_code=exc.reason)
            return Result.from_error(exc, upstream_ref=ref)
        mask = f"@{name}" if name else job.account_mask
        if order.get("status") == "preparing":
            return Result(Outcome.RETRYABLE, error_code="quote_pending", account_mask=mask)
        if order.get("status") != "prepared":
            return self._result(order, spec, mask, ref)
        if problem := _mismatch(order, spec, mask):
            return Result(Outcome.FATAL, error_code=problem, account_mask=mask)
        price, fee = _usd(order), money(order.get("serviceFee"))
        if price is None or fee is None:
            return Result(Outcome.FATAL, error_code="quote_unreadable", account_mask=mask)
        if price + fee > bound.amount:
            return Result(
                Outcome.FATAL,
                error_code="quote_over_bound",
                account_mask=mask,
                detail=clean_detail(f"quote_{price + fee:.2f}"),
            )
        try:
            short = await self._fund(spec.card_id, load_usd(price), fee, job.idempotency_key)
        except SupplierError as exc:
            # the same key is used again, so an unclear top-up is never repeated
            kind = Outcome.FATAL if exc.outcome is Outcome.UNAVAILABLE else Outcome.RETRYABLE
            return Result(kind, error_code=f"topup_{exc.reason}"[:64], account_mask=mask)
        if short is not None:
            kind = Outcome.FATAL if short == FUNDS_INSUFFICIENT else Outcome.RETRYABLE
            return Result(kind, error_code=short, account_mask=mask)
        return await self._confirm(order, spec, mask, job.idempotency_key)

    async def _confirm(
        self, order: dict[str, Any], spec: TelegramSpec, mask: str | None, key: str
    ) -> Result:
        """The one call that pays. Every answer carries the order id from here on."""
        ref = str(order["id"])
        try:
            paid = await self.client.call(
                "POST",
                f"/tg-direct/orders/{ref}/confirm",
                body={
                    "expectedAmountMinor": order["amountMinor"],
                    "currency": order["currency"],
                    "expectedServiceFee": order["serviceFee"],
                },
                write=True,
                charges=True,
                idem=f"{key}:confirm",
                timeout=PREPARE_TIMEOUT_S,
            )
        except SupplierError as exc:
            if exc.outcome in (Outcome.AMBIGUOUS, Outcome.RETRYABLE):
                return Result.from_error(exc, upstream_ref=ref, account_mask=mask)
            # a refusal: the order itself says whether it was paid
            try:
                paid = await self._read(ref)
            except SupplierError:
                return Result(Outcome.AMBIGUOUS, exc.reason, upstream_ref=ref, account_mask=mask)
            if paid.get("paymentAttempted") is not True and paid.get("status") not in _RUNNING:
                return Result(Outcome.FATAL, error_code=exc.reason, account_mask=mask)
        return self._result(paid, spec, mask, ref)

    async def _fund(self, card_id: int, need: Decimal, fee: Decimal, key: str) -> str | None:
        """Top the card up to ``need``. None = it holds enough now, else why not."""
        card = await self.client.call("GET", f"/cards/{card_id}")
        if card.get("status") != "ACTIVE":
            return "card_not_active"
        if card.get("pendingOperationId"):
            return "card_busy"
        topup = _topup(card, need)
        if topup is None:
            return "bad_response"
        if topup == 0:
            return None if await self.client.balance() >= fee else FUNDS_INSUFFICIENT
        amount = f"{topup:.2f}"
        quote = await self.client.call(
            "POST", f"/cards/{card_id}/recharge-quote", body={"amount": amount}
        )
        debit = money(quote.get("totalDebit"))
        if debit is None:
            return "bad_response"
        if await self.client.balance() < debit + fee:
            return FUNDS_INSUFFICIENT
        done = await self.client.call(
            "POST",
            f"/cards/{card_id}/recharge",
            body={"amount": amount, "expectedFee": quote.get("fee")},
            write=True,
            idem=f"{key}:fund:{amount}",
            timeout=PREPARE_TIMEOUT_S,
        )
        have = money(done.get("cardBalance"))
        return None if have is not None and have >= need else "topup_pending"

    # ------------------------------------------------------------------ helpers
    async def _find_quote(self, spec: TelegramSpec, name: str, key: str) -> dict[str, Any] | None:
        """The quote of this job: the first one that is fresh or was acted on. An old one that was
        never confirmed is left behind, one that may have been paid never is."""
        for n in range(QUOTE_TRIES):
            order = await self._quote(spec, name, f"{key}:{n}")
            at = iso_time(order.get("createdAt"))
            old = at is None or (datetime.now(timezone.utc) - at).total_seconds() > QUOTE_MAX_AGE_S
            if order.get("paymentAttempted") is True or not old:
                return order
        return None

    async def _quote(
        self,
        spec: TelegramSpec,
        name: str,
        seed: str,
        timeout: float = PREPARE_TIMEOUT_S,
        settle: float = SETTLE_S,
    ) -> dict[str, Any]:
        request_id = uuid.uuid5(_NAMESPACE, seed)
        order = await self.client.call(
            "POST",
            "/tg-direct/orders/prepare",
            body={
                "recipient": name,
                "plan": spec.plan,
                "cardId": spec.card_id,
                "clientRequestId": str(request_id),
            },
            write=True,
            idem=f"tgq:{request_id.hex}",
            timeout=timeout,
        )
        started = time.monotonic()
        while order.get("status") == "preparing" and time.monotonic() - started < settle:
            await asyncio.sleep(self.client.cfg.poll_wait_s)
            order = await self._read(str(order.get("id") or ""))
        return order

    async def _read(self, ref: str) -> dict[str, Any]:
        return await self.client.call("GET", f"/tg-direct/orders/{self.client.ext(ref)}")

    def _result(
        self, order: dict[str, Any], spec: TelegramSpec, mask: str | None, known: str | None
    ) -> Result:
        """What a paid, running or refused order means for the job."""
        status, ref = str(order.get("status") or ""), str(order.get("id") or "") or known
        if problem := _mismatch(order, spec, mask):
            return Result(Outcome.FATAL, error_code=problem, upstream_ref=ref, account_mask=mask)
        attempted = order.get("paymentAttempted") is True
        code = clean_detail(order.get("errorCode") or status)
        view: dict[str, Any] = {
            "upstream_ref": ref if attempted or known else None,
            "account_mask": mask or f"@{order.get('recipient')}"[:64],
            "detail": clean_detail(status, 32),
            "vendor": progress.vendor_view({"status": _VIEW.get(status, "running")}),
        }
        price, fee = _usd(order), money(order.get("serviceFee"))
        if status == "completed":
            text = f"{TELEGRAM}/{spec.plan}----{view['account_mask']}----{ref}"
            cost = Money(price + (fee or Decimal(0)), "USD") if price is not None else None
            return Result(Outcome.OK, secrets=(text,), cost=cost, **view)
        if status in _REFUSED or (status == "review_required" and not attempted):
            view["vendor"] = progress.vendor_view({"status": "failed"})
            return Result(Outcome.FATAL, error_code=code, **view)
        if status in ("prepared", "preparing"):  # the confirmation never arrived: send it again
            return Result(Outcome.UNAVAILABLE, error_code="not_confirmed", **view)
        # running, paid and waiting for the gift, or a status we do not know: keep reading. The
        # engine hands an order that never ends to staff, flagged as possibly charged
        return Result(Outcome.ACCEPTED_PENDING, **view)


def _name(credential: str | None) -> str | None:
    try:
        return validate_credential(TELEGRAM, credential).canonical
    except CredentialError:
        return None


def _mismatch(order: Mapping[str, Any], spec: TelegramSpec, mask: str | None) -> str | None:
    """An order that is not exactly ours is never confirmed and never counted as done."""
    who = str(order.get("recipient") or "").lstrip("@").lower()
    if order.get("plan") != spec.plan or order.get("cardId") != spec.card_id:
        return "order_mismatch"
    return "order_mismatch" if mask and who != mask.lstrip("@").lower() else None
