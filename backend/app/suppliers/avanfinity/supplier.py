"""Avanfinity as a ``suppliers`` row: SMS numbers (ADR-090) and Telegram Premium (ADR-091)."""

from __future__ import annotations

from typing import cast

from app.suppliers.avanfinity.client import AvanfinityClient
from app.suppliers.avanfinity.telegram import NameCheck, TelegramOrders
from app.suppliers.base import Availability, Capability, JobSpec, OfferSpec, Result
from app.suppliers.sms import SmsSupplier


class AvanfinitySupplier(SmsSupplier):
    """No webhook for either: the engine polls. Its SMS order list only holds orders of the shop's
    own API key, so a number that no order of the shop knows can be given back safely."""

    capabilities = frozenset({Capability.DIRECT})

    def __init__(self, code: str, client: AvanfinityClient) -> None:
        super().__init__(code, client)
        self.telegram = TelegramOrders(client)

    async def strays(self, older_than_s: float) -> list[str]:
        return await cast(AvanfinityClient, self.client).unused(older_than_s)

    async def availability(self, offer: OfferSpec) -> Availability:
        return await self.telegram.availability(offer)

    async def offer_check(self, offer: OfferSpec, credential: str) -> NameCheck:
        return await self.telegram.check(offer, credential)

    async def submit(self, job: JobSpec) -> Result:
        return await self.telegram.submit(job)

    async def query(self, job: JobSpec) -> Result:
        return await self.telegram.query(job)
