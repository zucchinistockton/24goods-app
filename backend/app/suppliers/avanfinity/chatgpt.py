"""ChatGPT plans and Codex credits through Avanfinity (ADR-096).

One pass of :meth:`ChatGptOrders.submit`:

1. ``preflight``: checks the buyer's sign-in and quotes the plan in the payment country (free).
2. ``orders`` with the quote, a cost limit of ours checked before it, and ``autoCard``: the supplier
   takes one of our cards there or opens one, loads it and pays. Cards that belong to something
   else (the Telegram card) and cards that already failed this order are excluded.

The supplier runs an order at most once per ``Idempotency-Key``. Our client request id is the job's
key, so an answer that got lost is settled by looking the order up, never by a second key.

What an order means for the job is read from its PAYMENT evidence, not from its status: the
supplier says "unknown is not uncharged". Only :func:`uncharged` lets the engine go to another
source. The sign-in, the preflight token and links of the answer are never logged or returned.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal
from typing import Any

from app.suppliers import direct_progress as progress
from app.suppliers.avanfinity.client import AvanfinityClient
from app.suppliers.avanfinity.telegram import NameCheck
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
from app.suppliers.direct_credential import mask_email
from app.suppliers.sms import money
from app.suppliers.zovocard.direct import COST_UNKNOWN, CREDIT_PLANS, FUNDS_INSUFFICIENT

log = logging.getLogger("app.suppliers.avanfinity")

# our plan key -> theirs
PLANS = {
    "go": "go",
    "plus": "plus",
    "plus_half": "plus",  # ``priceMode: promo``
    "pro_5x": "pro_5x",
    "pro_20x": "pro_20x",
    "pro_50x": "pro_25x",  # the 500 USD plan; its seller calls it 25x
    **{key: f"credits_{n}" for key, n in CREDIT_PLANS.items()},
}
CURRENCIES = {
    "PH": "PHP", "US": "USD", "JP": "JPY", "EG": "EGP", "CL": "CLP", "IN": "INR", "KR": "KRW",
    "RO": "RON", "PL": "PLN", "SE": "SEK", "MX": "MXN",
}  # fmt: skip
PAID_PLANS = ("plus", "pro", "business", "team", "enterprise")
CALL_TIMEOUT_S = 35.0  # the provider gives up after 30 s by itself
CHECK_TIMEOUT_S = 30.0
ORDER_TRIES = 4  # calls that may order; each of them has a key of its own
ORDER_BUDGET_S = 40.0  # no further try after this long (the engine's lease lasts 120 s)
# What the card is loaded with on top of the price. The supplier names it with each quote and its
# own pages use 1 USD without a name; its documentation says "at least 3". On 2027-01-02 it refused
# the documented amount (``AUTO_CARD_AMOUNT_CHANGED``), so the other one is the second try.
BUFFER, BUFFER_DOCUMENTED = Decimal(1), Decimal(3)
AMOUNT_REFUSED = "AUTO_CARD_AMOUNT_CHANGED"
LIST_SIZE = "100"
CENT, FEE_STEP = Decimal("0.01"), Decimal("0.0001")
MAX_CARD_EXTRA = Decimal(2)  # opening a card may cost at most this (USD)
# refusals of the sign-in, before anything was ordered
SESSION_CODES = frozenset(
    {
        "GPT_SESSION_INVALID", "GPT_SESSION_REAUTH_REQUIRED", "GPT_ACCESS_TOKEN_UNSUPPORTED",
        "GPT_PREFLIGHT_INPUT_INVALID",
    }
)  # fmt: skip
STALE_QUOTE = frozenset({"QUOTE_CHANGED", "QUOTE_EXPIRED", "GPT_PREFLIGHT_EXPIRED"})
RENEWAL_UNPAID = "subscription_recovery_required"  # the code the shop already has a text for
PLAN_ACTIVE = "plan_already_active"
_ENDED = frozenset({"declined", "failed", "failed_precharge", "cancelled"})
_FREE = ("", "none", "released", "refunded", "not_charged")
_ID_RE = re.compile(r"[0-9a-fA-F-]{8,64}")


@dataclass(frozen=True)
class GptSpec:
    plan: str  # theirs
    country: str
    currency: str
    half: bool = False

    @property
    def credits(self) -> bool:
        return self.plan.startswith("credits_")


def gpt_spec(offer: OfferSpec) -> GptSpec | None:
    """A ChatGPT source, checked before any call (None = invalid). The supplier picks the card."""
    p = offer.params
    if offer.kind != "direct" or set(p) - {"product", "plan", "payment_country"}:
        return None
    plan, country = p.get("plan"), p.get("payment_country")
    if p.get("product") != "gpt" or plan not in PLANS or country not in CURRENCIES:
        return None
    return GptSpec(PLANS[plan], country, CURRENCIES[country], plan == "plus_half")


@dataclass(frozen=True)
class Card:
    """What opening a card costs; the supplier wants these figures back with the order."""

    product: str
    open_fee: Decimal
    version: str
    rate: Decimal
    least: Decimal

    def load(self, price: Decimal, buffer: Decimal) -> Decimal:
        return max((price + buffer).quantize(CENT, rounding=ROUND_CEILING), self.least)

    def load_fee(self, load: Decimal) -> Decimal:
        return (load * self.rate).quantize(FEE_STEP, rounding=ROUND_CEILING)


def best_card(rows: Any) -> Card | None:
    """The card product ChatGPT accepted most often; the cheaper one of equals."""
    found: list[tuple[int, Decimal, Card]] = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or r.get("canOpen") is not True:
            continue
        if r.get("openAiBlocked") is True or r.get("openaiDisabled") is True:
            continue
        fee, rate, least = (money(r.get(k)) for k in ("openFee", "rechargeRate", "minAmount"))
        code, version = r.get("productCode"), r.get("openQuoteVersion")
        if fee is None or rate is None or not isinstance(code, str) or not isinstance(version, str):
            continue
        if fee > MAX_CARD_EXTRA:
            continue
        score = (r.get("openAiAuthorization") or {}).get("selectionScoreBps")
        card = Card(code, fee, version, rate, least or Decimal(0))
        found.append((score if isinstance(score, int) else 0, -fee, card))
    return max(found, key=lambda f: f[:2])[2] if found else None


def bin_rates(rows: Any) -> dict[str, dict[str, Any]]:
    """Range -> ``{pct, n}``: the share of OpenAI payments of the last 30 days that went through
    with the supplier's cards of that range, over all its customers, and how many there were."""
    found: dict[str, tuple[Decimal, int]] = {}
    for r in _dicts(rows):
        a = r.get("openAiAuthorization")
        bps, n = (a.get("successRateBps"), a.get("attempts")) if isinstance(a, dict) else (None, 0)
        bins = {str(b)[:6] for b in (r.get("displayBins") or [r.get("displayBin")]) if b}
        if not isinstance(bps, int) or not isinstance(n, int) or n <= 0 or not 0 <= bps <= 10000:
            continue
        for b in bins:
            if len(b) == 6 and b.isdigit():
                paid, seen = found.get(b, (Decimal(0), 0))
                found[b] = (paid + Decimal(bps) * n / 10000, seen + n)
    return {b: {"pct": float(round(p * 100 / n, 1)), "n": n} for b, (p, n) in found.items()}


