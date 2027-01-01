from __future__ import annotations

import re
import uuid
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.pow import PowIn
from app.core.textlen import at_least
from app.modules.payments.channel_field import PayChannel

_SOURCE = re.compile(r"^[a-z0-9_-]{1,32}$")


class BuyNowIn(BaseModel):
    product_id: uuid.UUID
    variant_id: uuid.UUID | None = None  # required when the product has active variants
    qty: int = Field(1, ge=1, le=10)
    src: str | None = Field(None, max_length=200)
    buyer_input: str | None = Field(None, max_length=4000)
    promo_code: str | None = Field(None, max_length=40)
    # upstream_direct ONLY: the buyer's account session (a ChatGPT session text is about 37 KB).
    # A live credential: sealed at once with the procurement public key, never stored in plaintext,
    # never logged, never echoed back. 64 KiB of text at most (the check below is by bytes).
    session: str | None = Field(None, max_length=70000, repr=False)
    # the buyer agrees that support may see the session if the top-up fails (review-v12 §26)
    share_session: bool = False
    # half-price plans (plus_half, Grok *_half): the passed eligibility check of this buyer
    half_check_id: uuid.UUID | None = None
    # a ``manual`` check is decided by staff AFTER payment: the buyer confirms that first
    half_check_confirm: bool = False
    # pre-order products (U10): the buyer confirmed the delivery window before paying
    preorder_ack: bool = False

    @field_validator("src")
    @classmethod
    def _src(cls, v: str | None) -> str | None:
        """Traffic-attribution tag: ``[a-z0-9_-]{0,32}``. Anything else is dropped, never
        stored, so a malformed link can't break checkout."""
        v = (v or "").strip().lower()
        return v if _SOURCE.match(v) else None


class DirectPrecheckIn(BaseModel):
    """The account check before an order exists; ``session`` as in :class:`BuyNowIn`."""

    product_id: uuid.UUID
    variant_id: uuid.UUID | None = None
    session: str = Field(min_length=1, max_length=70000, repr=False)


class DirectSessionIn(BaseModel):
    session: str = Field(min_length=1, max_length=70000, repr=False)
    share_session: bool = False


class PayIn(BaseModel):
    challenge_id: str | None = Field(None, max_length=64)
    pow: PowIn | None = None
    turnstile_token: str | None = Field(None, max_length=2048)
    idempotency_key: str | None = Field(None, max_length=64)
    channel: PayChannel


class PriceIn(BaseModel):
    amount: str = Field(max_length=20)
    reason: str = Field(min_length=1, max_length=500)
    remove_markup: bool = False
    # issue #131: staff saw the "buyer has an open payment" warning and reprice anyway
    confirm_open_payment: bool = False
    # ADR-092: ``amount`` is all the buyer pays, whichever method is used (no channel fee on top)
    final: bool = False
    # ADR-092: only these payment methods; [] = no limit any more, null = leave as it is
    pay_channels: list[PayChannel] | None = Field(None, max_length=32)


class PromoCodeIn(BaseModel):
    code: str = Field(min_length=1, max_length=40)
    turnstile_token: str | None = Field(None, max_length=2048)


class AfterSalesPeriodIn(BaseModel):
    """Hours (0 = no after-sales service) or months, counted from the delivery."""

    hours: int | None = Field(None, ge=0, le=8760)
    months: int | None = Field(None, ge=1, le=12)

    @model_validator(mode="after")
    def _one(self) -> AfterSalesPeriodIn:
        if (self.hours is None) == (self.months is None):
            raise ValueError("set either hours or months")
        return self


class DeliveryIn(BaseModel):
    text: str = Field("", max_length=5000)
    attachment_ids: list[uuid.UUID] = Field(default_factory=list, max_length=10)


class DeliverIn(DeliveryIn):
    attachment_id: uuid.UUID | None = None  # clients before ADR-093 send one file
    after_sales: AfterSalesPeriodIn | None = None  # null = as sold

    def files(self) -> list[uuid.UUID]:
        one = [self.attachment_id] if self.attachment_id else []
        return [*one, *self.attachment_ids]


class CancelIn(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


class SupportSessionRevealIn(BaseModel):
    """Why support needs the buyer's shared session (recorded in the audit log)."""

    reason: str = Field(max_length=200)

    check_reason = field_validator("reason")(lambda v: at_least(v, 8))


class ReleaseHoldIn(BaseModel):
    """#72 B2: staff exit from ``manual_review``."""

    outcome: Literal["accept", "close", "deliver"]
    reason: str = Field(min_length=1, max_length=200)
    # deliver (issue #131): the code staff got by hand for a failed SMS session (sealed, never
    # stored or logged in clear)
    text: str | None = Field(None, max_length=256)
    # accept (issue #131): restore the price the buyer paid before the last staff change
    accept_paid_amount: bool = False


class BuyerCancelIn(BaseModel):
    reason: str | None = Field(None, max_length=200)


class InputIn(BaseModel):
    buyer_input: str | None = Field(max_length=4000)


class CartItemIn(BaseModel):
    product_id: uuid.UUID
    variant_id: uuid.UUID | None = None
    qty: int = Field(1, ge=1, le=10)
    buyer_input: str | None = Field(None, max_length=4000)


class CartQuoteIn(BaseModel):
    channel: PayChannel | None = None
    items: list[CartItemIn] = Field(min_length=1, max_length=20)
    promo_code: str | None = Field(None, max_length=40)


class CheckoutIn(BaseModel):
    channel: PayChannel | None = None
    items: list[CartItemIn] = Field(min_length=1, max_length=20)
    source: str | None = Field(None, max_length=200)
    promo_code: str | None = Field(None, max_length=40)
    # the cart holds pre-order lines (U10): the buyer confirmed their delivery windows
    preorder_ack: bool = False

    @field_validator("source")
    @classmethod
    def _source(cls, v: str | None) -> str | None:
        v = (v or "").strip().lower()
        return v if _SOURCE.match(v) else None


class HalfCheckIn(BaseModel):
    product_id: uuid.UUID
    variant_id: uuid.UUID | None = None
    # the buyer's account session, used ONLY for the eligibility read (sealed at once, never
    # stored in plaintext, never logged, never echoed); not needed for the ``manual`` method
    session: str | None = Field(None, max_length=70000, repr=False)
    # an instant (guest) buyer solves a ``halfcheck`` proof of work per check (issue #131 §3)
    pow: PowIn | None = None
