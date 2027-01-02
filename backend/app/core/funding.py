"""``tenants.funding_settings``: automatic top-ups of direct orders' funding cards (ADR-048).

Shared by the console (validated write behind a fresh 2FA code) and the procurement engine
(read). Unknown keys are dropped; a stored value that no longer validates falls back to its
default, so a bad row can never switch spending on: ``auto_recharge`` is the master switch and
stays OFF by default. ADR-049 (owner 2026-11-21): ``auto_open_cards`` (open a new card when no
card has a use left) and ``sweep_leftover`` (move a used-up card's money back to the wallet) are
ON by default but only act while ``auto_recharge`` is on; ``wallet_alert_usd`` is the vendor
wallet level below which staff get a Telegram alert. 2026-11-25: ``upgrade_pay_difference`` and
``cancel_renewal_before_upgrade`` (both OFF by default) steer plan upgrades.
ADR-055 (owner 2026-11-25): ``zzshu_card_issuers`` (ordered supplier codes that may open the
dedicated card of a zzshu order; ZovoCard first, vmcardio only when ZovoCard opened nothing),
``vmcardio_bin_priority`` and ``vmcardio_reserve_slots`` (skip a vmcardio product whose open slots
are at or below this). ADR-096 (owner 2027-01-02): ``zzshu_first`` puts card.zzshu.pro ahead of
the other ChatGPT sources while it runs a promotion (``off`` | ``on``, until the end of
``zzshu_first_until`` in UTC when that is set | ``auto`` = while its last finished order cost no
points). Owner 2026-12-16 (#172):
``bin_priority_by_product`` (a product's own BIN order, ahead of everything else for it) and
``card_reuse_after_days`` (a capped card nothing charged for this long is reset; 0 = never).
ADR-098 (owner 2027-01-02): ``bin_blocked`` (ranges that are never used, whatever the lists say)
and ``bins_by_results`` (the order of the ranges follows what worked).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

# the card ranges for every product, best first: those the supplier's API offers (owner 2026-11-19
# and 2027-01-02; 486555, 446602 and 428852 left the list because it does not)
DEFAULT_BINS = ("532604", "537882", "537872", "441370", "474613", "555659", "446619")
MAX_BINS = 20
# ADR-098 (owner 2027-01-02): ranges that are never used again, for no product and at no issuer.
# ChatGPT's checkout blocked 5 of 5 orders paid with them
BLOCKED_BINS = ("558325", "545020")
# ADR-055
DEFAULT_ISSUERS = ("zovocard", "vmcardio")
MAX_ISSUERS = 4
_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
DEFAULT_VM_BINS = ("537872", "537882", "532604", "555659")
VM_RESERVE = (1, 0, 100)  # default, minimum, maximum
ZZSHU_FIRST = ("off", "on", "auto")  # ADR-096
# owner 2026-12-16 (#172): a card at its per-card use cap (the vendor's light_max_uses, kept low
# against Stripe disputes) is reset once nothing has charged it for this many days (0 = never)
REUSE_DAYS = (40, 0, 365)
_BIN_RE = re.compile(r"^\d{6,9}$")
# owner 2026-12-16 (#172): a BIN priority PER PRODUCT, ranked before everything else for that
# product (Google Pay takes HK ranges, so Gemini prefers them). Since ADR-099 the published rates
# below come first and this order decides between ranges without one. A product without a list uses
# the global ``bin_priority`` alone. The keys mirror the direct engine's products (the core cannot
# import the supplier package; a test pins the two together).
PRODUCT_BIN_KEYS = ("gpt", "claude", "grok", "gemini")
DEFAULT_PRODUCT_BINS: dict[str, tuple[str, ...]] = {
    "gemini": (
        "537165", "537882", "555659", "474613", "223467", "446619", "534934", "544937", "533347",
    )
}  # fmt: skip
# ADR-099 (owner 2027-01-02): what the suppliers publish per range and merchant, in percent.
# ZovoCard names bands for 90 days (90 and more = 95, 80 to 90 = 85), Avanfinity numbers; the lower
# one is used. Ranges that are not on offer today count from the day they are
DEFAULT_RATES: dict[str, dict[str, int]] = {
    "gpt": {"532604": 95, "537872": 95, "537882": 95, "428852": 95, "441370": 85, "474613": 85},
    "gemini": {
        "537165": 95, "532113": 95, "544923": 95, "532406": 95,
        "537882": 88, "555659": 85, "474613": 85, "537872": 85,
    },
}  # fmt: skip
# (default, minimum, maximum) in USD
LIMITS: dict[str, tuple[Decimal, Decimal, Decimal]] = {
    "daily_cap_usd": (Decimal(300), Decimal(0), Decimal(10000)),
    "per_topup_max_usd": (Decimal(200), Decimal(0), Decimal(5000)),
    "wallet_alert_usd": (Decimal(60), Decimal(0), Decimal(100000)),
    # ADR-054: a zzshu order's dedicated card is loaded with the plan cost x (1 + this / 100)
    "zzshu_card_margin_pct": (Decimal(20), Decimal(0), Decimal(100)),
    # ADR-097 (owner 2027-01-02): a supplier may ask this much more than the source's cost before
    # the order goes to the next one. The larger of the two counts
    "price_tolerance_pct": (Decimal(5), Decimal(0), Decimal(50)),
    "price_tolerance_usd": (Decimal(1), Decimal(0), Decimal(50)),
}
# switch -> default (ADR-049: the two card switches act only under ``auto_recharge``)
BOOLS: dict[str, bool] = {
    "auto_recharge": False,
    "auto_open_cards": True,
    "sweep_leftover": True,
    # owner 2026-11-25: an upgrade of a running plan is sold at the FULL list price by default
    # (the vendor still only charges us the difference); on = the buyer pays the difference +
    # markup with the credit shown (ADR-052)
    "upgrade_pay_difference": False,
    # owner 2026-11-25: call the vendor's cancel-renewal (session only) before each upgrade order;
    # off by default, results are logged either way and never block the order
    "cancel_renewal_before_upgrade": False,
    # ADR-098: a range that fails waits, ranges that work take turns; off = always the lists' order
    "bins_by_results": True,
}


# owner 2026-11-25: staff get a Telegram alert when card.zzshu.pro points drop to this (0 = off)
POINTS_ALERT = (3, 0, 1000)


def price_tolerance(st: Mapping[str, Any], cost: Decimal | None) -> Decimal:
    """The price limit of a source as a share of its cost: ``price_tolerance_pct``, or the fixed
    ``price_tolerance_usd`` where that is more (small plans)."""
    share = Decimal(str(st["price_tolerance_pct"])) / 100
    if cost is None or cost <= 0:
        return share
    return max(share, Decimal(str(st["price_tolerance_usd"])) / cost)


def defaults() -> dict[str, Any]:
    return {
        **BOOLS,
        "zzshu_points_alert": POINTS_ALERT[0],
        **{key: str(lim[0]) for key, lim in LIMITS.items()},
        "bin_priority": list(DEFAULT_BINS),
        "bin_blocked": list(BLOCKED_BINS),
        "zzshu_card_issuers": list(DEFAULT_ISSUERS),
        "vmcardio_bin_priority": list(DEFAULT_VM_BINS),
        "vmcardio_reserve_slots": VM_RESERVE[0],
        "zzshu_first": ZZSHU_FIRST[0],
        "zzshu_first_until": "",
        "bin_priority_by_product": {k: list(v) for k, v in DEFAULT_PRODUCT_BINS.items()},
        "bin_rates": {k: dict(v) for k, v in DEFAULT_RATES.items()},
        "card_reuse_after_days": REUSE_DAYS[0],
    }


def _money(v: Any, key: str) -> Decimal:
    if isinstance(v, bool) or v is None:
        raise ValueError(key)
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(key) from exc
    _dflt, lo, hi = LIMITS[key]
    if not d.is_finite() or d < lo or d > hi:
        raise ValueError(key)
    return d.quantize(Decimal("0.01"))


def _points_alert(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int | str | Decimal):
        raise ValueError("zzshu_points_alert")
    try:
        d = Decimal(str(v))
    except InvalidOperation as exc:
        raise ValueError("zzshu_points_alert") from exc
    if (
        not d.is_finite()
        or d != d.to_integral_value()
        or not POINTS_ALERT[1] <= d <= POINTS_ALERT[2]
    ):
        raise ValueError("zzshu_points_alert")
    return int(d)


def _issuers(v: Any) -> list[str]:
    """Ordered, distinct supplier codes (at least one). Whether each one is a configured supplier
    is checked by the console against the tenant's supplier rows."""
    if not isinstance(v, list) or not 1 <= len(v) <= MAX_ISSUERS:
        raise ValueError("zzshu_card_issuers")
    out: list[str] = []
    for c in v:
        s = c.strip() if isinstance(c, str) else ""
        if not _CODE_RE.fullmatch(s) or s.endswith("_sandbox"):
            raise ValueError("zzshu_card_issuers")
        if s not in out:
            out.append(s)
    return out


