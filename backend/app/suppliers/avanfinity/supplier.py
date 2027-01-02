"""Avanfinity as a ``suppliers`` row: SMS numbers (ADR-090), Telegram Premium (ADR-091) and ChatGPT
(ADR-096)."""

from __future__ import annotations

from typing import Any, cast

from app.suppliers.avanfinity.chatgpt import ChatGptOrders, bin_rates
from app.suppliers.avanfinity.client import AvanfinityClient
from app.suppliers.avanfinity.telegram import NameCheck, TelegramOrders
from app.suppliers.base import Availability, Capability, JobSpec, OfferSpec, Result
from app.suppliers.direct_credential import TELEGRAM
from app.suppliers.sms import SmsSupplier


class AvanfinitySupplier(SmsSupplier):
    """The engine polls; a webhook only makes it look earlier (ADR-094). Its SMS order list only
    holds orders of the shop's own API key, so a number that no order of the shop knows can be given
    back safely."""

    capabilities = frozenset({Capability.DIRECT})

    def __init__(self, code: str, client: AvanfinityClient) -> None:
        super().__init__(code, client)
        self.telegram = TelegramOrders(client)
        self.chatgpt = ChatGptOrders(client)

    async def bin_rates(self) -> dict[str, dict[str, Any]]:
        """How OpenAI payments went per card range here, over all customers (ADR-099)."""
        return bin_rates(await self.chatgpt.client.rows("/products"))

    def _orders(self, offer: OfferSpec) -> TelegramOrders | ChatGptOrders:
        return self.telegram if offer.params.get("product") == TELEGRAM else self.chatgpt

    async def strays(self, older_than_s: float) -> list[str]:
        return await cast(AvanfinityClient, self.client).unused(older_than_s)

    async def availability(self, offer: OfferSpec) -> Availability:
        return await self._orders(offer).availability(offer)

    async def offer_check(self, offer: OfferSpec, credential: str) -> NameCheck:
        return await self._orders(offer).check(offer, credential)

    async def submit(self, job: JobSpec) -> Result:
        return await self._orders(job.offer).submit(job)

    async def query(self, job: JobSpec) -> Result:
        return await self._orders(job.offer).query(job)