@dataclass(frozen=True)
class Quote:
    token: str
    usd: Decimal
    buffer: Decimal
    route: str


def read_quote(pre: Mapping[str, Any], spec: GptSpec) -> Quote | str:
    """The preflight answer as a quote, or why this account cannot buy the plan here."""
    sub = pre.get("subscription")
    sub = sub if isinstance(sub, dict) else {}
    if not spec.credits and (sub.get("replacedByOrder") is True or sub.get("overdue") is True):
        # the supplier would cancel the buyer's old plan first. The shop never does that by itself
        return RENEWAL_UNPAID
    current = str(pre.get("currentPlan") or "").lower()
    if not spec.credits and current == spec.plan:
        return PLAN_ACTIVE  # also when an earlier source delivered after all: never pay again
    name = "promoQuoteEstimatesUsd" if spec.half else "quoteEstimatesUsd"
    table = pre.get(name)
    usd = _price(table if isinstance(table, dict) else {}, spec)
    token = pre.get("preflightToken")
    if usd is None or not isinstance(token, str) or not token:
        return "half_price_not_offered" if spec.half else "quote_unavailable"
    return Quote(
        token,
        usd,
        money(pre.get("fundingBufferUsd")) or BUFFER,
        str(pre.get("route") or "primary"),
    )


