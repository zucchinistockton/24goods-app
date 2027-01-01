"""Avanfinity as a ``suppliers`` row (ADR-090)."""

from __future__ import annotations

from typing import cast

from app.suppliers.avanfinity.client import AvanfinityClient
from app.suppliers.sms import SmsSupplier


class AvanfinitySupplier(SmsSupplier):
    """No SMS webhook: the engine polls. Its order list only holds orders of the shop's own API
    key, so a number that no order of the shop knows can be given back safely."""

    async def strays(self, older_than_s: float) -> list[str]:
        return await cast(AvanfinityClient, self.client).unused(older_than_s)
