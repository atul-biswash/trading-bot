"""Portfolio state -- the account the risk manager reads and execution updates.

Design notes
------------
**State lives here; policy lives in ``risk/``.** :class:`Portfolio` holds what
the account *is* (open positions, free quote balance, the day's realised P&L,
per-symbol cooldowns); ``RiskManager`` holds what the operator *configured* and
decides what to do about it. Splitting them that way means the manager stays a
reconstructible, I/O-free policy object, persistence in a later phase has one
object to serialise instead of reaching into a risk component, and backtest and
paper modes reuse the same ledger rather than growing a second one.

**Mutable, by the same rule that makes ``Position`` mutable.** Value objects in
this system are frozen; objects that accumulate over a trade's -- or a run's --
life are not. A frozen snapshot rebuilt per signal would also have nowhere to
record "cooldown started at T", which is a write.

``validate_assignment`` is on, so the ``Money`` guard applies to *assignment*
and not just construction: ``portfolio.free_quote = 1.5`` raises instead of
quietly seeding the account with a binary float. Plain pydantic models only
validate at construction, which leaves exactly the leak path the guard exists
to close.

**Nothing here reads a clock.** Every time-dependent method takes ``now``
explicitly, which keeps the ledger a pure function of its inputs and leaves one
component -- the manager -- knowing what time it is. That is what makes the
daily-loss and cooldown tests hermetic without patching anything. A naive
``datetime`` is rejected rather than assumed to be UTC: guessing a timezone is
how a day boundary silently moves by hours.

**No mark prices are stored.** :meth:`Portfolio.equity` takes them per call.
The alternative -- holding a ``MarketDataProvider`` -- would be an import cycle
(``core.interfaces`` imports this module) and would put I/O behind an attribute
read; passing them in keeps equity a pure calculation over numbers.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_CEILING, Decimal
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from trading_bot.core.enums import EntrySettlementState, OrderSide, PositionSide, ProtectionState
from trading_bot.core.exceptions import (
    FeeAssetUnresolvableError,
    FeeFillsIncompleteError,
    FeeUnresolvableError,
    NonSellFillError,
    PositionNotHeldError,
)
from trading_bot.core.held import derive_held
from trading_bot.core.models import (
    DustClose,
    EntrySettlement,
    ExitSettlement,
    Fee,
    FeeBlock,
    HeldExit,
    Money,
    PendingBooking,
    Position,
    SaleSettlement,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import Mapping, Sequence

    from trading_bot.core.models import Trade

#: Divisor for the whole-percent config fields (``5.0`` means 5%).
_PERCENT = Decimal(100)

#: The one logger of this module: a third-asset fee is said at CRITICAL by the domain object that
#: learns it (M5o P172), because three different callers settle entries and none must forget to.
_log = logging.getLogger(__name__)

#: The ledger's quantum: every figure the venue reports and every figure
#: ``scripts/normalize_ledger_exponents.py`` writes is at exponent -8. A part's share of the
#: entry cost (R-OH-1 (1)) is quantised to it, so the allocation adds no digits the ledger
#: does not already carry.
_COST_QUANTUM = Decimal("1E-8")

#: The ``DustClose.reason`` of the base an entry's commission left under the lot step (M5o P172,
#: R-OI-2 (2)). A reason and not a column: the store's closed-dust record already has every field.
ENTRY_FEE_SUB_STEP_REASON = "entry_fee_sub_step"


@dataclass(frozen=True, slots=True)
class PartialExitBooking:
    """What :meth:`Portfolio.book_partial_exit` booked for one executed part. R-OH-1 (1).

    ``net`` is the cash credited (``quote_total - fee``), ``cost`` the share of the entry cost
    allocated to the part, and ``realised`` their difference, which is what the part added to
    the day's realised P&L. **``cost`` AND ``realised`` ARE ``None`` FOR A PENDING PART** (M5o
    P168, R-OH-2 (1)): the entry cost was unknown, so the cash and the quantity were booked and
    the figure waits (:attr:`pending`).
    """

    net: Decimal
    cost: Decimal | None
    realised: Decimal | None

    @property
    def pending(self) -> bool:
        """``True`` when the part's cash and quantity were booked and its realised figure was not."""
        return self.realised is None


#: Protection states in which a position's recorded stop level may be trusted
#: to actually rest at the exchange.
#:
#: **A whitelist, and the direction is the opposite of ``OrderStatus``'s -- on
#: purpose.** There, a blacklist of terminal states makes a new member default
#: to *open*, so the error costs one wasted round trip. Here, a new member
#: defaulting to *trusted* would make committed risk **understate**, which is
#: the error that lets an entry through on the strength of protection that does
#: not exist. Each field takes the direction whose wrong answer is the cheap
#: one, and for this field that means an unclassified state is not trusted.
#:
#: **``ACTIVE`` is the one member admitted against that default, and it is
#: admitted because it is EARNED rather than assumed.** Every other state is
#: trusted or not on the strength of what nobody checked; ``ACTIVE`` is
#: returned only when every requested leg was found resting at the venue, at
#: its requested trigger, for the requested quantity, under the requested list
#: id, with nothing executed. It is the only member whose truth is measured, so
#: it is the only one that may carry the expensive error direction.
#:
#: **What it unblocks is TRADING, not a defect.** Left out, a correctly
#: protected position counts uncomputable, which refuses every entry
#: portfolio-wide -- the interlock firing on the healthy path. Q-C section 7's
#: site 3 was already closed by the ``DIVERGED`` write plus this whitelist's
#: default, one commit earlier.
#:
#: **MEMBERSHIP HERE SAYS NOTHING ABOUT WHEN THE PROTECTION WAS LAST
#: VERIFIED**, and admitting ``ACTIVE`` is what makes that matter. The check in
#: :meth:`Portfolio.committed_risk` reads this set and does not read
#: ``last_reconciled_at``: before this member existed every reconciler-written
#: state was untrusted, so stale and fresh both counted uncomputable and the
#: omission was invisible. Now a position classified ``ACTIVE`` and never
#: re-read -- a dropped feed, a budget-skipped pass -- stays trusted
#: indefinitely and is priced off a stop that may no longer rest.
#: ``risk.max_position_staleness_s`` is the guarantee that would close it and
#: **it has no reader**; see ``docs/NEXT_MILESTONE.md`` item 14.
_TRUSTED_PROTECTION = frozenset({ProtectionState.ABSENT_BY_DESIGN, ProtectionState.ACTIVE})

#: Refusal text for a :meth:`Portfolio.close_position` given no exit value at
#: all. One constant because two sites raise it -- the guard, and the
#: unreachable backstop that keeps a future reordering loud -- and two spellings
#: of one refusal drift apart.
_NO_EXIT_VALUE = (
    "close_position needs exit_quote_total (the venue's own quote total, preferred) or "
    "exit_price (a unit price, which is a lossy quotient of that total); neither was given"
)


def settle_exit(
    trades: Sequence[Trade], *, order_id: str, quote_asset: str, executed_quantity: Decimal
) -> ExitSettlement:
    """Aggregate one exit order's fills into what booking needs. Refuses, never guesses.

    **THE LEDGER'S AGGREGATION**, by the project owner's ruling: the port returns
    one :class:`~trading_bot.core.models.Trade` per fill and this sums them. It
    sums and never divides, so fee, quote total and quantity are exact.

    **The fee must be in ``quote_asset``, every fill of it** -- there is no
    converter, and a fee in BNB or in the base asset subtracted from a quote
    total would write a plausible wrong number. And **the fills must account
    for the whole executed quantity**: a partial list would under-count the fee
    SILENTLY, so it is refused.

    :raises FeeFillsIncompleteError: no fill carries ``order_id``, or the fills
        sum to a quantity other than ``executed_quantity``. Waiting can cure
        this, so callers retry it.
    :raises NonSellFillError: a fill is not a sell. Waiting cannot cure this.
    :raises FeeAssetUnresolvableError: a fee is in an asset other than
        ``quote_asset``. Waiting cannot cure this.

    Both terminal refusals are ``FeeUnresolvableError`` subclasses, so their
    TYPE carries the cause a hold names -- see :func:`held_exit`.
    """
    fills = [trade for trade in trades if trade.order_id == order_id]
    if not fills:
        raise FeeFillsIncompleteError(
            f"the venue reported no fills for order {order_id}; a fill list the venue "
            "has not finished indexing looks exactly like this"
        )
    if any(trade.side is not OrderSide.SELL for trade in fills):
        raise NonSellFillError(
            f"order {order_id} carries a non-SELL fill; an exit settles sells only"
        )
    assets = {trade.fee.asset for trade in fills}
    if assets != {quote_asset}:
        raise FeeAssetUnresolvableError(
            f"order {order_id} is charged in {sorted(assets)}; only {quote_asset} can be "
            "subtracted from a quote-denominated exit, and there is no converter"
        )
    quantity = sum((trade.quantity for trade in fills), Decimal(0))
    if quantity != executed_quantity:
        raise FeeFillsIncompleteError(
            f"order {order_id}'s fills sum to {quantity} against {executed_quantity} "
            "executed; the fill list is incomplete"
        )
    return ExitSettlement(
        order_id=order_id,
        fee=Fee(amount=sum((trade.fee.amount for trade in fills), Decimal(0)), asset=quote_asset),
        quote_quantity=sum((trade.quote_quantity for trade in fills), Decimal(0)),
        quantity=quantity,
        filled_at=max(trade.filled_at for trade in fills),
        fill_count=len(fills),
    )


def held_exit(trades: Sequence[Trade], *, order_id: str, error: FeeUnresolvableError) -> HeldExit:
    """The hold for an exit ``settle_exit`` refused terminally: its cause, and its fees.

    R2. The fees are summed PER ASSET over the fills carrying ``order_id``,
    each amount kept beside its asset -- no converter, so nothing is combined
    across assets. ``cause`` comes from the refusal's TYPE: ``NonSellFillError``
    is a non-sell fill, and every other terminal refusal is a foreign fee
    asset. Never called with ``FeeFillsIncompleteError``, which callers catch
    first because waiting can cure it.
    """
    totals: dict[str, Decimal] = {}
    for trade in trades:
        if trade.order_id == order_id:
            totals[trade.fee.asset] = totals.get(trade.fee.asset, Decimal(0)) + trade.fee.amount
    return HeldExit(
        order_id=order_id,
        cause="non_sell_fill" if isinstance(error, NonSellFillError) else "foreign_fee_asset",
        reason=str(error),
        fees=tuple(Fee(amount=amount, asset=asset) for asset, amount in sorted(totals.items())),
    )


def _require_aware(name: str, moment: datetime) -> datetime:
    """Reject a naive ``datetime``.

    A naive value would be interpreted as local time by ``astimezone``, moving
    the UTC day boundary by the host's offset -- a daily-loss halt that resets
    at the wrong hour, on a machine whose timezone nobody thought about.
    """
    if moment.tzinfo is None or moment.tzinfo.utcoffset(moment) is None:
        raise ValueError(f"{name} must be timezone-aware, got naive {moment!r}")
    return moment


def _utc_day(name: str, moment: datetime) -> date:
    """The UTC calendar day ``moment`` falls on, rejecting a naive value.

    One definition, shared by the accrual path and the read path. Two copies of
    ``astimezone(timezone.utc).date()`` would be a duplicated predicate -- they
    answer the same question, "which day is this?", and an edit that reached one
    and missed the other would let a read disagree with the write it describes.
    """
    return _require_aware(name, moment).astimezone(timezone.utc).date()


