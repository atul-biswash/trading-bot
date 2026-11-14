"""What the account HOLDS of an entry, once its commission has been taken in the base asset.

**M5o P171 (H4 step 3(d), R-OI-1 (4)).** The owner's ruling, verbatim: *"Held = executed - the fill's
base-asset fee - quantity sold, from H1's settlement; residue = held - protective quantity when
positive, persisted as entry_dust (schema 11)."* Binance takes a BUY's commission out of the base
asset received when it is charged in that asset, so an entry that executed ``0.0123`` BTC with a
``0.0000123`` BTC fee leaves the account ``0.0122877``, and every order that sells it must ask for
no more.

**PURE.** No I/O, no clock, no exchange filters: the lot ``step`` is an argument. It is one function
because three places need it and must agree (a position opened at dispatch, a position whose entry
settles later, a position restored at boot), and a figure derived three times is derived three ways.

**ONLY A FEE IN THE BASE ASSET SUBTRACTS.** A fee in the quote asset left the quote balance and a
fee in a third asset (BNB) left that asset's, so neither takes base. Counting one would sell less
than is held, silently; that is the denomination rule (``CLAUDE.md``: a money figure crosses a
boundary with its asset), applied to a subtraction.

**``held`` IS STEP-ALIGNED, ROUNDED DOWN**, because a sale cannot be finer than the lot step and the
adapter rounds a sell down anyway: a held of ``0.0122877`` is sold as ``0.01228`` and the
``0.0000077`` stays in the account. Rounding it here makes the quantity every SELL site reads the
quantity the venue will execute, so completeness (``executed == held``) holds for a correct sale.

**``residue`` IS WHAT IS HELD BEYOND WHAT THE PROTECTIVE LEGS COVER**, never negative. A leg that
rests for ``P`` and fills leaves ``held - P`` in the account; that is the residue, sold with the
position at a strategy close and handled by H5's remainder path at a protective fill. When the legs
rest for the whole entry (``protective_quantity`` ``None``) nothing is left uncovered.
"""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Sequence

    from trading_bot.core.models import Fee

__all__ = ["HeldFigures", "derive_held"]

_ZERO = Decimal(0)


class HeldFigures(NamedTuple):
    """What an entry leaves the account, and how much of it the protective legs do not cover."""

    #: ``floor_to_step(executed - base fee)``, never negative: what a sale may ask for.
    held: Decimal
    #: ``max(0, held - protective_quantity)``; zero when the legs rest for the whole entry.
    residue: Decimal
    #: The sum of the fees charged in the BASE asset; the figure subtracted.
    base_fee: Decimal


def derive_held(
    *,
    executed: Decimal,
    fees: Sequence[Fee] | None,
    base_asset: str,
    step: Decimal,
    protective_quantity: Decimal | None,
) -> HeldFigures:
    """The held quantity and residue of an entry that executed ``executed`` base units.

    ``fees`` is ``None`` when the entry's fees were never recorded, which subtracts nothing (the
    position books gross and its line says so); ``step`` of zero or less leaves ``held`` unrounded.

    :raises ValueError: ``executed`` is not positive.
    """
    if executed <= 0:
        raise ValueError(f"an entry executed a positive quantity, got {executed}")
    base_fee = sum(
        (fee.amount for fee in (fees or ()) if fee.asset == base_asset),
        _ZERO,
    )
    after_fee = max(_ZERO, executed - base_fee)
    held = after_fee if step <= 0 else (after_fee / step).to_integral_value(ROUND_DOWN) * step
    covered = held if protective_quantity is None else protective_quantity
    return HeldFigures(held=held, residue=max(_ZERO, held - covered), base_fee=base_fee)
