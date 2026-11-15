"""What became of each durable record's order list while the bot was down -- PURE.

P-3k's boot classifier, C31 of the owner's P78 rulings. The boot (C32) reads
the venue, hands the answers here, and acts on what comes back; nothing in
this module performs I/O, reads a clock or writes anything. Two calls split
the work around the reads:

* :func:`reads_needed` says which orders to GET -- by the VENUE ``orderId`` of
  each matched list's legs, the owner's Q10(b) -- and which records are
  already refused without a read.
* :func:`classify` returns exactly one decision per record and per pending
  placement, from the lists, the orders read, the balances and the symbol
  filters.

:func:`refuse_disabled` is the owner's R5, separate because it needs nothing
from the venue and runs before any venue call.

**MATCHING IS :func:`~trading_bot.execution.resolution.resolve_placement`'S,
WITH ONE ROW STRICTER.** A record's list is found by the list id we derive
from its seeds, never by a remembered one. Several matches refuse the boot
here even when exactly one is live, where ``resolve_placement`` would answer
``PLACED_LIVE``: the prompt that ordered this module rules "several match" a
refusal outright, and at boot a refusal costs a restart rather than a trade.

**EVERY LEG IS READ, NOT ONLY THE WORKING LEG.** The owner's Q11 refuses the
boot on a partial execution of ANY leg (**ANNOTATED AT M5o P166, H5: except one
terminal protective leg whose part can be booked, the table's annotation below**), and a live list's protective leg can
only be seen partly filled by reading it. So a live record costs one GET per
leg, not the one the P77 specification's boot table (S3) listed
(``M5l-123``).

**THE DECISION TABLE**, per matched list. "0 executed" is ``filled_quantity ==
0``; "FILLED" is status ``FILLED`` with ``filled_quantity`` equal to the
record's quantity. Anything not listed refuses the boot.

====================================  ========================================
list and legs                         decision
====================================  ========================================
no list carries our id                record: ``RefuseBoot`` (Q6(a));
                                      pending placement: ``DropNotPlaced``
several carry it                      ``RefuseBoot``
leg ids differ from those we derive   ``RefuseBoot``
a leg was not read                    ``RefuseBoot``
live; working FILLED; protective      ``Restore``
legs NEW or PENDING_NEW, 0 executed
live; working not FILLED              ``RefuseBoot``
ALL_DONE; working EXPIRED, 0          ``DropExpired``
executed; protective EXPIRED, 0
ALL_DONE; working FILLED; one         ``BookExit``
protective FILLED; the other EXPIRED
or CANCELED, 0 executed
ALL_DONE; working FILLED; protective  base total below the ``LOT_SIZE`` step:
all CANCELED, 0 executed              ``Gone``; else base free at least the
                                      quantity: ``RestoreAndClose``; else
                                      ``RefuseBoot`` (Q4(b), Q11)
any leg partly executed               ``RefuseBoot`` (Q11), except as below
====================================  ========================================

**ANNOTATED AT M5o P168 (R-OH-2 (2)): "BASE TOTAL BELOW THE ``LOT_SIZE`` STEP: ``Gone``" HOLDS ONLY FOR
A RECORD THAT SOLD NOTHING, OR WHOSE BASE IS WHOLLY GONE.** A record that has sold a part
(``exited_quantity > 0``) and still holds a POSITIVE base total below the step is a
:class:`CloseDust`: its parts are booked, its remainder is persisted as dust and the position
closes. The owner's ruling, verbatim: *"A part-sold record whose remainder is below the lot step,
found at boot with its legs cancelled, books its executed parts, persists the remainder as dust
and closes; it is never classified Gone (M5o-208)."*

**ANNOTATED AT M5o P170 (R-OH-3): "OR WHOSE BASE IS WHOLLY GONE", ABOVE, IS NO LONGER TRUE.** A record
that has sold a part and holds NO base at all is a :class:`HoldSymbol` of kind
``part_sold_base_gone``: held for the operator with one ``CRITICAL``, the boot not refusing. The
ruling, verbatim: *"A part-sold record whose remainder base is zero at boot is held for the
operator with one CRITICAL, not classified Gone: the base left by a route outside the bot, and
the operator removes the record with release_position.py if it was a designed sale (widens
M5o-240)."* A record that sold NOTHING and holds no base is still ``Gone``.

**ANNOTATED AT M5o P166 (H5, R-OA and R-OH): THE PARTIAL ROW IS NO LONGER ABSOLUTE.**
For a position record whose list is ``ALL_DONE`` with the working leg FILLED, exactly ONE
protective leg TERMINAL and partly executed (``EXPIRED`` or ``CANCELED`` with ``0 < executed
< quantity``), and the other protective leg terminal with nothing executed:

====================================  ========================================
the partial leg's order id            decision
====================================  ========================================
not in the record's booked ids        :class:`BookPart` when the free base covers the remainder
                                      (the quantity less the parts already sold, less this
                                      one); else ``RefuseBoot``
in the record's booked ids            ``Restore`` when the free base covers what is left
                                      (``quantity - exited``); else ``RefuseBoot``
====================================  ========================================

A partly executed leg that is still LIVE, two partly executed legs and a sibling that executed
anything all still refuse. ``Requested`` carries no parts, so ``exited_quantity`` and
``booked_exit_order_ids`` are read off the record when it has them.

**ANNOTATED AT M5o P167 (R-OH-1 (7)): "AND A RECORD BESIDE A PENDING CLOSE ... ALL STILL REFUSE" IS NO
LONGER TRUE.** A record that has already sold a part, found beside a pending close (whose sale
quantity no longer matches the record's once a part is sold), is a :class:`HoldSymbol`: the symbol is
held and the boot does not refuse. It is decided FIRST and from the two records alone, so no venue
read is spent on it and a failed read cannot refuse the boot over it (:func:`reads_needed` skips it).

**A PENDING PLACEMENT TAKES THE SAME TABLE** (the owner's Q3(a)), except that
no match means it never placed. A terminal list whose working leg FILLED is
therefore a ``BookExit`` or its siblings, never a drop -- which is
``M5l-104``: ``resolve_placement`` answers ``PLACED_TERMINAL`` for it without
reading the working leg.

**A RECORD BESIDE A PENDING CLOSE TAKES A TABLE OF ITS OWN** (P81 amendment
1's final design, C32b-3). The bot's own close cancels the protective legs by
design, so the table above would read such a list as ``Gone`` or
``RestoreAndClose``, the second a sell beside the one the close record tracks
(``M5l-126``). So the close's sell is read too, by the client id the close
record derives (:func:`close_sell_id`), and it decides:

====================================  ========================================
list and legs, and the close's sell   decision
====================================  ========================================
ALL_DONE; working FILLED; protective  sell FILLED: ``BookExit`` of the sell,
all CANCELED, 0 executed              ``leg`` ``None``; sell absent, or
                                      terminal with 0 executed: base free at
                                      least the quantity: ``RestoreAndClose``,
                                      else ``RefuseBoot``
live; working FILLED; protective      sell absent: ``Restore``
legs NEW or PENDING_NEW, 0 executed
the sell was not read, or the close   ``RefuseBoot``
does not match the record
anything else                         ``RefuseBoot``
====================================  ========================================

What becomes of the close record is the caller's: it goes with a ``BookExit``
or a ``RestoreAndClose``, and it stays beside a ``Restore`` for Site B. A
pending close with NO record beside it is not classified here; Site B resolves
it on the first candle (the owner's Q13).

**TWO BASE FIGURES, AND THE DIFFERENCE IS DELIBERATE (``M5l-122``).** ``Gone``
reads the base's TOTAL, so base locked by some other order is never mistaken
for base that left. ``RestoreAndClose`` reads the FREE base, because it
implies a sell of ``quantity``, and base that is locked cannot be sold. Base
that is held but not free enough refuses.

**ONLY :class:`RestoreAndClose` IMPLIES A VENUE WRITE**, R3's market sell. It
is the one class whose ``writes_to_venue`` is true, so a caller can refuse to
act on the flag rather than on a remembered class name.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, ClassVar, Final, Protocol

from trading_bot.core.enums import OrderStatus
from trading_bot.core.held import derive_held
from trading_bot.exchange.ids import (
    OrderListLeg,
    client_order_id,
    close_client_order_id,
    list_client_order_id,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence
    from datetime import datetime

    from trading_bot.core.models import Balance, Order, OrderList, SymbolInfo

__all__ = [
    "DECISION_TYPES",
    "HOLD_PART_SOLD_BASE_GONE",
    "HOLD_PART_SOLD_BESIDE_CLOSE",
    "BookExit",
    "BookPart",
    "CloseDust",
    "Decision",
    "DropExpired",
    "DropNotPlaced",
    "Gone",
    "ReadPlan",
    "RefuseBoot",
    "Requested",
    "RequestedClose",
    "Restore",
    "RestoreAndClose",
    "classify",
    "close_sell_id",
    "reads_needed",
    "refuse_disabled",
]

#: `list_order_status` values that mean a list is still working. The same set
#: as `resolution._LIVE_STATUSES`, and a test pins that the two agree.
_LIVE_STATUSES = frozenset({"EXECUTING", "EXEC_STARTED"})
#: A terminal list. MEASURED 2026-08-21 on six expired FOK lists.
_DONE_STATUS = "ALL_DONE"
_PROTECTIVE = (OrderListLeg.STOP_LOSS, OrderListLeg.TAKE_PROFIT)
#: A protective leg of a live list that has not triggered.
_RESTING = frozenset({OrderStatus.NEW, OrderStatus.PENDING_NEW})

#: The two kinds of :class:`HoldSymbol`; each is the ``hold`` field of the one ``boot_symbol_blocked``
#: line the boot writes for it (R-OH-1 (7) and R-OH-3).
HOLD_PART_SOLD_BESIDE_CLOSE: Final = "part_sold_beside_pending_close"
HOLD_PART_SOLD_BASE_GONE: Final = "part_sold_base_gone"


class Requested(Protocol):
    """What a record REQUESTED, which is all this module reads of it.

    A protocol rather than a type, so the store's ``PositionRecord`` and the
    executor's ``PendingPlacement`` both satisfy it without this module
    importing either: ``execution/`` imports no store, and this module imports
    nothing ``resolution.py``'s own imports do not already reach.
    """

    @property
    def symbol(self) -> str: ...

    @property
    def entry_bar_time(self) -> datetime: ...

    @property
    def generation(self) -> int: ...

    @property
    def quantity(self) -> Decimal: ...

    @property
    def stop_loss(self) -> Decimal | None: ...

    @property
    def take_profit(self) -> Decimal | None: ...


class RequestedClose(Protocol):
    """What a pending close REQUESTED: the sell's id seeds and its quantity.

    The executor's ``PendingClose`` and the store's ``PendingCloseRecord`` both
    satisfy it. ``entry_bar_time`` is the POSITION'S entry bar, so it must
    equal the record's.
    """

    @property
    def symbol(self) -> str: ...

    @property
    def entry_bar_time(self) -> datetime: ...

    @property
    def generation(self) -> int: ...

    @property
    def quantity(self) -> Decimal: ...


def close_sell_id(close: RequestedClose) -> str:
    """The client id of the close's MARKET sell, derived from the close's seeds."""
    return close_client_order_id(close.symbol, close.entry_bar_time, generation=close.generation)


@dataclass(frozen=True, slots=True)
class Restore:
    """A live list whose working leg FILLED: restore the position, UNKNOWN, no debit.

    The entry economics come from the working leg (the owner's R2): its
    ``average_price`` and its ``filled_quote_quantity``, either of which the
    venue may omit. ``order_list`` is the one list matched, carried so the
    caller need not match again.
    """

    writes_to_venue: ClassVar[bool] = False
    record: Requested
    order_list: OrderList
    entry_fill_price: Decimal | None
    entry_quote_total: Decimal | None


@dataclass(frozen=True, slots=True)
class BookExit:
    """A protective leg FILLED while the bot was down: book it, ledger only.

    ``leg`` and ``order_id`` name the filled leg, whose fills settle the exit.
    The entry economics are carried as :class:`Restore` carries them, because
    booking the exit needs the cost basis and the classifier already read it.

    **``leg`` IS ``None`` FOR THE BOT'S OWN CLOSE SELL** (C32b-3): a record
    beside a pending close whose sell FILLED while the bot was down. That exit
    is no leg of the list; ``order_id`` is the sell's.
    """

    writes_to_venue: ClassVar[bool] = False
    record: Requested
    order_list: OrderList
    leg: OrderListLeg | None
    order_id: str
    entry_fill_price: Decimal | None
    entry_quote_total: Decimal | None


@dataclass(frozen=True, slots=True)
class RestoreAndClose:
    """Protection is gone and the base is held: restore, then SELL it (R3, Q4(b)).

    **THE ONLY DECISION THAT IMPLIES A VENUE WRITE.** ``base_free`` is the
    free base this was decided on, at least the record's quantity.
    """

    writes_to_venue: ClassVar[bool] = True
    record: Requested
    order_list: OrderList
    entry_fill_price: Decimal | None
    entry_quote_total: Decimal | None
    base_free: Decimal


@dataclass(frozen=True, slots=True)
class BookPart:
    """A protective leg executed only PART of the position and expired while the bot was down. R-OH.

    **M5o P166 (H5): THE BOOT'S ANSWER TO U10.** Before it this shape refused the boot (Q11). The
    leg is TERMINAL and its order id is not yet among the record's booked ids, so its executed
    part has not been booked: the boot settles that leg's own fills (``get_my_trades``), books the
    part LEDGER-ONLY (``free_quote`` was seeded after the fill, so crediting it would count it
    twice), restores the position with the reduced quantity, ``UNKNOWN``, and leaves the
    remainder to the executor, which sells it on the symbol's own candles (R-OH (2) to (4)).
    ``base_free`` is the free base this was decided on, at least the remainder. **No venue write
    is implied here**: the sale is the executor's, on a candle, after it re-reads the legs.
    """

    writes_to_venue: ClassVar[bool] = False
    record: Requested
    order_list: OrderList
    leg: OrderListLeg
    order_id: str
    executed: Decimal
    entry_fill_price: Decimal | None
    entry_quote_total: Decimal | None
    base_free: Decimal


@dataclass(frozen=True, slots=True)
class CloseDust:
    """A part-sold record whose REMAINDER is below the lot step, its legs cancelled: close it. R-OH-2 (2).

    **M5o P168.** The owner's ruling: *"A part-sold record whose remainder is below the lot step,
    found at boot with its legs cancelled, books its executed parts, persists the remainder as
    dust and closes; it is never classified Gone (M5o-208)."* The parts it sold are already
    booked (the record carries their cost and proceeds), so the close books the EXACT remainder
    of the entry cost as a loss, as :meth:`Portfolio.close_dust` does at runtime, and the
    remainder is persisted as a dust close. The base HELD is positive (a record whose base is
    wholly gone stays :class:`Gone`: nothing is left to be dust, and who sold the rest is not
    searched for, R6). ``dust`` is that base total and ``reason`` names the lot step. The entry
    economics are carried as :class:`Restore` carries them, because the close needs the cost
    basis, and a cost the boot cannot read holds the symbol instead of closing against a guess.
    **No venue write is implied.**

    **ANNOTATED AT M5o P170 (R-OH-3): *"a record whose base is wholly gone stays*
    :class:`Gone` *"* IS NO LONGER TRUE.** A part-sold record with no base at all is a
    :class:`HoldSymbol` of kind ``part_sold_base_gone``. **What survives:** the base HELD is
    positive for a ``CloseDust``, and a record that sold nothing with no base is still ``Gone``.
    """

    writes_to_venue: ClassVar[bool] = False
    record: Requested
    order_list: OrderList
    entry_fill_price: Decimal | None
    entry_quote_total: Decimal | None
    dust: Decimal
    reason: str


@dataclass(frozen=True, slots=True)
class HoldSymbol:
    """A record the boot cannot resolve but must not refuse over: HOLD its symbol. R-OH-1 (7).

    **M5o P167.** The owner's ruling: *"a part-sold record beside a pending close, holds that
    symbol (boot_symbol_blocked, CRITICAL) and does not refuse the boot."* The record has already
    sold a part, and a close record sits beside it whose quantity is the remainder it was selling
    when the process ended; what that sale did is unknowable from the two records, and reading the
    venue to find out is a speculative query (R6). So the record is KEPT on disk unchanged with no
    ``Position``, the symbol is blocked, and one ``CRITICAL`` names it; the close record stays too,
    for Site B. **No ``order_list`` field**, because the decision is made before the list is
    matched: that is what keeps it independent of the venue. No venue write is implied.

    **M5o P170 (R-OH-3): A SECOND HOLD, ``kind="part_sold_base_gone"``.** The owner's ruling,
    verbatim: *"A part-sold record whose remainder base is zero at boot is held for the operator
    with one CRITICAL, not classified Gone: the base left by a route outside the bot, and the
    operator removes the record with release_position.py if it was a designed sale (widens
    M5o-240)."* It is decided in :func:`_unprotected`, after the list is matched, so it carries
    that list's client order id; the pending-close hold is decided before any list is matched and
    carries none. ``kind`` is the ``hold`` field of the one ``boot_symbol_blocked`` line.
    """

    writes_to_venue: ClassVar[bool] = False
    record: Requested
    reason: str
    kind: str
    list_client_order_id: str | None = None


@dataclass(frozen=True, slots=True)
class Gone:
    """Protection is gone and so is the base: nothing to restore, nothing to sell.

    Dropped unbooked. Who sold it is not searched for: the owner's R6 forbids a
    query made to search for an explanation.
    """

    writes_to_venue: ClassVar[bool] = False
    record: Requested
    order_list: OrderList


@dataclass(frozen=True, slots=True)
class DropExpired:
    """The entry's FOK expired with nothing executed: nothing happened."""

    writes_to_venue: ClassVar[bool] = False
    record: Requested
    order_list: OrderList


@dataclass(frozen=True, slots=True)
class DropNotPlaced:
    """A pending placement no list carries: it never reached the venue."""

    writes_to_venue: ClassVar[bool] = False
    record: Requested


@dataclass(frozen=True, slots=True)
class RefuseBoot:
    """Anything the table does not name. ``reason`` names the symbol, our list id
    and the shape seen."""

    writes_to_venue: ClassVar[bool] = False
    record: Requested
    reason: str


Decision = (
    Restore
    | BookExit
    | RestoreAndClose
    | BookPart
    | CloseDust
    | HoldSymbol
    | Gone
    | DropExpired
    | DropNotPlaced
    | RefuseBoot
)
#: Every decision class, for a caller or a test that must enumerate them.
DECISION_TYPES: tuple[type[Decision], ...] = (
    Restore,
    BookExit,
    RestoreAndClose,
    BookPart,
    CloseDust,
    HoldSymbol,
    Gone,
    DropExpired,
    DropNotPlaced,
    RefuseBoot,
)


@dataclass(frozen=True, slots=True)
class ReadPlan:
    """The venue order ids to GET, the refusals already decided, and the close sells.

    ``sell_reads`` is one ``(symbol, client id)`` per pending close beside a
    record, to GET by that client id.
    """

    order_ids: tuple[str, ...]
    refusals: tuple[RefuseBoot, ...]
    sell_reads: tuple[tuple[str, str], ...] = ()


def refuse_disabled(
    records: Iterable[Requested], enabled_symbols: Collection[str]
) -> tuple[RefuseBoot, ...]:
    """The owner's R5: a record on a pair that is not enabled refuses the boot.

    Needs no venue answer, so the boot calls it before any venue call.
    """
    return tuple(
        _refuse(record, "its pair is not enabled")
        for record in records
        if record.symbol not in enabled_symbols
    )


def reads_needed(
    records: Sequence[Requested],
    pending_placements: Sequence[Requested],
    order_lists: Sequence[OrderList],
    closes: Sequence[RequestedClose] = (),
) -> ReadPlan:
    """The orders :func:`classify` needs, and the refusals it will make without them.

    One GET per leg of each list that exactly one record or pending placement
    matches, by the leg's venue ``orderId`` (Q10(b)), each id once, in input
    order. A pending placement that matches nothing needs no read and is not a
    refusal. And one GET per pending close beside a record, by the sell's
    client id (C32b-3); a close with no record beside it is Site B's.
    """
    order_ids: list[str] = []
    refusals: list[RefuseBoot] = []
    # M5o P167 (R-OH-1 (7)): a record that has sold a part and has a close beside it is HELD and
    # is decided without the venue, so it costs no leg read, no sell read and cannot refuse.
    held = {close.symbol for close in closes if close.symbol in {r.symbol for r in records}}
    held = {record.symbol for record in records if record.symbol in held and _exited(record) > 0}
    for record, pending in [(r, False) for r in records] + [(p, True) for p in pending_placements]:
        if not pending and record.symbol in held:
            continue
        found = _match(record, order_lists, pending=pending)
        if isinstance(found, RefuseBoot):
            refusals.append(found)
        elif isinstance(found, _Matched):
            order_ids.extend(i for i in found.leg_order_ids.values() if i not in order_ids)
    symbols = {record.symbol for record in records} - held
    return ReadPlan(
        order_ids=tuple(order_ids),
        refusals=tuple(refusals),
        sell_reads=tuple(
            (close.symbol, close_sell_id(close)) for close in closes if close.symbol in symbols
        ),
    )


def classify(
    records: Sequence[Requested],
    pending_placements: Sequence[Requested],
    order_lists: Sequence[OrderList],
    orders: Iterable[Order],
    balances: Iterable[Balance],
    filters: Mapping[str, SymbolInfo],
    *,
    closes: Sequence[RequestedClose] = (),
    sells: Mapping[str, Order | None] | None = None,
) -> tuple[Decision, ...]:
    """Exactly one decision per record, then one per pending placement, in input order.

    ``orders`` are the answers to :func:`reads_needed`'s GETs, found by
    ``order_id``. ``balances`` is the boot's one ``get_balances`` read; an asset
    it does not list holds zero. ``filters`` maps a symbol to its
    ``SymbolInfo``, whose ``step_size`` is the ``LOT_SIZE`` step.

    ``closes`` are the pending closes, and a record whose symbol has one takes
    the close-beside table. ``sells`` maps each such close's sell client id to
    the order read by it, or to ``None`` when the venue has no such order; an
    id that is not a key was not read, and refuses.
    """
    by_id = {order.order_id: order for order in orders}
    held = {balance.asset: balance for balance in balances}
    beside = {close.symbol: close for close in closes}
    read_sells: Mapping[str, Order | None] = {} if sells is None else sells
    decisions: list[Decision] = [
        _decide(
            record,
            order_lists,
            by_id,
            held,
            filters,
            pending=False,
            close=beside.get(record.symbol),
            sells=read_sells,
        )
        for record in records
    ]
    for pending in pending_placements:
        decisions.append(_decide(pending, order_lists, by_id, held, filters, pending=True))
    return tuple(decisions)


# -- internals ---------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class _Matched:
    order_list: OrderList
    leg_order_ids: dict[OrderListLeg, str]


def _list_id(record: Requested) -> str:
    return list_client_order_id(record.symbol, record.entry_bar_time, generation=record.generation)


def _refuse(record: Requested, shape: str) -> RefuseBoot:
    return RefuseBoot(
        record=record, reason=f"{record.symbol}, order list {_list_id(record)}: {shape}"
    )


def _expected_legs(record: Requested) -> dict[OrderListLeg, str]:
    """Our leg client ids for the list the record's seeds derive, by leg."""
    legs = [OrderListLeg.WORKING]
    if record.stop_loss is not None:
        legs.append(OrderListLeg.STOP_LOSS)
    if record.take_profit is not None:
        legs.append(OrderListLeg.TAKE_PROFIT)
    return {
        leg: client_order_id(
            record.symbol, record.entry_bar_time, leg, generation=record.generation
        )
        for leg in legs
    }


def _match(
    record: Requested, order_lists: Sequence[OrderList], *, pending: bool
) -> _Matched | RefuseBoot | DropNotPlaced:
    """Find the record's list and its legs, or decide without a read."""
    wanted = _list_id(record)
    matched = [ol for ol in order_lists if ol.list_client_order_id == wanted]
    if not matched:
        if pending:
            return DropNotPlaced(record=record)
        return _refuse(record, "no order list on the account carries this id")
    if len(matched) > 1:
        return _refuse(
            record,
            f"{len(matched)} order lists carry this id "
            f"({', '.join(ol.order_list_id for ol in matched)}), and none may be chosen",
        )
    only = matched[0]
    expected = _expected_legs(record)
    by_client_id = {entry.client_order_id: entry.order_id for entry in only.orders}
    if sorted(by_client_id) != sorted(expected.values()) or len(only.orders) != len(expected):
        return _refuse(
            record,
            f"list {only.order_list_id} holds legs {sorted(by_client_id)}, "
            f"not the {len(expected)} this record derives",
        )
    return _Matched(
        order_list=only,
        leg_order_ids={leg: by_client_id[client_id] for leg, client_id in expected.items()},
    )


def _filled(order: Order, quantity: Decimal) -> bool:
    """FILLED, and for exactly the quantity requested."""
    return order.status is OrderStatus.FILLED and order.filled_quantity == quantity


def _unexecuted(order: Order) -> bool:
    return order.filled_quantity == 0


def _held_total(record: Requested, filters: Mapping[str, SymbolInfo]) -> Decimal:
    """What the account held of the record's whole entry, or ``quantity`` when that is unknown.

    **M5o P171 (H4 step 3(d), R-OI-1 (4)).** *"restoration's fills and base needed use held less
    sold"*: held is ``floor_to_step(quantity - the entry's base-asset fee)``, derived from the
    record's persisted ``entry_fees`` and the symbol's lot step by the same function every other
    site uses. It is the whole entry's, with nothing sold taken off (callers subtract ``exited``).
    **Unknown reads as ``quantity``, today's reading**: a record whose fees were never recorded,
    still pending settlement, or whose symbol's filters were not read. Read off the record when it
    has fees, as `_exited` reads the parts (``Requested`` carries neither).
    """
    info = filters.get(record.symbol)
    fees = getattr(record, "entry_fees", None)
    if info is None or fees is None:
        return record.quantity
    return derive_held(
        executed=record.quantity,
        fees=fees,
        base_asset=info.base_asset,
        step=info.effective_step_size,
        protective_quantity=None,
    ).held


def _protective_quantity(record: Requested) -> Decimal:
    """What the record's protective legs were requested for: the netted quantity, else the whole.

    M5o P170 (H4, R-OI (2)). Read off the record when it has one, as `_exited` reads the parts
    (``Requested`` carries neither): a stand-in without the attribute means the whole quantity.
    """
    netted = getattr(record, "protective_quantity", None)
    return record.quantity if netted is None else Decimal(netted)


def _shape(order_list: OrderList, legs: Mapping[OrderListLeg, Order]) -> str:
    parts = ", ".join(
        f"{leg.value} {order.status.value} {order.filled_quantity}/{order.quantity}"
        for leg, order in legs.items()
    )
    return f"list {order_list.order_list_id} {order_list.list_order_status}: {parts}"


def _decide(
    record: Requested,
    order_lists: Sequence[OrderList],
    orders: Mapping[str, Order],
    balances: Mapping[str, Balance],
    filters: Mapping[str, SymbolInfo],
    *,
    pending: bool,
    close: RequestedClose | None = None,
    sells: Mapping[str, Order | None] | None = None,
) -> Decision:
    if close is not None and _exited(record) > 0:
        # M5o P167 (R-OH-1 (7)): decided FIRST, from the two records alone. The owner's ruling,
        # verbatim: "a part-sold record beside a pending close, holds that symbol
        # (boot_symbol_blocked, CRITICAL) and does not refuse the boot." Matching the list would
        # spend a venue read and could refuse over a list that is not the question.
        return HoldSymbol(
            record=record,
            kind=HOLD_PART_SOLD_BESIDE_CLOSE,
            reason=(
                f"{record.symbol}, order list {_list_id(record)}: the record has already sold "
                f"{_exited(record)} of {record.quantity} in parts, and a pending close for "
                f"{close.quantity} (generation {close.generation}) sits beside it. What that "
                "sale did is not knowable from the two records, and a query made to find out "
                "is speculative (R6), so the record and the close are kept and the symbol is held"
            ),
        )
    found = _match(record, order_lists, pending=pending)
    if not isinstance(found, _Matched):
        return found
    order_list = found.order_list
    legs: dict[OrderListLeg, Order] = {}
    for leg, order_id in found.leg_order_ids.items():
        order = orders.get(order_id)
        if order is None:
            return _refuse(record, f"leg {leg.value} (order {order_id}) was not read")
        legs[leg] = order
    working = legs[OrderListLeg.WORKING]
    protective = [legs[leg] for leg in _PROTECTIVE if leg in legs]
    quantity = record.quantity
    shape = _shape(order_list, legs)

    # M5o P170 (H4, R-OI (2)): the working leg rests for what was bought and each protective leg
    # for what it was REQUESTED for, which is the netted quantity when the record carries one. A
    # protective leg resting for the whole quantity against a netted request is an oversized
    # leg and refuses here. The fill and partial comparisons below stay against `quantity`.
    protective_quantity = _protective_quantity(record)
    if any(
        order.quantity != (quantity if leg is OrderListLeg.WORKING else protective_quantity)
        for leg, order in legs.items()
    ):
        return _refuse(
            record,
            f"a leg's quantity is not {quantity} (working) or {protective_quantity} "
            f"(protective); {shape}",
        )
    if close is not None:
        return _beside_close(record, close, order_list, legs, sells or {}, balances, filters, shape)

    status = order_list.list_order_status or ""
    if status in _LIVE_STATUSES:
        if _filled(working, quantity) and all(
            order.status in _RESTING and _unexecuted(order) for order in protective
        ):
            return Restore(
                record=record,
                order_list=order_list,
                entry_fill_price=working.average_price,
                entry_quote_total=working.filled_quote_quantity,
            )
    elif status == _DONE_STATUS:
        if (
            working.status is OrderStatus.EXPIRED
            and _unexecuted(working)
            and all(
                order.status is OrderStatus.EXPIRED and _unexecuted(order) for order in protective
            )
        ):
            return DropExpired(record=record, order_list=order_list)
        if _filled(working, quantity) and protective:
            # M5o P171 (R-OI-1 (4)): a protective leg exits the WHOLE position when it filled
            # everything the account held of the entry, which is `held`, not what was bought.
            exits = [
                leg
                for leg in _PROTECTIVE
                if leg in legs and _filled(legs[leg], _held_total(record, filters))
            ]
            others = [legs[leg] for leg in _PROTECTIVE if leg in legs and leg not in exits]
            if len(exits) == 1 and all(
                order.status in (OrderStatus.EXPIRED, OrderStatus.CANCELED) and _unexecuted(order)
                for order in others
            ):
                return BookExit(
                    record=record,
                    order_list=order_list,
                    leg=exits[0],
                    order_id=legs[exits[0]].order_id,
                    entry_fill_price=working.average_price,
                    entry_quote_total=working.filled_quote_quantity,
                )
            if all(
                order.status is OrderStatus.CANCELED and _unexecuted(order) for order in protective
            ):
                return _unprotected(record, order_list, working, balances, filters, shape)
            partial = _partly_executed_exit(
                record, order_list, legs, working, balances, filters, shape
            )
            if partial is not None:
                return partial

    if any(0 < order.filled_quantity < order.quantity for order in legs.values()):
        return _refuse(record, f"a leg is partly executed; {shape}")
    if status in _LIVE_STATUSES and not _filled(working, quantity):
        return _refuse(record, f"the list is live and its working leg is not FILLED; {shape}")
    return _refuse(record, f"no decision covers this shape; {shape}")


def _exited(record: Requested) -> Decimal:
    """What the record has already sold in parts (M5o P166), or zero for a record that has none.

    ``Requested`` is a Protocol both the store's record and the executor's ``PendingPlacement``
    satisfy, and only the first has parts, so it is read when present.
    """
    return Decimal(getattr(record, "exited_quantity", Decimal(0)))


def _booked_ids(record: Requested) -> tuple[str, ...]:
    """The venue orders the record has already booked as parts, or ``()``."""
    return tuple(getattr(record, "booked_exit_order_ids", ()))


def _partly_executed_exit(
    record: Requested,
    order_list: OrderList,
    legs: Mapping[OrderListLeg, Order],
    working: Order,
    balances: Mapping[str, Balance],
    filters: Mapping[str, SymbolInfo],
    shape: str,
) -> Decision | None:
    """R-OH at boot: ONE terminal, partly executed protective leg. ``None`` when the shape is not that.

    ``None`` falls through to the table's refusals, so a live partial leg, two partial legs and a
    sibling that executed anything refuse exactly as before. Both answers need the free base to
    cover what is left, because a position whose base the account no longer holds is the operator's
    (the release tool), not a sale the bot may attempt.
    """
    # M5o P171 (R-OI-1 (4)): partial and remaining are measured against what the account HELD of
    # the entry (`held`), not what was bought: a leg that filled all of it is a complete exit
    # (handled above), and one that filled less leaves `held - exited - filled`.
    quantity = _held_total(record, filters)
    partial = [
        leg
        for leg in _PROTECTIVE
        if leg in legs and 0 < legs[leg].filled_quantity < quantity and legs[leg].status.is_closed
    ]
    others = [legs[leg] for leg in _PROTECTIVE if leg in legs and leg not in partial]
    if len(partial) != 1 or not all(
        order.status in (OrderStatus.EXPIRED, OrderStatus.CANCELED) and _unexecuted(order)
        for order in others
    ):
        return None
    leg_order = legs[partial[0]]
    info = filters.get(record.symbol)
    if info is None:
        return _refuse(record, f"no symbol filters to judge the base against; {shape}")
    balance = balances.get(info.base_asset)
    free = balance.free if balance is not None else Decimal(0)
    exited = _exited(record)
    booked = leg_order.order_id in _booked_ids(record)
    remaining = quantity - exited - (Decimal(0) if booked else leg_order.filled_quantity)
    if remaining <= 0:
        return _refuse(
            record,
            f"the record has sold {exited} and the partly executed leg {leg_order.order_id} "
            f"{leg_order.filled_quantity}, leaving nothing of {quantity}; {shape}",
        )
    if free < remaining:
        return _refuse(
            record,
            f"{info.base_asset} free {free}, below the {remaining} the position still holds "
            f"after the partly executed leg {leg_order.order_id}; {shape}",
        )
    if booked:
        return Restore(
            record=record,
            order_list=order_list,
            entry_fill_price=working.average_price,
            entry_quote_total=working.filled_quote_quantity,
        )
    return BookPart(
        record=record,
        order_list=order_list,
        leg=partial[0],
        order_id=leg_order.order_id,
        executed=leg_order.filled_quantity,
        entry_fill_price=working.average_price,
        entry_quote_total=working.filled_quote_quantity,
        base_free=free,
    )


def _unprotected(
    record: Requested,
    order_list: OrderList,
    working: Order,
    balances: Mapping[str, Balance],
    filters: Mapping[str, SymbolInfo],
    shape: str,
) -> Decision:
    """Both protective legs cancelled unexecuted: what the base says (R3, Q4(b)).

    **ANNOTATED AT M5o P166 (H5): THE BASE REQUIRED IS WHAT IS LEFT**, ``quantity - exited``, for a
    record that has sold a part; a record that has not is unchanged. And such a record is
    ``Restore``d and not ``RestoreAndClose``d: its remainder is sold by the executor on the
    symbol's own candles (R-OH (2)), and ``_BootCloser``'s synthetic ``CLOSE`` would be refused as
    ``close_exit_in_progress``.

    **ANNOTATED AT M5o P168 (R-OH-2 (2)): A BASE TOTAL BELOW THE STEP IS ``Gone`` ONLY FOR A
    RECORD THAT SOLD NOTHING OR WHOSE BASE IS WHOLLY GONE.** A record that sold a part and holds a
    positive base under the step is a :class:`CloseDust`.

    **ANNOTATED AT M5o P170 (R-OH-3): *"OR WHOSE BASE IS WHOLLY GONE"* IS NO LONGER TRUE.** A
    record that sold a part and holds NO base at all is a :class:`HoldSymbol` of kind
    ``part_sold_base_gone``, held for the operator with one ``CRITICAL``. **What survives:** a
    record that sold NOTHING and holds no base is still ``Gone``, and a positive base under the
    step is still a ``CloseDust``.
    """
    info = filters.get(record.symbol)
    if info is None:
        return _refuse(record, f"no symbol filters to judge the base against; {shape}")
    balance = balances.get(info.base_asset)
    total = balance.total if balance is not None else Decimal(0)
    free = balance.free if balance is not None else Decimal(0)
    exited = _exited(record)
    # M5o P171 (R-OI-1 (4)): the base this record still needs is HELD less sold, not bought less
    # sold. A restored record whose entry paid a base fee holds less than it bought.
    needed = _held_total(record, filters) - exited
    if total < info.step_size:
        if exited > 0 and total > 0:
            # M5o P168 (R-OH-2 (2)): a record that sold a part and holds only a sub-step
            # remainder is DUST to close, never `Gone` (M5o-208). Parts already sold are
            # booked; what is held is persisted. (P168 said a record whose base is wholly gone
            # is still `Gone`; from M5o P170, R-OH-3, it is held, below. One that sold nothing
            # is still `Gone`.)
            return CloseDust(
                record=record,
                order_list=order_list,
                entry_fill_price=working.average_price,
                entry_quote_total=working.filled_quote_quantity,
                dust=total,
                reason=(
                    f"{info.base_asset} total {total} is below the lot step {info.step_size}, "
                    f"so the remainder of {needed} cannot be sold; {shape}"
                ),
            )
        if exited > 0:
            # M5o P170 (R-OH-3): a part-sold record with NO base is held for the operator, not
            # dropped. The base left by a route outside the bot (who is not searched for, R6),
            # or by a designed sale the record does not know of; `release_position.py` removes
            # the record once the operator has resolved it.
            return HoldSymbol(
                record=record,
                kind=HOLD_PART_SOLD_BASE_GONE,
                list_client_order_id=order_list.list_client_order_id,
                reason=(
                    f"{record.symbol}, order list {_list_id(record)}: the record has already "
                    f"sold {exited} of {record.quantity} in parts and the account now holds no "
                    f"{info.base_asset} at all, so the remainder of {needed} left by a route "
                    "outside this bot, or by a designed sale this record does not know of; "
                    f"{shape}"
                ),
            )
        return Gone(record=record, order_list=order_list)
    if free >= needed:
        if exited > 0:
            return Restore(
                record=record,
                order_list=order_list,
                entry_fill_price=working.average_price,
                entry_quote_total=working.filled_quote_quantity,
            )
        return RestoreAndClose(
            record=record,
            order_list=order_list,
            entry_fill_price=working.average_price,
            entry_quote_total=working.filled_quote_quantity,
            base_free=free,
        )
    return _refuse(
        record,
        f"{info.base_asset} total {total}, free {free}: held, but below the quantity "
        f"{needed}; {shape}",
    )


def _beside_close(
    record: Requested,
    close: RequestedClose,
    order_list: OrderList,
    legs: Mapping[OrderListLeg, Order],
    sells: Mapping[str, Order | None],
    balances: Mapping[str, Balance],
    filters: Mapping[str, SymbolInfo],
    shape: str,
) -> Decision:
    """A record beside a pending close: the close's sell decides (C32b-3).

    Only three shapes are named, and each is one the close sequence itself can
    leave: the legs cancelled and the sell filled, the legs cancelled and no
    sell, or the process gone before the cancel. Everything else refuses.
    """
    sell_id = close_sell_id(close)
    # M5o P171 (R-OI-1 (4)): the close record sells HELD (`sellable_quantity` at the time it was
    # written), so it is compared with held, and a held-unknown forced close that sold less is
    # a mismatch the boot refuses, never a guess.
    if close.entry_bar_time != record.entry_bar_time or close.quantity != _held_total(
        record, filters
    ):
        return _refuse(
            record,
            f"its pending close (sell {sell_id}, quantity {close.quantity}) does not match "
            f"it; {shape}",
        )
    if sell_id not in sells:
        return _refuse(record, f"its pending close's sell {sell_id} was not read; {shape}")
    sell = sells[sell_id]
    sold = (
        "absent" if sell is None else f"{sell.status.value} {sell.filled_quantity}/{sell.quantity}"
    )
    shape = f"{shape}; close sell {sell_id} {sold}"
    working = legs[OrderListLeg.WORKING]
    protective = [legs[leg] for leg in _PROTECTIVE if leg in legs]
    quantity = record.quantity
    status = order_list.list_order_status or ""

    cancelled = (
        status == _DONE_STATUS
        and _filled(working, quantity)
        and bool(protective)
        and all(order.status is OrderStatus.CANCELED and _unexecuted(order) for order in protective)
    )
    if cancelled and sell is not None and _filled(sell, close.quantity):
        return BookExit(
            record=record,
            order_list=order_list,
            leg=None,
            order_id=sell.order_id,
            entry_fill_price=working.average_price,
            entry_quote_total=working.filled_quote_quantity,
        )
    if cancelled and (sell is None or (sell.status.is_closed and _unexecuted(sell))):
        decision = _unprotected(record, order_list, working, balances, filters, shape)
        if isinstance(decision, RestoreAndClose | RefuseBoot):
            return decision
        return _refuse(
            record,
            f"its pending close sold nothing and its base is no longer held; {shape}",
        )
    if (
        status in _LIVE_STATUSES
        and sell is None
        and _filled(working, quantity)
        and all(order.status in _RESTING and _unexecuted(order) for order in protective)
    ):
        return Restore(
            record=record,
            order_list=order_list,
            entry_fill_price=working.average_price,
            entry_quote_total=working.filled_quote_quantity,
        )
    return _refuse(record, f"beside its pending close, no decision covers this shape; {shape}")