def _reserve_slots(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int | str):
        raise ValueError("vmcardio_reserve_slots")
    try:
        n = int(str(v))
    except ValueError:
        raise ValueError("vmcardio_reserve_slots") from None
    if not VM_RESERVE[1] <= n <= VM_RESERVE[2]:
        raise ValueError("vmcardio_reserve_slots")
    return n


def _first_mode(v: Any) -> str:
    if v not in ZZSHU_FIRST:
        raise ValueError("zzshu_first")
    return str(v)


def _first_until(v: Any) -> str:
    """The last day (UTC) of a promotion, ``YYYY-MM-DD``; empty = until it is switched off."""
    if v in (None, ""):
        return ""
    try:
        return date.fromisoformat(str(v)).isoformat()
    except ValueError:
        raise ValueError("zzshu_first_until") from None


def _bins(v: Any, key: str = "bin_priority") -> list[str]:
    if not isinstance(v, list) or len(v) > MAX_BINS:
        raise ValueError(key)
    out: list[str] = []
    for b in v:
        s = str(b).strip()
        if not _BIN_RE.fullmatch(s):
            raise ValueError(key)
        if s not in out:
            out.append(s)
    return out


def _reuse_days(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int | str):
        raise ValueError("card_reuse_after_days")
    try:
        n = int(str(v))
    except ValueError:
        raise ValueError("card_reuse_after_days") from None
    if not (n == 0 or 30 <= n <= REUSE_DAYS[2]):  # under 30 days defeats the point of the cap
        raise ValueError("card_reuse_after_days")
    return n