def _price(table: Mapping[str, Any], spec: GptSpec) -> Decimal | None:
    usd = money(table.get(spec.plan))
    if usd is None and spec.credits:  # listed are 250, 1000 ...: credits cost the same per piece
        each = money(table.get("credits_250"))
        n = int(spec.plan.removeprefix("credits_"))
        usd = (each * n / 250).quantize(Decimal("1e-8"), ROUND_CEILING) if each else None
    return usd if usd is not None and usd > 0 else None


def funding_ways(buffer: Decimal) -> tuple[tuple[Decimal, bool], ...]:
    """How to ask for the card, best first: ``(buffer, may reuse a card of ours)``."""
    other = BUFFER if buffer == BUFFER_DOCUMENTED else BUFFER_DOCUMENTED
    return ((buffer, True), (other, True), (buffer, False))


def uncharged(order: Mapping[str, Any]) -> bool:
    """The order is over and its own evidence says that no money left our card. Anything missing,
    unknown or unusual is a "no": then staff look at it."""
    pay, work = order.get("payment"), order.get("processing")
    if not isinstance(pay, dict) or not isinstance(work, dict):
        return False
    retry = order.get("retry")
    veto = retry.get("blockedReason") if isinstance(retry, dict) else None
    held = (order.get("fundingHoldStatus"), order.get("serviceFeeStatus"))
    return (
        pay.get("status") in ("not_submitted", "declined")
        and pay.get("authorizationObserved") is False
        and work.get("active") is False
        and work.get("status") == "finished"
        and veto not in ("authorization_unresolved", "already_paid_or_activated", "payment_unknown")
        and all(str(h or "").lower() in _FREE for h in held)
    )


def _check_ended(order: Mapping[str, Any]) -> bool:
    """The bank's human check was refused or nobody did it in time. Such an attempt took no money
    and the supplier never repeats it by itself, but its order stays open until it is cancelled."""
    again = order.get("verificationRetry")
    return (
        order.get("status") == "requires_action"
        and isinstance(again, dict)
        and again.get("running") is not True
        and again.get("lastResult") in ("refused", "expired")
    )


