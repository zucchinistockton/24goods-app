"""Staff messages about suppliers (ADR-097, owner 2027-01-02): every order that went to a backup, a
supplier that was moved behind the others or works again, each with the reason and what to do.

Procurement has no Telegram token: it leaves audit rows, and the API's minute job turns each row
into one message. A reason is put into words here; the supplier's own code stays in brackets, so
that a message is enough to look into a problem."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import notify_tg
from app.core.notify_tg import Line, T
from app.core.resources import Resources
from app.models import AuditLog, Order, SupplierAccount

WINDOW = timedelta(hours=6)
MAX_ROWS = 20
SMS_EVERY_S = 6 * 3600  # one message per SMS supplier and reason in this time
SWITCHED = (
    "procurement.precharge_failover", "sms.backup_used", "procurement.issuer_switched",
    "procurement.card_range_switched",
)  # fmt: skip
MOVED = ("procurement.direct_cooldown", "procurement.supplier_recovered")
NAMES = {
    "zovocard": "ZovoCard", "avanfinity": "Avanfinity", "zzshu": "ZZSHU", "vmcardio": "vmcardio",
    "smspool": "SMSPool", "herosms": "HeroSMS",
}  # fmt: skip
PRODUCTS = {"gpt": "ChatGPT", "gemini": "Google AI", "claude": "Claude", "grok": "Grok"}
PLANS = {
    "go": "ChatGPT Go", "plus": "ChatGPT Plus", "plus_half": "ChatGPT Plus 50 %",
    "pro_5x": "ChatGPT Pro 100", "pro_20x": "ChatGPT Pro 200", "pro_50x": "ChatGPT Pro 500",
    "credit250": "Codex 250", "credit500": "Codex 500", "ai_plus_monthly": "Google AI Plus",
    "ai_pro_monthly": "Google AI Pro", "ai_ultra_20tb_monthly": "Google AI Ultra 20 TB",
    "ai_ultra_monthly": "Google AI Ultra",
}  # fmt: skip
# first match wins; the texts are ``why.<word>`` and, where there is one, ``todo.<word>``
REASONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("checkout", ("checkout_blocked", "checkout_unusual")),
    ("paused", ("paused_after_failures", "offer_unusable")),
    ("balance", ("funds_insufficient", "balance", "insufficient", "no_money", "low_fund")),
    ("amount", ("amount_changed", "price_changed", "quote_changed", "quote_expired")),
    ("price", ("over_bound",)),
    ("sign_in", ("session", "sign_in", "token", "login", "credential")),
    ("range", ("no_other_range",)),
    ("card", ("no_funding_card", "funding_cap", "topup", "no_card", "card_pool")),
    ("stock", ("no_numbers", "plan_unavailable", "not_offered", "not_purchasable", "out_of_stock",
               "quote_unavailable")),
    ("silent", ("timeout", "network", "unavailable", "unreachable", "http_5", "bad_response",
                "precheck_failed", "retry", "too_large")),
)  # fmt: skip


def name(code: Any) -> str:
    return NAMES.get(str(code), str(code or "-"))


def explain(code: Any, supplier: Any, *, named: bool = False, word: str = "") -> list[Line]:
    """The supplier's code as a reason and, where staff can do something, what. ``named``: say
    which supplier it was first (the message does not do so itself). ``word``: a known reason."""
    text = str(code or "unknown")
    low = text.lower()
    word = word or next((w for w, parts in REASONS if any(p in low for p in parts)), "other")
    out: list[Line] = [T("proc.last_supplier", supplier=name(supplier))] if named else []
    out.append(T("proc.switch_why", reason=T(f"why.{word}"), code=text[:64]))
    if f"todo.{word}" in notify_tg.TEXTS["en"]:
        out.append(T("proc.switch_todo", todo=T(f"todo.{word}", supplier=name(supplier))))
    return out


async def alert_switches(res: Resources, db: AsyncSession, tid: uuid.UUID, now: datetime) -> int:
    """One message per audit row of :data:`SWITCHED` and :data:`MOVED`."""
    rows = (
        await db.execute(
            select(AuditLog.id, AuditLog.action, AuditLog.target, AuditLog.detail)
            .where(
                AuditLog.tenant_id == tid,
                AuditLog.action.in_((*SWITCHED, *MOVED)),
                AuditLog.created_at > now - WINDOW,
            )
            .order_by(AuditLog.id.desc())
            .limit(MAX_ROWS)
        )
    ).all()
    if not rows:
        await db.rollback()
        return 0
    ids = [_uuid((r.detail or {}).get("order_id")) for r in rows]
    orders = {
        str(o.id): o
        for o in await db.execute(
            select(Order.id, Order.order_no, Order.title).where(
                Order.tenant_id == tid,
                Order.id.in_([i for i in ids if i]),
            )
        )
    }
    codes = {
        str(s.id): s.code
        for s in await db.execute(
            select(SupplierAccount.id, SupplierAccount.code).where(SupplierAccount.tenant_id == tid)
        )
    }
    await db.rollback()
    for aid, action, target, detail in reversed(rows):
        d = detail or {}
        lines: list[Line] = []
        if (o := orders.get(str(d.get("order_id")))) is not None:
            lines = [T("order.no", no=o.order_no), str(o.title)]
        frm, to, code = name(d.get("from")), name(d.get("to")), d.get("problem") or d.get("code")
        once, label = (f"supplier_row:{aid}", 7 * 86400), "label.supplier_switch"
        if not d.get("from_ref") and d.get("vendor"):  # refused before an order: its figures
            code = f"{code}, {d['vendor']}"
        if action == "procurement.precharge_failover":
            word = "two_cards" if d.get("two_cards") is True else ""
            lines.append(T("proc.switched", frm=frm, to=to))
            lines += explain(code, d.get("from"), word=word)
        elif action == "procurement.issuer_switched":
            lines.append(T("proc.issuer_backup", frm=frm, to=to))
        elif action == "procurement.card_range_switched":
            bin6, last4 = str(d.get("range") or "-"), str(d.get("last4") or "-")
            what = PRODUCTS.get(str(d.get("product")), str(d.get("product") or ""))
            lines += [
                T("proc.range_refused", bin=bin6, last4=last4, product=what, code=str(code)[:64]),
                T("proc.range_next", supplier=name(d.get("supplier"))),
            ]
            label = "label.card_range"
        elif action == "sms.backup_used":
            lines += [
                T("proc.sms_backup", frm=frm, to=to, country=str(d.get("country"))),
                *explain(code, d.get("from")),
            ]
            once = (f"sms_backup:{d.get('from')}:{code}", SMS_EVERY_S)
        else:
            who = name(codes.get(str(target).partition(":")[2]))
            what = PRODUCTS.get(str(d.get("product")), str(d.get("product") or ""))
            if action == "procurement.direct_cooldown":
                hours = round(int(d.get("cooldown_s") or 0) / 3600) or 1
                n = str(d.get("failures"))
                lines = [T("proc.cooldown", supplier=who, n=n, product=what, hours=str(hours))]
                label = "label.supplier"
            else:
                lines = [T("proc.recovered", supplier=who, product=what)]
                label = "label.supplier_recovered"
        notify_tg.notify_bg(
            res,
            tid,
            "supplier",
            lines,
            link=notify_tg.admin_link(res, "procurement"),
            once=once,
            label=T(label),
        )
    return len(rows)


def _uuid(v: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(v))
    except ValueError:
        return None
