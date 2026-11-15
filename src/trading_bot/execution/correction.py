"""Re-protecting an entry whose commission left less base than its protective legs rest for.

**M5o P171 (H4 step 3(d), R-OI-1 (6)).** The owner's ruling, verbatim: *"Held below protective:
cancel the OCO and place a new one sized to held with the next generation's client ids, up to 3
attempts in the same bar; if none succeeds, complete the exit by a MARKET sell of held. Held above
protective: the difference is persisted residue, and nothing is placed for it."*

This module is the PURE half: when a position needs it, the generation it moves to, and the request
to send. The venue half, which cancels, places, retries and falls back, is
``OrderExecutor._correct_protections``. Nothing here performs I/O or reads a clock.

**THE GENERATION IS PARSED FROM THE POSITION'S OWN LIST ID**, by the owner's Q9 at M5l P78
(``Position`` carries no generation): :func:`list_generation` reads it, so a position whose list was
re-placed at generation 1 is reconciled, confirmed and persisted under generation 1 by the one
function that every site calls. A figure derived in four places is derived four ways.

**THE WIRE OF THE OCO RE-PLACE IS UNMEASURED.** Nothing has ever sent one (``docs/RUN_LEDGER.md``
section 132, reading 6). The request type and mapper are written against the documented endpoint
and a venue that refuses it takes the fallback.

**A STOP-ONLY POSITION HAS NO OCO TO RE-PLACE.** With no take-profit the entry placed an OTO whose
one protective leg is a stop; the ruling names an OCO and a lone stop has no list the close path
could cancel (it cancels by the venue's list id). :func:`plan_correction` therefore answers a plan
with no request for it, and the executor goes straight to the ruling's fallback, the ``MARKET`` sell
of held. That departs from section 132's reading (a single ``STOP_LOSS`` through ``create_order``)
and is reported to the owner as a question, not decided here.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from trading_bot.core.enums import EntrySettlementState
from trading_bot.core.models import OcoOrderListRequest, Position
from trading_bot.exchange.ids import list_client_order_id, parse_list_client_order_id

__all__ = [
    "CORRECTION_ATTEMPT_LIMIT",
    "CorrectionPlan",
    "list_generation",
    "needs_correction",
    "plan_correction",
]

#: R-OI-1 (6): *"up to 3 attempts in the same bar"*. A count of placements, not of bars.
CORRECTION_ATTEMPT_LIMIT: Final = 3


def list_generation(position: Position) -> int:
    """The generation the position's protective list was placed under; ``0`` when it has none.

    Parsed from :attr:`~trading_bot.core.models.Position.order_list_id`, which is OUR list client
    id (``tb1-SYMBOL-MS-GEN-L``) and is rewritten when a list is re-placed. A position with no list
    id (an unprotected one) or one this scheme did not write answers ``0``, the generation every
    entry's own list carries, so a caller that asks of a position with no protection reads the same
    figure it read before generations moved.
    """
    list_id = position.order_list_id
    if list_id is None:
        return 0
    parts = parse_list_client_order_id(list_id)
    return 0 if parts is None else parts.generation


def needs_correction(position: Position) -> bool:
    """Whether the position's protective legs rest for more than the account holds.

    True only when every one of these holds, each of which keeps the correction from acting on a
    state it cannot read: held is KNOWN (``entry_held`` derived, which a position pending
    settlement has not been); the legs were requested for a netted quantity that is MORE than held;
    nothing has been sold (a part sold makes the legs' share a different question, H5's); the
    position is not held for an operator and owes no booking; and it has a stop and a venue list id
    to cancel by. A position the legs cover (held at or above the protective quantity) is not
    corrected: *"the difference is persisted residue, and nothing is placed for it"*.
    """
    protective = position.protective_quantity
    held = position.entry_held
    if protective is None or held is None or held >= protective:
        return False
    if position.entry_settlement is not EntrySettlementState.SETTLED:
        return False
    if position.exited_quantity > 0 or position.settlement_hold:
        return False
    if position.pending_booking is not None:
        return False
    return position.stop_loss is not None and position.venue_order_list_id is not None


@dataclass(frozen=True, slots=True)
class CorrectionPlan:
    """What a correction would send, derived from the position alone."""

    #: The generation the new legs are named under: the position's own plus one.
    generation: int
    #: What the new legs rest for, and what the fallback sale sells: the held quantity.
    held: Decimal
    #: The OCO to place, or ``None`` for a stop-only position (see the module docstring).
    oco: OcoOrderListRequest | None

    @property
    def new_list_id(self) -> str | None:
        """The new list's client id; ``None`` when there is no OCO to place."""
        if self.oco is None:
            return None
        return list_client_order_id(
            self.oco.symbol, self.oco.entry_bar_time, generation=self.generation
        )


def plan_correction(position: Position) -> CorrectionPlan:
    """The request that re-protects ``position`` for what it holds, at the NEXT generation.

    :raises ValueError: the position does not need correcting (a caller asked without checking
        :func:`needs_correction`).
    """
    held = position.entry_held
    stop = position.stop_loss
    if not needs_correction(position) or held is None or stop is None:
        raise ValueError(f"{position.symbol} does not need its protection corrected")
    generation = list_generation(position) + 1
    take_profit = position.take_profit
    oco = (
        None
        if take_profit is None
        else OcoOrderListRequest(
            symbol=position.symbol,
            quantity=held,
            stop_price=stop,
            take_profit=take_profit,
            entry_bar_time=position.entry_bar_time,
            generation=generation,
        )
    )
    return CorrectionPlan(generation=generation, held=held, oco=oco)
