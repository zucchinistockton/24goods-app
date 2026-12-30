"""GPT half price on the direct engine, as the vendor documents it (§6.18.3, ``plus_half``).

Issue #172: both half-price orders of 2026-12-13/14 were paid, then stopped at
``quote_missing`` and were fulfilled by hand. ``quotes`` never lists ``plus_half`` ("this is
normal", says the vendor): the half price and the verdict live in ``promotions.plus_half``, which
arrives as a map, and only when the preflight names the plan. We neither named it nor read the
map. Pure unit tests (no database, no network); the shapes are the vendor's documented example.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.suppliers.base import OfferSpec
from app.suppliers.zovocard import direct as dr
from app.suppliers.zovocard import funding as fd

NOW = datetime(2026, 12, 16, tzinfo=timezone.utc)

# the vendor's own example answer (§6.18.3), trimmed to what is read
DOC_ANSWER: dict[str, object] = {
    "email": "user@example.com",
    "currentPlan": "free",
    "preflight_token": "t" * 64,
    "payment_country": "PH",
    "payment_currency": "PHP",
    "quotes": {
        "plus": {
            "country": "PH",
            "currency": "PHP",
            "plan": "plus",
            "amountMinor": 98214,
            "minorUnitExponent": 2,
        }
    },
    "quote_error": "",
    "blocking_reason": "",
    "promotions": {
        "plus_half": {
            "kind": "half_price",
            "eligible": True,
            "discount_percent": 50,
            "amount_minor": 49107,
            "list_amount_minor": 98214,
            "currency": "PHP",
            "amount_estimated": True,
        }
    },
}


def answer(**promo: object) -> dr.Preflight:
    data = dict(DOC_ANSWER)
    base = dict(DOC_ANSWER["promotions"]["plus_half"])  # type: ignore[index]
    data["promotions"] = {"plus_half": {**base, **promo}}
    pf = dr.parse_preflight(data, lambda _v: None)
    assert pf is not None
    return pf


def spec(plan: str, product: str = "gpt", country: str = "PH") -> dr.DirectSpec:
    currency = {"PH": "PHP", "US": "USD"}[country]
    params = {"product": product, "plan": plan, "card_id": 7}
    s = dr.direct_spec(
        OfferSpec(
            kind="direct",
            params={**params, "payment_country": country, "payment_currency": currency},
        )
    )
    assert s is not None
    return s


# ------------------------------------------------------------------ the preflight names the plan
@pytest.mark.parametrize(
    ("plan", "named"), [("plus_half", True), ("plus_auto", False), ("plus", False)]
)
def test_the_preflight_names_a_half_price_plan(plan: str, named: bool) -> None:
    """§6.18.3: ``plan`` is optional, but ``plus_half`` eligibility is judged only when it is
    named. Other plans keep the body they always had."""
    body = dr.preflight_body(spec(plan), "session-json")
    assert ("plan" in body) is named
    if named:
        assert body["plan"] == plan
    assert body["product"] == "gpt"


def test_other_products_never_name_a_plan_on_the_preflight() -> None:
    body = dr.preflight_body(spec("ai_pro_monthly", "gemini", "US"), "cookie-json")
    assert "plan" not in body


# ------------------------------------------------------------------ the promotions map
def test_the_documented_promotions_map_is_read() -> None:
    pf = answer()
    assert pf.promotions == ("plus_half",)  # what staff see in the decision
    promo = pf.promos["plus_half"]
    assert promo == dr.Promo(
        eligible=True, amount_minor=49107, list_amount_minor=98214, currency="PHP"
    )


def test_a_list_of_names_is_still_read_as_names() -> None:
    """The earlier (inferred) shape: names only, no verdict."""
    pf = dr.parse_preflight({"promotions": [{"key": "plus_half"}, "x_plan"]}, lambda _v: None)
    assert pf is not None and pf.promotions == ("plus_half", "x_plan") and pf.promos == {}


@pytest.mark.parametrize(
    ("field", "value", "attr"),
    [
        ("eligible", "true", "eligible"),  # a string is not the vendor's boolean
        ("amount_minor", "49107", "amount_minor"),
        ("amount_minor", -1, "amount_minor"),
        ("amount_minor", True, "amount_minor"),
        ("currency", "PHPX", "currency"),
    ],
)
def test_an_unreadable_promotion_field_is_dropped_not_guessed(
    field: str, value: object, attr: str
) -> None:
    assert getattr(answer(**{field: value}).promos["plus_half"], attr) is None


# ------------------------------------------------------------------ the verdict
def test_eligible_true_passes_without_any_quote_for_the_half_plan() -> None:
    pf = answer()
    assert "plus_half" not in pf.quotes  # the vendor never quotes it
    assert dr.half_eligibility(pf, "plus_half", NOW) == (True, "")


def test_eligible_false_is_a_verdict_on_the_account() -> None:
    ok, why = dr.half_eligibility(answer(eligible=False), "plus_half", NOW)
    assert (ok, why) == (False, "half_price_ineligible")
    assert why not in dr.NOT_PRICED  # a definite refusal, never "ask someone else"


def test_eligible_null_is_no_conclusion_not_a_refusal() -> None:
    """Vendor: ``null`` = "upstream gave no conclusion this time" (not "not eligible")."""
    ok, why = dr.half_eligibility(answer(eligible=None), "plus_half", NOW)
    assert (ok, why) == (False, "half_price_unconfirmed")
    assert why in dr.NOT_PRICED


def test_an_account_block_still_wins_over_the_promotion() -> None:
    data = dict(DOC_ANSWER, blocking_reason="half price not available for this account")
    pf = dr.parse_preflight(data, lambda _v: None)
    assert pf is not None
    assert dr.half_eligibility(pf, "plus_half", NOW) == (False, "preflight_blocked")


def test_without_a_promotions_entry_the_old_rule_applies() -> None:
    pf = dr.parse_preflight(dict(DOC_ANSWER, promotions=None), lambda _v: None)
    assert pf is not None
    assert dr.half_eligibility(pf, "plus_half", NOW) == (False, "plan_not_quoted")


# ------------------------------------------------------------------ the price the bound reads
def test_the_half_price_is_the_promotions_amount_with_the_quotes_exponent() -> None:
    assert dr.half_quote(answer(), "plus_half") == (49107, "PHP", 2)


def test_a_yen_half_price_takes_the_yen_exponent() -> None:
    data = dict(DOC_ANSWER)
    data["quotes"] = {"plus": {"currency": "JPY", "amountMinor": 3000, "minorUnitExponent": 0}}
    data["promotions"] = {"plus_half": {"eligible": True, "amount_minor": 1500, "currency": "JPY"}}
    pf = dr.parse_preflight(data, lambda _v: None)
    assert pf is not None and dr.half_quote(pf, "plus_half") == (1500, "JPY", 0)


@pytest.mark.parametrize(
    "promo",
    [
        {"eligible": None},  # no verdict: no price either
        {"eligible": False},
        {"amount_minor": None},
        {"currency": None},
    ],
)
def test_no_half_price_unless_eligible_and_fully_stated(promo: dict[str, object]) -> None:
    assert dr.half_quote(answer(**promo), "plus_half") is None


# ------------------------------------------------------------------ funding
def test_a_half_price_card_is_funded_at_the_full_plus_price() -> None:
    """Vendor: prepare the card at the Plus list price; what is not charged stays on the card.
    The half price is only an estimate until OpenAI's checkout, and a declined charge costs one
    of the card's few attempts. Only the base price doubles: the buffer floor and the service fee
    are added once, as for any plan."""
    assert dr.half_funding_base(Decimal("7.7123"), None) == Decimal("15.4246")
    assert dr.half_funding_base(None, Decimal("10")) == Decimal("20")  # the vendor's USD cost
    assert dr.half_funding_base(None, None) is None
    assert dr.half_funding_base(Decimal(0), None) is None
    plan = {"balanceBufferBps": 500, "minBalanceBufferUsdMinor": 100, "serviceFeeUsdMinor": 30}
    half = fd.card_need(Decimal("7.7123"), plan, usd_price=False)
    full = fd.card_need(dr.half_funding_base(Decimal("7.7123"), None), plan, usd_price=False)
    assert half is not None and full is not None
    assert half < full < 2 * half  # the fee and the floor are not doubled


def test_only_plus_half_is_named_and_unknown_currencies_take_two_decimals() -> None:
    assert dr.PLAN_NAMED_ON_PREFLIGHT == frozenset({"plus_half"})  # plus_auto: not read yet
    assert (dr.minor_exponent("JPY"), dr.minor_exponent("KWD"), dr.minor_exponent("PHP")) == (
        0,
        3,
        2,
    )


def test_without_a_same_currency_quote_the_iso_exponent_is_used() -> None:
    """A preflight whose ``quotes`` is null still yields the half price (review of #177)."""
    data = dict(DOC_ANSWER, quotes=None)
    data["promotions"] = {"plus_half": {"eligible": True, "amount_minor": 1500, "currency": "JPY"}}
    pf = dr.parse_preflight(data, lambda _v: None)
    assert pf is not None and dr.half_quote(pf, "plus_half") == (1500, "JPY", 0)


def test_only_offered_promotions_are_listed_for_staff() -> None:
    assert answer(eligible=False).promotions == ()
    assert answer(eligible=None).promotions == ()
    assert answer().promotions == ("plus_half",)


def test_a_valid_entry_after_many_unreadable_ones_is_still_read() -> None:
    junk = {f"bad key {i}": {} for i in range(12)}
    pf = dr.parse_preflight(
        dict(DOC_ANSWER, promotions={**junk, "plus_half": {"eligible": True}}), lambda _v: None
    )
    assert pf is not None and pf.promos["plus_half"].eligible is True