class Ledger(BaseModel):
    """Realised P&L and the UTC day it covers, as ONE assignable value.

    **FROZEN, and that is the whole point.** These were two fields on
    :class:`Portfolio` -- ``realised_pnl: Money`` and ``pnl_date: date | None``
    -- written by two separate assignments with no ``await`` between them. A
    signal delivered between the bytecodes left a NEW TOTAL UNDER A STALE DATE,
    which :meth:`Portfolio.realised_today` reads as ``Decimal(0)``: a booked
    loss reading as zero, the daily-loss halt releasing, an entry permitted on
    an account that is halted. Under-reporting -- the one direction a risk
    control may not err in.

    **The interleaved state is now unrepresentable BY CONSTRUCTION, not by
    assertion.** One field means one assignment, so there is no intermediate to
    observe. No test can demonstrate that -- a test shows the presence of a
    state, never its absence -- and the two instruments that can are this type
    and a mutation proof that the two-write form fails a test this one passes.

    **The window opened only on a day roll**, since the second write was guarded
    by ``if rolled``; and a killed process cannot run a ``finally``, so no
    graceful path existed to rely on. M5h measured the first non-SIGINT death
    in this project's record.

    **Construction is the fallible step and it precedes the write.** ``Money``
    runs ``_reject_float`` and pydantic's ``allow_inf_nan=False`` here, at
    ``Ledger(...)``, so a bad total raises before ``Portfolio.ledger`` is
    touched -- which strengthens the ordering rule rather than merely
    preserving it.

    **``None`` is the field's business, not this type's.** A ``Portfolio``
    whose ``ledger`` is ``None`` has never accrued, which is a different fact
    from having accrued to zero -- the distinction
    ``persistence.store`` states at length and this type keeps
    representable by refusing to model "no day".

    Deliberately NOT ``store.LedgerRecord``, which carries the same two fields:
    ``core/`` may not import ``persistence/``, and the mapping between them is
    the composition root's.
    """

    model_config = ConfigDict(frozen=True)

    realised_pnl: Money
    #: The UTC day :attr:`realised_pnl` belongs to. Required and non-nullable:
    #: "no day" is spelled by the FIELD being ``None``, never by a ``Ledger``
    #: with a missing date. A total without a day reads as zero for every
    #: ``now`` -- see :func:`_ledger_is_stale` -- so the two must not be
    #: separable.
    pnl_date: date
    #: How many closes have been booked into :attr:`pnl_date` so far.
    #:
    #: **DEFAULTED, and 149 construction sites are why.** ``Ledger`` and
    #: ``Portfolio`` are built at 23 and 126 places across ``src/`` and
    #: ``tests/``; a required field would break every one. C1 measured that
    #: shape the expensive way -- a mutation making one field required
    #: predicted 2 failures and produced 15, because everything CONSTRUCTING a
    #: model is downstream of its fields, not only everything reading them.
    #:
    #: **THE FIRST RESTORED DAY UNDERSTATES, AND IT IS ZERO RATHER THAN LOW.**
    #: MEASURED against the live ``data/state.json``: it holds ``pnl_date
    #: 2026-09-09``, ``realised_pnl 4.0960280000`` and ``trades_count 0``, while
    #: the log carries exactly TWO closes whose ``candle_time`` falls on that
    #: UTC day -- ``+2.2781952000`` and ``+1.8178328000``, summing to the stored
    #: total byte for byte. The count is right only from the first day that
    #: BEGINS after this ships; the total was already right and stays right.
    #:
    #: No backfill corrects it, deliberately: a count this code did not compute
    #: would afterwards be indistinguishable from one it did.
    trades_count: int = Field(0, ge=0)


class DaySummary(BaseModel):
    """One COMPLETED UTC day: what it realised, and how many closes did it.

    Written when a day ROLLS, never while it is current -- the day in progress
    is the :class:`Ledger`, which the daily-loss gate reads. A day appears here
    exactly once, when it is over and its total can no longer change.

    **THE STORE HAS A MIRROR OF THIS AND THEY ARE DELIBERATELY TWO TYPES.**
    ``persistence.store.DayRecord`` carries the same two fields under the same
    two names; the mapping between them is the composition root's, because
    ``core/`` may not import ``persistence/``. That is the same split
    :class:`Ledger` and ``store.LedgerRecord`` already take, and the field
    names are mirrored exactly so the mapping is a rename of nothing.

    ``realised`` rather than ``realised_pnl``: the store's record chose the
    shorter name for a type with no on-disk history to preserve, and this
    mirrors it rather than introducing a third spelling.
    """

    model_config = ConfigDict(frozen=True)

    realised: Money
    trades_count: int = Field(0, ge=0)


#: The most days :attr:`Portfolio.daily_history` may carry.
#:
#: **DUPLICATED FROM ``persistence.store.MAX_DAILY_HISTORY``, AND THAT IS A
#: KNOWN TEMPORARY STATE.** One number in two files is what this project guards
#: hardest against, and the collapse is one line: ``store.py`` already imports
#: from ``core`` -- ``Money`` and ``TradingBotError`` -- so the store should
#: import this and delete its own. It is not done here because ``store.py`` is
#: outside this commit's authorisation, and importing ``persistence`` into
#: ``core`` to avoid the duplication would invert the layering, which is far
#: worse than a number stated twice.
#:
#: **A TEST ASSERTS THE TWO AGREE**, so the duplication is caught rather than
#: silent until it is collapsed.
#:
#: 400 is a year plus margin. The bound loses granularity and never the total,
#: because :attr:`Portfolio.lifetime_realised` accumulates every day including
#: the ones pruned away -- which is the whole reason bounding is safe.
MAX_DAILY_HISTORY = 400


def _pruned_history(history: dict[date, DaySummary]) -> dict[date, DaySummary]:
    """``history`` cut to the newest :data:`MAX_DAILY_HISTORY` days.

    **PRUNED BY PARSED DATE, NEVER BY INSERTION ORDER.** ``sorted`` here orders
    the ``date`` KEYS, which are real dates by the time they reach memory. A
    dict preserves insertion order and it is tempting to drop the first item --
    but a restored history's order is whatever the JSON file listed, and a
    hand-edited file has no reliable order at all. Dropping "the first" would
    then discard an arbitrary day and read as correct.

    Returns the input unchanged when it is within the bound, so the common path
    allocates nothing.
    """
    if len(history) <= MAX_DAILY_HISTORY:
        return history
    keep = sorted(history)[-MAX_DAILY_HISTORY:]
    return {day: history[day] for day in keep}


def _ledger_is_stale(ledger: Ledger | None, now_day: date) -> bool:
    """Whether ``ledger`` is out of date at ``now_day``.

    **Strictly later, not merely different, and that is the whole decision.**
    A ``now`` that moves *backwards* across midnight -- an NTP correction, or an
    out-of-order replay -- makes the two days differ without the ledger being
    stale at all. Read as "different", the write path resets a day of booked
    realised facts and back-dates what survives, and the read path reports zero
    for a day whose loss is still recorded, releasing the daily-loss halt on a
    loss that really happened. Read as "later", the same backwards ``now``
    accrues into the day the ledger already covers and reads that day's figure:
    the wrong day, conservatively, rather than no day at all.

    ``ledger is None`` is the first accrual of a run, before any day is
    recorded, and it is not an edge case to tolerate but the guard that makes
    the comparison legal -- ``date > None`` raises ``TypeError``.

    One definition for both paths, for the reason :func:`_utc_day` is one: the
    comparison direction is now the thing that could drift between the read and
    the write of the same field, and it is exactly the thing being fixed here.

    Takes the whole ``Ledger`` rather than a bare date, so the ``None`` case is
    "there is no ledger" rather than "there is a ledger with no day" -- a state
    :class:`Ledger` no longer permits.
    """
    return ledger is None or now_day > ledger.pnl_date