class ChatGptOrders:
    def __init__(self, client: AvanfinityClient) -> None:
        self.client = client

    # ------------------------------------------------------------------ reads
    async def availability(self, offer: OfferSpec) -> Availability:
        """Fail closed: the plan is sold in the country and the wallet covers a new card for it."""
        now = datetime.now(timezone.utc)
        spec, cost = gpt_spec(offer), offer.cost_usd
        if spec is None:
            return Availability(False, "invalid_offer", checked_at=now)
        if cost is None or cost <= 0:
            return Availability(False, COST_UNKNOWN, checked_at=now)
        try:
            plans, products, wallet = await asyncio.gather(
                self.client.call("GET", "/gpt-direct/plans"),
                self.client.rows("/products"),
                self.client.balance(),
            )
        except SupplierError as exc:
            return Availability(False, exc.reason, checked_at=now)
        lands = {c.get("country") for c in _dicts(plans.get("checkoutCountries"))}
        if spec.country not in lands:
            return Availability(False, "region_not_offered", checked_at=now)
        row = _plan_row(plans, spec)
        if row is None or row.get("enabled") is not True:
            return Availability(False, "not_purchasable", checked_at=now)
        card, fee = best_card(products), money(row.get("customerServiceFee"))
        if card is None or fee is None:
            return Availability(False, "not_purchasable", checked_at=now)
        if wallet < self._needs(card, cost, BUFFER_DOCUMENTED, fee):
            return Availability(False, FUNDS_INSUFFICIENT, checked_at=now)
        return Availability(True, cost_estimate=Money(cost, "USD"), checked_at=now)

    async def check(self, offer: OfferSpec, credential: str) -> NameCheck:
        """Before payment, when the first supplier cannot answer: is the sign-in valid and can the
        account buy the plan? Plan changes of a paid account stay with the first supplier."""
        spec = gpt_spec(offer)
        if spec is None:
            return NameCheck("unavailable", "invalid_offer")
        try:
            pre = await self._preflight(spec, credential, CHECK_TIMEOUT_S)
        except SupplierError as exc:
            if exc.reason in SESSION_CODES:
                return NameCheck("blocked", "session_invalid", detail=clean_detail(exc.reason))
            return NameCheck("unavailable", clean_detail(exc.reason))
        plan = str(pre.get("currentPlan") or "").lower()
        mask, shown = _own_mask(credential), plan[:32] or None
        paid = plan.startswith(PAID_PLANS)
        quote = read_quote(pre, spec)
        if quote == RENEWAL_UNPAID:
            return NameCheck("blocked", "renewal_unpaid", mask, shown)
        if quote == PLAN_ACTIVE:
            return NameCheck("blocked", "plan_active", mask, shown)
        if spec.credits and not paid:
            return NameCheck("blocked", "plan_required", mask, shown)
        if isinstance(quote, str) or (paid and not spec.credits):
            why = quote if isinstance(quote, str) else "plan_change"
            return NameCheck("unavailable", why, mask, shown)
        return NameCheck("passed", "", mask, shown)

    async def query(self, job: JobSpec) -> Result:
        spec = gpt_spec(job.offer)
        if spec is None:
            return Result(Outcome.FATAL, error_code="invalid_offer")
        ref = job.upstream_ref
        try:
            if ref:
                order = await self._read(ref)
            else:
                found = await self._find(job.idempotency_key)
                if found is None:  # never arrived: the engine sends it again under the same key
                    return Result(Outcome.UNAVAILABLE, error_code="not_recorded")
                order = found
        except SupplierError as exc:
            return Result.from_error(exc, upstream_ref=ref)
        if not job.read_only:
            order = await self._tidy(order, spec)
        return self._result(order, spec, job)

    # ------------------------------------------------------------------ writes
    async def submit(self, job: JobSpec) -> Result:
        spec, bound = gpt_spec(job.offer), job.cost_bound
        if spec is None:
            return Result(Outcome.FATAL, error_code="invalid_offer")
        if job.upstream_ref:
            return await self._continue(job, spec)
        if bound is None or bound.amount <= 0:
            return Result(Outcome.FATAL, error_code=COST_UNKNOWN)
        if job.credential is None:
            return Result(Outcome.FATAL, error_code="credential_unreadable")
        if job.prior_send:  # an earlier pass may have ordered: then that order is the one
            try:
                found = await self._find(job.idempotency_key)
            except SupplierError as exc:
                return Result.from_error(exc)
            if found is not None:
                return self._result(found, spec, job)
        limit = bound.amount
        if job.upgrade_max_usd is not None:
            limit = min(limit, job.upgrade_max_usd * (1 + job.quote_tolerance))
        way, started = 0, time.monotonic()
        for n in range(ORDER_TRIES):
            res, again = await self._order(job, spec, limit, n, way)
            if again == AMOUNT_REFUSED:
                way += 1
            if again is None or way > 2 or time.monotonic() - started > ORDER_BUDGET_S:
                break
        return res

    async def _order(
        self, job: JobSpec, spec: GptSpec, limit: Decimal, n: int, way: int
    ) -> tuple[Result, str | None]:
        """Quote and order once. The second value: why asking again makes sense (the quote ran out
        in between, or the card amount was refused); no order exists then."""
        credential = str(job.credential)
        mask = _own_mask(credential)

        def no(code: str, kind: Outcome = Outcome.FATAL, **kw: Any) -> tuple[Result, None]:
            return Result(kind, error_code=code, account_mask=mask, **kw), None

        try:
            plans, pre = await asyncio.gather(
                self.client.call("GET", "/gpt-direct/plans"),
                self._preflight(spec, credential, CALL_TIMEOUT_S),
            )
            quote = read_quote(pre, spec)
            if isinstance(quote, str):
                return no(quote)
            products, wallet = await asyncio.gather(
                self.client.rows("/products", params={"route": quote.route}), self.client.balance()
            )
        except SupplierError as exc:  # nothing was ordered yet
            if exc.reason in SESSION_CODES:
                return no("session_invalid", detail=clean_detail(exc.reason, 32))
            definite = exc.outcome in (Outcome.UNAVAILABLE, Outcome.FATAL)
            return no(_plain(exc.reason), Outcome.FATAL if definite else Outcome.RETRYABLE)
        row, card = _plan_row(plans, spec), best_card(products)
        fee = money(row.get("customerServiceFee")) if row else None
        version = plans.get("version")
        if fee is None or card is None or not isinstance(version, int):
            return no("not_purchasable")
        if quote.usd + fee > limit:
            return no("quote_over_bound", detail=clean_detail(f"quote_{quote.usd + fee:.2f}"))
        buffer, reuse = funding_ways(quote.buffer)[way]
        if wallet < self._needs(card, quote.usd, buffer, fee):
            return no(FUNDS_INSUFFICIENT)
        key = job.idempotency_key + (f":{n + 1}" if n else "")
        load = card.load(quote.usd, buffer)
        body: dict[str, Any] = {
            "cardId": 0,
            "plan": spec.plan,
            "credential": {"mode": "session", "session": credential},
            "preflightToken": quote.token,
            "clientRequestId": key,
            "pricingVersion": version,
            "expectedCustomerServiceFee": str(row["customerServiceFee"]) if row else "0",
            "autoCard": {
                "productCode": card.product,
                "initAmount": f"{load:.2f}",
                "expectedOpenFee": f"{card.open_fee:.4f}",
                "expectedInitialRechargeFee": f"{card.load_fee(load):.4f}",
                "openQuoteVersion": card.version,
                "quoteCountry": spec.country,
                "quoteCurrency": spec.currency,
                "quotedAmountUsd": str(quote.usd),
                "reuseExisting": reuse,
                # (the supplier wants this list empty when it may not reuse a card)
                "excludedCardIds": [int(c) for c in job.avoid_cards if c.isdigit()][:8]
                if reuse
                else [],
            },
        }
        if spec.half:
            body["priceMode"] = "promo"
        if quote.route != "upstream":
            # no second attempt over the small Go plan after a refusal: the shop has other sources,
            # and a half-finished upgrade could not be given to them
            body["declineRetry"] = False
        cost = Money((quote.usd + fee).quantize(CENT, rounding=ROUND_CEILING), "USD")
        try:
            sent = await self._send(body, key)
        except SupplierError as exc:
            if exc.reason == AMOUNT_REFUSED:
                log.info(
                    "avanfinity card amount refused plan=%s country=%s price=%.2f load=%.2f "
                    "named_buffer=%s reuse=%s",
                    spec.plan, spec.country, quote.usd, load, quote.buffer, reuse,
                )  # fmt: skip
                res, again = await self._settle(exc, spec, job, mask, cost)
                figures = f"price_{quote.usd:.2f}_load_{load:.2f}"
                return replace(res, detail=clean_detail(figures)) if again else res, again
            return await self._settle(exc, spec, job, mask, cost)
        finally:
            body.clear()
        return self._result(sent, spec, job, mask=mask, cost=cost), None

    async def _send(self, body: dict[str, Any], key: str) -> dict[str, Any]:
        """The one call that orders. Without an answer it is repeated once with the same key, which
        the supplier answers with the same order."""
        for last in (False, True):
            try:
                return await self.client.call(
                    "POST",
                    "/gpt-direct/orders",
                    body=body,
                    write=True,
                    charges=True,
                    idem=key,
                    timeout=CALL_TIMEOUT_S,
                )
            except SupplierError as exc:
                if last or exc.outcome is not Outcome.AMBIGUOUS:
                    raise
                await asyncio.sleep(self.client.cfg.poll_wait_s)
        raise AssertionError("unreachable")

    async def _settle(
        self, exc: SupplierError, spec: GptSpec, job: JobSpec, mask: str | None, cost: Money
    ) -> tuple[Result, str | None]:
        """The order call failed: does an order exist after all?"""
        if exc.outcome is Outcome.RETRYABLE:  # never reached the supplier, or "slow down"
            return Result(Outcome.RETRYABLE, error_code=exc.reason, account_mask=mask), None
        try:
            found = await self._find(job.idempotency_key)
        except SupplierError:
            return Result(Outcome.AMBIGUOUS, error_code=exc.reason, account_mask=mask), None
        if found is not None:
            return self._result(found, spec, job, mask=mask, cost=cost), None
        if exc.outcome is Outcome.AMBIGUOUS or "IDEMPOTENCY" in exc.reason:
            # no answer and not listed (yet): looked up again before anything else is sent
            return Result(Outcome.AMBIGUOUS, error_code=exc.reason, account_mask=mask), None
        code = "half_price_not_offered" if exc.reason == "GPT_PROMO_INELIGIBLE" else exc.reason
        res = Result(
            Outcome.FATAL, error_code=_plain(code), account_mask=mask, no_order_verified=True
        )
        again = exc.reason in STALE_QUOTE or exc.reason == AMOUNT_REFUSED
        return res, exc.reason if again else None

    async def _continue(self, job: JobSpec, spec: GptSpec) -> Result:
        """The order exists. When it waits for a fresh sign-in and the buyer gave one, hand it in:
        the same order goes on, a payment that was made counts."""
        ref = str(job.upstream_ref)
        try:
            order = await self._read(ref)
            if order.get("nextAction") == "submit_session" and job.credential:
                await self.client.call(
                    "POST",
                    f"/gpt-direct/orders/{self.client.ext(ref)}/session",
                    body={"credential": {"mode": "session", "session": job.credential}},
                    write=True,
                    timeout=CALL_TIMEOUT_S,
                )
                # accepted; the order itself may still show the old state for a moment
                return Result(Outcome.ACCEPTED_PENDING, upstream_ref=ref, detail="running")
        except SupplierError as exc:
            if exc.reason in SESSION_CODES or exc.reason == "GPT_ACCOUNT_MISMATCH":
                return Result(Outcome.FATAL, error_code=progress.SESSION_NEEDED, upstream_ref=ref)
            kind = exc.outcome if exc.outcome is not Outcome.FATAL else Outcome.AMBIGUOUS
            return Result(
                Outcome.AMBIGUOUS if kind is Outcome.UNAVAILABLE else kind,
                error_code=exc.reason,
                upstream_ref=ref,
            )
        return self._result(order, spec, job)

    async def _tidy(self, order: dict[str, Any], spec: GptSpec) -> dict[str, Any]:
        """Two things the supplier leaves to us: closing an order whose human check is over, and the
        renewal of a finished plan where it is still on. Refused = the order as it was."""
        if _check_ended(order):
            path = "cancel"
        elif order.get("status") == "completed" and order.get("willRenew") is True:
            path = "" if spec.credits else "cancel-renewal"
        else:
            path = ""
        if not path:
            return order
        ref = str(order.get("id") or "")
        try:
            await self.client.call(
                "POST", f"/gpt-direct/orders/{self.client.ext(ref)}/{path}", body={}, write=True
            )
            return await self._read(ref)
        except SupplierError:
            return order

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _needs(card: Card, price: Decimal, buffer: Decimal, fee: Decimal) -> Decimal:
        load = card.load(price, buffer)
        return load + card.load_fee(load) + card.open_fee + fee

    async def _preflight(self, spec: GptSpec, credential: str, timeout: float) -> dict[str, Any]:
        return await self.client.call(
            "POST",
            "/gpt-direct/preflight",
            body={
                "credential": {"mode": "session", "session": credential},
                "paymentCountry": spec.country,
                "paymentCurrency": spec.currency,
            },
            write=True,
            timeout=timeout,
        )

    async def _read(self, ref: str) -> dict[str, Any]:
        data = await self.client.call("GET", f"/gpt-direct/orders/{self.client.ext(ref)}")
        order = data.get("order")
        if not isinstance(order, dict):
            raise SupplierError(
                "bad answer", outcome=Outcome.RETRYABLE, error_code="malformed_order"
            )
        return {**order, "events": data.get("events")}

    async def _find(self, key: str) -> dict[str, Any] | None:
        """Our order by its client request id (the newest 100 orders of the account)."""
        data = await self.client.call(
            "GET", "/gpt-direct/orders", params={"page": "1", "page_size": LIST_SIZE}
        )
        mine = (key, *(f"{key}:{n + 1}" for n in range(1, ORDER_TRIES)))
        return next((o for o in _dicts(data.get("list")) if o.get("clientRequestId") in mine), None)

    def _result(
        self,
        order: Mapping[str, Any],
        spec: GptSpec,
        job: JobSpec,
        *,
        mask: str | None = None,
        cost: Money | None = None,
    ) -> Result:
        ref = str(order.get("id") or "")
        if not _ID_RE.fullmatch(ref):
            return Result(Outcome.AMBIGUOUS, error_code="malformed_order", cost=cost)
        who = mask_email(order.get("email")) or mask or job.account_mask
        status = str(order.get("status") or "")
        card = order.get("cardId")
        last4 = order.get("cardLastFour")
        seen: dict[str, Any] = {
            "upstream_ref": ref,
            "account_mask": who,
            "cost": cost,
            "card_id": str(card) if isinstance(card, int) and card > 0 else None,
            "card_last4": last4 if isinstance(last4, str) else None,
            "vendor": _view(order, status),
        }
        if order.get("plan") != spec.plan:
            return Result(Outcome.FATAL, error_code="order_mismatch", **seen)
        pay = order.get("payment")
        pay = pay if isinstance(pay, dict) else {}
        if status == "completed":
            sure = pay.get("targetConfirmed") is True or order.get("observedPlan") == spec.plan
            if pay.get("status") != "paid" or not sure:
                # the card was charged, the plan is not seen yet: read on, never done by guess
                return Result(Outcome.ACCEPTED_PENDING, detail="completed:unconfirmed", **seen)
            ended = spec.credits or order.get("willRenew") is False
            text = "----".join((f"gpt/{job.offer.params.get('plan')}", who or "-", ref))
            return Result(
                Outcome.OK,
                detail="completed" if ended else "completed:renew_unconfirmed",
                secrets=(text,),
                **seen,
            )
        if order.get("nextAction") == "submit_session":
            return Result(
                Outcome.FATAL, error_code=progress.SESSION_NEEDED, detail=status[:32], **seen
            )
        if _check_ended(order):  # the cancel was refused: staff look at it
            return Result(Outcome.FATAL, error_code="check_not_passed", detail=status[:32], **seen)
        if status in _ENDED:
            if uncharged(order):
                return Result(
                    Outcome.FATAL,
                    error_code="order_failed_precharge",
                    detail="failed_precharge:released",
                    precharge_clean=True,
                    **seen,
                )
            work = order.get("processing")
            if isinstance(work, dict) and work.get("active") is True:
                return Result(Outcome.ACCEPTED_PENDING, detail=clean_detail(status, 32), **seen)
            return Result(
                Outcome.FATAL,
                error_code="order_failed",
                detail=clean_detail(f"{status}:{pay.get('status')}", 32),
                **seen,
            )
        # running, waiting, or a word we do not know: keep reading. The engine hands an order that
        # never ends to staff, flagged as possibly charged
        return Result(Outcome.ACCEPTED_PENDING, detail=clean_detail(status, 32), **seen)


