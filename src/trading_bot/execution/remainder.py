"""What to do with the unsold remainder of a partly executed exit -- sell it, or call it dust. PURE.

M5o P166 (H5), the owner's R-OH (2) and (3): after a protective leg's or a sale's executed part is
booked, the rest of the position is sold by a bounded number of ``MARKET`` attempts, and a
remainder the venue would refuse to sell closes the position as dust, with no trade invented.
This module is the DECISION between those two, and nothing else: no client, no I/O, no clock, no
portfolio. The caller sells, books and closes.

**WHAT DUST IS, as the bot already models the venue's filters** (``docs/RUN_LEDGER.md`` section
107): a remainder is dust when, after rounding DOWN to the symbol's effective lot step,

* nothing is left, or what is left is below the effective minimum quantity; or
* what is left, priced at the reference price, is below ``min_notional``.

``SymbolInfo.effective_step_size`` and ``effective_min_qty`` take the stricter of ``LOT_SIZE`` and
``MARKET_LOT_SIZE``, the same figures sizing and ``BinanceClient._enforce`` use, so this test is
never weaker than the guard that would refuse the order. A remainder with a part above the step
(``0.01940004`` against a step of ``0.00001``) is SOLD for the rounded quantity, and the tail left
behind is dust on the NEXT decision, after the part is booked.

**THE REFERENCE PRICE IS THE CALLER'S AND IS AN ESTIMATE.** A ``MARKET`` order has no price of its
own, and the venue evaluates its notional against a market average; the candle close is the figure
this tree has everywhere else for that purpose. A remainder just above ``min_notional`` that the
venue then refuses is a failed attempt, bounded like any other (R-OH (4)), and not a silent loss.

**``symbol_info`` IS ``None`` WHEN THE CALLER HOLDS NONE**, and then nothing is decided here: the
answer is SELL for the whole quantity, and the client's own guard decides. That is the reading whose
wrong answer is the cheap one: a refused order is an attempt spent, where a wrongly declared dust
would write off a sellable position.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from typing import TYPE_CHECKING, Final

from trading_bot.utils.helpers import round_step_size

if TYPE_CHECKING:
    from trading_bot.core.models import SymbolInfo

__all__ = ["REMAINDER_ATTEMPT_LIMIT", "RemainderKind", "RemainderPlan", "plan_remainder"]

#: How many sales of a remainder are sent before it is held (R-OH (4)). **A PLACEHOLDER**,
#: ``docs/M5_NUMBERS.md`` section 7: unmeasured against any thin book, chosen to match
#: ``bookability.SETTLEMENT_RETRY_LIMIT`` so an operator reads one number, "five bars", for both.
#: One attempt is made per bar of the symbol, and every attempt counts, a failed one and a
#: partial one alike. The owner's to change.
REMAINDER_ATTEMPT_LIMIT: Final = 5


class RemainderKind(str, Enum):
    """The two things a remainder can be. ``str, Enum`` per the project-wide ``UP042`` rule."""

    #: Sell ``RemainderPlan.quantity`` at market.
    SELL = "sell"
    #: Close the position with the remainder written off. Nothing is sent.
    DUST = "dust"


@dataclass(frozen=True, slots=True)
class RemainderPlan:
    """The decision, carrying its reason -- never a bare enum.

    ``quantity`` is what to SELL for :attr:`RemainderKind.SELL` (already on the lot step) and
    the whole remainder for :attr:`RemainderKind.DUST`.
    """

    kind: RemainderKind
    quantity: Decimal
    reason: str


def plan_remainder(
    quantity: Decimal, *, price: Decimal, symbol_info: SymbolInfo | None
) -> RemainderPlan:
    """Decide whether ``quantity`` is sold or is dust, against the venue's filters.

    :param quantity: the unsold remainder; positive.
    :param price: the reference price, strictly positive, in the quote asset.
    :param symbol_info: the symbol's filters, or ``None`` when the caller holds none.
    :raises ValueError: ``quantity`` or ``price`` is not strictly positive; a zero remainder
        is a closed position and a zero price is no estimate, and neither is a decision.
    """
    if quantity <= 0:
        raise ValueError(f"a remainder must be positive, got {quantity}")
    if price <= 0:
        raise ValueError(f"a reference price must be positive, got {price}")
    if symbol_info is None:
        return RemainderPlan(
            kind=RemainderKind.SELL,
            quantity=quantity,
            reason="no symbol filters are held, so the venue's own guard decides",
        )
    sellable = round_step_size(quantity, symbol_info.effective_step_size)
    if sellable <= 0:
        return RemainderPlan(
            kind=RemainderKind.DUST,
            quantity=quantity,
            reason=(
                f"{quantity} is below the lot step {symbol_info.effective_step_size}, so "
                "nothing of it can be sold"
            ),
        )
    if sellable < symbol_info.effective_min_qty:
        return RemainderPlan(
            kind=RemainderKind.DUST,
            quantity=quantity,
            reason=(
                f"{sellable} (of {quantity}, on the lot step) is below the minimum quantity "
                f"{symbol_info.effective_min_qty}"
            ),
        )
    notional = sellable * price
    if notional < symbol_info.min_notional:
        return RemainderPlan(
            kind=RemainderKind.DUST,
            quantity=quantity,
            reason=(
                f"{sellable} at {price} is {notional}, below the minimum notional "
                f"{symbol_info.min_notional}"
            ),
        )
    return RemainderPlan(
        kind=RemainderKind.SELL,
        quantity=sellable,
        reason=f"{sellable} clears the lot step, the minimum quantity and the minimum notional",
    )