class Portfolio(BaseModel):
    """Open positions, free balance, and the limit state the risk rules read.

    Constructed by the composition root and passed to
    :meth:`~trading_bot.core.interfaces.RiskManager.evaluate` per call. The risk
    manager only ever *reads* it; the mutators below are called by execution
    when an order actually fills.
    """

    model_config = ConfigDict(validate_assignment=True)

    #: Currency every balance, P&L and equity figure here is denominated in.
    quote_asset: str = "USDT"
    #: Unencumbered quote balance -- what an order can actually spend. Never
    #: negative: with ``validate_assignment`` on, an over-spend raises here
    #: rather than leaving the ledger describing an account that cannot exist.
    free_quote: Money = Field(Decimal(0), ge=0)
    #: Open positions by symbol. One position per symbol: this system does not
    #: pyramid, and a second entry would have to merge or overwrite.
    positions: dict[str, Position] = Field(default_factory=dict)
    #: **M5o P171 (R-OI-1 (4)): each symbol's lot step for a SALE** (the stricter of ``LOT_SIZE`` and
    #: ``MARKET_LOT_SIZE``), supplied by the composition root from the pair contexts. The held
    #: quantity of an entry is rounded DOWN to it. A symbol with no entry here is not rounded,
    #: which is every symbol of a portfolio built without a root (a test), and then ``held`` is the
    #: executed quantity less the base fee exactly.
    lot_steps: dict[str, Money] = Field(default_factory=dict)
    #: **M5o P172 (step 3(b), R-OI-2 (2)): THE SUB-STEP BASE OF EVERY POSITION THIS PORTFOLIO HAS
    #: CLOSED SINCE IT WAS BUILT**, one :class:`~trading_bot.core.models.DustClose` per closed
    #: position whose entry fee left base under the lot step. Appended, never pruned and never
    #: read back by the domain: the composition root copies it into the store's ``dust_closes``
    #: (which the boot's own list already carries from before), where the base reconciliation
    #: reads it. Empty for a portfolio built at a zero fee, which is every portfolio before H4.
    closed_dust: list[DustClose] = Field(default_factory=list)
    #: **M5o P172 (step 3(e), R-OI (5)): WHO IS TOLD WHEN BASE LEAVES THE ACCOUNT.** Callables with no
    #: arguments, called AFTER every irreversible step of a close or a part, so the hourly base
    #: comparison also runs *"after each exit"*. A listener SETS A FLAG and does nothing else: it is
    #: called from inside a booking, so it must neither await, nor perform I/O, nor raise (one that
    #: raises is swallowed, because the booking has already happened and cannot be undone).
    exit_listeners: list[Callable[[], None]] = Field(default_factory=list, exclude=True)
    #: **M5o P172 (step 3(e), R-OI (6)): SYMBOLS WHOSE ENTRIES ARE BLOCKED BY A THIRD-ASSET FEE.**
    #: Written by :meth:`_note_third_asset_fee`, PERSISTED by the root (schema 12) and restored at
    #: boot before any record, and removed only by the operator's release tool. Read by the risk
    #: manager, which refuses a BUY on a blocked symbol; a ``CLOSE`` never reads it.
    fee_blocks: dict[str, FeeBlock] = Field(default_factory=dict)
    #: Realised P&L and the day it covers, as ONE value. ``None`` until the
    #: first accrual -- **absent, not zero**, and the two are different facts:
    #: absent means nothing has ever been booked, where a ``Ledger`` carrying
    #: ``Decimal(0)`` means accruals netted out. A reader acting on the second
    #: when the first is true takes "the ledger says zero" as authority.
    #:
    #: **These were two fields until M5h.** One assignment cannot leave a new
    #: total under a stale date, so the interleaving that made a booked loss
    #: read as zero is now unrepresentable. See :class:`Ledger`.
    ledger: Ledger | None = None
    #: Per-symbol instants before which no new entry is allowed.
    cooldown_until: dict[str, datetime] = Field(default_factory=dict)
    #: Completed UTC days, keyed by the day they cover. Bounded at
    #: :data:`MAX_DAILY_HISTORY` by :func:`_pruned_history`, at the roll.
    #:
    #: **THE RISK PATH DOES NOT READ THIS, AND IT IS ON THE OBJECT THE RISK
    #: PATH HOLDS.** Those are different statements and the second is the
    #: honest one. ``daily_loss_exceeded`` and ``realised_today`` are unchanged
    #: and both read :attr:`ledger` alone; nothing consults history to decide
    #: anything. But it sits on ``Portfolio``, within reach of any future edit,
    #: so "no risk-path contact" would be a claim about today rather than a
    #: property. Said this way so a later reader knows which they have.
    #:
    #: **EMPTY UNTIL THE FIRST UTC-MIDNIGHT ROLL AFTER THIS SHIPS.** A day
    #: appears only when it ENDS with a booking in it, so ``{}`` on a bot that
    #: has traded today is the expected state rather than a lost write.
    daily_history: dict[date, DaySummary] = Field(default_factory=dict)
    #: Realised P&L across every day that has rolled, including days
    #: :func:`_pruned_history` has since dropped. That is what makes the bound
    #: safe.
    #:
    #: **``None`` MEANS NEVER ROLLED, NOT ZERO** -- the absent-versus-zero
    #: distinction :attr:`ledger` already carries. A lifetime of ``0`` is a bot
    #: that closed days and came out flat; ``None`` is one that has not closed
    #: a day yet.
    #:
    #: **IT IS NOT A LIFETIME FIGURE FOR TRADING ALREADY DONE.** It starts from
    #: whatever the current day holds at the first roll after this ships. The
    #: twenty closes and three reconciler bookings already made are in the log
    #: and not in this number, and no backfill puts them there: a figure the
    #: code did not compute would be indistinguishable afterwards from one it
    #: did.
    lifetime_realised: Money | None = None
    #: Material base holdings the account had at boot that this bot did not
    #: open, keyed by the **symbol** they are priced against -- so the same
    #: ``marks`` mapping that values positions values these too. The quantity is
    #: the **total** balance, free plus locked, because equity asks what the
    #: account owns.
    #:
    #: **Counted toward equity, never adopted as positions, and their symbols
    #: refuse entries.** Adopting them would manufacture a stopless position at
    #: every boot and would eventually have the bot sell an asset a human
    #: bought; ignoring them entirely would let a ``BUY`` pass
    #: ``ALREADY_IN_POSITION`` and pyramid onto the holding, sized against an
    #: equity that excludes it.
    #:
    #: **Immutable for the process lifetime -- by convention, not enforcement.**
    #: ``validate_assignment`` re-validates a *reassignment* of this field but
    #: cannot see an in-place mutation of the dict, so nothing here stops a
    #: caller adding a key. The snapshot is taken once, at boot, before any
    #: ``Position`` exists, and that timing is the correctness argument: taken
    #: later it would count base held by positions the bot opened, which
    #: ``equity`` would then double-count and the refusal would mislabel.
    unmanaged_holdings: dict[str, Money] = Field(default_factory=dict)

    #: Symbols this bot may not enter because an order list of **ours** is still
    #: working at the venue, mapped to the reason an operator needs. Recorded at
    #: boot by ``engine.modes._snapshot_live_order_lists``.
    #:
    #: **NOT ``unmanaged_holdings``, and the separation is load-bearing rather
    #: than tidy.** That dict is summed by :meth:`equity` and enumerated by
    #: :meth:`marked_symbols`, so writing a symbol into it makes the whole bot
    #: depend on being able to price that symbol -- and ``NO_MARK_PRICE``
    #: refuses **portfolio-wide**, not just for the symbol it could not price.
    #: A blocking mechanism that can halt every pair is the wrong instrument for
    #: "do not enter this one".
    #:
    #: **A ``str`` value, not a quantity, because there is no honest quantity to
    #: store.** The bot holds no ``Position`` for the list -- that is the whole
    #: problem -- and the enumeration carries identity only:
    #: ``OrderListEntry`` is ``{symbol, order_id, client_order_id}`` with no
    #: size. What the operator needs is which list, not how much.
    #:
    #: **Immutable for the process lifetime, by the same convention as
    #: ``unmanaged_holdings``**: recorded once at boot, and cleared only by
    #: cancelling the list at the venue and restarting.
    blocked_symbols: dict[str, str] = Field(default_factory=dict)

    # -- positions ----------------------------------------------------------
    @property
    def open_positions(self) -> list[Position]:
        """Positions with a non-zero size on a real side (never ``FLAT``)."""
        return [position for position in self.positions.values() if position.is_open]

    @property
    def position_count(self) -> int:
        """How many positions count against ``max_open_positions``."""
        return len(self.open_positions)

    def has_position(self, symbol: str) -> bool:
        """Whether ``symbol`` already has an open position."""
        position = self.positions.get(symbol)
        return position is not None and position.is_open

    def has_unmanaged_holding(self, symbol: str) -> bool:
        """Whether ``symbol``'s base asset carries a holding the bot did not open."""
        return symbol in self.unmanaged_holdings

    def is_blocked(self, symbol: str) -> bool:
        """Whether an order list of ours is still working on ``symbol``.

        Deliberately NOT reflected in :meth:`marked_symbols` or :meth:`equity`:
        see :attr:`blocked_symbols` for why a blocking mechanism that can halt
        every pair is the wrong instrument for one symbol.
        """
        return symbol in self.blocked_symbols

    def marked_symbols(self) -> list[str]:
        """Every symbol ``equity`` needs a mark for, open positions first.

        Both open positions and unmanaged holdings are valued, so both must be
        priced. Returned in a stable order and de-duplicated, so a caller
        reporting which symbols it could not price reports them deterministically.
        """
        symbols: list[str] = []
        seen: set[str] = set()
        for symbol in [p.symbol for p in self.open_positions] + list(self.unmanaged_holdings):
            if symbol not in seen:
                seen.add(symbol)
                symbols.append(symbol)
        return symbols

    def open_position(self, position: Position, *, cost: Decimal) -> None:
        """Record ``position`` and debit ``cost`` from the free quote balance.

        **The debit happens first, and the order is load-bearing.**
        ``free_quote`` carries ``ge=0`` under ``validate_assignment``, so an
        over-spend raises on that assignment. Debiting first means such a raise
        leaves the ledger untouched; inserting first would leave a position in
        the book with its cost unaccounted for -- a ledger that has already
        stopped matching the account. Affordability is checked upstream by the
        risk manager, so reaching the raise is a bug rather than a market state,
        which is exactly why it must not half-apply.

        ``cost`` is passed rather than derived from ``entry_price x quantity``
        because the two are not the same number once fees exist, and the ledger
        must track what actually left the balance.
        """
        # The held derivation is the one step here that can raise on its own input, and it writes
        # only to `position`, so it runs first: a refusal leaves the balance and the book as they
        # were (the fallible step precedes the irreversible one).
        self._derive_held(position)
        self.free_quote = self.free_quote - cost
        self.positions[position.symbol] = position

    def _derive_held(self, position: Position) -> None:
        """Set ``position``'s held quantity and residue from its entry, when its entry has settled.

        **M5o P171 (R-OI-1 (4)).** Held is derived ONCE, here, for the three ways a position
        becomes sellable: opened at dispatch (:meth:`open_position`), restored at boot
        (:meth:`restore_position`), and an entry that settled later
        (:meth:`complete_entry_settlement`). A position whose entry is still PENDING settlement
        has no fees to subtract and is left with ``entry_held`` ``None``: its held is unknown,
        which the SELL sites read as the bought quantity and the forced close reads as a question
        for the venue (R-OI-1 (5)). A symbol that does not end in the quote asset cannot be
        split into a base asset and is left underived, rather than guessed.
        """
        if position.entry_settlement is not EntrySettlementState.SETTLED:
            return
        if not position.symbol.endswith(self.quote_asset) or position.symbol == self.quote_asset:
            return
        figures = derive_held(
            executed=position.quantity + position.exited_quantity,
            fees=position.entry_fees,
            base_asset=position.symbol.removesuffix(self.quote_asset),
            step=self.lot_steps.get(position.symbol, Decimal(0)),
            protective_quantity=position.protective_quantity,
        )
        position.record_held(figures.held, figures.residue, figures.substep)
        self._note_third_asset_fee(position)

    def is_fee_blocked(self, symbol: str) -> bool:
        """Whether new entries on ``symbol`` are blocked by a third-asset fee. R-OI (6)."""
        return symbol in self.fee_blocks

    def _note_third_asset_fee(self, position: Position) -> None:
        """Block ``position``'s symbol when its entry was charged in an asset that is neither base
        nor quote, and say so ONCE. M5o P172 (step 3(e), R-OI (6)).

        *"The first third-asset fee blocks new entries on that symbol with one CRITICAL"*. Called
        from the one derivation every settled entry passes through (opened, restored, settled late,
        and the boot's detached basis), so no path that learns the fee can forget it. Idempotent:
        a symbol already blocked (restored from the store, or by an earlier fill) logs nothing
        more, which is what makes the CRITICAL one and not one per boot. The trade's own net P&L is
        marked UNMEASURED by :meth:`unmeasured_entry_fee_assets` and is not touched here.
        """
        assets = self.unmeasured_entry_fee_assets(position)
        if not assets or position.symbol in self.fee_blocks:
            return
        self.fee_blocks[position.symbol] = FeeBlock(
            asset=assets[0], entry_bar_time=position.entry_bar_time
        )
        _log.critical(
            "%s's entry was charged commission in %s, which is neither its base nor its quote "
            "asset: new entries on it are BLOCKED until an operator releases the block",
            position.symbol,
            ", ".join(assets),
            extra={
                "event": "fee_asset_blocked",
                "symbol": position.symbol,
                "fee_assets": ",".join(assets),
                "entry_bar_time": position.entry_bar_time.isoformat(),
                "release": f"python scripts/release_position.py --release-fee-block {position.symbol}",
            },
        )

    def derive_held_for(self, position: Position) -> None:
        """Derive ``position``'s held figures when it is NOT inserted: the boot's detached basis.

        **M5o P172 (step 3(b)).** The boot judges an exit that filled while the bot was down against
        a position it builds from the record and does not insert, so :meth:`restore_position` never
        ran for it and its held was ``None``: a stop that sold everything the account held read
        PARTIAL against the bought quantity and refused the boot (found by the sub-step dust test).
        The same single derivation, for the caller that cannot be inserted.
        """
        self._derive_held(position)

    def _note_closed_dust(self, position: Position, *, now: datetime) -> None:
        """Record the base an entry's fee left under the lot step, as the position leaves. R-OI-2 (2).

        *"The sub-step base an entry fee leaves is persisted as dust on the closed record."* The
        position is about to be deleted and the store keeps no trade history, so this is the only
        trace that the account still holds that base. Called LAST in each deleting method, with
        the deletion, so a refused booking leaves no dust behind it. ``realised`` is zero: the
        base is not sold and the cost it carries is already in the entry's.
        """
        self._notify_exit()
        if position.entry_substep <= 0:
            return
        self.closed_dust.append(
            DustClose(
                symbol=position.symbol,
                entry_bar_time=position.entry_bar_time,
                quantity=position.entry_substep,
                reason=ENTRY_FEE_SUB_STEP_REASON,
                realised=Decimal(0),
                closed_at=now,
            )
        )

    def _notify_exit(self) -> None:
        """Tell every :attr:`exit_listeners` that base left the account. Never raises.

        Called from the four methods that remove a position (through :meth:`_note_closed_dust`)
        and from :meth:`book_partial_exit`. A listener that raises is swallowed: the booking it
        follows is irreversible and a failed flag-set must not turn a booked trade into an error.
        """
        for listener in self.exit_listeners:
            try:
                listener()
            except Exception:  # pragma: no cover - a listener only sets a flag
                continue

    def restore_position(self, position: Position) -> None:
        """Insert a position restored at boot: UNKNOWN, and with NO debit.

        The project owner's R1: a persisted position is reconciled against the
        venue at boot and restored. **No debit, and that is the whole
        difference from :meth:`open_position`.** At boot :attr:`free_quote` is
        seeded from the venue's own balance, which already reflects the quote
        that left the account for this entry; debiting it again would count the
        entry twice (``M5l-108``).

        **UNKNOWN, whatever the caller supplied.** A restored position is
        trusted only once the reconciler has seen its protection resting, as
        every position is; ``THE EXECUTOR CONSTRUCTS EVERY Position WITH
        ProtectionState.UNKNOWN`` binds this construction too.

        :raises ValueError: ``position.symbol`` is already held. A restore onto
            a held symbol would overwrite a position silently. Refused before
            anything is written.
        """
        if position.symbol in self.positions:
            raise ValueError(
                f"restore_position: {position.symbol} is already held; a restore would "
                "overwrite that position silently"
            )
        position.protection = ProtectionState.UNKNOWN
        self._derive_held(position)
        self.positions[position.symbol] = position

    def complete_entry_settlement(self, symbol: str, settlement: EntrySettlement) -> None:
        """Give a position whose entry fills were unread its cost basis, and true up the debit.

        **The one writer of** ``PENDING_SETTLEMENT -> SETTLED`` (M5o H1). It sets
        :attr:`Position.entry_fill_price` and :attr:`Position.entry_quote_total`
        from ``settlement`` and, when the position was opened on an ESTIMATE
        (:attr:`Position.entry_debit_estimate`, set when ``_open_position``
        debited the requested limit because the fill was unknown), credits back
        ``estimate - settlement.quote_quantity`` so ``free_quote`` matches what
        left the account. A restored position carries no estimate -- the boot
        seeded ``free_quote`` from the venue -- and so corrects nothing.

        **Refused before anything is written**, for a symbol not held
        (:class:`PositionNotHeldError`), a position not pending, and a
        settlement whose quantity is not the position's: a fill of a different
        size than the position records is the anomaly this ledger must not
        paper over by overwriting a cost basis. The fallible step precedes the
        irreversible one, as everywhere in this class: ``free_quote`` carries
        ``ge=0`` under ``validate_assignment``, so the credit goes first, and the
        state flag last, so an interrupted write leaves the position pending and
        retried and never settled with a stale estimate.

        **The estimate was an over-debit in every measured instance** (the
        request exceeded the fill five times of five), so the correction is
        normally a credit; a quote total above the estimate would debit more and
        is handled by the same arithmetic.

        :raises PositionNotHeldError: ``symbol`` is not held.
        :raises ValueError: the position is not ``PENDING_SETTLEMENT``, or
            ``settlement.quantity`` differs from the position's quantity.
        """
        position = self.positions.get(symbol)
        if position is None:
            raise PositionNotHeldError(
                f"complete_entry_settlement was asked about {symbol}, which this portfolio "
                "does not hold; nothing was written"
            )
        if position.entry_settlement is not EntrySettlementState.PENDING_SETTLEMENT:
            raise ValueError(
                f"{symbol} is not pending settlement ({position.entry_settlement.value}); "
                "nothing was written"
            )
        # M5o P168 (R-OH-2 (1)): the entry's quantity is what was BOUGHT, the remainder plus every
        # part already sold. A part sold while the cost was unknown leaves `quantity` smaller than
        # the entry, and comparing with it would refuse the settlement the pending part waits for.
        bought = position.quantity + position.exited_quantity
        if settlement.quantity != bought:
            raise ValueError(
                f"{symbol}'s entry settled for {settlement.quantity} against a position of "
                f"{bought}; nothing was written"
            )
        estimate = position.entry_debit_estimate
        if estimate is not None:
            # H3 (R-OE): what left the account is the fill's total PLUS the commission paid in the
            # quote asset, so the true-up credits back `estimate - (total + that fee)`.
            fee_in_quote = sum(
                (fee.amount for fee in settlement.fees if fee.asset == self.quote_asset),
                Decimal(0),
            )
            self.free_quote = self.free_quote + estimate - settlement.quote_quantity - fee_in_quote
        position.entry_fees = settlement.fees
        position.entry_fill_price = settlement.price
        position.entry_quote_total = settlement.quote_quantity
        position.entry_debit_estimate = None
        position.entry_settlement = EntrySettlementState.SETTLED
        self._derive_held(position)

    def record_pending_booking(self, symbol: str, booking: PendingBooking) -> None:
        """Record that ``symbol``'s position was SOLD and cannot be booked yet. R-OG.

        **The position STAYS in the portfolio, counted, and its sale credits nothing.**
        Deleting it would understate equity by its value until a booking that may be
        hours away; leaving it counted keeps equity approximately right, and
        :meth:`complete_pending_booking` is the one writer that finally credits the
        proceeds and deletes it. Protection is written ``UNKNOWN``: the legs are
        cancelled and the base is sold, so nothing rests, and an untrusted position
        refuses every entry portfolio-wide while a booking is owed -- the
        fail-closed direction, as for a held exit.

        **Refused before anything is written**, for a symbol not held
        (:class:`PositionNotHeldError`), a position that already carries a booking,
        and a sale of a different quantity than the position records: a partial sale
        cannot be expressed here (``close_position`` has no partial path), and
        recording one would book a quantity the venue did not clear. The booking is
        written LAST, so an interrupted write leaves the position untrusted and
        unbooked and never a booking on a trusted position.

        :raises PositionNotHeldError: ``symbol`` is not held.
        :raises ValueError: the position already has a pending booking, or
            ``booking.quantity`` differs from the position's quantity (ANNOTATED AT M5o P172: from
            its ``completeness_quantity``, which is the quantity at a zero fee).
        """
        position = self.positions.get(symbol)
        if position is None:
            raise PositionNotHeldError(
                f"record_pending_booking was asked about {symbol}, which this portfolio "
                "does not hold; nothing was written"
            )
        if position.pending_booking is not None:
            raise ValueError(
                f"{symbol} already carries a pending booking for order "
                f"{position.pending_booking.order_id}; nothing was written"
            )
        # M5o P172 (step 3(a), R-OI-1 (5)): *"booking waits under R-OG"*. A sale is complete when it
        # cleared what the position could sell (`completeness_quantity`: held less sold, or the
        # quantity a forced close with held unknown was sent for), which is below `quantity` for an
        # entry whose commission came out of the base asset. Equal to `quantity` at a zero fee.
        if booking.quantity != position.completeness_quantity:
            raise ValueError(
                f"{symbol}'s sale cleared {booking.quantity} against a position of "
                f"{position.completeness_quantity}; a partial sale cannot be recorded as a "
                "pending booking, and nothing was written"
            )
        position.protection = ProtectionState.UNKNOWN
        position.pending_booking = booking

    def complete_pending_booking(self, symbol: str, *, now: datetime) -> Decimal:
        """Book ``symbol``'s pending sale now that its cost basis exists, and return the realised P&L.

        Goes through :meth:`close_position` with the booking's own quote total and fee,
        so there is ONE writer of the credit, the deletion and the accrual and this
        adds no accounting path of its own: it is the same arithmetic a booking at the
        time of the sale would have run, on the same venue figures, later.

        **Refused before anything is written** while the position still has no cost
        basis, and that refusal is ``close_position``'s own: its fallible step, the
        realised figure, runs before the credit and the deletion, and
        :meth:`_realised_from_total` raises on an absent ``entry_fill_price``. This
        method deliberately does NOT test the basis itself: the tree keeps ONE
        predicate for the cost basis and a census test holds it there
        (``test_bookability_criterion_census``), and a second copy here would be the
        kind that census exists to refuse. It likewise raises, from ``close_position``,
        on a fee in another asset, before it writes.

        :raises PositionNotHeldError: ``symbol`` is not held.
        :raises ValueError: the position carries no pending booking, or its cost basis
            is still unknown (raised by ``close_position``).
        """
        position = self.positions.get(symbol)
        if position is None:
            raise PositionNotHeldError(
                f"complete_pending_booking was asked about {symbol}, which this portfolio "
                "does not hold; nothing was written"
            )
        booking = position.pending_booking
        if booking is None:
            raise ValueError(f"{symbol} carries no pending booking; nothing was written")
        if not booking.measured:
            # R-OG-1 (a): the trade is booked only when BOTH legs are measured. The sale's
            # own fills have not been read, so there is no fee and nothing to credit.
            raise ValueError(
                f"{symbol}'s sale {booking.order_id} is not measured yet (its fills were not "
                "read); nothing was written"
            )
        self._complete_parts(
            position, now=now
        )  # R-OH-2 (1): parts first; close_position repeats it
        quote_total, _source = booking.figures()
        if not position.pending_booking_in_balance:
            return self.close_position(
                symbol, exit_quote_total=quote_total, now=now, fee=booking.fee
            )
        # A position RESTORED at boot with its sale owed: ``free_quote`` was seeded from
        # the venue after the sale, so the proceeds are in it. Crediting them again would
        # count the sale twice (``M5l-108``), so this is the LEDGER only, as
        # :meth:`book_restored_exit` is, through the same ``_realised_from_total`` and fee
        # subtraction and the one accrual path. Everything that can raise runs first and
        # the deletion is last, as in :meth:`close_position`.
        if booking.fee.asset != self.quote_asset:
            raise FeeUnresolvableError(
                f"complete_pending_booking takes a fee in {self.quote_asset}; given "
                f"{booking.fee.amount} {booking.fee.asset}, and there is no converter"
            )
        _require_aware("now", now)
        pnl = self._realised_from_total(position, quote_total) - booking.fee.amount
        self.record_realised_pnl(pnl, now=now)
        self._note_closed_dust(position, now=now)
        del self.positions[symbol]
        return pnl

    def complete_sale_settlement(self, symbol: str, settlement: ExitSettlement) -> None:
        """Give a recorded sale its measurement: the fee, the fill time, and a total if it had none. R-OG-1.

        **The one writer of the sale leg** (``settlement is None`` to a
        :class:`~trading_bot.core.models.SaleSettlement`), the counterpart of
        :meth:`complete_entry_settlement` for the entry leg. The booking's quote total is the
        VENUE's when it gave one and is kept (the fills' sum is only compared with it by the
        caller, which warns when they differ); when the venue gave none, the sum of the
        sale's own fills becomes the total and ``"fills"`` its source.

        **Refused before anything is written**, for a symbol not held
        (:class:`PositionNotHeldError`), a position with no pending booking, a sale already
        measured, a settlement of another order, and a settlement whose quantity is not the
        booking's: a fill of a different size than the sale recorded is the anomaly this
        ledger must not paper over. The write is one assignment, so nothing is half applied.

        :raises PositionNotHeldError: ``symbol`` is not held.
        :raises ValueError: no booking, already measured, another order, or another quantity.
        """
        position = self.positions.get(symbol)
        if position is None:
            raise PositionNotHeldError(
                f"complete_sale_settlement was asked about {symbol}, which this portfolio "
                "does not hold; nothing was written"
            )
        booking = position.pending_booking
        if booking is None:
            raise ValueError(f"{symbol} carries no pending booking; nothing was written")
        if booking.measured:
            raise ValueError(
                f"{symbol}'s sale {booking.order_id} is already measured; nothing was written"
            )
        if settlement.order_id != booking.order_id:
            raise ValueError(
                f"{symbol}'s booking is for sale {booking.order_id}, not {settlement.order_id}; "
                "nothing was written"
            )
        if settlement.quantity != booking.quantity:
            raise ValueError(
                f"{symbol}'s sale settled for {settlement.quantity} against a booking of "
                f"{booking.quantity}; nothing was written"
            )
        if booking.quote_total is not None:
            total, source = booking.quote_total, booking.total_source
        else:
            total, source = settlement.quote_quantity, "fills"
        position.pending_booking = PendingBooking(
            order_id=booking.order_id,
            quantity=booking.quantity,
            quote_total=total,
            total_source=source,
            settlement=SaleSettlement(
                fee=settlement.fee,
                filled_at=settlement.filled_at,
                fill_count=settlement.fill_count,
            ),
            order_created_at=booking.order_created_at,
        )

    def close_position(
        self,
        symbol: str,
        *,
        exit_price: Decimal | None = None,
        exit_quote_total: Decimal | None = None,
        now: datetime,
        fee: Fee,
    ) -> Decimal:
        """Close ``symbol``, credit the proceeds, and book the realised P&L.

        Returns the realised P&L (negative for a loss).

        **A SYMBOL THIS PORTFOLIO DOES NOT HOLD RAISES** :class:`~trading_bot.
        core.exceptions.PositionNotHeldError`, *after* the illegal-combination
        and fee-denomination guards. **It RETURNED ``Decimal(0)`` until M5l P93
        (P-3e, ``M5k-073``)**, on the grounds that *"a `CLOSE` can arrive for a
        symbol the bot does not hold"* -- and that is true, but it is answered
        UPSTREAM: the risk manager answers ``NOTHING_TO_CLOSE`` and the
        executor refuses at ``close_no_position``, so no caller of this method
        passes a symbol it does not hold. The zero therefore never meant "a
        normal outcome" to anyone; it meant a booking path that reached here
        with the position already gone could log a trade as BOOKED when nothing
        had been written. Reaching it is a bug, and a bug is reported.

        **TWO WAYS TO SAY WHAT THE EXIT WAS WORTH, AND THE TOTAL IS THE
        ACCURATE ONE.** Exactly one of ``exit_quote_total`` and ``exit_price``
        is given.

        ``exit_quote_total`` is the venue's own wire report -- Binance's
        ``cummulativeQuoteQty``, the quote currency the account actually
        received. ``exit_price`` is a UNIT PRICE, and a later reader will
        assume it is the precise one, because a price looks more primitive
        than a total and a total looks like something derived from it. **It is
        the other way round: the price is the approximate one.** A price is
        recovered from a total by dividing, and MEASURED, that division does
        not round-trip: 5 of 10 realistic Binance shapes fail, including run
        3's own -- ``0.02257000`` against ``35.38691640`` returns a delta of
        ``-1E-26``. No precision setting fixes it, because ``T/Q`` is
        non-terminating in base 10 for general inputs. And
        ``persistence.store._dump_money`` writes a ``Decimal``'s exact
        ``str``, so such a residual persists into ``data/state.json`` verbatim
        and compounds across trades.

        So the two parameters are **not redundant and neither may be deleted**:
        the total is ground truth, the price is a lossy quotient of it, and the
        price path stays because every historical caller expresses an exit that
        way.

        **What becomes exact, stated narrowly.** With ``exit_quote_total`` the
        credit to :attr:`free_quote` is exactly the venue's figure -- no
        division and no multiplication, ours or anyone's. The realised P&L is
        exact too **when the position carries ``entry_quote_total``** (P-3h,
        from M5l P93): both its terms are then the venue's totals. Without
        one its entry term is ``entry_fill_price x quantity``, and
        ``entry_fill_price`` is itself a quotient this codebase computed. See
        :meth:`_realised_from_total`.

        **Illegal combinations are refused, never resolved**, and refused
        *before* the absent-symbol return -- an illegal call is a programming
        error whether or not the symbol is held, and checking later would hide
        it on exactly the calls that hold no position. Both given raises: they
        are one fact at two precisions, and preferring either would let a
        caller believe the other was used. Neither given raises: there is no
        default here that is not a guess. Static ``@overload`` pairs were
        considered and declined -- the runtime check must exist regardless,
        since a caller can supply both dynamically, and a second expression of
        one rule is the drift this project guards hardest against.

        **``fee`` is subtracted from the realised P&L**, because the reason the
        ledger holds realised facts only is that it must match an exchange
        statement -- and a statement is net of fees. A gross-only close would
        fail the test that rule sets for itself.

        **``fee`` IS A :class:`~trading_bot.core.models.Fee`, REQUIRED, AND ITS
        ASSET MUST BE :attr:`quote_asset`** -- the project owner's rulings at
        M5k. There is no default, so no caller can book without stating what
        the fee was and in what; and there is no converter, so a fee in any
        other asset is refused with :class:`FeeUnresolvableError` before
        anything is written, for a symbol not held as much as for one held.
        **It is the EXIT fee only**: an entry's commission is netted nowhere,
        so the ledger is net of exit fees and gross of entry fees, and the
        paragraph above does not yet hold of it.

        **ANNOTATED AT M5o P168 (H3, R-OE): "GROSS OF ENTRY FEES" IS NO LONGER TRUE OF A
        QUOTE-ASSET ENTRY FEE THAT WAS RECORDED.** The entry term of the realised figure is
        :meth:`_entry_cost`, which now adds the commission the entry paid in the quote asset
        (``Position.entry_fees``), so ``fee`` here is still the EXIT fee only and the entry's is
        inside the cost. A base-asset entry fee is recorded and not subtracted (H4 nets it into the
        quantity), a third-asset fee is recorded and marks the trade UNMEASURED (R-OC), and a
        position whose fees were never recorded (``entry_fees is None``) still books gross.

        Accrual goes through :meth:`record_realised_pnl` rather than assigning
        :attr:`realised_pnl` directly, so there is one accrual path and one day
        roll. Cooldown is **not** started here: ``cooldown_minutes`` is
        configuration, and this object holds none.

        **Nothing is written until everything that can fail has run** -- the
        discipline :meth:`open_position` states from the other side. The
        arithmetic raises on a ``float`` operand and ``now`` must be
        timezone-aware, so both run while the ledger is still untouched; the
        credit then goes first, because ``free_quote`` carries ``ge=0``. Note
        the two methods look opposite -- one debits first, one credits first --
        and are the same rule: in both, the fallible step precedes the
        irreversible one. Reaching any of these raises is a bug rather than a
        market state, which is exactly why it must not half-apply: a position
        removed with its proceeds unaccounted for is a ledger that has already
        stopped matching the account.

        **THE DELETION IS LAST, AND UNTIL M5h IT WAS NOT.** This paragraph used
        to call ``free_quote`` *"the one commit step that can still raise"*, and
        that premise was false: :meth:`record_realised_pnl` can raise too --
        ``Money`` rejects a non-finite total, and the accrual's own docstring
        depends on exactly that. It ran AFTER ``del self.positions[symbol]``, so
        a raise there left the proceeds credited, the position gone and the loss
        unbooked.

        **What made that unrecoverable is retryability, not the write itself.**
        ``reconcile_open_positions`` iterates ``portfolio.open_positions``, so a
        symbol removed from ``positions`` is never visited again -- there is no
        later pass that could notice the omission and no state from which to
        retry. A permanent, silent under-report, which is the one direction a
        risk control may not err in. With the deletion last, the same failure
        leaves the position PRESENT and the next pass can try again.

        **The credit stays first, deliberately, and the alternative was
        rejected on its error direction.** Moving the accrual ahead of the
        credit would protect against a non-finite total, which is barely
        reachable -- but it would write ``realised_pnl`` before ``free_quote``
        raises, and ``free_quote`` raising IS reachable: an over-large ``fee``
        or a negative ``exit_price`` both drive ``proceeds`` below zero, and
        both are covered rows in
        ``test_a_failed_close_leaves_the_ledger_untouched``. So accrual-first
        would touch the ledger on the failures that actually happen in order to
        guard one that does not.

        **The residual, stated rather than hidden.** If the accrual raises after
        the credit lands, ``free_quote`` has been credited and the position
        survives -- so a retry would credit it twice. That is accepted: it needs
        a non-finite total to reach, the position surviving makes the failure
        visible and repeating, and the alternative is losing the position
        outright. ``CLAUDE.md``'s rule is *"the fallible step precedes the
        irreversible one ... Everything that can raise runs first, so a failure
        leaves the object exactly as it was"*; with three writes and two of them
        fallible, no ordering satisfies it completely, and this is the one whose
        worst case is recoverable.
        """
        # BEFORE the absent-symbol return; see the docstring for why.
        if exit_price is not None and exit_quote_total is not None:
            raise ValueError(
                "close_position takes exit_quote_total or exit_price, never both: they are one "
                f"fact at two precisions, and given total={exit_quote_total} with "
                f"price={exit_price} there is no answer to which the caller meant"
            )
        if exit_price is None and exit_quote_total is None:
            raise ValueError(_NO_EXIT_VALUE)
        if fee.asset != self.quote_asset:
            raise FeeUnresolvableError(
                f"close_position takes a fee in {self.quote_asset}; given {fee.amount} "
                f"{fee.asset}, and there is no converter"
            )

        position = self.positions.get(symbol)
        if position is None:
            raise PositionNotHeldError(
                f"close_position was asked to book {symbol}, which this portfolio does not hold; "
                "nothing was written"
            )
        # M5o P168 (R-OH-2 (1)): parts sold while the cost was unknown are booked FIRST, so the
        # last exit takes the exact remainder of a cost that already carries their shares.
        self._complete_parts(position, now=now)

        if exit_quote_total is not None:
            pnl = self._realised_from_total(position, exit_quote_total) - fee.amount
            proceeds = self.free_quote + exit_quote_total - fee.amount
        elif exit_price is not None:
            if position.exited_quantity > 0:
                # R-OH: this limb prices the whole CURRENT quantity at one unit price and has
                # no term for the parts already sold, so booking a part-exited position
                # through it would drop their proceeds from the realised figure silently.
                raise ValueError(
                    f"{symbol} has already sold {position.exited_quantity} in parts; close it "
                    "with exit_quote_total, which carries them, not exit_price"
                )
            # UNCHANGED, and not rewritten in the other limb's shape.
            # ``unrealized_pnl`` computes ``(exit_price - entry_fill_price) x
            # quantity``; the exact limb computes ``total - entry_fill_price x
            # quantity``. Those are not the same expression under a finite
            # context -- Decimal distributivity fails -- so expressing this one
            # as the other would move figures the eight close tests in
            # ``test_risk_manager.py`` pin.
            pnl = position.unrealized_pnl(exit_price) - fee.amount
            proceeds = self.free_quote + position.quantity * exit_price - fee.amount
        else:  # pragma: no cover - refused above
            # A REAL BRANCH, not an ``assert``, which vanishes under -O. It is
            # unreachable today and deliberately kept: it is what makes a future
            # reordering of the guards fail loudly here instead of raising
            # ``UnboundLocalError`` two lines down.
            raise ValueError(_NO_EXIT_VALUE)
        _require_aware("now", now)

        self.free_quote = proceeds
        self.record_realised_pnl(pnl, now=now)
        # LAST, because it is the only irreversible step: nothing revisits a
        # symbol that has left `positions`.
        self._note_closed_dust(position, now=now)
        del self.positions[symbol]

        return pnl

    def book_partial_exit(
        self,
        symbol: str,
        *,
        order_id: str,
        quantity: Decimal,
        quote_total: Decimal,
        fee: Fee,
        now: datetime,
        credit: bool = True,
    ) -> PartialExitBooking:
        """Book ONE EXECUTED PART of ``symbol``'s exit, realise its figure, and leave the rest held. R-OH (1), R-OH-1 (1).

        **THE ONE LEDGER OPERATION FOR A PARTLY EXECUTED EXIT, used by every site that meets
        one**: the reconciliation driver (a protective leg that expired short), the executor's
        own sale (Site A and Site B) and the boot. Returns a :class:`PartialExitBooking`: the
        part's NET proceeds (``quote_total - fee.amount``), the share of the entry cost it was
        allocated, and the realised figure it booked, their difference.

        **ANNOTATED AT M5o P167 (R-OH-1 (1)): IT NOW BOOKS A REALISED FIGURE, AND P166's "IT
        BOOKS NO REALISED P&L" IS NO LONGER TRUE.** P166 accumulated the cost basis (charter
        section 16, reading 4) and booked one figure at the last exit; the owner ruled
        allocation, *"so the daily-loss limit never sees a realised loss later than it
        occurred"*. The part credits its cash, realises ``net - share`` through
        :meth:`record_realised_pnl` on the day of ``now``, and reduces
        :attr:`~trading_bot.core.models.Position.quantity` by exactly ``quantity``. **The share
        is** ``entry cost x quantity / (position quantity + exited_quantity)`` **quantised UP to
        1E-8**, the one quotient the ledger admits, and **the LAST exit takes** ``entry cost -
        exited_cost`` **exactly** (:meth:`_realised_from_total`), never a quotient, so the
        parts and the last exit sum to the whole-trade figure to the last digit. Rounding UP
        overstates a part's cost by less than a quantum and so errs toward a larger loss, the
        direction a loss limit may err in; the share is clamped to the cost left, so the last
        exit is never given a negative cost.

        **IT NEEDS THE COST BASIS FOR THE FIGURE, NOT FOR THE PART.** P167 made a position with no
        ``entry_fill_price`` REFUSE the part; **ANNOTATED AT M5o P168 (R-OH-2 (1)): THAT IS NO
        LONGER TRUE.** The owner's ruling: *"A part whose entry cost is unknown becomes a pending
        part-booking carrying the leg's fills; the remainder sale proceeds; the booking completes
        when the entry settles."* Such a part credits its cash, leaves the quantity and joins
        :attr:`~trading_bot.core.models.Position.pending_parts`, and :meth:`complete_pending_parts`
        books its figure when the cost is known.

        **``credit=False`` IS THE BOOT'S**, as for :meth:`book_restored_exit`: ``free_quote`` was
        seeded from the venue after the fill, so the cash is already in it and crediting it
        again would count the part twice (``M5l-108``). The quantity, the allocation, the
        realised figure and the order id are written either way; the boot passes the fill's own
        time as ``now`` (R4) and books in ascending fill time.

        **A PART IS BOOKED ONCE.** ``order_id`` is recorded on the position, and a second call
        with the same id is refused, because the same expired leg is read again on every pass
        until the remainder is sold.

        **Refused before anything is written**, in this order: a fee not in :attr:`quote_asset`
        (:class:`FeeUnresolvableError`), a symbol not held (:class:`PositionNotHeldError`), a
        position that is not long, an order id already booked, a quantity not strictly between
        zero and the position's (the part that empties a position is a close, never a part), a
        quote total not above the fee, a naive ``now``, a position with no cost basis. Then the
        credit goes first because ``free_quote`` carries ``ge=0`` (:meth:`close_position`'s own
        ordering), the accrual second, and the position's own update LAST; the residual is
        :meth:`close_position`'s, a failed accrual after the credit, accepted for the same
        reason.

        :raises FeeUnresolvableError: ``fee`` is not in :attr:`quote_asset`.
        :raises PositionNotHeldError: ``symbol`` is not held.
        :raises ValueError: any of the other refusals above.
        """
        if fee.asset != self.quote_asset:
            raise FeeUnresolvableError(
                f"book_partial_exit takes a fee in {self.quote_asset}; given {fee.amount} "
                f"{fee.asset}, and there is no converter"
            )
        position = self.positions.get(symbol)
        if position is None:
            raise PositionNotHeldError(
                f"book_partial_exit was asked about {symbol}, which this portfolio does not "
                "hold; nothing was written"
            )
        if position.side is not PositionSide.LONG:
            raise ValueError(
                f"{symbol} is not long, and a partial exit is modelled for a long position "
                "only; nothing was written"
            )
        if order_id in position.booked_exit_order_ids:
            raise ValueError(
                f"{symbol}'s order {order_id} is already booked as a part; nothing was written"
            )
        if not Decimal(0) < quantity < position.quantity:
            raise ValueError(
                f"{symbol}'s part of {quantity} is not strictly between zero and the position's "
                f"{position.quantity}; the part that empties a position is a close, and "
                "nothing was written"
            )
        net = quote_total - fee.amount
        if net <= 0:
            raise ValueError(
                f"{symbol}'s part brought in {quote_total} against a fee of {fee.amount}; a "
                "sale cannot cost more than it received, and nothing was written"
            )
        _require_aware("now", now)
        if self._entry_cost_or_none(position) is None:
            # M5o P168 (R-OH-2 (1)): THE ENTRY COST IS UNKNOWN, so the part is booked in two steps.
            # The cash and the quantity go in now (the balance rose, and the remainder is what is
            # left to sell); the realised figure waits in `pending_parts` for
            # `complete_pending_parts`, which the entry settlement triggers.
            if credit:
                self.free_quote = self.free_quote + net
            position.record_pending_part(order_id=order_id, quantity=quantity, net_quote=net)
            self._notify_exit()
            return PartialExitBooking(net=net, cost=None, realised=None)
        share = self.part_cost_share(position, quantity)
        realised = net - share
        if credit:
            self.free_quote = self.free_quote + net
        self.record_realised_pnl(realised, now=now)
        position.record_partial_exit(
            order_id=order_id, quantity=quantity, net_quote=net, cost=share
        )
        self._notify_exit()
        return PartialExitBooking(net=net, cost=share, realised=realised)

    def complete_pending_parts(
        self, symbol: str, *, now: datetime
    ) -> tuple[PartialExitBooking, ...]:
        """Book the realised figure of every pending part of ``symbol``, now its cost is known. R-OH-2 (1).

        The pending parts are completed IN THE ORDER THEY WERE SOLD, each against
        :meth:`part_cost_share` of the cost as it stands, so the shares and the last exit's exact
        remainder still sum to the whole trade. Each figure lands on the day of ``now``: the loss
        was not knowable earlier. Returns one :class:`PartialExitBooking` per part (none when
        nothing is pending).

        **Refused before anything is written** when the cost is still unknown (the
        :meth:`_entry_cost` refusal), for a symbol not held, and for a naive ``now``. The ledger
        and the position are written part by part, the accrual first and the position's own
        update second, so an interrupted pass leaves the remaining parts pending and retried.

        :raises PositionNotHeldError: ``symbol`` is not held.
        :raises ValueError: the cost basis is unknown, or ``now`` is naive.
        """
        position = self.positions.get(symbol)
        if position is None:
            raise PositionNotHeldError(
                f"complete_pending_parts was asked about {symbol}, which this portfolio does not "
                "hold; nothing was written"
            )
        return self._complete_parts(position, now=now)

    def _complete_parts(
        self, position: Position, *, now: datetime
    ) -> tuple[PartialExitBooking, ...]:
        """:meth:`complete_pending_parts` for a position in hand, which may be a detached basis."""
        if not position.pending_parts:
            return ()
        _require_aware("now", now)
        self._entry_cost(position)  # refuses before any write while the cost is unknown
        done: list[PartialExitBooking] = []
        for part in position.pending_parts:
            share = self.part_cost_share(position, part.quantity)
            realised = part.net_quote - share
            self.record_realised_pnl(realised, now=now)
            position.complete_part(order_id=part.order_id, cost=share)
            done.append(PartialExitBooking(net=part.net_quote, cost=share, realised=realised))
        return tuple(done)

    def close_dust(self, symbol: str, *, now: datetime) -> Decimal:
        """Close a position whose remainder is DUST: book the realised figure, send nothing. R-OH (3).

        **NO TRADE IS INVENTED, AND NOTHING IS CREDITED.** The remainder is below the venue's
        minimum notional or lot step, so it cannot be sold; the position leaves the portfolio
        and its realised P&L is booked as ``-(entry cost - exited_cost)``, the dust's cost
        being the EXACT remainder of the entry cost the parts were not allocated, a loss
        (ANNOTATED AT M5o P167, R-OH-1 (1): it read ``exited_net_quote - entry cost`` under the
        accumulated basis, and the parts' proceeds are now realised as each part is booked).
        Only a position that has ALREADY exited in parts
        can be closed this way: dust is what is left of an exit, and a position that has sold
        nothing is not dust, whatever it is worth.

        Returns the realised P&L. The dust's quantity is the position's quantity at the call;
        the caller reads it before and records it (the ``close_dust_booked`` line), because the
        position is deleted here and the store keeps no trade history.

        **Nothing is written until everything that can fail has run**, and the deletion is
        last, as in :meth:`close_position`. A position with no cost basis is refused by
        :meth:`_realised_from_total` and stays, so the dust is never closed against an unknown
        entry.

        :raises PositionNotHeldError: ``symbol`` is not held.
        :raises ValueError: the position has not exited in parts; ``now`` is naive; or the cost
            basis is unknown.
        """
        position = self.positions.get(symbol)
        if position is None:
            raise PositionNotHeldError(
                f"close_dust was asked about {symbol}, which this portfolio does not hold; "
                "nothing was written"
            )
        if position.exited_quantity <= 0:
            raise ValueError(
                f"{symbol} has sold nothing, so its quantity is a position and not the dust of "
                "an exit; nothing was written"
            )
        _require_aware("now", now)
        self._complete_parts(position, now=now)
        pnl = self._realised_from_total(position, Decimal(0))
        self.record_realised_pnl(pnl, now=now)
        self._note_closed_dust(position, now=now)
        del self.positions[symbol]
        return pnl

    def book_restored_exit(
        self,
        position: Position,
        *,
        exit_quote_total: Decimal,
        fee: Fee,
        filled_at: datetime,
    ) -> Decimal:
        """Book an exit that filled while the bot was down: the LEDGER only.

        Returns the realised P&L, net of ``fee``, exactly as
        :meth:`close_position` computes it -- through :meth:`_realised_from_total`
        and the same fee subtraction, never a second copy of that arithmetic.

        **NO CREDIT, and that is the whole difference from
        :meth:`close_position`.** At boot :attr:`free_quote` is seeded from the
        venue's own balance, read after the fill, so the proceeds are already in
        it; crediting them again would count the exit twice (``M5l-108``).

        **Booked to the FILL's UTC day, by the project owner's R4.**
        ``filled_at`` is the venue's fill time, and :meth:`record_realised_pnl`
        rolls and accrues against it as it would against a live booking. A
        caller booking several must do so in ascending ``filled_at``.

        **The position is not in the book, and must not be.** It is the exit of
        a position the venue has already closed; one held here would be booked
        and still counted. So a ``position`` whose symbol is held is refused.

        **Nothing is written until everything that can fail has run**, as in
        :meth:`close_position`: the fee's asset, the symbol, the aware time and
        the arithmetic all run first, and the one write is the accrual.

        :raises FeeUnresolvableError: ``fee`` is not in :attr:`quote_asset`.
        :raises ValueError: the symbol is held; ``filled_at`` is naive; or the
            position has no ``entry_fill_price``, as :meth:`_realised_from_total`
            states.
        """
        if fee.asset != self.quote_asset:
            raise FeeUnresolvableError(
                f"book_restored_exit takes a fee in {self.quote_asset}; given {fee.amount} "
                f"{fee.asset}, and there is no converter"
            )
        if position.symbol in self.positions:
            raise ValueError(
                f"book_restored_exit: {position.symbol} is held; a restored exit belongs to "
                "a position the venue has already closed, and booking one still held would "
                "count it twice"
            )
        _require_aware("filled_at", filled_at)
        self._complete_parts(position, now=filled_at)  # R-OH-2 (1), on the detached basis
        pnl = self._realised_from_total(position, exit_quote_total) - fee.amount
        self.record_realised_pnl(pnl, now=filled_at)
        # The position was never restored (the venue closed it while the bot was down), so its
        # held has not been derived; derive it now so the sub-step its fee left is recorded.
        self._derive_held(position)
        self._note_closed_dust(position, now=filled_at)
        return pnl

    def part_cost_share(self, position: Position, quantity: Decimal) -> Decimal:
        """The share of ``position``'s entry cost a part of ``quantity`` is allocated. R-OH-1 (1).

        **PURE, AND THE ONE PLACE THE SHARE IS COMPUTED**: :meth:`book_partial_exit` books with
        it and the boot's decide phase calls it on the position it would restore, so a part whose
        entry cost is unknown is refused BEFORE anything is written (the boot's apply phase
        cannot refuse). ``entry cost x quantity / quantity bought``, quantised UP to the ledger's
        ``1E-8``, then clamped to the cost the parts have not yet been allocated, so the last
        exit's exact remainder is never negative. The one quotient the ledger admits.

        :raises ValueError: the cost basis is unknown (:meth:`_entry_cost`).
        """
        entry_cost = self._entry_cost(position)
        left = entry_cost - position.exited_cost
        bought = position.quantity + position.exited_quantity
        return min(
            (entry_cost * quantity / bought).quantize(_COST_QUANTUM, rounding=ROUND_CEILING),
            left,
        )

    def has_cost_basis(self, position: Position) -> bool:
        """Whether ``position`` has a cost basis to book against: the question, not a test copy.

        **M5o P168 (R-OH-2 (2)).** The boot asks it before it closes a remainder as dust, so a
        cost it cannot read HOLDS the symbol and does not close against a guess. It asks
        :meth:`_entry_cost_or_none`, the one place the cost is derived, and does not repeat its
        comparison: ``test_bookability_criterion_census`` holds that comparison to one site.
        """
        return self._entry_cost_or_none(position) is not None

    def _entry_cost_or_none(self, position: Position) -> Decimal | None:
        """:meth:`_entry_cost`, or ``None`` when the cost basis is unknown (its one refusal).

        **ASKS THE ENFORCER AND DOES NOT COPY ITS TEST.** The tree keeps one site for the
        ``entry_fill_price`` comparison and ``test_bookability_criterion_census`` holds it
        there; a second ``is None`` here is the copy that census exists to refuse.
        """
        try:
            return self._entry_cost(position)
        except ValueError:
            return None

    def entry_fee_in_quote(self, position: Position) -> Decimal:
        """The entry commission paid in the QUOTE asset, or zero. H3, R-OE.

        **Only a fee whose asset IS the quote asset is summed.** A base-asset fee is recorded and
        changes no figure here (H4 nets it into the quantity), and a third-asset fee is recorded
        and changes none (R-OC marks the trade unmeasured). Adding either to a quote-denominated
        cost would succeed silently and write a plausible wrong number, which is the failure the
        money rule's denomination invariant exists to refuse. A position whose fees were never
        recorded (``None``) contributes zero and books gross, saying so on its line.
        """
        if position.entry_fees is None:
            return Decimal(0)
        return sum(
            (fee.amount for fee in position.entry_fees if fee.asset == self.quote_asset),
            Decimal(0),
        )

    def unmeasured_entry_fee_assets(self, position: Position) -> tuple[str, ...]:
        """The assets among the entry fees that are neither the base nor the quote asset. R-OC.

        A non-empty tuple says this trade's net P&L is UNMEASURED. The base asset is the symbol
        without its quote-asset suffix; a symbol that does not end in the quote asset cannot be
        classified, and then EVERY non-quote fee asset is reported, which is the cautious
        direction (an extra mark costs a reader a second look; a missing one hides a fee the
        ledger did not subtract).
        """
        if position.entry_fees is None:
            return ()
        base = (
            position.symbol.removesuffix(self.quote_asset)
            if position.symbol.endswith(self.quote_asset)
            else None
        )
        assets = {fee.asset for fee in position.entry_fees}
        return tuple(sorted(asset for asset in assets if asset not in {base, self.quote_asset}))

    def _entry_cost(self, position: Position) -> Decimal:
        """The WHOLE entry's cost in the quote asset: the venue's own total, else a product.

        **The entry term of every realised figure and the base every part's share is a fraction
        of** (R-OH-1 (1)). The venue's ``entry_quote_total`` when the position carries one;
        otherwise ``entry_fill_price x (quantity + exited_quantity)``, the quantity BOUGHT,
        which is the remainder plus every part already sold. Checked for the cost basis first,
        and refused when it is unknown, for the reason :meth:`_realised_from_total` states.

        **PLUS THE ENTRY COMMISSION PAID IN THE QUOTE ASSET (H3, R-OE).** It is added here, in
        the one place the cost is derived, so every consumer takes it without a second site to
        forget: the whole close, the deferred booking, each part's share, the dust close, and
        the restored exit. Allocated per part like the rest of the cost, so the parts and the
        last exit sum to the whole trade to the last digit.

        :raises ValueError: :attr:`~trading_bot.core.models.Position.entry_fill_price` is
            ``None``.
        """
        if position.entry_fill_price is None:
            raise ValueError(
                f"{position.symbol} has no entry_fill_price, so its cost basis is unknown and "
                "realised P&L cannot be booked. The requested entry_price is NOT a substitute; "
                "see Position.unrealized_pnl for the three states this value conflates"
            )
        if position.entry_quote_total is not None:
            return position.entry_quote_total + self.entry_fee_in_quote(position)
        return position.entry_fill_price * (
            position.quantity + position.exited_quantity
        ) + self.entry_fee_in_quote(position)

    def _realised_from_total(self, position: Position, gross: Decimal) -> Decimal:
        """Realised P&L from the venue's own exit quote total.

        **The mirror of :meth:`~trading_bot.core.models.Position.unrealized_pnl`
        with the exit-side multiplication removed.** That method computes
        ``(price - entry_fill_price) x quantity`` and therefore needs a unit
        price; this takes the quote total directly, so the exit side
        contributes no arithmetic of ours at all -- ``gross`` is the number the
        venue reported, used as it arrived.

        **The side convention is DUPLICATED from ``unrealized_pnl`` and is
        pinned by a test rather than by structure.** It cannot be shared:
        ``unrealized_pnl`` lives on ``Position``, takes a price, and is the
        fallback path's own expression, so calling it here would reintroduce
        the very division this method exists to avoid.
        ``test_both_paths_agree_when_the_division_is_exact`` is what reports a
        drift between the two conventions, and it is the reason the duplication
        is recorded here rather than left for a reader to find.

        **THE ENTRY TERM IS THE ENTRY'S OWN QUOTE TOTAL WHEN THE POSITION HAS ONE**
        (P-3h, the owner's P92-6): ``position.entry_quote_total``, the venue's
        ``cummulativeQuoteQty`` for the entry, used as it arrived -- so both
        terms are the venue's and the realised figure is exact, at the venue's
        exponent. **Only when it is absent does this fall back to
        ``entry_fill_price x quantity``**, which is a QUOTIENT: ``Order.
        average_price`` is ``cummulativeQuoteQty / executedQty``, our own
        division, and MEASURED a multi-price entry makes it a 28-digit number
        whose product carries exponent -24 (``M5l-209``). In production the
        total is absent only for a position built without one, since a price
        implies a total (``to_order``); the fallback keeps every such
        position bookable exactly as it was.

        :raises ValueError: :attr:`entry_fill_price` is ``None`` -- the same
            refusal ``unrealized_pnl`` makes, on the same three states it
            conflates, for the same reason: the cost basis is unknown and the
            requested ``entry_price`` is not a substitute. **Checked before
            the total is read**, so a position with a total and no price is
            still refused, as ``classify_bookability``'s cost-basis fact
            already refuses it.
        """
        entry_cost = self._entry_cost(position)
        if position.side is PositionSide.LONG:
            # R-OH-1 (1): the parts have each realised their own figure against their own share
            # of the entry cost, so the LAST exit takes the EXACT remainder, ``entry_cost -
            # exited_cost``, and no quotient. For a position that sold no part ``exited_cost``
            # is zero and this is ``gross - entry_cost`` as it always was.
            return gross - (entry_cost - position.exited_cost)
        if position.exited_quantity > 0:
            raise ValueError(
                f"{position.symbol} has exited in parts, and a partial exit is modelled for a "
                "long position only; this ledger will not guess a short's"
            )
        if position.side is PositionSide.SHORT:
            return entry_cost - gross
        return Decimal(0)

    def equity(self, marks: Mapping[str, Decimal]) -> Decimal:
        """Total portfolio value in the quote currency.

        **Three terms, not two.** Free quote balance, **plus** the
        mark-to-market value of every open position, **plus** the
        mark-to-market value of every unmanaged base holding -- the definition
        ``size_position`` documents, and the difference between "2% of equity
        per position" meaning a stable size and one that shrinks as capital
        deploys.

        **The third term is easy to miss and this docstring used to omit it.**
        An unmanaged holding is counted for the reason the body's own comment
        gives: it is the account's rather than the bot's, but it is still the
        account's value, and equity is the denominator of every sizing decision
        and of the daily-loss threshold.

        Note the asymmetry with the boot step that records one.
        ``engine.modes._snapshot_unmanaged_holdings`` stores ``balance.total``
        into :attr:`unmanaged_holdings`, which is what this sums, while
        deciding materiality on ``balance.free``. Both are right and they
        answer different questions: equity asks what the account **owns**,
        where dust asks what it could **sell**.

        ``marks`` must price every open position **and every unmanaged
        holding** -- :meth:`marked_symbols` returns exactly that union, which is
        why it exists. A missing mark raises rather than defaulting to the entry
        price or to zero: both would silently misstate equity, and equity is the
        denominator of every sizing and daily-loss decision. The caller (the
        manager) checks first and turns the condition into a representable
        refusal, so these raises are a contract violation, not a market state.

        Raises:
            ValueError: if an open position cannot be marked, if an unmanaged
                holding cannot be marked, or if a position is not ``LONG``.
        """
        total = self.free_quote
        for position in self.open_positions:
            if position.side is not PositionSide.LONG:
                raise ValueError(
                    f"cannot value a {position.side.value} position in {position.symbol}: "
                    "spot holdings are long-only"
                )
            mark = marks.get(position.symbol)
            if mark is None:
                raise ValueError(
                    f"no mark price for open position {position.symbol}; equity is unknown"
                )
            if position.pending_booking_in_balance:
                # R-OG: a position restored at boot with its sale owed to the books. The
                # base is SOLD and its proceeds are in `free_quote` already (the boot seeded
                # the balance after the sale), so counting its mark as well would count the
                # same money twice -- sizes too large and a daily-loss threshold too generous,
                # the two dangers the equity docstring names. The mark was still required.
                continue
            total += position.quantity * mark
        for symbol, quantity in self.unmanaged_holdings.items():
            # An unmanaged holding is the account's, not the bot's, but it is
            # still the account's value -- and equity is the denominator of
            # every sizing decision and of the daily-loss threshold.
            mark = marks.get(symbol)
            if mark is None:
                raise ValueError(f"no mark price for unmanaged holding {symbol}; equity is unknown")
            total += quantity * mark
        return total

    # -- daily realised P&L -------------------------------------------------
    def realised_today(self, now: datetime) -> Decimal:
        """Realised P&L for the UTC day containing ``now``. Negative is a loss.

        **Derived, never assigned.** A ledger whose :attr:`pnl_date` has gone
        stale reads as zero for the new day without being rewritten, so this is
        a read in the sense the port docstring claims: it cannot change what a
        later caller sees. Resetting belongs to :meth:`record_realised_pnl`,
        which is a write already, and which is what a bot that trades nothing
        overnight never reaches -- so the derivation, not the reset, is what
        releases yesterday's daily-loss halt.

        Zero is returned only for a **later** day. A ``now`` that has moved
        backwards still reads the recorded figure: answering zero there would
        hide a booked loss from the daily-loss check and permit an entry the
        account is halted for.
        """
        # FIRST, and unconditionally: `_utc_day` is what rejects a naive `now`,
        # and `or` short-circuits. Inlined into the condition below it would be
        # skipped whenever the ledger is absent -- so a naive value would pass
        # silently on exactly the path a fresh process takes. MEASURED: writing
        # it that way failed `test_naive_datetime_is_rejected`.
        today = _utc_day("now", now)
        ledger = self.ledger
        # The `ledger is None` limb is mypy narrowing, not a second predicate:
        # `_ledger_is_stale` already answers True for None. A real branch
        # rather than an `assert`, which vanishes under -O.
        if ledger is None or _ledger_is_stale(ledger, today):
            return Decimal(0)
        return ledger.realised_pnl

    def record_realised_pnl(self, amount: Decimal, *, now: datetime) -> None:
        """Accrue ``amount`` of realised P&L into the day containing ``now``.

        Called by execution when a position closes. Negative for a loss.

        **This is the only place the day rolls**, and the roll is lazy rather
        than scheduled: a bot that trades nothing overnight would otherwise
        carry yesterday's halt into a new day with nothing to poke it.
        :meth:`realised_today` reaches the same outcome on the read side
        without writing, by deriving it -- which is what makes it usable here
        as the base this accrual adds to, so the roll's effect has one
        expression rather than two. Note the consequence: a public read is
        load-bearing for a write, so a side effect added to
        :meth:`realised_today` would break both.

        **Nothing is written until everything that can fail has run.** The
        addition raises on a ``float``, a ``numpy.float64`` or a ``str``
        operand, and the assignment raises on a non-finite result -- ``Money``
        rejects those independently of the float guard. Both run first, so a
        failed accrual leaves the ledger exactly as it was. Committing the roll
        first, as this method did until M5b, left a zeroed new day that nothing
        was ever booked into: the previous day's realised facts destroyed by a
        write that then failed.

        ``pnl_date`` moves **only** when the ledger is stale. Assigning it
        unconditionally would back-date on a ``now`` that has moved backwards,
        which is the defect :func:`_ledger_is_stale` exists to prevent.

        **THE INVARIANT IS CONSTRUCTION-BEFORE-ASSIGNMENT. It read "ONE
        ASSIGNMENT, AND THAT IS THE M5h CHANGE" until this commit, and that is
        now false** -- a roll writes three attributes. Amended rather than
        deleted, because the reason the single assignment existed still governs
        what replaced it.

        **What the single assignment prevented.** This method once wrote
        ``realised_pnl`` and then, conditionally, ``pnl_date`` -- two
        ``STORE_ATTR`` bytecodes with no suspension point between them, but
        interruptible all the same. Between them the object held **a new total
        under a stale date**, and :meth:`realised_today` reads exactly that pair:
        it would have reported a booked loss as zero, released the daily-loss
        halt, and permitted an entry on a halted account. Collapsing the two
        into one ``Ledger`` made that intermediate state unrepresentable rather
        than merely unlikely.

        **Why three assignments do not reopen it.** The hazard was never
        arithmetic; it was that a READER could observe a half-written pair.
        ``realised_today`` and ``daily_loss_exceeded`` read :attr:`ledger`
        alone, and :attr:`ledger` is still written by ONE assignment of ONE
        frozen value. :attr:`daily_history` and :attr:`lifetime_realised` are
        read by nothing on the decision path, so an observer between those two
        writes sees nothing it acts on.

        **So the rule that binds is the one `CLAUDE.md` states generally: the
        fallible step precedes the irreversible one.** Every construction that
        can raise -- the new ``Ledger``, the ``DaySummary``, the pruned mapping
        -- completes BEFORE any attribute is written. A failure therefore leaves
        the portfolio exactly as it was, which is the property the single
        assignment was protecting all along.

        **The roll's push is guarded on the OUTGOING LEDGER, not on ``rolled``.**
        ``_ledger_is_stale`` answers ``True`` for ``ledger is None``, which is
        the first accrual of a fresh portfolio -- a roll with no outgoing day to
        preserve. Pushing there would write a history entry for a day that never
        accrued anything.
        """
        today = _utc_day("now", now)
        ledger = self.ledger
        rolled = _ledger_is_stale(ledger, today)
        total = self.realised_today(now) + amount
        # Not stale => keep the day the ledger already covers. `ledger is not
        # None` is mypy narrowing: `rolled` is True whenever it is None.
        covered = ledger.pnl_date if ledger is not None and not rolled else today
        # THE DAY BEING LEFT BEHIND, or `None` when there is none. A first-ever
        # accrual is `rolled` with nothing outgoing; see the docstring.
        outgoing = ledger if rolled and ledger is not None else None
        # A roll starts the new day's count at THIS booking; otherwise it
        # continues the day the ledger already covers. Keyed on `rolled` alone:
        # an outgoing day being present says which day is ENDING, never how the
        # new one begins, and conflating the two continued the old count into
        # the new day. `ledger is None` is mypy narrowing -- `rolled` is True
        # whenever it is None -- exactly as the `covered` line above.
        counted = 1 if rolled or ledger is None else 1 + ledger.trades_count

        # -- CONSTRUCT. Everything below can raise; nothing above is written. --
        new_ledger = Ledger(realised_pnl=total, pnl_date=covered, trades_count=counted)
        history: dict[date, DaySummary] | None = None
        lifetime: Money | None = None
        if outgoing is not None:
            history = _pruned_history(
                {
                    **self.daily_history,
                    outgoing.pnl_date: DaySummary(
                        realised=outgoing.realised_pnl, trades_count=outgoing.trades_count
                    ),
                }
            )
            lifetime = (self.lifetime_realised or Decimal(0)) + outgoing.realised_pnl

        # -- ASSIGN. The ledger goes LAST, because it is the one the decision
        # path reads: an observer between the two writes above sees history
        # that nothing consults, where one that saw a half-updated ledger
        # would act on it.
        if history is not None:
            self.daily_history = history
            self.lifetime_realised = lifetime
        self.ledger = new_ledger

    @staticmethod
    def _binding_stop(position: Position) -> Decimal | None:
        """The stop that actually protects ``position``, or ``None`` if none does.

        **Committed risk prices off what RESTS AT THE VENUE.** That is the rule;
        the set of resting levels is a consequence of it rather than a
        preference. Q-C section 3 fixes the order list at three legs -- the
        working ``LIMIT``, the ``STOP_LOSS`` and the ``TAKE_PROFIT`` -- so today
        that set is exactly ``{stop_loss}``. When venue-side trailing lands, a
        trailing level starts resting and becomes eligible here **without
        re-opening this decision**.

        ``trailing_stop`` is therefore excluded, and the exclusion is about
        where the level lives rather than about which is nearer. It is written
        by ``RiskManager.advance_trailing_stop`` and read by ``should_exit``;
        nothing places or amends an order for it, and Q-C section 5 retains the
        field "pending the trailing milestone".

        **The asymmetry with ``should_exit`` is deliberate: the two answer
        different questions.** ``should_exit`` asks whether to exit *now*, so it
        prefers the trail, which is the level a live bot would act on.
        ``_binding_stop`` asks what happens if the bot **stops running** -- and
        only the second is what committed risk means. A trailed position whose
        process dies is protected at ``stop_loss``, not at the trail.

        This supersedes the earlier reasoning that reading ``stop_loss``
        directly "would price off a level no longer operative and OVERSTATE".
        That is correct about its mechanism and wrong about this system: it
        assumed the trailing level is operative, and it landed before the design
        that would make it so. Overstating is also the error this codebase
        chooses -- Q-C section 7: the error that refuses an entry costs a missed
        trade, the error that trusts a stop that is not there costs the
        position.

        **Q-C section 7's site-3 defect is NOT closed here.** A position whose
        *requested* ``stop_loss`` was found not to be resting still prices off
        it, because that level is non-``None`` by definition -- that is how the
        divergence was detected. Its discriminator is ``protection``, not level
        selection, and closing it remains M5d's.
        """
        return position.stop_loss

    def committed_risk(self, marks: Mapping[str, Decimal]) -> tuple[Decimal, int]:
        """Forward loss already committed by resting stops, and what could not be priced.

        Returns ``(total, uncomputable_count)``. ``total`` is negative or zero.

        **Mark-to-stop, never entry-to-stop**, and the reason is basis coherence
        rather than magnitude. The daily-loss check already compares two
        quantities: realised P&L measured *from the start of today to now*, and
        a percentage of equity measured *as of now*. ``(binding_stop - mark)``
        measures *from now, forward to the stop* -- the same anchor, so the
        comparison stays at two bases. ``(binding_stop - entry)`` would measure
        from whenever the position opened, a third window that can span days.
        It would also double-count: the entry-to-mark move is already unrealised
        P&L, so ``equity(now)`` has already reduced the threshold by
        ``limit_percent`` of it on the right-hand side, and entry-to-stop would
        put the same move on the left at full weight. The overlap is
        ``1 + limit_percent``, not ``2x``.

        **An uncomputable position is counted, not silently zeroed.** A position
        whose forward risk cannot be priced contributes ``0`` to a sum, which
        tells the caller that an unprotected position carries *no* forward risk
        -- the exact inverse of the truth. So the count comes back beside the
        total and the caller refuses on it. Whether a non-zero count *should*
        refuse is policy, and lives in the risk manager: this object holds no
        config and does not know whether stops are enabled.
        """
        total = Decimal(0)
        uncomputable = 0
        for position in self.open_positions:
            stop = self._binding_stop(position)
            mark = marks.get(position.symbol)
            if stop is None or mark is None or position.protection not in _TRUSTED_PROTECTION:
                uncomputable += 1
                continue
            # min(0, ...) so a stop already better than the mark commits nothing.
            # Long-only by construction: `equity` raises on any other side.
            total += min(Decimal(0), (stop - mark) * position.quantity)
        return total, uncomputable

    def daily_loss_exceeded(
        self,
        *,
        limit_percent: Decimal,
        equity: Decimal,
        now: datetime,
        committed: Decimal,
    ) -> bool:
        """Whether today's realised loss *plus committed risk* has breached the cap.

        An account 4% down realised, holding a position whose resting stop
        commits another 2%, is not "4% down" for the purposes of a 5% cap. A
        limit that counted only money already gone would break its own promise
        **structurally**: it would permit opening position N+1 while position
        N's committed loss was still unbooked, and it would do so on a perfect
        feed rather than merely under polling.

        ``committed`` is supplied rather than computed, for the same reason
        ``equity`` is: both are derived from the same ``marks`` mapping by the
        caller, and computing one here while taking the other as an argument
        was the asymmetry that made ``committed_risk`` run twice per
        evaluation. The caller keeps the uncomputable *count* from that one
        computation and checks it upstream, before the limits are consulted at
        all, because an inability to compute is not a limit's verdict.

        ``equity`` is the value *now*, not at the start of the day. That is a
        deliberate approximation with a known direction: after a 5% loss equity
        is 95% of where it started, so a 5% cap sits at 4.75% of the original
        and the halt fires marginally **early**. Erring early is the correct
        posture for a loss limit -- the alternative approximation errs late,
        which is the one that costs money. Exact start-of-day semantics would
        require the ledger to be handed mark prices at the day roll, which can
        fall when no signal is in flight.

        The :attr:`ledger` is untouched by any of this. The committed term lives
        in the check, never in the ledger -- which is what keeps the ledger
        matching an exchange statement.
        """
        threshold = -(equity * limit_percent / _PERCENT)
        return self.realised_today(now) + committed <= threshold

    # -- cooldown -----------------------------------------------------------
    def start_cooldown(self, symbol: str, *, now: datetime, minutes: int) -> None:
        """Block new entries in ``symbol`` for ``minutes`` after ``now``.

        Called by execution when a position closes -- the "do not immediately
        re-enter what just stopped you out" rule. ``minutes == 0`` is a
        supported configuration and records nothing, so no entry is ever blocked
        by a zero-length window.
        """
        _require_aware("now", now)
        if minutes <= 0:
            return
        self.cooldown_until[symbol] = now + timedelta(minutes=minutes)

    def cooldown_expiry(self, symbol: str) -> datetime | None:
        """When ``symbol``'s cooldown ends, or ``None`` if it is not cooling down."""
        return self.cooldown_until.get(symbol)

    def in_cooldown(self, symbol: str, now: datetime) -> bool:
        """Whether ``symbol`` is still cooling down at ``now``.

        Expiry is lazy -- a comparison, not a sweep. There is no timer to run
        and no task to leak, and the number of stale keys is bounded by the
        number of symbols traded.
        """
        _require_aware("now", now)
        expiry = self.cooldown_until.get(symbol)
        return expiry is not None and now < expiry