def _dicts(rows: Any) -> list[dict[str, Any]]:
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _plan_row(plans: Mapping[str, Any], spec: GptSpec) -> dict[str, Any] | None:
    rows = {r.get("key"): r for r in _dicts(plans.get("plans"))}
    return rows.get(spec.plan) or (rows.get("credits_250") if spec.credits else None)


def _plain(code: str) -> str:
    """A refusal that is not about the buyer's sign-in must not read like one: the shop offers the
    buyer a new sign-in when a code says "account" or "session"."""
    return "supplier_cooldown" if code == "GPT_ACCOUNT_COOLDOWN" else code


def _own_mask(credential: str) -> str | None:
    """The masked address of the sign-in itself. Memory only."""
    try:
        user = json.loads(credential).get("user")
    except (ValueError, AttributeError):
        return None
    return mask_email(user.get("email")) if isinstance(user, dict) else None


def _view(order: Mapping[str, Any], status: str) -> dict[str, Any]:
    """The supplier's timeline in the shop's words, with the reason of a failure at the end."""
    events = [
        {
            "id": e.get("eventId"),
            "category": e.get("category"),
            "step": e.get("step"),
            "public_code": e.get("publicCode"),
            "public_message": e.get("publicMessage"),
            "created_at": e.get("occurredAt"),
        }
        for e in _dicts(order.get("events"))
    ]
    fail = order.get("failure")
    if isinstance(fail, dict) and (status in _ENDED or status == "requires_action"):
        events.append(
            {
                "id": f"fail-{order.get('id')}-{fail.get('code')}"[:64],
                "category": "failed",
                "step": fail.get("stage"),
                "public_code": fail.get("code"),
                "public_message": fail.get("message"),
                "created_at": order.get("updatedAt"),
            }
        )
    pay = order.get("payment")
    sent = isinstance(pay, dict) and pay.get("submitted") is True
    state = {"status": status, "stage": order.get("stage")}
    return progress.vendor_view({**state, "payment_state": "submitted" if sent else None}, events)
