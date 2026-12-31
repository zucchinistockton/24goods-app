"""A buyer's own changes to a delivered account (ADR-089): new password, 2FA key, a remark.

The API seals what the buyer typed with the vault's public key and cannot read it back; only the
delivery process opens it, for the signed-in owner of the order. The delivered card stays as it is.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit
from app.core.cardvault import edit_context
from app.core.errors import InvalidState, NotFound
from app.core.resources import Resources
from app.models import CardStock, DeliveryEdit, Order, User
from app.modules.common.views import REVEALABLE

MAX_PARTS = 20
_LINE = re.compile(r"[^\x00-\x1f\x7f]*")
_TEXT = re.compile(r"[^\x00-\x08\x0b-\x1f\x7f]*")

Line = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]


class EditIn(BaseModel):
    """``fields``: position in the delivered card -> the new value (changed positions only)."""

    model_config = ConfigDict(extra="forbid")

    fields: dict[Annotated[int, Field(ge=0, lt=MAX_PARTS)], Line] = Field(
        default_factory=dict, max_length=MAX_PARTS
    )
    totp: Line = ""  # a 2FA key the delivered card did not have
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] = ""

    @field_validator("fields")
    @classmethod
    def _fields(cls, v: dict[int, str]) -> dict[int, str]:
        if any(not x or not _LINE.fullmatch(x) for x in v.values()):
            raise ValueError("one line of text per field")
        return v

    @field_validator("totp")
    @classmethod
    def _totp(cls, v: str) -> str:
        if not _LINE.fullmatch(v):
            raise ValueError("one line of text")
        return v

    @field_validator("note")
    @classmethod
    def _note(cls, v: str) -> str:
        if not _TEXT.fullmatch(v):
            raise ValueError("text only")
        return v

    def empty(self) -> bool:
        return not (self.fields or self.totp or self.note)


async def save(
    db: AsyncSession,
    res: Resources,
    order: Order,
    user: User,
    card_id: uuid.UUID,
    body: EditIn,
    ip: str | None,
) -> dict:
    """Replace the buyer's changes of one delivered card; an empty body removes them."""
    if order.delivery_mode != "auto_card" or order.status not in REVEALABLE:
        raise InvalidState("This order has no account to change")
    mine = await db.scalar(
        select(CardStock.id).where(
            CardStock.id == card_id,
            CardStock.tenant_id == order.tenant_id,
            CardStock.order_id == order.id,
            CardStock.status != "void",
        )
    )
    if mine is None:
        raise NotFound("Account not found")
    now = datetime.now(timezone.utc)
    if body.empty():
        await db.execute(
            delete(DeliveryEdit).where(
                DeliveryEdit.tenant_id == order.tenant_id,
                DeliveryEdit.card_stock_id == card_id,
                DeliveryEdit.order_id == order.id,
            )
        )
    else:
        text = json.dumps(
            {"fields": {str(k): v for k, v in body.fields.items()}}
            | {"totp": body.totp, "note": body.note, "at": now.isoformat()},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        blob = res.sealer.seal(text, edit_context(order.tenant_id, order.id, card_id))
        await db.execute(
            insert(DeliveryEdit)
            .values(
                card_stock_id=card_id,
                tenant_id=order.tenant_id,
                order_id=order.id,
                blob=blob,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_update(
                index_elements=[DeliveryEdit.card_stock_id],
                set_={"blob": blob, "updated_at": now},
            )
        )
    await audit(
        db,
        tenant_id=order.tenant_id,
        action="order.account_edit_removed" if body.empty() else "order.account_edit_saved",
        actor_id=user.id,
        actor_role=user.role,
        target=f"order:{order.id}",
        # which parts, never what
        detail={
            "card": str(card_id),
            "fields": sorted(body.fields),
            "totp": bool(body.totp),
            "note": bool(body.note),
        },
        ip=ip,
    )
    await db.commit()
    return {"updated_at": None if body.empty() else now.isoformat()}