def _product_bins(v: Any) -> dict[str, list[str]]:
    """``{product: [bin, ...]}``; an empty list removes the product's own order."""
    if not isinstance(v, Mapping) or len(v) > len(PRODUCT_BIN_KEYS):
        raise ValueError("bin_priority_by_product")
    out: dict[str, list[str]] = {}
    for key, bins in v.items():
        if key not in PRODUCT_BIN_KEYS:
            raise ValueError("bin_priority_by_product")
        clean = _bins(bins, "bin_priority_by_product")
        if clean:
            out[str(key)] = clean
    return out


def _rates(v: Any) -> dict[str, dict[str, int]]:
    """``{product: {range of six digits: percent}}``; an empty table removes the product's rates."""
    if not isinstance(v, Mapping) or len(v) > len(PRODUCT_BIN_KEYS):
        raise ValueError("bin_rates")
    out: dict[str, dict[str, int]] = {}
    for key, table in v.items():
        if key not in PRODUCT_BIN_KEYS or not isinstance(table, Mapping) or len(table) > MAX_BINS:
            raise ValueError("bin_rates")
        clean: dict[str, int] = {}
        for b, pct in table.items():
            if not re.fullmatch(r"\d{6}", str(b)) or isinstance(pct, bool):
                raise ValueError("bin_rates")
            if not isinstance(pct, int) or not 0 <= pct <= 100:
                raise ValueError("bin_rates")
            clean[str(b)] = pct
        if clean:
            out[str(key)] = clean
    return out


def validate(patch: Mapping[str, Any], current: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """``current`` (normalised) with ``patch`` applied; raises ``ValueError(<field>)``."""
    out = dict(normalize(current))
    for key, v in patch.items():
        if key in BOOLS:
            if not isinstance(v, bool):
                raise ValueError(key)
            out[key] = v
        elif key in LIMITS:
            out[key] = str(_money(v, key))
        elif key == "zzshu_points_alert":
            out[key] = _points_alert(v)
        elif key == "bin_priority":
            out[key] = _bins(v)
        elif key in ("vmcardio_bin_priority", "bin_blocked"):
            out[key] = _bins(v, key)
        elif key == "bin_priority_by_product":
            out[key] = _product_bins(v)
        elif key == "bin_rates":
            out[key] = _rates(v)
        elif key == "card_reuse_after_days":
            out[key] = _reuse_days(v)
        elif key == "zzshu_card_issuers":
            out[key] = _issuers(v)
        elif key == "vmcardio_reserve_slots":
            out[key] = _reserve_slots(v)
        elif key == "zzshu_first":
            out[key] = _first_mode(v)
        elif key == "zzshu_first_until":
            out[key] = _first_until(v)
        else:
            raise ValueError(key)
    return out


def normalize(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """A stored value -> a complete, valid settings dict (each bad field -> its default)."""
    out = defaults()
    if not isinstance(raw, Mapping):
        return out
    for key in BOOLS:
        if isinstance(raw.get(key), bool):
            out[key] = raw[key]
    for key in LIMITS:
        try:
            out[key] = str(_money(raw.get(key), key))
        except ValueError:
            pass
    try:
        if "zzshu_points_alert" in raw:
            out["zzshu_points_alert"] = _points_alert(raw["zzshu_points_alert"])
    except ValueError:
        pass
    try:
        if "bin_priority" in raw:
            out["bin_priority"] = _bins(raw.get("bin_priority"))
    except ValueError:
        pass
    for key, fn in (
        ("zzshu_card_issuers", _issuers),
        ("vmcardio_reserve_slots", _reserve_slots),
        ("zzshu_first", _first_mode),
        ("zzshu_first_until", _first_until),
        ("vmcardio_bin_priority", lambda v: _bins(v, "vmcardio_bin_priority")),
        ("bin_blocked", lambda v: _bins(v, "bin_blocked")),
        ("bin_priority_by_product", _product_bins),
        ("bin_rates", _rates),
        ("card_reuse_after_days", _reuse_days),
    ):
        try:
            if key in raw:
                out[key] = fn(raw[key])
        except ValueError:
            pass
    return out
