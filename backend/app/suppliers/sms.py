"""What the SMS engine needs from a provider of one-time phone numbers (ADR-057, ADR-088, ADR-090).

The engine (``app.procurement.sms``) talks to every provider through :class:`SmsClient` and acts on
a small set of error codes: ``NO_NUMBERS``, ``NO_BALANCE``, ``BAD_KEY``, ``EARLY_CANCEL_DENIED``,
``HAS_CODE`` (a code arrived while we cancelled), ``NO_ROUTE`` (the provider does not sell this
country / service). Country ids and service names are the shop's own: the HeroSMS ones it started
with. An adapter whose provider counts differently translates them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from app.suppliers.base import (
    Availability,
    Balance,
    Capability,
    JobSpec,
    OfferSpec,
    Outcome,
    ProbeReport,
    Result,
    SupplierError,
    SupplierEvent,
    WebhookRejected,
)

SMS_ADAPTERS: tuple[str, ...] = ("smspool", "avanfinity", "herosms")
NOT_A_JOB = "sms_not_a_job"


class SmsError(SupplierError):
    """A provider call failed; ``error_code`` is a machine code or ``http_<n>``."""


def money(v: Any) -> Decimal | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() and d >= 0 else None


def iso_time(v: Any) -> datetime | None:
    if not isinstance(v, str) or not v:
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class Activation:
    """One rented number as the provider reports it. ``codes`` are plaintext: the caller seals
    the first one at once and never stores or logs them."""

    upstream_id: str
    phone: str
    country: int | None
    operator: str
    price: Decimal | None
    status: int | None
    expires_at: datetime | None
    codes: tuple[str, ...] = field(default=(), repr=False)
    otp_total: int = 0  # codes the provider counted (the list may carry fewer than it counted)


@dataclass(frozen=True)
class Look:
    """One number read by itself. ``open``: True = still waits upstream, False = closed there,
    None = the provider does not say (the open list decides)."""

    codes: tuple[str, ...] = field(default=(), repr=False)
    open: bool | None = None


class SmsClient(Protocol):
    cfg: Any

    async def aclose(self) -> None: ...

    async def balance(self) -> Decimal: ...

    async def offers(
        self, service: str, countries: list[int]
    ) -> dict[int, tuple[Decimal | None, int]]: ...

    async def open_activations(self) -> tuple[list[Activation], bool]: ...

    async def look(self, upstream_id: str) -> Look: ...

    async def buy(
        self, *, service: str, country: int, max_price: Decimal, operator: str | None = None
    ) -> Activation: ...

    async def cancel(self, upstream_id: str) -> None: ...

    async def finish(self, upstream_id: str) -> None: ...


class SmsSupplier:
    """A provider as a ``suppliers`` row: probe, balance and the breaker come from the shared
    supplier machinery. SMS orders are never run by the job engine, so the job calls answer FATAL;
    the SMS flow uses :attr:`client` directly."""

    capabilities: frozenset[Capability] = frozenset()

    def __init__(self, code: str, client: SmsClient) -> None:
        self.code = code
        self.env = client.cfg.env
        self.client = client

    async def aclose(self) -> None:
        await self.client.aclose()

    async def strays(self, older_than_s: float) -> list[str]:
        """Numbers this key rented at least that long ago that could still be given back. The
        engine gives back the ones no order knows. Nothing by default: an account may also be used
        by hand, and a number rented there is not ours to cancel."""
        return []

    async def probe(self) -> ProbeReport:
        now = datetime.now(timezone.utc)
        try:
            bal = await self.client.balance()
        except SmsError as exc:
            return ProbeReport(
                supplier=self.code,
                env=self.env,
                ok=False,
                auth_ok=False if exc.outcome is Outcome.FATAL else None,
                errors=(exc.reason,),
                checked_at=now,
            )
        return ProbeReport(
            supplier=self.code,
            env=self.env,
            ok=True,
            auth_ok=True,
            permissions={"sms": True},
            balance=Balance(spendable=bal, currency="USD", total=bal),
            checked_at=now,
        )

    async def balance(self) -> Balance:
        bal = await self.client.balance()
        return Balance(spendable=bal, currency="USD", total=bal)

    async def availability(self, offer: OfferSpec) -> Availability:
        # SMS availability lives on sms_products (app.procurement.sms), not on supplier offers
        return Availability(False, reason=NOT_A_JOB, checked_at=datetime.now(timezone.utc))

    async def submit(self, job: JobSpec) -> Result:
        return Result(outcome=Outcome.FATAL, error_code=NOT_A_JOB)

    async def query(self, job: JobSpec) -> Result:
        return Result(outcome=Outcome.FATAL, error_code=NOT_A_JOB)

    async def void(self, job: JobSpec) -> Result:
        return Result(outcome=Outcome.FATAL, error_code=NOT_A_JOB)

    def verify_webhook(self, raw: bytes, headers: Mapping[str, str]) -> list[SupplierEvent]:
        raise WebhookRejected("SMS webhooks are verified by the API (app.modules.webhooks)")
