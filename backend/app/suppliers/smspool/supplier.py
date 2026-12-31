"""SMSPool as a ``suppliers`` row (ADR-088)."""

from __future__ import annotations

from app.suppliers.sms import SmsSupplier


class SmsPoolSupplier(SmsSupplier):
    """Nothing of its own: its webhook is verified by the API (``app.modules.webhooks``), which
    only tells procurement which number to read."""
