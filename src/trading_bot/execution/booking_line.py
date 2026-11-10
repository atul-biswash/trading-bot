"""What a booking line says about the settlement it was booked net of.

**ONE FIELD SET FOR THREE EMITTERS.** The reconciliation driver's
``exit_booked`` and both of the executor's ``close_booked`` lines book an exit
through ``Portfolio.close_position`` net of an
:class:`~trading_bot.core.models.ExitSettlement`, and until this module each
wrote its own subset of that settlement: the driver five fields, the sell site
four, and the resolved-close site two. A reader of one line could not tell
which of the others it resembled without knowing which path ran. Ruled by the
project owner: one helper, one field set, every site.

**EVERY FIELD COMES FROM THE SETTLEMENT, SO EVERY FIELD IS PROVABLE AT EVERY
SITE** -- except one. ``order_created_at`` is the venue's timestamp for the
ORDER RECORD, which the settlement does not carry, so the caller supplies it;
when the venue sent none it is OMITTED, never emitted as ``null``. That is the
log schema's rule: a field that would have to lie is absent.

**``order_id`` AND ``quantity`` ARE THE SETTLEMENT'S, AND AT THE TWO SITES
THAT ALREADY LOGGED THEM THEY ARE EQUAL BY CONSTRUCTION.**
:func:`~trading_bot.core.portfolio.settle_exit` is called with the order id and
executed quantity those sites used to log; it keeps only the fills carrying
that order id, returns it as ``order_id``, and refuses unless the fills sum to
exactly that quantity. ``Decimal`` compares numerically, so the equality is of
VALUE; the exponent is the venue's in both sources.

**Whitelist types only**, per the ``extra=`` rule: ``Decimal`` for money and
quantity, ``str`` for ids and ``.isoformat()`` times, ``int`` for the count.
Nothing here performs I/O and nothing here logs; each caller emits its own line
at its own level.

**THE HOLD LINE LIVES HERE TOO** (R2): an exit that filled and cannot be
booked is held at three sites, and :func:`hold_fields` is their one field set,
for the reason ``settlement_fields`` is the booking lines'.

**SO DO THE BOOKED FIGURE'S PROVENANCE AND THE DISAGREEMENT LINE** (3b-2b). A
booked total is the venue's own or the sum of the order's own fills, and
:func:`quote_total_fields` writes it BESIDE the source that says which, for all
three booking lines. When the venue's total exists and the fills sum to
something else, the venue's is booked and each site emits ONE WARNING through
:func:`disagreement_fields`, both amounts paired with their asset.

**AND THE ENTRY'S QUOTE TOTAL** (P-3h, the owner's P92-8): every booking line
also carries ``entry_quote_total`` through :func:`entry_total_fields`, so a
reader can see which term the realised figure was computed from. It is OMITTED
when the position had none -- never ``null`` -- and then the realised figure
was computed from ``entry_fill_price x quantity``, which is what the absence
says. **The FOUR booking lines, not three**: the boot's ``exit_booked``
line (``engine/modes.py``) books through the same ledger method and carries it
too.

**AND THE ENTRY'S COMMISSION** (M5o P168, H3, R-OE): the same lines, and the part,
pending-part and dust lines beside them, carry :func:`entry_fee_fields`, so a reader
can tell a realised figure NET of a quote-asset entry fee from one booked GROSS
(``entry_fee_unrecorded``) and from one whose trade is not net of a third-asset fee
(``net_pnl_unmeasured``). The ledger is net of the fee only where it was recorded.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:  # pragma: no cover - typing only
    from datetime import datetime
    from decimal import Decimal

    from trading_bot.core.models import ExitSettlement, HeldExit, PendingBooking, Position
    from trading_bot.core.portfolio import Portfolio
    from trading_bot.execution.bookability import TotalSource

__all__ = [
    "DISAGREE_MESSAGE",
    "EVENT_QUOTE_TOTALS_DISAGREE",
    "EVENT_SETTLEMENT_HELD",
    "HOLD_MESSAGE",
    "disagreement_fields",
    "entry_fee_fields",
    "entry_total_fields",
    "hold_fields",
    "pending_booking_fields",
    "quote_total_fields",
    "settlement_fields",
]

#: The event of the one CRITICAL an exit hold emits, at whichever site holds
#: it -- the reconciliation driver, the executor's sell, or its resolution. R2.
EVENT_SETTLEMENT_HELD: Final = "exit_settlement_held"
#: Its message. ``%s`` is the symbol, so every site passes the same arguments.
HOLD_MESSAGE: Final = (
    "%s: an exit FILLED and cannot be booked -- NOTHING WAS BOOKED and the position is "
    "HELD until an operator acts"
)

#: The event of the one WARNING a booking site emits when the venue's quote
#: total and the sum of the order's own fills disagree. The venue's is booked.
EVENT_QUOTE_TOTALS_DISAGREE: Final = "exit_quote_totals_disagree"
#: Its message. ``%s`` is the symbol, so every site passes the same arguments.
DISAGREE_MESSAGE: Final = (
    "%s: the venue's quote total and the sum of its fills disagree -- the VENUE'S is booked"
)


def quote_total_fields(total: Decimal, source: TotalSource) -> dict[str, Decimal | str]:
    """The booked total and its provenance, as ``extra=`` may carry them.

    ``quote_total`` is the figure ``close_position`` was handed and
    ``quote_total_source`` says whose it is: ``"venue"`` for the order's own
    ``cummulativeQuoteQty``, ``"fills"`` for the sum of its fills. The two are
    one fact and are written together, by this function only; a booking line
    spreads the result and writes neither key itself.
    """
    return {"quote_total": total, "quote_total_source": source}


def entry_total_fields(entry_quote_total: Decimal | None) -> dict[str, Decimal]:
    """The entry's quote total for a booking line, or nothing. P-3h.

    ``{"entry_quote_total": total}`` when the position carried one, and an
    EMPTY dict when it did not: the field is omitted, never ``null``, per the
    log schema's rule that a field which would have to lie is absent. A caller
    spreads the result and must not write the key itself.
    """
    if entry_quote_total is None:
        return {}
    return {"entry_quote_total": entry_quote_total}


def entry_fee_fields(position: Position, portfolio: Portfolio) -> dict[str, object]:
    """What a booking line says about the ENTRY's commission, from the position. M5o P168, H3.

    **THREE STATES, AND THE LINE MUST NOT BLUR THEM.** Fees never recorded (``entry_fees is
    None``): ``entry_fee_unrecorded=True`` and nothing else, because the realised figure is GROSS
    of an entry fee this position never measured. Fees recorded: ``entry_fees`` (each amount
    beside its asset, one string so both log sinks render it alike; omitted when the tuple is
    empty) and ``entry_fee_quote``, the part the ledger NETTED, which is the quote-asset fee
    alone. A third-asset fee adds ``net_pnl_unmeasured=True`` and ``unmeasured_fee_assets`` (R-OC):
    the realised figure is not net of it, and a reader must not take it for the trade's net P&L.
    A base-asset fee shows in ``entry_fees`` and nowhere else, since H4 nets it into the quantity.

    Absent fields are absent, never null (the log schema's rule). Call it where the position is
    still in hand: ``close_position`` deletes it from the portfolio, but the object a caller
    already holds still carries its fees.
    """
    if position.entry_fees is None:
        return {"entry_fee_unrecorded": True}
    fields: dict[str, object] = {"entry_fee_quote": portfolio.entry_fee_in_quote(position)}
    if position.entry_fees:
        fields["entry_fees"] = ",".join(f"{fee.asset}={fee.amount}" for fee in position.entry_fees)
    unmeasured = portfolio.unmeasured_entry_fee_assets(position)
    if unmeasured:
        fields["net_pnl_unmeasured"] = True
        fields["unmeasured_fee_assets"] = ",".join(unmeasured)
    return fields


def disagreement_fields(
    *, order_id: str, venue_total: Decimal, fills_total: Decimal, quote_asset: str, site: str
) -> dict[str, Decimal | str]:
    """The disagreement line's fields: BOTH amounts, beside the ONE asset naming them.

    ``venue_total`` is what is booked; ``fills_total`` is what the order's own
    fills sum to. ``quote_asset`` is the portfolio's -- the asset both figures
    are denominated in, per the money rule's pairing -- and ``site`` is which of
    the three booking sites saw it. Nothing here logs; the caller emits at
    WARNING.
    """
    return {
        "order_id": order_id,
        "venue_quote_total": venue_total,
        "fills_quote_total": fills_total,
        "quote_asset": quote_asset,
        "site": site,
    }


def settlement_fields(
    settlement: ExitSettlement, *, order_created_at: datetime | None
) -> dict[str, Decimal | str | int]:
    """The settlement's fields for a booking line, as ``extra=`` may carry them.

    Seven when the order record carried a timestamp, six when it did not:
    ``order_created_at`` is OMITTED rather than ``null``. A caller spreads the
    result into its own ``extra=`` and must not emit any of these keys itself --
    a dict display keeps the LAST of two equal keys silently.
    """
    fields: dict[str, Decimal | str | int] = {
        "order_id": settlement.order_id,
        "quantity": settlement.quantity,
        "fee": settlement.fee.amount,
        "fee_asset": settlement.fee.asset,
        "fills": settlement.fill_count,
        "filled_at": settlement.filled_at.isoformat(),
    }
    if order_created_at is not None:
        fields["order_created_at"] = order_created_at.isoformat()
    return fields


def pending_booking_fields(booking: PendingBooking) -> dict[str, Decimal | str | int]:
    """A pending booking's fields, under the SAME keys :func:`settlement_fields` writes. R-OG.

    The line that records a sale owed to the books and the line that books it later
    carry the sale's figures from the persisted :class:`PendingBooking`, which holds
    the same seven facts a settlement does -- order id, quantity, fee beside its
    asset, fill count, fill time, and the order's creation time when the venue sent
    one (OMITTED otherwise, never ``null``). Reading them off the booking and not off
    a rebuilt settlement is deliberate: the booking's quote total may be the venue's,
    which is not the fills' sum, so no ``ExitSettlement`` can be rebuilt from it.
    """
    fields: dict[str, Decimal | str | int] = {
        "order_id": booking.order_id,
        "quantity": booking.quantity,
    }
    # **From R-OG-1 (a) the sale leg may be UNMEASURED**, and then there is no fee, fill count
    # or fill time to write: those keys are OMITTED, never null, as the schema rule has it.
    settlement = booking.settlement
    if settlement is not None:
        fields["fee"] = settlement.fee.amount
        fields["fee_asset"] = settlement.fee.asset
        fields["fills"] = settlement.fill_count
        fields["filled_at"] = settlement.filled_at.isoformat()
    if booking.order_created_at is not None:
        fields["order_created_at"] = booking.order_created_at.isoformat()
    return fields


def hold_fields(
    held: HeldExit, *, quote_asset: str, quantity: Decimal, quote_total: Decimal | None
) -> dict[str, Decimal | str]:
    """The hold line's fields, as ``extra=`` may carry them. R2.

    ONE field set for the three sites that hold, rendered from one
    :class:`~trading_bot.core.models.HeldExit`, so the line cannot disagree
    with the refusal it reports. ``fees`` renders each amount BESIDE its
    asset, never a bare ``Decimal``, and ``str()`` keeps the venue's exponent.
    ``quote_total`` is OMITTED when the venue gave none -- never ``null``.
    """
    fields: dict[str, Decimal | str] = {
        "order_id": held.order_id,
        "cause": held.cause,
        "quantity": quantity,
        "fees": "; ".join(f"{fee.amount} {fee.asset}" for fee in held.fees),
        "reason": held.reason,
        "resolution": (
            "THE EXIT FILLED and IT CANNOT BE BOOKED: the fees field names what the venue "
            f"charged, and this ledger subtracts only {quote_asset} from a quote total with "
            "no converter -- or a fill of this order is not a sell. NOTHING WAS BOOKED. THE "
            "BASE IS ALREADY SOLD: DO NOT SELL IT BY HAND. The position is HELD in memory "
            "with untrusted protection and is no longer reconciled, so ENTRIES ARE REFUSED "
            "PORTFOLIO-WIDE until an operator acts -- as committed risk unknown at first, "
            "then as a stale position once it ages. Resolve it at the venue, then release the "
            "record: python scripts/release_position.py --symbol <SYMBOL>. "
            "A restart keeps the hold: boot re-derives it from the venue's fills and keeps the "
            "record, with the symbol blocked."
        ),
    }
    if quote_total is not None:
        fields["quote_total"] = quote_total
    return fields
