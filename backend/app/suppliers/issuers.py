"""Ordered issuers of the dedicated card of a zzshu order (ADR-054, ADR-055).

``CardIssuers`` stands in for the single ZovoCard supplier a ``ZzshuSupplier`` used to hold: the
same few methods (wallet, open / read / reuse / finish a dedicated card), routed over an ordered
list of issuers. The order comes from the funding setting ``zzshu_card_issuers``
(``FundingPolicy.card_issuers``, supplier codes) and only names issuers configured in this
process.

Fallback rule: the next issuer is tried ONLY after a definite "nothing opened" answer (UNAVAILABLE,
or a refusal that carries a vendor business code, before any card exists). Anything else may mean a
card exists: it is raised as is. Which issuer was asked is persisted on the job (``CardOpenState``)
BEFORE it is called and cleared only by a definite "nothing opened", so a restart or another worker
asks the SAME issuer again and never falls through to the next while a card may be open.

A card id belongs to its issuer: ``vm:<id>`` is vmcardio, a plain number is ZovoCard.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from app.suppliers.base import Balance, CardOpenState, FundingPolicy, Outcome, SupplierError
from app.suppliers.vmcardio.supplier import is_vm_card
from app.suppliers.zovocard.supplier import DedicatedCard, DedicatedRead

log = logging.getLogger("app.suppliers.issuers")


def nothing_opened(exc: SupplierError) -> bool:
    """A definite refusal: no card exists, the next issuer may try."""
    if exc.outcome is Outcome.UNAVAILABLE:
        return True
    code = exc.error_code or ""
    # FATAL counts only with a vendor business code (``vm_<n>`` / a ZovoCard error code), never a
    # generic ``http_4xx`` (the vendor did not say what happened)
    return exc.outcome is Outcome.FATAL and bool(code) and not code.startswith("http_")


class CardIssuers:
    """``issuers``: ``(supplier code, supplier)`` pairs in the adapter's default order."""

    def __init__(self, issuers: Sequence[tuple[str, Any]], *, owns: bool = False) -> None:
        if not issuers:
            raise ValueError("at least one issuer")
        self.issuers = list(issuers)
        self._owns = owns

    async def aclose(self) -> None:
        if self._owns:
            for _code, sup in self.issuers:
                await sup.aclose()

    def _ordered(self, pol: FundingPolicy | None) -> list[tuple[str, Any]]:
        names = pol.card_issuers if pol is not None else ()
        if not names:
            return list(self.issuers)
        by_code = dict(self.issuers)
        return [(c, by_code[c]) for c in names if c in by_code]

    def _of(self, card_id: str) -> Any:
        want = "vmcardio" if is_vm_card(card_id) else "zovocard"
        for _code, sup in self.issuers:
            if getattr(sup, "adapter_name", None) == want:
                return sup
        return None

    # ---- reads
    async def balance(self) -> Balance:
        return await self.issuers[0][1].balance()

    async def _wallet(self, fresh: bool) -> Decimal | None:
        """The most any issuer's wallet holds (None = none readable)."""
        best: Decimal | None = None
        for _code, sup in self.issuers:
            w = await sup._wallet(fresh)
            if w is not None and (best is None or w > best):
                best = w
        return best

    # ---- the dedicated card
    async def open_dedicated_card(
        self,
        need: Decimal,
        pol: FundingPolicy,
        key: str,
        state: CardOpenState | None = None,
    ) -> DedicatedCard:
        order = self._ordered(pol)
        if not order:
            raise SupplierError(
                "no card issuer configured", outcome=Outcome.UNAVAILABLE, error_code="no_issuer"
            )
        state = state or CardOpenState()
        if state.issuer is not None:
            # a card may exist at this issuer: only it is asked, whatever the order says now
            by_code = dict(self.issuers)
            if state.issuer not in by_code:
                raise SupplierError(
                    "the issuer of a possibly opened card is not configured",
                    outcome=Outcome.AMBIGUOUS,
                    error_code="issuer_unavailable",
                )
            order = [(state.issuer, by_code[state.issuer])]
        first_error: SupplierError | None = None
        for code, sup in order:
            await state.save(code)  # persisted BEFORE the call
            try:
                card = await sup.open_dedicated_card(need, pol, key, state)
            except SupplierError as exc:
                if not nothing_opened(exc):
                    raise  # the issuer stays recorded: a card may exist there
                log.info("card issuer %s opened nothing reason=%s", code, exc.reason)
                await state.save(None, state.seq + 1)  # a definite no: the next request id is new
                first_error = first_error or exc
                continue
            return card
        assert first_error is not None
        raise first_error

    async def read_dedicated_card(self, card_id: str) -> DedicatedRead | None:
        sup = self._of(card_id)
        return await sup.read_dedicated_card(card_id) if sup is not None else None

    async def finish_dedicated_card(
        self, card_id: str, *, key: str, hold: bool = True
    ) -> Decimal | None:
        """ADR-079: finish the order's dedicated card at its issuer - refund the leftover and
        FREEZE it, whoever issued it.

        The security review of #197 asked for one exception: a card at an issuer that cannot take
        it back into use (vmcardio has no usage read, so :func:`reuse_dedicated_card` never offers
        its cards) stays frozen for ever, holding the vendor's minimum and one of the account's
        card slots. The owner overruled that on 2026-12-18 - *"you cannot delete the card. If it
        cannot be reused, try to freeze it instead ... keep the physical card"* - so nothing
        deletes a card for being unreusable; staff decide what happens to those."""
        sup = self._of(card_id)
        return (
            await sup.finish_dedicated_card(card_id, key=key, hold=hold)
            if sup is not None
            else None
        )

    async def dedicated_card_state(self, card_id: str) -> tuple[str, Decimal] | None:
        """ADR-079: the card's status and balance at its issuer, never its number."""
        sup = self._of(card_id)
        read = getattr(sup, "dedicated_card_state", None) if sup is not None else None
        return await read(card_id) if read is not None else None

    async def reuse_dedicated_card(
        self, card_id: str, need: Decimal, key: str, pol: FundingPolicy, *, tier: str = "light"
    ) -> DedicatedCard | None:
        """ADR-079: take a kept card of this issuer back into use, topping it up inside ``pol``
        (a reuse spends the same wallet as an open, so it obeys the same caps). ``None`` = this
        card cannot be used now (including an issuer that cannot freeze, so keeps no cards): the
        caller tries the next candidate and finally opens a new card."""
        sup = self._of(card_id)
        take = getattr(sup, "reuse_dedicated_card", None) if sup is not None else None
        return await take(card_id, need, key, pol, tier=tier) if take is not None else None

    def take_abandoned(self) -> tuple[str, ...]:
        """ADR-079: across the issuers, the cards a reuse attempt left live (unfrozen, unused and
        refused the re-freeze). Cleared as they are read, so each is reported once."""
        out: list[str] = []
        for _code, sup in self.issuers:
            drain = getattr(sup, "take_abandoned", None)
            if drain is not None:
                out.extend(drain())
        return tuple(out)
