"""The minimum length of a reason counts a Chinese character as two (owner 2026-12-31)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.textlen import at_least, text_weight
from app.modules.admin.payment_ops import ResolveIn
from app.modules.admin.procurement_jobs import ReasonIn
from app.modules.aftersales.schemas import RefundIn
from app.modules.orders.schemas import SupportSessionRevealIn


@pytest.mark.parametrize(
    ("text", "weight"),
    [
        ("", 0),
        (None, 0),
        ("  abc  ", 3),
        ("已核对", 6),
        ("已核对，ok", 10),  # a full-width comma takes the room of a character too
        ("환불 완료", 9),
        ("𠮷", 2),
        ("é", 1),
    ],
)
def test_weight(text, weight):
    assert text_weight(text) == weight


@pytest.mark.parametrize(
    ("model", "field", "enough", "short"),
    [
        (ReasonIn, "reason", ["作废", "bad"], ["废", "no", "   "]),
        (ResolveIn, "note", ["已核对未付款", "0123456789"], ["已核对了", "012345678"]),
        (SupportSessionRevealIn, "reason", ["排查订单", "12345678"], ["排查单", "1234567"]),
        (RefundIn, "reference", ["微信", "tx1"], ["退", "tx"]),
    ],
)
def test_a_short_chinese_reason_is_enough(model, field, enough, short):
    base = {"outcome": "not_paid"} if model is ResolveIn else {}
    for text in enough:
        assert getattr(model(**base, **{field: text}), field) == text
    for text in short:
        with pytest.raises(ValidationError):
            model(**base, **{field: text})


def test_the_maximum_still_counts_characters():
    assert SupportSessionRevealIn(reason="查" * 200).reason == "查" * 200
    with pytest.raises(ValidationError):
        SupportSessionRevealIn(reason="查" * 201)
    assert at_least("  已核对  ", 6) == "已核对"
