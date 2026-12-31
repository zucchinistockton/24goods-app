"""HeroSMS as a ``suppliers`` row (ADR-057)."""

from __future__ import annotations

from app.suppliers.sms import SmsSupplier


class HeroSmsSupplier(SmsSupplier):
    """Nothing of its own: the shop polls HeroSMS, its webhook is unsigned and not used."""
