"""Order executor -- the first thing in ``src/`` that places an order.

**What it is.** A terminal collaborator on the signal chain, after
:class:`~trading_bot.engine.modes.IntentLogger`. It takes an approved
:class:`~trading_bot.core.assessment.EntryIntent`, maps it to a placement
shape with :func:`~trading_bot.execution.placement.build_placement`, spends a
:class:`~trading_bot.execution.dispatch_budget.DispatchBudget`, dispatches,
and records a :class:`~trading_bot.core.models.Position`.

**It is ALSO a candle subscriber**, and that is not a second job bolted on: it
is where Option 4 resolution runs. See :meth:`__call__`.

**It must never raise.** Both entry points are reached from isolation layers
that catch, log without structured fields, and continue -- forever, once per
bar, with no counter quarantining anything. So every phase carries its own
``try`` and its own name in the log line, exactly as
``ReconciliationDriver`` and the signal handler do.

(ANNOTATED AT M5l P83, C33: *"every phase carries its own ``try``"* is not true
of one phase. A raise from ``_open_position`` after a placed list escapes
``dispatch``, MEASURED by
``test_a_raise_after_a_placed_list_keeps_the_pending_record_and_refuses_the_symbol``
(``M5l-150``), and what contains it is ``TradingEngine._emit``'s isolation, not
this class. What survives: the contract for every phase that has a ``try``, and
the pending record the raise leaves behind, which the next bar resolves.)
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Final, Literal

from trading_bot.core.assessment import EntryIntent
from trading_bot.core.enums import (
    EntrySettlementState,
    OrderSide,
    OrderType,
    PositionSide,
    ProtectionState,
    SignalAction,
)
from trading_bot.core.exceptions import (
    ClientRefusalError,
    CommissionRateUnavailableError,
    ExchangeError,
    FeeFillsIncompleteError,
    FeeUnresolvableError,
    OrderNotFoundError,
)
from trading_bot.core.models import (
    DustClose,
    ExitSettlement,
    Fee,
    HeldExit,
    Money,
    Order,
    OrderRequest,
    OrphanSale,
    OtocoOrderListRequest,
    OtoOrderListRequest,
    PendingBooking,
    Position,
    SaleSettlement,
    Signal,
)
from trading_bot.core.portfolio import held_exit, settle_exit
from trading_bot.exchange.ids import (
    OrderListLeg,
    client_order_id,
    close_client_order_id,
    list_client_order_id,
    parse_list_client_order_id,
)
from trading_bot.execution.bookability import (
    SETTLEMENT_RETRY_LIMIT,
    BookabilityOutcome,
    BookabilityVerdict,
    classify_bookability,
    require_bookable,
)
from trading_bot.execution.booking_line import (
    DISAGREE_MESSAGE,
    EVENT_QUOTE_TOTALS_DISAGREE,
    EVENT_SETTLEMENT_HELD,
    HOLD_MESSAGE,
    disagreement_fields,
    entry_fee_fields,
    entry_total_fields,
    hold_fields,
    pending_booking_fields,
    quote_total_fields,
    settlement_fields,
)
from trading_bot.execution.close_plan import CloseAction, LegReport, plan_close
from trading_bot.execution.correction import (
    CORRECTION_ATTEMPT_LIMIT,
    list_generation,
    needs_correction,
    plan_correction,
)
from trading_bot.execution.dispatch_budget import CallBounds, DispatchBudget
from trading_bot.execution.placement import build_placement, netted_protective_quantity
from trading_bot.execution.remainder import REMAINDER_ATTEMPT_LIMIT, RemainderKind, plan_remainder
from trading_bot.execution.resolution import (
    _LIVE_STATUSES as _LIVE_LIST_STATUSES,
)
from trading_bot.execution.resolution import (
    PlacementOutcome,
    PlacementVerdict,
    resolve_placement,
)
from trading_bot.execution.settlement import (
    DEFAULT_RETRY,
    SINGLE_ATTEMPT,
    RetryPolicy,
    SettlementOutcome,
    SettlementStatus,
    base_asset_of,
    settle_entry,
)
from trading_bot.utils.helpers import round_step_size, utc_now
from trading_bot.utils.logger import get_logger

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
    from datetime import datetime

    from trading_bot.core.assessment import RiskAssessment
    from trading_bot.core.interfaces import ExchangeClient
    from trading_bot.core.models import Candle, OcoOrderListRequest, OrderList, SymbolInfo
    from trading_bot.core.portfolio import Portfolio
    from trading_bot.execution.bookability import TotalSource
    from trading_bot.execution.commission import CommissionRateBook

__all__ = ["OrderExecutor", "Pending", "PendingClose", "PendingPlacement"]


def _matched_list_id(verdict: PlacementVerdict) -> str | None:
    """The list id of the single live match, or ``None``.

    ``matched`` can hold more than one -- MEASURED, a Testnet census found one
    ``listClientOrderId`` mapping to three lists -- but ``PLACED_LIVE`` is only
    returned when exactly one of them is live, so the id is unambiguous here.
    ``None`` rather than a guess if the shape is ever otherwise: an absent
    ``order_list_id`` on the position is honest, where a wrong one would send
    the reconciler to compare against somebody else's legs.
    """
    live = _single_live(verdict)
    if live is None:
        return None
    return live.list_client_order_id


def _matched_venue_list_id(verdict: PlacementVerdict) -> int | None:
    """The VENUE's numeric id of the single live match, or ``None``.

    The sibling of :func:`_matched_list_id`, and deliberately a second function
    rather than a second return value: the two identifier spaces stay separate
    all the way to the ``Position``, and a caller that wants both asks twice.
    Returning a pair would put them in one expression, which is where the run-1
    defect came from -- see :attr:`Position.order_list_id`.

    **Both answer ``None`` on the SAME condition**, because the selection is
    shared: if no single live list can be identified, neither id may be taken,
    and taking one without the other would leave a position half-identified.
    """
    live = _single_live(verdict)
    if live is None:
        return None
    return _venue_list_id(live)


def _single_live(verdict: PlacementVerdict) -> OrderList | None:
    """The one live list this verdict matched, or ``None`` if not exactly one.

    Factored out so the two id accessors above cannot drift in WHICH list they
    describe. Two copies of this filter would be two answers to "which list is
    this position's", and the whole point of the pair is that there is one.
    """
    live = [ol for ol in verdict.matched if ol.list_order_status in _LIVE_LIST_STATUSES]
    if len(live) != 1:
        return None
    return live[0]


def _venue_list_id(order_list: OrderList) -> int | None:
    """``OrderList.order_list_id`` as the integer the venue issued.

    ``to_order_list`` stringifies ``orderListId`` for the domain, and the cancel
    and read-back endpoints take it back as a number -- the adapter already
    writes ``params["orderListId"] = int(order_list_id)``. This is that same
    conversion, at the one place a ``Position`` acquires the value.

    **ANNOTATED AT M5l P81 (C32a, ``M5l-129``): "the one place a
    ``Position`` acquires the value" IS NO LONGER TRUE.** P-3k's boot
    resolution in ``engine/modes.py`` restores a ``Position`` from a matched
    list and calls this function too. What survives: this is still the one
    CONVERSION, shared by both sites, so the two cannot disagree about it.

    **``None`` rather than a raise on a non-numeric id, and the error direction
    decides it.** Reaching here means a placement has ALREADY LANDED at the
    venue. Raising would abandon the ``Position`` for a list that exists,
    producing an orphan -- the direction :func:`_matched_list_id` already
    refuses in its own words. A missing number costs the close path one
    enumeration; a missing position costs the list entirely.

    Unreachable on every payload measured: ``orderListId`` is an integer on the
    read-back, the list history and the placement response alike.
    """
    try:
        return int(order_list.order_list_id)
    except ValueError:
        _log.error(
            "Order list id is not numeric",
            extra={
                "event": _EVENT_NON_NUMERIC_LIST_ID,
                "symbol": order_list.symbol,
                "order_list_id": order_list.order_list_id,
            },
        )
        return None


_log = get_logger(__name__)

_EVENT_PLACED = "order_placed"
_EVENT_REFUSED = "dispatch_refused"
_EVENT_AMBIGUOUS = "placement_ambiguous"
_EVENT_RESOLVED = "placement_resolved"
#: A resolution ATTEMPT that did not resolve. Its own event name rather than
#: `_EVENT_RESOLVED` carrying an `outcome` field, because that is the schema
#: convention everywhere else in `src/`: `IntentLogger` emits `risk_refused`
#: or `intent_dispatched` from ONE call site depending on the outcome, and
#: `ReconciliationDriver` splits `reconciliation_pass` from
#: `reconciliation_untrusted`. Nowhere does one name carry an outcome field
#: to distinguish outcomes a reader acts on differently.
_EVENT_UNRESOLVED = "placement_unresolved"
#: A resolution that found nothing and will not be retried -- the trade is gone.
#: Its own name for the same reason `_EVENT_UNRESOLVED` has one, and at ERROR
#: rather than the INFO it shared with a successful resolution: `placement_
#: unresolved` is SELF-CLEARING (retried next bar) while this is TERMINAL, and
#: Q-B's rule is that escalating a self-clearing condition at the same level as
#: a terminal one "is how a `CRITICAL` line stops being read". Read the other
#: way it says a terminal condition must not hide at a self-clearing one's
#: level. Not CRITICAL: Q-B reserves that for a log line AND A HALT, and this
#: halts nothing.
_EVENT_MISSED = "dispatch_missed"
#: The entry leg reported no fill. Its own name rather than a failure event:
#: the query SUCCEEDED and the venue's answer was "nothing filled", which is a
#: different fact from "we could not ask" -- and the two are the first two of
#: `entry_fill_price`'s three `None` meanings. A reader who cannot separate
#: them cannot tell an expired FOK from a network fault.
_EVENT_NO_ENTRY_FILL = "entry_fill_absent"
#: `free_quote` was debited from the REQUESTED limit because no fill price was
#: obtained. Its own name rather than a field on `entry_fill_absent`: that one
#: reports what the venue said, this one reports the MONEY CONSEQUENCE, and an
#: operator reconciling a balance needs the second without having to infer it
#: from the first. It also fires on the query-failure path, which
#: `entry_fill_absent` does not.
_EVENT_DEBIT_ESTIMATED = "debit_from_requested_limit"
#: M5o H1: an entry's fills were read and settled -- the quantity, the exact quote
#: total, the VWAP and every commission beside its asset (R-OE: every entry fee is
#: recorded). INFO, once per settlement, whichever path reached it.
_EVENT_ENTRY_SETTLED = "entry_settled"
#: M5o H1: the entry filled (or may have) and the bounded retries could not read its
#: fills, so the position carries `PENDING_SETTLEMENT` and the reconciliation driver
#: retries. WARNING. Not an expiry: the entry may well have filled.
_EVENT_ENTRY_SETTLEMENT_PENDING = "entry_settlement_pending"
#: Q-C section 4b's confirming query ran and its decision table answered. **The
#: ONLY instrument that will ever report how long that costs**, because the
#: close branch sits ahead of `dispatch`'s single budget sample -- see
#: `_plan_close`. `elapsed_s` is the field the whole read half exists to
#: produce.
_EVENT_CLOSE_PLANNED = "close_planned"
#: An ``orderListId`` that will not parse as an integer. Unreachable on every
#: payload this project has measured, and named rather than silent because the
#: consequence is a position the close path cannot cancel by number.
_EVENT_NON_NUMERIC_LIST_ID = "order_list_id_not_numeric"
#: Q-C section 4b's unprotected window OPENS. There is no matching close event,
#: and `_go_naked` says why: the state it can leave behind does not resolve
#: in-process, so there is nothing in-process to report its end.
_EVENT_CLOSE_WINDOW_OPEN = "close_window_open"
_EVENT_CLOSE_CANCEL_TERMINAL = "close_cancel_already_terminal"
_EVENT_CLOSE_CANCEL_FAILED = "close_cancel_failed"
#: The re-query after a successful cancel disagreed with the plan. Its own
#: event, because the plan's `close_planned` already said SELL and a reader
#: needs to see that the second look changed the answer.
_EVENT_CLOSE_ABANDONED = "close_abandoned_after_cancel"
#: M5o P171 (R-OI-1 (6)): the settlement correction. One event per step, so an operator reading
#: the log sees the cancel, each placement attempt and the end (placed, or the fallback sale).
_EVENT_CORRECTION_STARTED = "protection_correction_started"
_EVENT_CORRECTION_CANCEL_FAILED = "protection_correction_cancel_failed"
_EVENT_CORRECTION_ABANDONED = "protection_correction_abandoned"
_EVENT_CORRECTION_ATTEMPT_FAILED = "protection_correction_attempt_failed"
_EVENT_CORRECTION_PLACED = "protection_corrected"
_EVENT_CORRECTION_FALLBACK = "protection_correction_fallback_sale"
_EVENT_CORRECTION_NO_STOP_ONLY = "protection_correction_stop_only_sold"
_EVENT_CLOSE_BOOKED = "close_booked"
_EVENT_CLOSE_BOOK_FAILED = "close_book_failed"
#: P-3c (the owner's P94): a bookability verdict that was not BOOKABLE reached the
#: booking guard AFTER the MARKET sell. HELD, with this CRITICAL, never a raise.
_EVENT_CLOSE_UNBOOKABLE_HELD = "close_unbookable_held"
_EVENT_CLOSE_NAKED = "close_position_naked"
#: A pending close record was resolved: the venue was asked what became of the
#: sell and whatever was learned was LOGGED. Its own event rather than reusing
#: `close_position_naked`, because that one describes a position this process
#: still holds and re-observes every pass, and this one describes a record this
#: process is letting go of. An operator filtering for the first and finding the
#: second would look for a position that is not there.
#:
#: **THIS COMMENT SAID "A RESTORED close record" AND "the record was DROPPED",
#: AND BOTH WERE FALSE** -- `M5i-011` and `M5i-007`, the same two falsehoods the
#: log message carried, in a second location. Restored: nothing here knows the
#: provenance. Dropped: under ruling 5 a confirmed fill against an in-memory
#: position is BOOKED, and on the unconfirmed branch the position is RETAINED.
#: Corrected in place rather than annotated, because it is a claim about the
#: tree; see `_log_close_resolved` for the argument.
_EVENT_CLOSE_RESOLVED = "close_record_resolved"
#: The sell was dispatched and the client never learned its outcome. Its own
#: event, and the separation is a SAFETY property rather than tidiness:
#: `close_position_naked` tells an operator to sell the base by hand, and on
#: this branch the sell MAY ALREADY HAVE FILLED, so acting on that instruction
#: would sell twice. An operator filtering for one and finding the other would
#: take the one action this state cannot survive.
_EVENT_CLOSE_SELL_UNCONFIRMED = "close_sell_unconfirmed"
#: The bot's OWN close sell completed against a position with NO COST BASIS, and the
#: entry's fills could not be read, so the sale is recorded on the position as a
#: PENDING BOOKING (R-OG) and the position is KEPT until the basis exists. **B-i.**
#: This is the event that replaced `close_sold_unbooked` at M5o P163: that one DROPPED
#: the position and booked nothing, and a sale never leaves the books now. Its own
#: event rather than reusing `close_record_resolved`, on the grounds
#: `_go_naked_retaining` already states for its own name: that one describes a record
#: RESTORED and resolved a bar later, this one a sell this process just sent, and an
#: operator filtering for one must not find the other. What it must NOT reuse is
#: `close_position_naked` -- that line says the position is still open and instructs
#: a manual sale, and both are false here because the base is gone.
_EVENT_CLOSE_BOOKING_PENDING = "close_booking_pending"
#: The entry's fills were read at the moment of a close, BEFORE the cancel and the sell
#: (R-OG's first step), so the sale books as an ordinary one. INFO.
_EVENT_ENTRY_SETTLED_AT_CLOSE = "entry_settled_at_close"
#: A close record was released unread because its sale is already recorded on the
#: position (R-OG). INFO, once.
_EVENT_CLOSE_RECORD_BOOKING_OWED = "close_record_booking_owed"
#: The bot's close sell FILLED and its fee -- and, when the venue gave no quote
#: total, that total too -- could not be settled yet. WARNING, and its own
#: event: the record is KEPT and settlement is retried on the symbol's next
#: candles, so this is neither `close_record_resolved` (nothing resolved) nor
#: `close_booking_pending` (the sale's figures are not known yet).
_EVENT_CLOSE_SETTLEMENT_DEFERRED = "close_settlement_deferred"
#: R-OG-1 (b): handing an orphan sale to the composition root raised. CRITICAL; the
#: resolution line that follows carries every figure, so nothing is silent.
_EVENT_ORPHAN_RECORD_FAILED = "orphan_sale_record_failed"
#: M5o H5 (R-OH). One executed part of an exit was booked against a position that keeps the rest
#: (WARNING), or the ledger refused to book it (CRITICAL).
_EVENT_EXIT_PART_BOOKED = "exit_part_booked"
_EVENT_EXIT_PART_BOOK_FAILED = "exit_part_book_failed"
_EVENT_PENDING_PART_COMPLETED = "exit_pending_part_completed"
#: The remainder's sale: sent (WARNING), waiting because the legs do not plan SELL (WARNING), executed
#: nothing (WARNING), held after the bound (CRITICAL).
_EVENT_REMAINDER_SENT = "remainder_sale_sent"
_EVENT_REMAINDER_WAITING = "remainder_sale_waiting"
_EVENT_REMAINDER_UNFILLED = "remainder_sale_unfilled"
_EVENT_REMAINDER_HELD = "remainder_unsold_held"
#: A remainder below the venue's filters closed the position with nothing sold (WARNING), or could
#: not be closed and the position is held (CRITICAL).
_EVENT_CLOSE_DUST_BOOKED = "close_dust_booked"
_EVENT_CLOSE_DUST_FAILED = "close_dust_failed"
_EVENT_CLOSE_DUST_RECORD_FAILED = "close_dust_record_failed"

#: The working leg expired: the venue ANSWERED and said nothing filled, so no
#: trade happened. Its own reason rather than reusing an existing one, because
#: an operator meeting it must not go looking for a rejected order -- the
#: placement was accepted and the FOK simply found no counterparty.
_REASON_ENTRY_EXPIRED = "entry_leg_expired"

#: The close path PLANNED and did not act. One reason per verdict, because an
#: operator acts differently on each: a reserved sell is work waiting on C5, an
#: already-closed position is the reconciler's to book, and a halt is a state
#: nobody may sell against. Reusing one string would collapse three responses
#: into one line -- the shape `_REASON_PENDING`'s comment already rejects.
_REASON_CLOSE_SELL_RESERVED = "close_sell_reserved"
_REASON_CLOSE_ALREADY_CLOSED = "close_already_closed"
_REASON_CLOSE_HALTED = "close_halted"
#: The portfolio holds nothing for this symbol by the time dispatch runs.
#: Distinct from `RiskManager`'s `nothing_to_close`, which is the CORRECT
#: refusal made at evaluate time; this one means the position left between the
#: two, and an operator meeting it should look for what removed it.
_REASON_CLOSE_NO_POSITION = "close_no_position"
#: No numeric list id, so the cancel cannot be addressed. Ruling 1: the
#: documented `listClientOrderId` alternative has never been sent by this
#: project and an irreversible write does not gamble on an unmeasured wire
#: parameter.
_REASON_CLOSE_NO_VENUE_ID = "close_no_venue_list_id"
_REASON_CLOSE_CANCEL_FAILED = "close_cancel_failed"
#: The sell PROVABLY did not happen: this process refused to send it, so no
#: request left here and nothing can be resting. Its meaning NARROWED at B1 --
#: it used to cover every exception out of the sell, including the ones where
#: the venue may have filled. It now names only the class the marker
#: `ClientRefusalError` identifies, which is the one case where "failed" is a
#: fact rather than an assumption about a venue we could not reach.
_REASON_CLOSE_SELL_FAILED = "close_sell_failed"
#: The sell was SENT and its outcome is unknown. Deliberately NOT
#: `_REASON_CLOSE_SELL_FAILED`: "failed" asserts a venue state this client does
#: not possess, and an operator who reads a failure acts as though nothing was
#: sold. Ruling 2.
_REASON_CLOSE_SELL_UNCONFIRMED = "close_sell_unconfirmed"
_REASON_CLOSE_PARTIAL_FILL = "close_partial_fill"

#: One refusal reason per verdict, as a total mapping rather than a chain of
#: ``if``s. Exhaustive by construction: `CloseAction` has three members and a
#: fourth would raise `KeyError` at the site rather than falling through to a
#: default, which is the same reason `plan_close` has no trailing ``else``.
_CLOSE_REFUSALS: Final[dict[CloseAction, str]] = {
    CloseAction.SELL: _REASON_CLOSE_SELL_RESERVED,
    CloseAction.ALREADY_CLOSED: _REASON_CLOSE_ALREADY_CLOSED,
    CloseAction.HALT: _REASON_CLOSE_HALTED,
}

#: The generation the CLOSE's own ids are derived at (the first sale and its close record). Zero.
#:
#: **ANNOTATED AT M5o P171 (R-OI-1 (6)): THIS READ *"The generation the confirm step derives leg
#: ids at. Zero, and NOT read off the position -- `Position` carries no generation... nothing in
#: this tree computes a non-zero generation yet."* AS FAR AS THE CONFIRM STEP GOES, IT IS NO LONGER
#: TRUE.** The settlement correction re-places a position's legs at the next generation, so the
#: confirm step reads the position's list generation (`correction.list_generation`, parsed from its
#: list id, the owner's Q9 at M5l P78). **What survives:** the close's own sale and record ids are a
#: different family from the legs' and stay at generation 0 for the first sale.
_CLOSE_GENERATION: Final = 0

#: How many of the symbol's OWN candles a close whose sell FILLED may wait for
#: its settlement before it is dropped unbooked at CRITICAL, outcome
#: `settlement_timeout`. Ruled by the project owner: five bars of the symbol's
#: timeframe, counted from the first deferral. See `_settlement_deferrals`.
#:
#: (ANNOTATED AT M5o P164, R-OG-1 (a): *"dropped unbooked at CRITICAL"* is no longer
#: true. At the bound the sale is RECORDED on the position as a pending booking with
#: its own fills unmeasured, and with no position it is recorded as an orphan sale.
#: What survives: the count, its unit and the retention.)
#:
#: **THE NUMBER IS SHARED AND THE NAME IS NOT.** From M5l P93 (P-3b) the value
#: is `bookability.SETTLEMENT_RETRY_LIMIT`, which the reconciliation driver
#: also reads, there as FAILED PASSES. This name stays because it states THIS
#: site's unit -- the symbol's own bars -- and a test pins that the two are one
#: object, so neither site can move the number without the other.
_SETTLEMENT_RETRY_BARS: Final = SETTLEMENT_RETRY_LIMIT

_REASON_UNPROTECTED = "unprotected_branch"
_REASON_NO_BUDGET = "budget_exhausted"
_REASON_PENDING = "placement_pending"
#: M5o P170 (H4): the book holds no commission rate for the symbol, so the protective quantity
#: cannot be sized. ITS OWN REASON: an operator sent to `dispatch_deadline_s` or to the filters
#: would be looking in the wrong place.
_REASON_NO_COMMISSION_RATE = "no_commission_rate"
#: M5o P170 (H4): the entry is one lot (or so near it) that its commission-netted protective
#: quantity rounds to zero, so no leg could rest for it.
_REASON_PROTECTIVE_ZERO = "protective_quantity_zero"
#: M5o P171 (R-OI-1 (5)): a CLOSE whose position's held quantity is UNKNOWN (its entry is pending
#: settlement) and whose free base could not be read, or is nil. Nothing has been sent: a sale whose
#: quantity cannot be bounded is not dispatched. ITS OWN REASON, not `close_settlement_held`'s.
_REASON_CLOSE_HELD_UNKNOWN = "close_held_unknown"
#: A CLOSE for a symbol whose own close is already pending. ITS OWN REASON,
#: never `_REASON_PENDING`'s: that one names an unresolved PLACEMENT, and an
#: operator sent there would look for an entry nobody made.
_REASON_CLOSE_PENDING = "close_pending"
#: A CLOSE for a symbol whose position is HELD (R2, ruling B): its exit
#: already FILLED at the venue and could not be booked. ITS OWN REASON, never
#: `_REASON_CLOSE_PENDING`'s: a reconciler-held position has no close record.
_REASON_CLOSE_HELD = "close_settlement_held"
#: A CLOSE for a symbol whose position carries a PENDING BOOKING (R-OG): its sale already
#: FILLED and is owed to the books. ITS OWN REASON, because the position is neither
#: held (`_REASON_CLOSE_HELD`: unbookable for good) nor mid-close
#: (`_REASON_CLOSE_PENDING`: the record is released once the sale is recorded). A second
#: sell would sell base already gone.
_REASON_CLOSE_BOOKING_OWED = "close_booking_owed"
#: A CLOSE for a symbol whose position has ALREADY SOLD A PART (R-OH): its remainder is being
#: sold, one attempt per bar, by `_complete_exit`. ITS OWN REASON, because the position is not
#: held, not mid-close and not owed a booking: it is being exited, and a second sell would race it.
_REASON_CLOSE_EXIT_IN_PROGRESS = "close_exit_in_progress"
_REASON_CLIENT_REFUSAL = "client_refusal"
#: ITS OWN REASON, never the budget's and never the pending guard's. An
#: operator reading this must be sent to the DISK; reusing another string here
#: would send them to `dispatch_deadline_s` for a cause that is not there.
_REASON_STORE_UNWRITABLE = "store_unwritable"


@dataclass(frozen=True, slots=True)
class _CloseResolutionText:
    """Everything ONE close-resolution outcome says, as ONE value.

    **THE THREE FIELDS ARE ONE FACT AND MUST MOVE TOGETHER.** They are the
    machine-readable discriminator, the operator's instruction and the log
    line's human-readable headline -- three renderings of a single question,
    *what became of this close?* Holding them apart is what let the headline
    describe a design two commits old while the other two described the
    current one; see `_log_close_resolved` for what that cost.

    Same argument as `_EntryFill` below, from the other side: that type exists
    because one value collapsed two facts, this one because three values held
    one fact. Both are the file's answer to the same hazard.

    `message` carries its own ``%s`` for the symbol, so every branch takes the
    identical argument list -- which is the constraint that keeps the call site
    free of a second branch.
    """

    outcome: str
    resolution: str
    message: str


#: The sell filled and ruling 5 booked it.
_RESOLVED_BOOKED: Final = _CloseResolutionText(
    outcome="filled_and_booked",
    resolution=(
        "THE SELL FILLED and THIS BOT HAS BOOKED IT. The position is closed, the "
        "proceeds are credited and the realised P&L is accrued from the VENUE'S "
        "own quote total. The pending record is gone from memory and from the "
        "store. DO NOT enter this trade by hand -- the ledger already carries it. "
        "Trading continues."
    ),
    message=(
        "%s: a pending close record was resolved -- the sell FILLED and the trade is "
        "BOOKED; the venue's figures are recorded below"
    ),
)

#: M5o P166 (H5, R-OH): the sell filled IN PART and this bot has booked the part. The position is
#: kept with what is left and the remainder is sold one attempt per bar, so nothing was dropped.
_RESOLVED_PART_BOOKED: Final = _CloseResolutionText(
    outcome="filled_part_booked",
    resolution=(
        "THE SELL FILLED IN PART and THIS BOT HAS BOOKED THAT PART: its proceeds are credited "
        "and its quantity is out of the position, which is KEPT with the rest. The remainder is "
        "sold on this symbol's next candles, one attempt per bar, and booked when it fills; "
        "after the bound it is held at CRITICAL. DO NOT sell the remainder by hand unless that "
        "CRITICAL says so, and do not enter this part by hand -- the ledger carries it."
    ),
    message=(
        "%s: a pending close record was resolved -- the sell FILLED IN PART, the part is BOOKED "
        "and the rest of the position is kept"
    ),
)

#: The balance-sheet sentence, ONE value read by every text that drops a filled
#: close unbooked. `_RESOLVED_RELEASED`'s own note below says the sentence is
#: added ONCE and must not be copied to a second site; a shared constant is how
#: two texts carry it without a copy. Its evaluated string is byte-identical
#: to the one `_RESOLVED_RELEASED` carried before the refactor.
_UNBOOKED_BALANCE_SHEET_NOTE: Final = (
    "NOTE THE BALANCE SHEET: the free quote balance is NOT credited here, so it "
    "stays short by those proceeds until the next restart re-seeds it from the "
    "venue -- entries may be refused or under-sized until then."
)

#: The sell filled and could not be priced, so it is dropped without booking.
#:
#: **READ FROM TWO SITES UNTIL M5o P163, AND THAT IS WHY THE BALANCE-SHEET SENTENCE
#: LIVES HERE.** `_log_close_resolved` renders it for a record resolved a bar later,
#: and `_sold_unbooked` read `outcome` and `resolution` off it for the bot's own
#: completed sell -- ruling 1 required the two to present the IDENTICAL operational
#: surface, and sharing the value is what makes that true by construction rather
#: than by two strings kept in step by hand. `_sold_unbooked` is gone (R-OG records
#: that sale as a pending booking instead), so the value has ONE reader now and the
#: argument for sharing it is spent; the sentence is still added ONCE. Do not copy it
#: to a second site.
#:
#: **THE BALANCE-SHEET SENTENCE IS `M5i-042`, MEASURED at `52.250000000`** on
#: the close suite's own figures: `51.25000000` of proceeds never credited plus
#: `1.000000000` of open-time over-debit, the latter fired by this very state
#: because `_open_position` falls back to the REQUESTED limit when there is no
#: fill price. Every reader of `free_quote` moves CONSERVATIVELY on it --
#: affordability refuses, `equity` understates, sizing shrinks and the
#: daily-loss threshold tightens -- so it costs opportunity, never safety. It
#: is said anyway: an operator watching entries be refused has nothing else
#: connecting that to this line.
_RESOLVED_RELEASED: Final = _CloseResolutionText(
    outcome="filled_and_released",
    resolution=(
        "THE SELL FILLED and NOTHING WAS BOOKED by this bot. The position is "
        "released and the pending record is gone from memory and from the store. "
        "That trade is NOT in the ledger -- enter it by hand: the executed quantity "
        "below, and the quote total from this line's quote_total when it is present "
        "or, when it is absent, from the order's own trades at the venue. Trading "
        "continues. " + _UNBOOKED_BALANCE_SHEET_NOTE
    ),
    message=(
        "%s: a pending close record was resolved -- the sell FILLED and was DROPPED "
        "UNBOOKED; the venue's figures are recorded below for manual accounting"
    ),
)

#: Nothing confirms the sell. **The message may not claim a venue answer**: this
#: branch is reached both when the venue answered with nothing filled AND when
#: the query raised and there is no answer at all -- `M5i-012`. "what is known"
#: is true of both; "the venue's answer" is false of the second.
_RESOLVED_RETAINED: Final = _CloseResolutionText(
    outcome="unconfirmed_position_retained",
    resolution=(
        "THE SELL IS UNCONFIRMED, so BASE INVENTORY MAY STILL BE AT THE VENUE. "
        "NOTHING WAS BOOKED, and whether anything was SOLD is exactly what is "
        "unknown. The pending record is gone, but "
        "the POSITION IS RETAINED with its protection marked UNKNOWN -- so entries "
        "on this symbol are refused, AND entries on EVERY symbol are refused while "
        "committed risk cannot be summed. Exits are still permitted. Check the "
        "account: sell the base by hand if it is there, then restart."
    ),
    message=(
        "%s: a pending close record was resolved -- the sell is UNCONFIRMED and the "
        "POSITION IS RETAINED; what is known is recorded below"
    ),
)

#: The sell filled, booking was ATTEMPTED, and the write FAILED. **The fourth
#: outcome, and it exists because the label became a CONSEQUENCE** -- `M5i-055`.
#:
#: **IT CANNOT REUSE `_RESOLVED_RELEASED`, and the reason is one clause.** That
#: text opens *"The position is released"*, which is TRUE when booking was never
#: attempted and FALSE here: `close_position` raised, so the symbol is still in
#: `positions`. Reusing it would swap a label that lies about the ledger for one
#: that lies about the position -- the same trade `M5i-007` refused one commit
#: earlier, in the other direction.
#:
#: **AND IT IS THE STATE `M5h-370`/W1 SAYS NOTHING COULD SEPARATE.** V2, booking
#: never ran, and V5, booking ran and wrote nothing, leave IDENTICAL portfolio
#: state and were indistinguishable from any assertion over it. They are not the
#: same fact: V5 may carry the C12 residual, because `close_position` credits
#: `free_quote` BEFORE it accrues, so the proceeds can land with the P&L
#: unaccrued. This label is what separates them.
#:
#: The wording is the ARCHITECT'S ruling, not the project owner's: it is new
#: text for a state that has never occurred, and it is reversible in one commit.
_RESOLVED_BOOK_FAILED: Final = _CloseResolutionText(
    outcome="filled_and_book_failed",
    resolution=(
        "THE SELL FILLED and BOOKING IT FAILED. That is NOT the same as nothing "
        "being booked: the write was ATTEMPTED, so the ledger may be HALF-APPLIED. "
        "Booking credits the free quote balance BEFORE it accrues the realised "
        "P&L, so the proceeds may be credited with the P&L unaccrued. DO NOT "
        "assume the ledger is untouched, and DO NOT assume it holds this trade. "
        "IF THE PORTFOLIO HOLDS THE POSITION IT IS STILL IN MEMORY while "
        "the venue is flat, so this bot's book and the account disagree about "
        "what is held; IF IT NO LONGER HOLDS ONE, nothing was written and the "
        "book has already lost it -- the error recorded below says which. Check "
        "the free quote balance and the realised P&L against the venue before "
        "acting."
    ),
    message=(
        "%s: a pending close record was resolved -- the sell FILLED and BOOKING IT "
        "FAILED; a position the portfolio still holds SURVIVES, and the ledger may be "
        "half-applied"
    ),
)

#: The sell FILLED and there is NO POSITION to book it against, so it is recorded as an
#: ORPHAN SALE and held for the operator. R-OG-1 (b). This replaces the text that said
#: the sale was dropped when its settlement timed out after `_SETTLEMENT_RETRY_BARS` of
#: the symbol's own candles (outcome `settlement_timeout`): a timeout with a position
#: present now records the sale on the position instead (`_record_pending_booking`), and
#: the only sale left without a position is this one. Not booked, because there is no cost
#: basis to book it against; not dropped, because it is in `data/state.json` until an
#: operator releases it.
_RESOLVED_ORPHANED: Final = _CloseResolutionText(
    outcome="filled_and_orphaned",
    resolution=(
        "THE SELL FILLED and NO POSITION IS HELD to book it against, so NOTHING WAS "
        "BOOKED. The sale is RECORDED as an ORPHAN SALE in data/state.json, with the "
        "figures below, and is held for you: it blocks nothing and is reported once. "
        "That trade is NOT in the ledger -- enter it by hand: the executed quantity "
        "below, and the quote total from this line's quote_total when it is present "
        "or, when it is absent, from the order's own trades at the venue. Then release "
        "the record with scripts/release_position.py. Trading continues."
    ),
    message=(
        "%s: a pending close record was resolved -- the sell FILLED with no position to "
        "book it against; it is RECORDED as an ORPHAN SALE for the operator"
    ),
)


@dataclass(frozen=True, slots=True)
class PendingPlacement:
    """A placement whose outcome we did not observe, awaiting resolution.

    **Every field is something WE REQUESTED, never something the venue
    reported.** That is the line this type is drawn along, and it is the whole
    of why the record is safe to hold.

    The first three are ID SEEDS: Q-C section 6 makes a generation-0 client
    order id derivable from ``(symbol, entry_bar_time, generation)`` by pure
    computation, so they are *reconstructible input* -- what the query needs to
    re-derive the ids we would have sent.

    **The last four are the requested ECONOMICS** (ANNOTATED AT M5o P170, H4: five from there,
    ``protective_quantity`` joining them) -- ``quantity``,
    ``entry_limit`` and the two protective levels -- and they sit on the same
    side of that line for the same reason. Every one is computed by our own
    risk layer BEFORE any venue contact, so carrying them forward is carrying
    our own arithmetic, not an observation. Q-C keys reconciliation off what
    was **requested** rather than off what the venue holds, which is precisely
    the category these belong to. R23, ruled by the reviewer under delegation.

    **THE LINE, STATED SO IT CAN BE ENFORCED: a record of OUR INTENT, never a
    shadow of venue state.** ``executedQty``, a fill price, a leg status or an
    ``orderId`` fall on the OTHER side and **must never be added here**. Those
    are facts a ``Position`` or the venue owns, and duplicating one into this
    record is exactly the second-source-of-truth the reconciliation driver
    refused to become.

    This widens the type's own justification rather than contradicting it: an
    earlier version of this docstring said "three fields, and every one of them
    is a SEED", which was true of what it then held and stated the boundary
    more narrowly than the boundary actually is.

    **Why this is NOT the cross-pass state the reconciliation driver refused.**
    That refusal is quoted in ``docs/NEXT_MILESTONE.md`` in these words: the
    N-cycle counter "needs cross-pass state, which the driver commit
    deliberately refused to hold, on the grounds that **a driver holding
    position state becomes a second source of truth for a fact the position
    already owns**." The operative words are *position state*. This record
    exists precisely because **there is no position** -- whether one was opened
    is the unknown it exists to resolve -- so there is no owner for it to
    duplicate and no second source of truth to create. It is deleted the moment
    the question is answered, in either direction.
    """

    symbol: str
    entry_bar_time: datetime
    generation: int
    quantity: Money
    entry_limit: Money
    stop_loss: Money | None
    take_profit: Money | None
    #: **M5o P170 (H4, R-OI (2)): WHAT THE PROTECTIVE LEGS WERE REQUESTED FOR**, when it is less
    #: than :attr:`quantity`; ``None`` is the whole entry. Our own arithmetic computed before any
    #: venue contact, so it sits on the requested side of this type's line like the quantities
    #: above, and the recovery path needs it: a re-place or a resolved ``PLACED_LIVE`` must
    #: reproduce the legs that were sent. DEFAULTED, like the tag after it, for the same reason.
    protective_quantity: Money | None = None
    #: The union tag. LAST because it has a default and the others do not, and
    #: defaulted so every existing construction in this tree and its tests is
    #: unchanged -- the tag adds a discriminator without adding a keyword to
    #: forty call sites.
    kind: Literal["placement"] = "placement"


@dataclass(frozen=True, slots=True)
class PendingClose:
    """A discretionary close whose outcome we did not observe.

    **The sibling of :class:`PendingPlacement`, and it holds FOUR fields where
    that holds seven.** The difference is not economy: an exit HAS no
    ``entry_limit``, because Q-C section 4b dispatches a ``MARKET`` sell, and
    it has no ``stop_loss`` or ``take_profit``, because it removes protection
    rather than requesting it. ``PendingPlacement``'s line is *"every field is
    something WE REQUESTED"*; a limit price on a market order is not something
    anyone requested, so carrying one would be a fabricated value in the one
    type whose whole justification is that it holds none.

    That is why this is a sibling rather than a widening. Making
    ``entry_limit`` optional on ``PendingPlacement`` would put three fields
    that are meaningless for half its instances into one type, and would erase
    the inclusion test that makes the record safe to hold.

    **The first three fields are the ID SEEDS**, exactly as they are next door,
    and they carry the same guarantee: ``close_client_order_id`` derives the
    sell's identity from ``(symbol, entry_bar_time, generation)`` by pure
    computation, so a restarted process can query the ID it *would have sent*
    without ever having stored it. ``entry_bar_time`` is the POSITION'S entry
    bar -- see that function for why the close's own bar cannot serve.

    ``quantity`` is the fourth and is the requested economics in full: what we
    asked the venue to sell. It falls on the requested side of the line.

    **What must never be added here is what must never be added there**:
    ``executedQty``, a fill price, an order status or an ``orderId``. Those are
    venue facts, and this type is a record of our intent.

    **TWO SITES CONSTRUCT ONE, AND THIS PARAGRAPH SAID NONE DID.
    ``M5i-018``.** It read *"NOTHING CONSTRUCTS ONE. The dispatch path that
    would is Q-C section 4b's, and the executor still refuses ``CLOSE`` by
    name"* -- true when written, false since the close path landed. The two
    doors are :meth:`OrderExecutor._execute_close`, which records the sell it
    just sent, and ``engine/modes.py``'s boot restore, which rebuilds one from
    the store. They produce IDENTICAL objects: no field distinguishes them, and
    :meth:`OrderExecutor._resolve_close` therefore cannot know which door a
    record came through -- which is why its log line says "a pending close
    record" and not "a restored" one (``M5i-011``).

    **WHY IT WENT STALE IS A MECHANISM, NOT AN OVERSIGHT -- ``M5i-025``.** The
    struck sentence ended *"this is the shape arriving before its writer, as
    ``persist_pending`` and ``persist_ledger`` each did one commit before
    theirs"*. That pattern is deliberate and is declared in four docstrings
    here; what it does not carry is anything that schedules the correction when
    the writer lands. Two of the four were stale when surveyed. The `tests/`
    side of this one WAS corrected, in ``TestThePendingUnion``'s docstring,
    and this copy was not -- the commit doing the work edits the test and
    leaves the type alone.
    """

    symbol: str
    entry_bar_time: datetime
    generation: int
    quantity: Money
    #: The union tag; see :attr:`PendingPlacement.kind`.
    kind: Literal["close"] = "close"


#: One unresolved write against one symbol, of either kind.
#:
#: **ONE KEYSPACE, and that is the ruling rather than a convenience.** Both
#: kinds live in ``OrderExecutor._pending``, keyed by symbol, because the
#: EXISTING guard -- ``if signal.symbol in self._pending`` -- then refuses an
#: entry while an exit is unresolved with no rewrite of entry gating at all. A
#: separate dictionary for closes would leave that guard blind to them, and an
#: entry could dispatch on a symbol the bot is midway through exiting.
#:
#: Discriminated by ``kind`` rather than by ``isinstance``, so a narrowing that
#: forgets a member fails the TYPE CHECK rather than falling through at
#: runtime.
Pending = PendingPlacement | PendingClose


if TYPE_CHECKING:  # pragma: no cover - typing only
    #: Writes the WHOLE pending set durably. **Raising means the write did NOT
    #: happen**, and the caller must treat the record as non-existent.
    #:
    #: A callable rather than an imported module, so ``execution/`` never
    #: depends on ``persistence/``: `CLAUDE.md` has outer layers "depend inward
    #: only", and the composition root is the one layer permitted to know both.
    #: It is also what keeps the whole-file ``store.save`` safe -- the root owns
    #: the ledger this executor never sees.
    #:
    #: Declared HERE rather than in the import block above because it names
    #: ``Pending``, which is defined immediately above it. A forward reference
    #: would need a quoted name, and this project's style forbids those in new
    #: code.
    #:
    #: **It takes the UNION, so the root's closure must map both kinds.** That
    #: is contravariance doing useful work: a closure written for placements
    #: alone stops satisfying this alias, and mypy names the site rather than
    #: letting a close reach a mapper that would drop it.
    PendingWriter = Callable[[tuple[Pending, ...]], None]

    #: Hands the composition root a filled SELL of ours that no record accounts for
    #: (R-OG-1 (b)). The root persists it as an orphan sale and holds it for the operator;
    #: ``execution/`` never imports ``persistence/``, for the reason ``PendingWriter`` states.
    OrphanWriter = Callable[[OrphanSale], None]

    #: Hands the composition root a remainder closed as DUST (M5o P167, R-OH-1 (5)). The root
    #: persists it in the list of dust closes, which is never pruned; ``execution/`` never imports
    #: ``persistence/``, for the reason ``PendingWriter`` states.
    DustWriter = Callable[[DustClose], None]


@dataclass(frozen=True, slots=True)
class _EntryFill:
    """What the working-leg query established -- THREE states, not two.

    **A bare ``Money | None`` collapsed two facts that want opposite actions**,
    which is why this type exists. ``None`` meant both "the venue answered and
    the leg did not fill" and "we could not ask", and the guard below must
    refuse on the first and proceed on the second. This is the project's
    ordinary idiom for the same reason ``SizingDecision`` and
    ``ProtectionAssessment`` are values carrying their reason: a verdict is
    never a bare ``None``.

    * ``price`` set                     -- FILLED. Open the position.
    * ``price`` ``None``, answered      -- EXPIRED. No trade happened.
    * ``price`` ``None``, not answered  -- UNKNOWN. The venue did not say.

    **FROM M5o H1 THE FIRST AND THIRD ARE THE ENTRY SETTLEMENT'S VERDICTS**
    (``execution/settlement.py``): ``SETTLED`` carries the VWAP and the exact quote
    total derived from the order's own fills, and ``PENDING`` -- the fills could not
    be read after the bounded retries -- is the unanswered state, which now also
    NAMES itself on the position (``PENDING_SETTLEMENT``) and counts its attempts,
    where it used to leave a bare ``None`` that nothing retried (U13).
    """

    price: Money | None
    #: Whether the venue answered at all. ``False`` means the query failed, so
    #: nothing about the leg is known -- NOT that the leg did not fill.
    answered: bool
    #: The venue's own quote total for the fill, from the SAME response as
    #: ``price`` (P-3h, the owner's P92-6) -- no second call. ``None`` whenever
    #: ``price`` is: ``to_order`` derives the price from the total, so a price
    #: implies a total in production.
    quote_total: Money | None = None
    #: Settlement attempts that began and did NOT read the fills. Zero unless the
    #: fill is unanswered; recorded on the position so an operator can see it.
    failed_attempts: int = 0
    #: **EVERY COMMISSION THE ENTRY'S FILLS CHARGED, each beside its asset (H3, R-OE)**, from the
    #: SAME settlement as ``price``. ``None`` whenever the fills were not read: not a zero, and
    #: ``Position.entry_fees`` keeps the difference.
    fees: tuple[Fee, ...] | None = None

    @property
    def expired(self) -> bool:
        """The venue answered and the leg did not fill. The only refusable state."""
        return self.answered and self.price is None

    @property
    def settlement_state(self) -> EntrySettlementState:
        """``PENDING_SETTLEMENT`` exactly when the venue never answered about the fills.

        An EXPIRED fill is answered (and refused by dispatch); the recovery path,
        which opens a position the verdict proved exists, keeps ``SETTLED`` for it,
        as before.
        """
        return (
            EntrySettlementState.SETTLED
            if self.answered
            else EntrySettlementState.PENDING_SETTLEMENT
        )


class OrderExecutor:
    """Dispatches approved entries; resolves ambiguous writes on the next bar."""

    def __init__(
        self,
        *,
        client: ExchangeClient,
        portfolio: Portfolio,
        budget: DispatchBudget,
        settlement_bounds: CallBounds,
        persist_pending: PendingWriter | None = None,
        record_orphan: OrphanWriter | None = None,
        record_dust: DustWriter | None = None,
        restored_pending: Sequence[Pending] = (),
        entry_retry: RetryPolicy | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        symbol_infos: Mapping[str, SymbolInfo] | None = None,
        boot_held_symbols: Collection[str] = (),
        commission_rates: CommissionRateBook | None = None,
    ) -> None:
        """Build the executor, optionally seeded with records from a prior process.

        ``commission_rates`` is M5o P170's (H4, R-OI (2)): the predicted taker rate that nets the
        protective quantity at placement, ``floor_to_step(quantity x (1 - rate))``. ``None`` means
        no netting, so a request is as it was before the field and every existing caller is
        unchanged. **With a book, an entry for a symbol the book holds no rate for is REFUSED**
        (``no_commission_rate``), nothing marked and nothing sent, rather than placing legs it
        cannot size.

        ``boot_held_symbols`` is M5o P168's (R-OH-2 (3)): the symbols the BOOT held, whose record
        is kept on disk with no ``Position``. A restored close record beside one is kept while the
        symbol is held, because the sale it tracks cannot be read from the two records and releasing
        it would drop the only note that a sell may be in flight. It defaults to none.

        ``symbol_infos`` is M5o H5's (R-OH (3)): each symbol's venue filters, which decide whether
        the unsold remainder of a partly executed exit can be sold or is dust. The composition root
        supplies the pair contexts' own; ``None`` means none are held, and then a remainder is
        always attempted and the client's own guard decides (``execution/remainder.py``).

        ``entry_retry`` and ``sleep`` are M5o H1's: the bounded retry of the entry
        settlement (three attempts and waits of 0.25 s and 0.5 s unless stated) and
        the sleep it waits with, injected as ``BaseExchangeClient`` injects its own so
        a test records the waits and never sleeps. Both default, so every caller and
        test that predates them is unchanged.

        **A RESTORED RECORD IS A QUESTION, NOT AN ANSWER.** It says only that
        some earlier process sent a placement and never learned the outcome --
        exactly what ``PendingPlacement`` means in the running process. It is
        **not** evidence that a list rests at the venue, and it must never be
        read as one: ``NOT_PLACED`` is a real and expected verdict for a
        restored record, because the request may never have reached the venue
        at all.

        **The answer comes from the existing first-candle path.** :meth:`__call__`
        runs ``resolve_placement`` over each record out of that bar's fresh
        dispatch budget and acts on the verdict -- ``PLACED_LIVE`` opens the
        position, ``NOT_PLACED`` deletes the record and reports a missed trade,
        ``UNRESOLVED`` keeps it for the next bar and re-places nothing. Nothing
        resolves at construction, and nothing here performs I/O.

        **What restoring buys, stated as the failure it removes.** Without it a
        process that died between an ambiguous write and its resolution lost the
        only record that a list might be resting -- in-process state, gone with
        the process, and ``reconcile_open_positions`` structurally silent
        because it iterates positions and there was none. That is named in
        ``CLAUDE.md`` as the whole of what fail-closed could not bound: *"a
        crash between the ambiguous write and the next bar loses the only record
        that a list may be resting."* The bound is now a restart rather than
        nothing.

        **``dispatch`` refuses a symbol carrying a restored record**, by the
        same pending guard that refuses one placed this session -- the guard
        reads ``_pending`` and does not care where an entry came from. So a
        restored record cannot be pyramided onto while it is unresolved.

        ``restored_pending`` defaults to empty, so every caller and test that
        predates it is unchanged. **Records are keyed by symbol**, matching the
        dict this executor has always kept; the store is written from that same
        dict and so cannot produce two records for one symbol, but a
        hand-edited file could, and the later one would win silently.
        """
        self._client = client
        self._portfolio = portfolio
        self._budget = budget
        #: Bounds ONE settlement fetch: ``reconcile_deadline_s`` at one attempt,
        #: by the project owner's ruling, supplied by the composition root. Not
        #: ``budget``'s: a settlement follows a sell that has already spent it.
        self._settlement_bounds = settlement_bounds
        self._entry_retry = DEFAULT_RETRY if entry_retry is None else entry_retry
        self._sleep = sleep
        self._symbol_infos: dict[str, SymbolInfo] = (
            {} if symbol_infos is None else dict(symbol_infos)
        )
        if commission_rates is not None and not self._symbol_infos:
            raise ValueError(
                "commission_rates needs symbol_infos: netting floors the protective quantity "
                "to each symbol's lot step, and no step is known"
            )
        self._commission_rates = commission_rates
        #: ``None`` means DO NOT PERSIST, and that default is what keeps every
        #: existing test and any caller not yet updated byte-for-byte
        #: unchanged. The composition root supplies the real writer.
        self._persist_pending = persist_pending
        #: R-OG-1 (b). ``None`` means the orphan is LOGGED at CRITICAL with every figure and
        #: kept nowhere else, which is what a caller that predates the hook gets; the
        #: composition root supplies the real one, and it writes before the close record's
        #: release persists the state.
        self._record_orphan = record_orphan
        #: R-OH-1 (5). ``None`` means the dust close is LOGGED (``close_dust_booked``) and kept
        #: nowhere else, which is what a caller that predates the hook gets; the composition root
        #: supplies the real one, and it writes before the close's own persist.
        self._record_dust = record_dust
        self._pending: dict[str, Pending] = {record.symbol: record for record in restored_pending}
        self._boot_held_symbols: frozenset[str] = frozenset(boot_held_symbols)
        #: THE RETENTION TRACKER, ruled by the project owner: symbol -> the
        #: symbol's OWN candles seen since its close first deferred settlement.
        #: Set by the first deferral at either site, advanced in ``__call__``
        #: only by a candle of that symbol, cleared by ``_release_close`` and by
        #: ``_hold_close`` -- a held close is not a deferral (R2) -- and at
        #: ``_SETTLEMENT_RETRY_BARS`` the record is dropped unbooked at CRITICAL.
        #: (ANNOTATED AT M5o P164, R-OG-1 (a): at the bound the sale is RECORDED as a
        #: pending booking, or as an orphan sale when no position is held.)
        #:
        #: **IN MEMORY ONLY, and that is sufficient.** After a restart there is
        #: no ``Position``, so a restored close classifies ``POSITION_ABSENT``,
        #: never fetches settlement, and is released on the first candle.
        #:
        #: **THE STALLED-FEED LIMIT, stated so it is not mistaken for a wall-
        #: clock bound.** The count is of the symbol's own candles, so if that
        #: symbol's feed stops, its count stops too, and its record is held
        #: until the feed resumes or the process restarts -- while retries go
        #: on during other symbols' candles.
        self._settlement_deferrals: dict[str, int] = {}
        #: M5o P171 (R-OI-1 (6)): the symbols whose correction could not CANCEL their legs and
        #: have said so once at ``CRITICAL``. Memory only: a correction retried every bar must not
        #: repeat its alarm every bar, and a restart is a fresh episode.
        self._correction_alarmed: set[str] = set()

    def pending_records(self) -> tuple[Pending, ...]:
        """The records this executor holds right now, as a tuple copy. R-OG-2 (b).

        Read-only, so the composition root's watermark can write the same set every other
        persistence call writes (``persist_pending`` is handed ``tuple(self._pending.values())``
        at each mutation) without reaching into a private dict. A copy: a later mutation of
        the executor does not alter what was returned.
        """
        return tuple(self._pending.values())

    # -- Option 4 resolution, on the candle subscription --------------------
    async def __call__(self, candle: Candle) -> None:
        """Resolve any ambiguous placement, at the START of the bar.

        **This is Option 4, and the ordering is structural rather than
        remembered.** ``_notify`` runs candle subscribers in registration
        order and the engine registers its own hook inside ``start()`` -- after
        the composition root has yielded -- so subscribers registered at boot
        always run before any signal is evaluated. Registering the reconciler
        then this executor gives, on every bar: reconcile, resolve, then decide.
        A resolution therefore lands **before any new dispatch**, out of this
        invocation's fresh ``D`` rather than out of the exhausted budget of the
        invocation that created the ambiguity.

        **THE ORPHAN WINDOW, which is Option 4's whole cost.** Between the
        ambiguous write and this resolution -- up to one bar, 60s on the
        shipped 1-minute pair list -- an order list may be resting at the venue
        while ``has_position`` is false for that symbol. What that permits is
        specific: a second ``BUY`` on the same symbol in that window passes
        ``ALREADY_IN_POSITION``, because the guard reads a portfolio that has
        no position in it. Nothing here closes that; :meth:`dispatch` refuses
        while a placement is pending, which narrows it to the case where the
        process dies inside the window.

        **Under FAIL-CLOSED, an ``UNRESOLVED`` verdict means NO RE-PLACE.** The
        record is kept and retried on the following bar; it is never resolved
        by resending. See the findings block of the commit that added this for
        the ``CLAUDE.md`` rule that says the opposite and is not edited here.

        A ``CandleHandler``; never raises.
        """
        if not self._pending:
            # Nothing to resolve; the only work a bar can still owe is the remainder of a
            # position that has sold a part (R-OH (2)), which needs no record to be due, and the
            # settlement correction of a position whose legs rest for more than it holds.
            started = utc_now()
            await self._correct_protections(candle, started_at=started)
            await self._complete_exits(candle, started_at=started)
            return
        # THE RETENTION COUNT ADVANCES ON THE SYMBOL'S OWN CANDLE, and ahead of
        # the budget's `break` below, so a bar with no budget still counts.
        if candle.symbol in self._settlement_deferrals:
            self._settlement_deferrals[candle.symbol] += 1
        now = utc_now()
        started_at = now
        for symbol, record in list(self._pending.items()):
            if record.kind == "close" and self._held(symbol):
                # R2: A HELD CLOSE IS NOT RE-RESOLVED. Its CRITICAL has been
                # said; the record stays so the close_pending guard refuses a
                # second sell, and asking the venue again answers nothing new.
                # Ahead of the bounds, so it spends no budget either.
                continue
            if record.kind == "close" and symbol in self._boot_held_symbols:
                # M5o P168 (R-OH-2 (3)): A CLOSE RECORD BESIDE A SYMBOL THE BOOT HELD IS KEPT
                # WHILE THE SYMBOL IS HELD. The record it tracks is on disk with no `Position`,
                # so Site B would find nothing and release it on this candle, dropping the only
                # note that a sell may be in flight. Not re-resolved either: the venue was
                # deliberately not asked (R6), and asking now answers nothing the boot could
                # not. It leaves with the hold, at a restart after an operator releases the
                # record. Ahead of the bounds, so it spends no budget.
                continue
            # BOUNDS FIRST, BECAUSE BOTH KINDS NOW MAKE A VENUE CALL. This sat
            # BELOW the kind guard while a close did nothing, so the close
            # branch had no bounds to spend and none to be refused by. Hoisting
            # it puts both resolutions under one budget and preserves the skip
            # rule: a record that cannot BEGIN survives to the next bar, which
            # is the same thing an exhausted budget has always done to it.
            bounds = self._budget.bounds_for_next_call(started_at=started_at, now=utc_now())
            if bounds is None:
                # Out of budget this bar. The record survives to the next one --
                # that is the whole point of holding it.
                break
            if record.kind != "placement":
                # A CLOSE IS RESOLVED BY A DIFFERENT INSTRUMENT, and this
                # branch used to say so and then do nothing.
                #
                # `resolve_placement` cannot answer for one. It derives the
                # `listClientOrderId` of the ENTRY's order list -- a DIFFERENT
                # id from the close sell's, which carries the `CL` suffix -- so
                # it answers about the entry throughout. MEASURED against the
                # real function with close-shaped arguments: three answers,
                # none about the sell. `NOT_PLACED` when no list is enumerated;
                # `PLACED_TERMINAL` reasoning "no position was opened" when the
                # cancelled entry list is still enumerable; and `PLACED_LIVE`
                # when the cancel has not landed, which reaches the branch
                # below that RECORDS A POSITION -- for a symbol being closed.
                #
                # `_resolve_close` asks the right question instead: a
                # `get_order` against the derived close id. What it does with
                # the answer is LOG it. The action -- clear the lock, drop the
                # position unbooked, escalate -- is the same whatever comes
                # back, including nothing.
                #
                # WRAPPED LIKE THE PLACEMENT CALL BELOW, and for the same
                # reason: this method is a `CandleHandler` and NEVER RAISES.
                # `_resolve_close` is written not to, but it is one `finally`
                # deep and the promise belongs to this loop rather than to the
                # method it calls.
                try:
                    await self._resolve_close(record, candle, bounds=bounds)
                except Exception as exc:  # never raises; see the module docstring
                    self._log_failure("resolve-close", symbol, exc)
                continue
            try:
                verdict = await resolve_placement(
                    self._client,
                    symbol=symbol,
                    entry_bar_time=record.entry_bar_time,
                    generation=record.generation,
                    timeout_s=bounds.timeout_s,
                    attempts=bounds.attempts,
                )
            except Exception as exc:  # never raises; see the module docstring
                self._log_failure("resolve", symbol, exc)
                continue

            if verdict.outcome is PlacementOutcome.UNRESOLVED:
                # Fail-closed: keep the record, do NOT re-place.
                #
                # ITS OWN EVENT NAME. Under fail-closed this is the branch that
                # LEAVES AN ORPHANED LIST -- the record survives, nothing is
                # re-placed, and a list may be resting at the venue that the
                # portfolio does not know about. A reader filtering on
                # `placement_resolved` and counting this as one of them is wrong
                # in the expensive direction: they would see a resolution rate
                # of 100% while every attempt was failing.
                _log.warning(
                    "Placement still unresolved",
                    extra={
                        "event": _EVENT_UNRESOLVED,
                        "symbol": symbol,
                        "outcome": verdict.outcome.value,
                        "reason": verdict.reason,
                        "candle_time": candle.close_time.isoformat(),
                    },
                )
                continue

            # R24. A LIVE list means the working leg FILLED, so a position
            # exists and this is where it gets recorded.
            #
            # WHAT THIS CLOSES. Until R24 every branch here merely deleted the
            # record. A placement that landed but whose response we never saw
            # therefore left a live list at the venue with NO `Position` and NO
            # debit: `has_position` false, so a later `BUY` pyramids onto it;
            # `free_quote` overstated by the committed cost, so every subsequent
            # size is computed against money already spent; and nothing for
            # `reconcile_open_positions` to iterate, because it iterates
            # `portfolio.open_positions`. UNBOUNDED, because the record was
            # deleted and nothing retried.
            #
            # THAT IS THE OUTCOME FAIL-CLOSED EXISTS TO PREVENT, reached through
            # the branch that SUCCEEDS rather than the one that fails. The
            # `UNRESOLVED` branch above is careful never to strand a list; this
            # one stranded every list it successfully found.
            #
            # WHY LIVE AND TERMINAL ARE NOT ONE BRANCH. Q-C section 3 fixes the
            # working leg as `LIMIT`+`FOK`, which cannot rest -- it fills or
            # expires at once. So a list still EXECUTING has passed its working
            # leg and its pendings are live: capital is committed. A TERMINAL
            # list is the opposite and it is MEASURED: six probe lists with a
            # FOK working leg read ALL_DONE/ALL_DONE, every leg EXPIRED,
            # `executedQty` 0. Constructing a position there would INVENT one
            # and debit `free_quote` for money never spent. The S5 reading of
            # terminal -- filled, then protection triggered (M5f-037) -- agrees
            # on the treatment for a different reason: that position has already
            # closed, so opening one now would also be wrong.
            #
            # THE LIVE HALF IS INFERRED, NOT MEASURED, and C3 said so when it
            # shipped the classifier: "a falsification of the live half lands on
            # the RISK PATH." This is that path.
            if verdict.outcome is PlacementOutcome.PLACED_LIVE:
                # THE RECOVERY PATH QUERIES TOO, and without it every restored
                # position would be permanently unbookable. `PendingPlacement`
                # carries only what we REQUESTED -- that is the line the type
                # is drawn along -- so a fill price can never come from the
                # record and must come from the venue.
                #
                # Charged to this bar's budget, unlike the dispatch path's:
                # the loop above re-reads the clock, so this call really is
                # bounded by what remains.
                fill = await self._entry_fill_price(
                    symbol=symbol,
                    entry_bar_time=record.entry_bar_time,
                    generation=record.generation,
                    started_at=started_at,
                )
                # NO EXPIRY GUARD HERE, DELIBERATELY, and it is not an
                # oversight. The verdict already IS the guard: `PLACED_LIVE`
                # means the list is live at the venue, and a live list "has
                # passed its working leg and its pendings are live: capital is
                # committed" -- an expired FOK yields `PLACED_TERMINAL`, whose
                # branch constructs nothing. Refusing here on a leg query that
                # disagreed with the verdict would discard a position
                # `resolve_placement` proved exists, which is the orphan
                # direction. The purpose-built instrument wins over the
                # follow-up read.
                self._open_position(
                    symbol=symbol,
                    quantity=record.quantity,
                    entry_limit=record.entry_limit,
                    entry_fill_price=fill.price,
                    entry_quote_total=fill.quote_total,
                    entry_fees=fill.fees,
                    entry_settlement=fill.settlement_state,
                    settlement_attempts=fill.failed_attempts,
                    stop_loss=record.stop_loss,
                    take_profit=record.take_profit,
                    protective_quantity=record.protective_quantity,
                    entry_bar_time=record.entry_bar_time,
                    # A RESTORED POSITION GETS BOTH, and that was not obvious.
                    # `PendingPlacement` carries only what we requested, so the
                    # venue's number cannot come from the record -- but
                    # `resolve_placement` enumerates real `OrderList` objects
                    # from the venue, and the one it matched carries it. So the
                    # recovery path is no worse off than the dispatch path.
                    order_list_id=_matched_list_id(verdict),
                    venue_order_list_id=_matched_venue_list_id(verdict),
                )

            del self._pending[symbol]
            self._persist_after_removal(symbol)

            if verdict.outcome is PlacementOutcome.NOT_PLACED:
                # THE TRADE IS GONE, NOT DEFERRED, and it now says so.
                #
                # `NOT_PLACED` IS AN INFERENCE, NOT AN OBSERVATION. It means
                # "no list on the account carried our id", which covers at
                # least THREE venue states that want different things:
                #   1. the request never reached the venue -- nothing created;
                #   2. it reached the venue and was REJECTED at submission --
                #      band, filter, -1106, insufficient balance -- so no list
                #      was ever created;
                #   3. a list WAS created but is absent from the enumeration.
                #      `get_all_order_lists` passes no `limit` and no `fromId`,
                #      and the window's size is UNMEASURED in this tree.
                # Do not read the event name as "confirmed not placed". State
                # 3 is the one in which something may be resting right now.
                #
                # WHY IT IS FINAL. `CLAUDE.md`: strategies are "**Edge-
                # triggered, not level-triggered.** A cross fires on the
                # transition bar and is silent while the condition persists".
                # So the signal will NOT be re-emitted on the next bar: this is
                # not a deferral, it is a trade the bot decided to take and did
                # not. Counting these against `order_placed` is the only way an
                # operator sees that rate at all.
                #
                # WHETHER TO RE-PLACE IS UNRULED. `CLAUDE.md`'s locked
                # timed-out-write rule prescribes the opposite of this branch
                # -- "Not found => nothing rests; re-place at the same
                # generation." Which is right is reserved to the project owner.
                # THIS COMMIT DELIBERATELY DOES NOT SETTLE IT: the branch still
                # deletes the record and re-places nothing. Only what it SAYS
                # has changed.
                _log.error(
                    "Dispatch missed; the trade will not be retried",
                    extra={
                        "event": _EVENT_MISSED,
                        "symbol": symbol,
                        "quantity": record.quantity,
                        "entry": record.entry_limit,
                        "stop_loss": record.stop_loss,
                        "entry_bar_time": record.entry_bar_time.isoformat(),
                        "reason": verdict.reason,
                        "candle_time": candle.close_time.isoformat(),
                    },
                )
                continue

            _log.info(
                "Placement resolved",
                extra={
                    "event": _EVENT_RESOLVED,
                    "symbol": symbol,
                    "outcome": verdict.outcome.value,
                    "reason": verdict.reason,
                    "quantity": record.quantity,
                    "entry": record.entry_limit,
                    "stop_loss": record.stop_loss,
                    "candle_time": candle.close_time.isoformat(),
                },
            )
        # R-OH (2): AFTER every record has been resolved, so a sale that resolved this bar is
        # booked before the remainder is considered, and out of the same budget. The correction
        # runs first: a position whose legs are oversized has nothing to complete yet.
        await self._correct_protections(candle, started_at=started_at)
        await self._complete_exits(candle, started_at=started_at)

    # -- dispatch, on the signal chain --------------------------------------
    async def dispatch(self, signal: Signal, assessment: RiskAssessment, candle: Candle) -> None:
        """Place the order ``assessment`` approved, if it is one this can place.

        ``candle`` supplies ``entry_bar_time``; see ``SignalHandler`` for why it
        is forwarded rather than re-read, and why ``Signal.timestamp`` is not
        used.
        """
        if not assessment.approved:
            return
        intent = assessment.intent

        # Refusal one: CLOSE is PLANNED AND REPORTED, and still refused.
        #
        # This branch used to refuse by name under `close_not_implemented`,
        # which fired 27 times across 8 supervised runs while saying nothing
        # about what an exit would have done. It now runs Q-C section 4b's READ
        # half -- confirm, then decide -- and refuses the sell.
        #
        # **NOTHING IRREVERSIBLE HAPPENS HERE.** No cancel, no sell, no
        # booking. The two point queries are reads. Every write in section 4b's
        # sequence is reserved.
        if not isinstance(intent, EntryIntent):
            # THE CLOSE GUARD, ruled by the project owner at M5k. A pending
            # record of kind "close" means this symbol's protection is already
            # cancelled and its MARKET sell already sent. `_plan_close` would
            # read those cancelled legs as "nothing executed", plan SELL, and
            # send a SECOND sell -- of base already sold, or of base this bot
            # does not own. So it is refused BEFORE any read. That refuses a
            # double-sell, not an exit: the exit is the record's.
            #
            # CLOSE RECORDS ONLY. While a PLACEMENT is pending no `Position`
            # exists, so `RiskManager` has already refused this CLOSE at
            # `NOTHING_TO_CLOSE` and `_plan_close` would refuse it again at
            # `close_no_position`; widening the guard would name that state
            # wrongly.
            record = self._pending.get(signal.symbol)
            if record is not None and record.kind == "close":
                self._refuse(signal, _REASON_CLOSE_PENDING, candle)
                return
            # RULING B (the project owner, M5k): a HELD position's exit has
            # already filled at the venue and cannot be booked. A CLOSE would
            # plan against legs that are filled or cancelled, so it is refused
            # before any read. An executor-held position also keeps its close
            # record and is refused ONCE, by the guard above; this one covers
            # the reconciler-held case, which has no record.
            if self._held(signal.symbol):
                self._refuse(signal, _REASON_CLOSE_HELD, candle)
                return
            # R-OG: A POSITION THAT CARRIES A PENDING BOOKING HAS ALREADY BEEN SOLD. Its
            # protection is cancelled and its sale filled; only the bookkeeping is owed.
            # `_plan_close` would read the cancelled legs as "nothing executed" and plan a
            # SECOND sell of base this bot no longer holds. This refuses a double-sell,
            # not an exit, for the reason the two guards above give; it lifts when the
            # booking completes and the position leaves the portfolio.
            if self._booking_owed(signal.symbol):
                self._refuse(signal, _REASON_CLOSE_BOOKING_OWED, candle)
                return
            # R-OH: A POSITION THAT HAS SOLD A PART IS ALREADY BEING EXITED. Its remainder is
            # sold by `_complete_exit`, one attempt per bar and bounded; a strategy `CLOSE`
            # beside it would race that sale for the same base, and the legs are terminal so
            # there is nothing for `_execute_close` to cancel. This refuses a double-sell,
            # not an exit, for the reason the guards above give; it lifts when the remainder
            # is sold, closed as dust, or held (the hold's guard above then answers).
            held_part = self._portfolio.positions.get(signal.symbol)
            if held_part is not None and held_part.exited_quantity > 0:
                self._refuse(signal, _REASON_CLOSE_EXIT_IN_PROGRESS, candle)
                return
            await self._plan_close(signal, candle)
            return

        # R21, refusal two: the unprotected branch. Q-C section 2's fourth row
        # maps to a bare LIMIT+FOK with nothing resting behind it.
        #
        # THE CONFIGURATION REMAINS LEGAL AND CONSTRUCTIBLE -- this refuses
        # DISPATCH, not the config, and the distinction is the whole ruling.
        # Config load exists to refuse INCOHERENT configurations: a take-profit
        # sized off a stop distance that does not exist, a trailing level
        # nothing places. Both-disabled is not incoherent. It is a coherent
        # style the project deliberately supports -- `SignalAction.CLOSE`
        # exists so a strategy can own its exits -- and only DISPATCH makes it
        # dangerous, because only dispatch can leave money at the venue with
        # nothing protecting it. Refusing it at load would delete the style;
        # refusing it here deletes only the unprotected order.
        if intent.levels.stop_loss is None:
            self._refuse(signal, _REASON_UNPROTECTED, candle)
            return

        if signal.symbol in self._pending:
            # An unresolved placement for this symbol is outstanding. Dispatching
            # now could open a second position against the first -- the orphan
            # window narrowed to the process-death case. See __call__.
            #
            # ITS OWN REASON, not the budget's. This refusal and the one below
            # both stop a dispatch, and reusing one string for both would send
            # an operator to tune `dispatch_deadline_s` when the actual cause is
            # a placement nobody has resolved yet -- a wrong diagnosis reached
            # by reading a correct log line.
            self._refuse(signal, _REASON_PENDING, candle)
            return

        started_at = utc_now()
        bounds = self._budget.bounds_for_next_call(started_at=started_at, now=started_at)
        if bounds is None:
            self._refuse(signal, _REASON_NO_BUDGET, candle)
            return

        # M5o P170 (H4, R-OI (2)): THE PROTECTIVE QUANTITY, netted for the commission the entry
        # will be charged in the base asset. No book means no netting (`None`, the whole entry).
        # A book that holds no rate for the symbol REFUSES the entry: legs cannot be sized on a
        # rate nobody knows, and a rate of zero assumed would size them at the whole entry.
        protective_quantity: Decimal | None = None
        if self._commission_rates is not None:
            try:
                rate = self._commission_rates.rate_for(signal.symbol)
            except CommissionRateUnavailableError as exc:
                self._log_failure("commission_rate", signal.symbol, exc)
                self._refuse(signal, _REASON_NO_COMMISSION_RATE, candle)
                return
            try:
                protective_quantity = netted_protective_quantity(
                    intent.quantity, rate, self._symbol_infos[signal.symbol].effective_step_size
                )
            except ValueError:
                self._refuse(signal, _REASON_PROTECTIVE_ZERO, candle)
                return

        entry_bar_time = candle.close_time
        request = build_placement(
            intent, entry_bar_time=entry_bar_time, protective_quantity=protective_quantity
        )
        if isinstance(request, OrderRequest):  # pragma: no cover - unreachable
            # build_placement returns this only for the unprotected branch,
            # which the guard above has already refused. Defensive and named
            # rather than silent, because a future fourth branch would land here.
            self._refuse(signal, _REASON_UNPROTECTED, candle)
            return

        # Mark BEFORE the venue write. A record created after a call that never
        # returned would not exist, which is the exact state it is for.
        record = PendingPlacement(
            symbol=signal.symbol,
            entry_bar_time=entry_bar_time,
            generation=0,
            quantity=intent.quantity,
            entry_limit=intent.entry_limit,
            stop_loss=intent.levels.stop_loss,
            take_profit=intent.levels.take_profit,
            protective_quantity=protective_quantity,
        )
        # THE DURABLE WRITE GOES FIRST, because it is the FALLIBLE step and the
        # dict assignment is not. `CLAUDE.md`'s locked ordering -- "The fallible
        # step precedes the irreversible one ... Everything that can raise runs
        # first, so a failure leaves the object exactly as it was" -- applied
        # across two STORES rather than two fields. That is what makes the
        # refusal below need no rollback.
        if self._persist_pending is not None:
            try:
                self._persist_pending((*self._pending.values(), record))
            except Exception as exc:
                # REFUSE, never proceed. Placing without a durable record
                # recreates the unbounded state the store exists to close: an
                # order list resting at the venue that nothing knows about.
                # Nothing is marked and nothing has been sent, so this costs
                # exactly one trade. A full disk therefore HALTS ENTRIES on
                # every symbol until it is cleared -- the recoverable
                # direction, against an unrecorded live order list which has no
                # bound at all.
                self._log_failure("persist", signal.symbol, exc)
                self._refuse(signal, _REASON_STORE_UNWRITABLE, candle)
                return
        self._pending[signal.symbol] = record
        try:
            order_list = await self._place(request, bounds.timeout_s, bounds.attempts)
        except ClientRefusalError as exc:
            # NO REQUEST LEFT THIS PROCESS, so there is nothing to resolve.
            # Ruled by the PROJECT OWNER as "e3-narrow, at full scope".
            #
            # WHAT THIS BUYS. Every surviving pending record is now AMBIGUOUS
            # BY CONSTRUCTION with respect to client-side failure: the only
            # records that exist are ones where a request may have reached the
            # venue. A future re-place rule operating on records is therefore
            # already scoped to the failure `CLAUDE.md`'s locked timed-out-write
            # rule was written about -- WITHOUT retaining any classification on
            # the record. That is why (e2), retaining the failure reason on
            # `PendingPlacement`, was held rather than ruled: this delivers its
            # purpose as a side effect of recording less.
            #
            # THE ERROR DIRECTION, which is why only this half was ruled.
            # Misclassifying a client refusal as ambiguous costs one wasted
            # resolver call next bar. Misclassifying a VENUE failure as
            # client-side SKIPS RECOVERY on a placement that may have landed,
            # and no later edit un-places an order. The marker's silent failure
            # is the cheap one: an unmarked client refusal simply looks
            # venue-side and keeps its record.
            #
            # THE CASE THAT MOTIVATED THE RULING. `SymbolInfoNotPrimedError`
            # was added at C4-b to keep an UNBOUNDED call out of a BOUNDED
            # dispatch sequence -- and then caused a resolver call on the next
            # bar asking the venue about an id that was never sent. A fix
            # producing the cost it was written to prevent, one branch over.
            #
            # THE MARKER MEANS "NEVER SENT", NOT "OUR REFUSAL", and the
            # distinction is not decorative. Three client-side refusals in
            # `src/` deliberately do NOT carry it -- an unknown symbol after
            # `get_symbol_info` RETURNED, a malformed `exchangeInfo` after the
            # payload arrived, and an unparseable client order id on an order
            # the venue SENT US. In each the venue answered and the refusal is
            # ours. None of the three is on the placement path.
            self._pending.pop(signal.symbol, None)
            self._persist_after_removal(signal.symbol)
            _log.warning(
                "Dispatch refused before any request left the process",
                extra={
                    "event": _EVENT_REFUSED,
                    "symbol": signal.symbol,
                    "action": signal.action.value,
                    "reason": _REASON_CLIENT_REFUSAL,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "candle_time": candle.close_time.isoformat(),
                },
            )
            return
        except Exception as exc:  # never raises; see the module docstring
            # EVERYTHING NOT MARKED KEEPS ITS RECORD, including venue refusals
            # that almost certainly did not land. That half is UNRULED and rests
            # on `CLAUDE.md`'s "a 429 is rejected pre-acceptance", which is
            # REASONING rather than measurement -- settling it needs a measured
            # rate-limited placement showing no order was created. And
            # `BinanceRequestException` is raised only AFTER a 2xx, when the
            # body will not parse, so for a placement the venue ACCEPTED and we
            # cannot read what it said: it leans toward LANDED and must keep its
            # record.
            #
            # U2 IS RULED, AND THIS IS READING A: THE DURABLE RECORD IS
            # DROPPED, THE IN-PROCESS RECORD IS KEPT. "Never persist
            # unconfirmed refusals" is satisfied literally -- nothing
            # unconfirmed reaches disk -- while `__call__` still resolves this
            # on the next bar. Only a restart forgets, which is exactly the
            # exposure that existed before this commit.
            #
            # THERE IS NO `pop` HERE, DELIBERATELY, and the reason is that this
            # branch is NOT a refusal branch. MEASURED: it catches three
            # classes. Venue refusals where nothing rests
            # (`InsufficientBalanceError`, `FilterRejectedError`,
            # `MalformedRequestError`, `ContractViolationError`,
            # `RateLimitError`, `OrderError`); UNKNOWN outcomes where a list
            # MAY be resting (`ExchangeConnectionError`, and the
            # `BinanceRequestException` raised only AFTER a 2xx); and
            # `DuplicateOrderError`, which Q-C section 8 classifies as a
            # SUCCESS signal -- a duplicate means the FIRST one landed.
            # Dropping the in-process record would remove the only mechanism
            # that ever finds such a list, on every occurrence rather than only
            # on a crash.
            #
            # So the two stores deliberately DISAGREE here and nowhere else:
            # disk forgets, memory remembers.
            self._persist_dropping(signal.symbol)
            _log.warning(
                "Placement outcome unknown; resolution deferred to the next bar",
                extra={
                    "event": _EVENT_AMBIGUOUS,
                    "symbol": signal.symbol,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "entry_bar_time": entry_bar_time.isoformat(),
                },
            )
            return

        # THE PENDING RECORD STAYS UNTIL THE POSITION EXISTS (M5l-102, C30).
        # It used to be popped and the durable set rewritten HERE, before the
        # fill query -- so that write held neither the placement record nor the
        # position's, and a kill during the query left nothing on disk for a
        # list that is live. It is now removed below, after `_open_position`,
        # in the one save that also carries the new position's record.
        #
        # THE SECOND AND LAST VENUE CALL OF AN ENTRY DISPATCH. The count is
        # pinned by a test on the fake client, because the coherence validator
        # contains no call count and cannot guard one -- and because this
        # project's own `dispatch_budget.py` records the dispatch call count as
        # having been MEASURED WRONG TWICE.
        #
        # It reuses `bounds` rather than asking for fresh ones, which is
        # honest about what the budget currently is: `bounds_for_next_call` is
        # consulted once on this path, with `now == started_at`, so nothing
        # re-measures and a second consultation would return the same numbers
        # while implying otherwise.
        fill = await self._entry_fill_price(
            symbol=intent.symbol,
            entry_bar_time=entry_bar_time,
            generation=0,
            started_at=started_at,
        )
        # P6, CLOSED HERE. Until this guard, a `Position` was constructed
        # unconditionally after a successful placement -- so an FOK that
        # EXPIRED produced a holding the account does not have.
        #
        # NOTHING RESTS, SO THERE IS NOTHING TO UNWIND. MEASURED, and the
        # resolution path above already says it: "six probe lists with a FOK
        # working leg read ALL_DONE/ALL_DONE, every leg EXPIRED, `executedQty`
        # 0." So the pending record is popped and the durable set rewritten
        # here, before the refusal: there is no list to resolve on a later bar.
        # (Until C30 that removal happened before the query, for every outcome;
        # it now happens on each branch, after the outcome is known.)
        #
        # THE SAME REASONING ALREADY RAN ON THE OTHER PATH. `PLACED_TERMINAL`
        # refuses to construct for exactly this, in those words -- "Constructing
        # a position there would INVENT one and debit `free_quote` for money
        # never spent". Dispatch simply never asked the question.
        #
        # ONLY A POSITIVE "DID NOT FILL" REFUSES. A failed query is NOT an
        # expiry: `fill.expired` requires the venue to have ANSWERED. Treating
        # silence as an expiry would refuse to record a position that may be
        # filled and protected at the venue -- an orphan of our own making,
        # which `M5h-097` names as the worst state this milestone recorded.
        # The opposite error, a phantom, is bounded: it is unbookable because
        # `unrealized_pnl` raises on an absent fill price, and the next boot
        # re-seeds `free_quote` from the venue.
        if fill.expired:
            self._pending.pop(signal.symbol, None)
            self._persist_after_removal(signal.symbol)
            self._refuse(signal, _REASON_ENTRY_EXPIRED, candle)
            return
        self._open_position(
            symbol=intent.symbol,
            quantity=intent.quantity,
            entry_limit=intent.entry_limit,
            entry_fill_price=fill.price,
            entry_quote_total=fill.quote_total,
            entry_fees=fill.fees,
            entry_settlement=fill.settlement_state,
            settlement_attempts=fill.failed_attempts,
            stop_loss=intent.levels.stop_loss,
            take_profit=intent.levels.take_profit,
            protective_quantity=protective_quantity,
            entry_bar_time=entry_bar_time,
            order_list_id=order_list.list_client_order_id,
            venue_order_list_id=_venue_list_id(order_list),
        )
        # ONE SAVE SWAPS THE PLACEMENT RECORD FOR THE POSITION RECORD. The
        # position is in the portfolio now, and the root's writer reads the
        # open positions live, so this write drops the one and carries the
        # other: no save between placement and position lacks both.
        self._pending.pop(signal.symbol, None)
        self._persist_after_removal(signal.symbol)
        _log.info(
            "Order list placed",
            extra={
                "event": _EVENT_PLACED,
                "symbol": signal.symbol,
                "quantity": intent.quantity,
                "entry": intent.entry_limit,
                "stop_loss": intent.levels.stop_loss,
                # BOTH IDS, UNDER DISTINCT KEYS. `order_list_id` used to carry
                # the CLIENT id, which is how the first live run printed
                # `order_list_id=tb1-BTCUSDT-...-0-L` -- a venue-sounding key
                # holding a value the venue never issued. `order_list_id` now
                # means what it means everywhere else in this tree (`Order`,
                # `OrderList`, and `docs/QB_ESCALATION.md`'s CRITICAL schema):
                # the venue's numeric id. Ours gets its own key. Emitting both
                # rather than renaming one is what lets an operator move
                # between our log and the venue's UI without a lookup.
                "order_list_id": order_list.order_list_id,
                "list_client_order_id": order_list.list_client_order_id,
                "entry_bar_time": entry_bar_time.isoformat(),
                # M5o P172 (R-OI-4 (3)): WHAT THE PROTECTIVE LEGS WERE SENT FOR, when it is not the
                # whole entry. Before this the netted quantity was visible only in `data/state.json`
                # and at the venue, so a log could not say which placements were netted. ABSENT, never
                # null, when `protective_quantity` is `None` (a zero rate, or no rate book): the log
                # schema's rule, and it makes a count by PRESENCE exact (`scripts/h7_daily.py`).
                **(
                    {}
                    if protective_quantity is None
                    else {"protective_quantity": protective_quantity}
                ),
            },
        )

    # -- internals ----------------------------------------------------------
    async def _place(
        self,
        request: OtocoOrderListRequest | OtoOrderListRequest,
        timeout_s: float,
        attempts: int,
    ) -> OrderList:
        """Dispatch by request type. No ``else`` here can occur."""
        if isinstance(request, OtocoOrderListRequest):
            return await self._client.create_otoco_order_list(
                request, timeout_s=timeout_s, attempts=attempts
            )
        return await self._client.create_oto_order_list(
            request, timeout_s=timeout_s, attempts=attempts
        )

    async def _entry_fill_price(
        self,
        *,
        symbol: str,
        entry_bar_time: datetime,
        generation: int,
        started_at: datetime,
    ) -> _EntryFill:
        """What the working leg actually filled at, and whether the venue said. M5o H1.

        **IT NOW SETTLES THE ENTRY** (``execution/settlement.py``) where it used to make
        one ``get_order`` and give up: the order read says whether and how much
        executed, the order's own fills supply the exact quote total, the VWAP and every
        commission beside its asset, and a failure waiting may cure is retried -- three
        attempts, waits of 0.25 s and 0.5 s, every call gated by what remains of THIS
        sequence's ``dispatch_deadline_s`` (``started_at`` is the sequence's start, so a
        slow placement leaves the settlement less, and none left refuses to begin).

        **The working leg is TERMINAL by the time the placement returns**, and that is
        why this belongs here and not on a later bar. Q-C section 3 fixes it as
        ``LIMIT``+``FOK``: it has filled completely or expired before the venue answers.
        **REASONED, NOT MEASURED** for the leg's own point query; the measured resting
        shape describes PROTECTIVE legs, which do rest.

        **NEVER FALLS BACK TO THE REQUESTED LIMIT.** ``answered=False`` on any persistent
        failure and any exhausted budget, and ``price=None`` on a leg reporting no fill.
        The limit is measured wrong by 76.65 and 2.09 per unit, and the ledger is
        durable, so a fallback would write a permanent distortion afterwards
        indistinguishable from a correct figure. A refused booking is visible and
        recoverable; a corrupt one is neither.

        **A FAILURE IS NO LONGER A BARE ``None``.** It is ``PENDING_SETTLEMENT`` on the
        position, with its attempts counted, retried each reconciliation pass, and the
        ``collaborator_failed`` line of phase ``entry-fill-query`` is kept, once per
        settlement, as the operator signal it always was.

        **Never raises.** A dispatch that placed successfully must not be turned into a
        failure by a follow-up read: the order list is already at the venue, and the
        position must be recorded whatever this returns.
        """
        quote_asset = self._portfolio.quote_asset
        try:
            base_asset = base_asset_of(symbol, quote_asset)
        except ValueError as exc:
            # A symbol that does not end in the quote asset cannot have its commission
            # classified. Unreachable behind the root's priming; never raising is the
            # contract, so it is a pending settlement that says why.
            self._log_failure("entry-fill-query", symbol, exc)
            return _EntryFill(price=None, answered=False)

        outcome = await settle_entry(
            self._client,
            symbol,
            client_order_id=client_order_id(
                symbol, entry_bar_time, OrderListLeg.WORKING, generation=generation
            ),
            base_asset=base_asset,
            quote_asset=quote_asset,
            bounds=lambda: self._budget.bounds_for_next_call(started_at=started_at, now=utc_now()),
            policy=self._entry_retry,
            sleep=self._sleep,
        )
        return self._entry_fill_from(outcome, symbol)

    @staticmethod
    def _entry_fill_from(outcome: SettlementOutcome, symbol: str) -> _EntryFill:
        """Translate the settlement's verdict into the executor's, logging what it says."""
        settlement = outcome.settlement
        if outcome.status is SettlementStatus.SETTLED and settlement is not None:
            extra: dict[str, object] = {
                "event": _EVENT_ENTRY_SETTLED,
                "symbol": symbol,
                "order_id": settlement.order_id,
                "quantity": settlement.quantity,
                "quote_total": settlement.quote_quantity,
                "price": settlement.price,
                "fill_count": settlement.fill_count,
                "attempts": outcome.attempts,
                # EVERY ENTRY FEE IS RECORDED (R-OE), each amount beside its asset, as
                # one string so both log sinks render it alike.
                "fees": ",".join(f"{fee.asset}={fee.amount}" for fee in settlement.fees),
            }
            if settlement.unmeasured_fee_assets:
                # R-OC's mark: absent when empty, never null.
                extra["unmeasured_fee_assets"] = ",".join(settlement.unmeasured_fee_assets)
            _log.info("Entry settled", extra=extra)
            return _EntryFill(
                price=settlement.price,
                answered=True,
                quote_total=settlement.quote_quantity,
                fees=settlement.fees,
            )
        if outcome.status is SettlementStatus.EXPIRED:
            order = outcome.order
            _log.warning(
                "Entry leg reports no fill; the position's cost basis is unknown",
                extra={
                    "event": _EVENT_NO_ENTRY_FILL,
                    "symbol": symbol,
                    "status": "" if order is None else order.status.value,
                    "filled_quantity": None if order is None else order.filled_quantity,
                },
            )
            # ANSWERED, and the answer was no. An FOK that found no counterparty: no
            # trade happened, and the caller refuses.
            return _EntryFill(price=None, answered=True)

        # PENDING. NOT an expiry: nothing is known about the fills.
        error_type, _, error = (outcome.failure or "").partition(": ")
        _log.error(
            "Executor phase failed",
            extra={
                "event": "collaborator_failed",
                "phase": "entry-fill-query",
                "symbol": symbol,
                "error_type": error_type,
                "error": error,
            },
        )
        _log.warning(
            "Entry settlement is pending; the position opens with its cost basis unknown",
            extra={
                "event": _EVENT_ENTRY_SETTLEMENT_PENDING,
                "symbol": symbol,
                "attempts": outcome.attempts,
                "failure": outcome.failure or "",
            },
        )
        return _EntryFill(price=None, answered=False, failed_attempts=outcome.attempts)

    def _open_position(
        self,
        *,
        symbol: str,
        quantity: Money,
        entry_limit: Money,
        entry_fill_price: Money | None,
        entry_quote_total: Money | None,
        entry_fees: tuple[Fee, ...] | None,
        entry_settlement: EntrySettlementState,
        settlement_attempts: int,
        stop_loss: Money | None,
        take_profit: Money | None,
        protective_quantity: Money | None,
        entry_bar_time: datetime,
        order_list_id: str | None,
        venue_order_list_id: int | None,
    ) -> None:
        """Construct the position this placement opened, UNKNOWN until reconciled.

        ``protective_quantity`` (M5o P170, H4) is what the protective legs were requested for,
        ``None`` for the whole ``quantity``; REQUIRED, so a third caller cannot forget it.

        **``entry_quote_total`` is REQUIRED, as ``entry_fill_price`` is** (P-3h):
        a caller that forgot it would silently book against the quotient, so it
        cannot omit it. It is the venue's own total from the entry GET, and the
        open DEBIT uses it when present -- see the comment at the debit.

        **R19 / M5e-075: every ``Position`` is constructed with
        ``ProtectionState.UNKNOWN``.** M5e's grounds, and they are not restated
        loosely because the direction is the whole argument: a position wrongly
        marked ``UNKNOWN`` costs entries until the next pass corrects it, while
        one wrongly marked ``ACTIVE`` is priced off a stop nobody confirmed.

        **ONE CONSTRUCTION SITE, TWO CALLERS.** The dispatch success path and
        the ``PLACED_LIVE`` resolution branch both arrive here, taking values
        rather than an ``EntryIntent`` because the second has no intent -- it
        has the requested economics carried on its ``PendingPlacement``. A
        second construction site would be a second place for M5e-075's ruling
        to be forgotten.

        **A placement response is NOT an observation of what rests.**
        Acceptance is not activation. The venue has accepted a list; whether
        both protective legs are resting at their requested triggers for the
        requested quantity is a different question, answered only by reading
        what is there.

        **The reconciler is what promotes it.**
        ``reconcile_open_positions`` reads the venue, classifies, and writes
        ``ACTIVE`` when every requested leg is found. Until it does, this
        position counts as uncomputable committed risk and REFUSES ENTRIES
        portfolio-wide. **That is the designed behaviour, not a defect** -- it
        is why the reconciler shipped before the first order rather than after
        it, and why ``ACTIVE`` was admitted to ``_TRUSTED_PROTECTION``.
        """
        # **P6 IS CLOSED, AND NOT HERE.** This method still constructs
        # whatever it is asked to; the guard lives at the DISPATCH call site,
        # which is the only one that can reach an expired FOK. The other
        # caller, the `PLACED_LIVE` branch, is guarded by its verdict.
        #
        # It is deliberately NOT a guard on this method. `_open_position` takes
        # values rather than an outcome, and giving it one would move a
        # dispatch decision into a recorder -- the same reason
        # `Portfolio.open_position` takes a `cost` it does not compute.
        #
        # What survives from the pre-fix note: a position carrying
        # `entry_fill_price=None` is UNBOOKABLE, because `unrealized_pnl`
        # raises. That is now the fail-closed floor under the ambiguous case
        # rather than under the phantom, since the phantom no longer reaches
        # here.
        position = Position(
            symbol=symbol,
            side=PositionSide.LONG,
            quantity=quantity,
            entry_price=entry_limit,
            entry_fill_price=entry_fill_price,
            entry_quote_total=entry_quote_total,
            entry_fees=entry_fees,
            entry_settlement=entry_settlement,
            entry_settlement_attempts=settlement_attempts,
            entry_bar_time=entry_bar_time,
            protection=ProtectionState.UNKNOWN,
            # BOTH IDENTIFIER SPACES, under names that say which is which. The
            # first is ours and the second is the venue's; see
            # `Position.order_list_id` for the run-1 defect that conflating them
            # produced, and why the differing types are load-bearing rather than
            # incidental.
            order_list_id=order_list_id,
            venue_order_list_id=venue_order_list_id,
            stop_loss=stop_loss,
            take_profit=take_profit,
            protective_quantity=protective_quantity,
        )
        # THE DEBIT USES WHAT THE VENUE ACTUALLY CHARGED. `Portfolio.
        # open_position` has always said `cost` must be "what actually left
        # the balance" and takes it as an argument for exactly that reason;
        # this caller was the one passing the wrong number. MEASURED apart by
        # 76.65 and 2.09 per unit -- 1.81 and 1.59 USDT on 2026-09-02's two
        # positions.
        #
        # WHERE THE ERROR WENT, and it is NOT the ledger. `close_position`
        # derives realised P&L from the position's entry term -- from M5l P93
        # its `entry_quote_total`, and before it `entry_fill_price x quantity`,
        # which `unrealized_pnl` also read -- and never this debit, so
        # `realised_pnl` was already correct once 6a landed. The debit's error lands in
        # `free_quote`, and closing credits back `quantity * exit_price`, so
        # it NEVER UNWINDS: a permanent per-trade drift for the life of the
        # process, bounded only by the next boot re-seeding from the venue.
        # `free_quote` feeds `equity`, which feeds sizing and the daily-loss
        # threshold.
        #
        # THE FALLBACK IS THE REQUEST, and the alternative was rejected.
        # `entry_fill_price` can be `None` -- a failed query, or an FOK that
        # expired -- so a debit must still be chosen. Refusing to record the
        # position instead would leave a filled entry and two resting
        # protective legs at the venue with nothing tracking them: an orphan
        # of our own making, which `M5h-097` records as the state persistence
        # exists to close. Falling back is wrong by a measured amount in the
        # CONSERVATIVE direction -- the request exceeded the fill on all five
        # measured instances, so the over-debit under-states `free_quote` --
        # and the position is UNBOOKABLE anyway, because `unrealized_pnl`
        # raises on an absent fill price. So the fallback's error cannot reach
        # the ledger.
        #
        # **THE DEBIT IS THE ENTRY'S OWN QUOTE TOTAL WHEN WE HAVE ONE** (P-3h,
        # the owner's P92-6): that is literally what left the balance, to the
        # venue's exponent, where `quantity * entry_fill_price` re-multiplies a
        # quotient (`M5l-215`). The price path stays as the fallback, and the
        # requested limit under it, exactly as above.
        if entry_quote_total is not None:
            # H3 (R-OE): what left the balance is the fill's total PLUS the commission the entry
            # paid in the QUOTE asset. A base- or third-asset fee left the quote balance
            # untouched, and `entry_fee_in_quote` counts neither. Unrecorded fees add nothing.
            self._portfolio.open_position(
                position, cost=entry_quote_total + self._portfolio.entry_fee_in_quote(position)
            )
            return
        cost_basis = entry_fill_price
        if cost_basis is None:
            cost_basis = entry_limit
            _log.warning(
                "Debited at the REQUESTED limit; the fill price is unknown",
                extra={
                    "event": _EVENT_DEBIT_ESTIMATED,
                    "symbol": symbol,
                    "entry_limit": entry_limit,
                    "quantity": quantity,
                },
            )
        cost = quantity * cost_basis
        if entry_settlement is EntrySettlementState.PENDING_SETTLEMENT:
            # M5o H1: this debit is an ESTIMATE of what left the account. Remembered
            # (memory only) so the late settlement can credit back the difference.
            position.entry_debit_estimate = cost
        self._portfolio.open_position(position, cost=cost)

    def _persist_after_removal(self, symbol: str) -> None:
        """Rewrite the durable set after ``symbol``'s record left ``_pending``."""
        self._persist_quietly(tuple(self._pending.values()), symbol)

    def _persist_dropping(self, symbol: str) -> None:
        """Rewrite the durable set WITHOUT ``symbol``, which stays in ``_pending``.

        The one site where the two stores disagree on purpose: U2's Reading A
        drops the durable record for an unconfirmed outcome while the
        in-process record survives to be resolved on the next bar. A separate
        method rather than a flag, because the two situations are genuinely
        different and the name is where that difference is stated.
        """
        self._persist_quietly(
            tuple(record for key, record in self._pending.items() if key != symbol), symbol
        )

    def _persist_quietly(self, records: tuple[Pending, ...], symbol: str) -> None:
        """Write ``records`` durably. **NEVER raises.**

        Deliberately the OPPOSITE of the write path's refusal, and the
        asymmetry is principled rather than pragmatic: it turns on which side
        of the venue call the failure falls.

        A failed WRITE happens BEFORE the call -- nothing is at the venue, so
        refusing costs one trade. A failed DELETE happens AFTER it: the order
        exists, there is nothing left to refuse, and the only cost of a stale
        record is one resolver call at the next boot, which queries the venue,
        gets an answer and removes it. Self-correcting, where a failed write is
        not. `CLAUDE.md`: a budget may refuse to BEGIN work, and must never
        abandon a write in flight.
        """
        if self._persist_pending is None:
            return
        try:
            self._persist_pending(records)
        except Exception as exc:  # never raises; see the module docstring
            self._log_failure("persist-delete", symbol, exc)

    async def _plan_close(self, signal: Signal, candle: Candle) -> None:
        """Q-C section 4b's READ half: confirm by query, decide, report, refuse.

        **IT PLANS AND IT DOES NOT ACT.** Section 4b's sequence is cancel ->
        confirm -> sell, and only the middle step runs here. No cancel is sent,
        no sell is dispatched, and nothing is booked. Every irreversible step is
        the commit that supplies the caller for `cancel_order_list`, which is
        deliberately still undeclared on the port -- finding GG binds a port
        declaration to its production caller, and this method is not one.

        **WHY IT RUNS AT ALL, given that it refuses either way.** The one thing
        nobody can answer from the tree is what section 4b's confirm step COSTS.
        `dispatch_deadline_s = 9.0` is a PLACEHOLDER, its four-call derivation
        is arithmetic rather than observation, and no close has ever run. This
        emits `elapsed_s` on every CLOSE signal, so the duration is measured in
        production before anything irreversible is written against it.

        **THE BUDGET WILL NOT MEASURE IT, WHICH IS WHY THIS DOES.** `dispatch`
        samples once, at ``bounds_for_next_call(started_at=x, now=x)`` -- zero
        elapsed, the full deadline granted -- and that sample is taken THIRTY
        LINES BELOW the branch that reaches here. So these reads are charged
        against nothing at runtime and would lengthen the candle pipeline
        unobserved. The elapsed field is the only instrument that will ever see
        them.

        **THEY ARE BOUNDED ANYWAY, and that is a locked decision rather than a
        precaution.** `CLAUDE.md`: *"the candle pipeline must never be blocked
        by latency we do not bound ourselves -- a budget, not an abstinence."*
        A fresh `started_at` opens a sequence, each read takes the remainder,
        and a read that cannot begin is refused rather than started. That is the
        same shape a full close will need, exercised early on its read half.

        **TWO READS, AND THE COUNT IS RULED.** The confirm step queries the
        PROTECTIVE legs only. The working leg is `LIMIT`+`FOK` and terminal at
        placement, so a point query on it costs a round trip and yields no
        protection state. A leg that was never requested is not queried, because
        it has no id to query -- so an OTO position reads once and a
        both-disabled position reads not at all, which `plan_close` answers with
        HALT on its empty-set row.

        **A LEG THAT CANNOT BE READ IS `executed=None`, NEVER `Decimal(0)`.**
        The verdict it produces is HALT, but the LOG distinguishes it from a leg
        that answered: an unreadable leg carries a null status and its error type
        appears beside it. Section 4b reads `executedQty`, not merely `status`,
        and `LegReport.executed` is the field that carries it -- a leg reporting
        FILLED with nothing executed decides on the quantity.

        **NOTHING CALLS `close_position` HERE, INCLUDING ON `ALREADY_CLOSED`.**
        A protective leg that filled while we were deciding means the position
        is gone at the venue -- and booking it is the next commit's, not this
        one's. The position stays in `portfolio.positions`, which is not a leak:
        the reconciliation driver's booking path is already live for exactly
        this shape, and it will see the filled leg on its next pass and book it.
        Doing it here would be a SECOND booking path racing that one.
        """
        position = self._portfolio.positions.get(signal.symbol)
        if position is None:
            # `RiskManager._exit_assessment` already refuses when nothing is
            # held, so reaching here means the position left between evaluate
            # and dispatch. Its own reason, not that one's: an operator meeting
            # this should look for what removed it.
            self._refuse(signal, _REASON_CLOSE_NO_POSITION, candle)
            return

        started_at = utc_now()
        legs, failures = await self._confirm_protective_legs(position, started_at=started_at)
        elapsed_s = (utc_now() - started_at).total_seconds()

        plan = plan_close(legs, booked=position.booked_exit_order_ids)
        reason = _CLOSE_REFUSALS[plan.action]

        extra: dict[str, object] = {
            "event": _EVENT_CLOSE_PLANNED,
            "symbol": signal.symbol,
            "decision": plan.action.value,
            "detail": plan.reason,
            "reads": len(legs),
            "elapsed_s": elapsed_s,
            "refused_as": reason,
            "candle_time": candle.close_time.isoformat(),
        }
        if position.order_list_id is not None:
            extra["list_client_order_id"] = position.order_list_id
        for report in legs:
            # ABSENT means the leg was never requested; NULL means it was
            # requested and could not be read. Two different facts, and the log
            # schema's absent-not-null rule is what keeps them apart.
            extra[f"{report.leg.lower()}_status"] = report.status
            extra[f"{report.leg.lower()}_executed"] = report.executed
        for leg_code, error in failures.items():
            extra[f"{leg_code.lower()}_error"] = error

        _log.info(
            "Close planned for %s: %s",
            signal.symbol,
            plan.action.value,
            extra=extra,
        )

        if plan.action is not CloseAction.SELL:
            # ALREADY_CLOSED and HALT both stop here, and neither books. A
            # filled leg means the reconciliation driver's booking path will
            # see it on its next pass; booking it here would be a SECOND path
            # racing that one.
            self._refuse(signal, reason, candle)
            return
        await self._execute_close(signal, position, candle)

    async def _execute_close(self, signal: Signal, position: Position, candle: Candle) -> None:
        """Q-C section 4b's IRREVERSIBLE half: cancel, re-confirm, sell, book.

        **THE FIRST PLACE THIS BOT WRITES AT A VENUE OF ITS OWN VOLITION.**
        Everything before it either read, or wrote an order the strategy asked
        for. This cancels protection and sells a position, and neither can be
        un-sent.

        **THE ORDER IS FORCED, and section 4b argues it rather than asserting
        it.** Sell-then-cancel leaves the position flat with a live protective
        leg, which can sell base no longer held. Cancel-then-sell leaves it open
        and unprotected between two calls we are actively making.
        *"Unprotected-and-known is preferable to protected-against-nothing."*

        **THE POSITION IS RE-CHECKED, and the state it guards is currently
        UNREACHABLE.** `_book_exits` runs at subscriber ZERO and may delete a
        position earlier in the same bar; dispatch is later. That cannot bite
        today, because `RiskManager._exit_assessment` then answers
        `nothing_to_close` and no `ExitIntent` is approved -- and because the
        whole chain runs on ONE task, so nothing interleaves with the awaits
        above. **Both of those are properties of other files.** D1 locked the
        single-task model precisely so `Portfolio` is not written from a task
        that is not reading it; if that ever changes, this guard is what stops a
        cancel being sent for a position that no longer exists -- a venue write
        against nothing.

        **THE UNPROTECTED WINDOW IS LOGGED ON ENTRY AND NOT ON EXIT**, and that
        is half of what section 4b asks for. There is no in-process exit event
        because the naked-position state does not resolve in-process; see
        :meth:`_go_naked`. Recorded rather than quietly dropped.
        """
        if self._portfolio.positions.get(signal.symbol) is not position:
            # See the docstring: unreachable today, guarded because the write
            # below is irreversible and the reasoning that makes it unreachable
            # lives in three other files.
            self._refuse(signal, _REASON_CLOSE_NO_POSITION, candle)
            return

        if position.venue_order_list_id is None:
            # RULING 1. The cancel endpoint takes the venue's numeric id, and
            # Binance documents `listClientOrderId` as an alternative --
            # **which this project has never sent.** Falling back to it would
            # stake an irreversible write on an unmeasured wire parameter when
            # the verified path is simply absent here. A refused close costs a
            # missed exit and the position keeps its protection; a cancel that
            # silently addressed nothing would leave both.
            self._refuse(signal, _REASON_CLOSE_NO_VENUE_ID, candle)
            return

        # R-OG, FIRST STEP: AN UNKNOWN COST BASIS IS READ ONCE, BEFORE ANYTHING IRREVERSIBLE.
        # The position is still protected here, so the read costs the unprotected window
        # nothing, and a basis cured now lets the sale below book as any other. It never
        # blocks the exit: whatever it returns, the sequence goes on.
        await self._settle_entry_before_sale(position)

        # M5o P171 (R-OI-1 (4), (5)): THE SALE IS WHAT THE ACCOUNT HOLDS. Held less sold when the
        # entry has settled (every settlement derives it), and, when the settlement could not be
        # read and held is therefore UNKNOWN, `min(bought, the venue's free base rounded down to
        # the lot step)`: the ruling's own words are *"a SELL that must proceed sells min(bought,
        # the venue's free base rounded down to the lot step), and booking waits under R-OG"*. The
        # read is bounded and precedes every write, so a failure refuses a close that has sent
        # nothing, which is what "a failed confirming query means do NOT sell" asks.
        sell_quantity = position.sellable_quantity
        if position.entry_settlement is EntrySettlementState.PENDING_SETTLEMENT:
            readable = await self._held_when_unknown(position)
            if readable is None or readable <= 0:
                self._refuse(signal, _REASON_CLOSE_HELD_UNKNOWN, candle)
                return
            sell_quantity = readable
            # The sale is COMPLETE when it fills what it was sent for (M5o P172, step 3(a)): held
            # is unknown, so `quantity` is not the figure and a sale below it is not a partial.
            position.record_sale_intent(sell_quantity)

        record = PendingClose(
            symbol=signal.symbol,
            entry_bar_time=position.entry_bar_time,
            generation=_CLOSE_GENERATION,
            quantity=sell_quantity,
        )
        # RULING 3: THE DURABLE WRITE PRECEDES THE **CANCEL**, not the sell --
        # and that is a departure from `dispatch`'s ordering worth stating.
        # There, the record covers one venue write and precedes it. Here it
        # covers a SEQUENCE, and the first irreversible step is the cancel. A
        # persist that failed after the cancel would leave a position with its
        # protection gone and no durable trace that anything was attempted;
        # refusing here costs nothing, because nothing has been sent.
        if self._persist_pending is not None:
            try:
                self._persist_pending((*self._pending.values(), record))
            except Exception as exc:
                self._log_failure("persist-close", signal.symbol, exc)
                self._refuse(signal, _REASON_STORE_UNWRITABLE, candle)
                return
        self._pending[signal.symbol] = record

        _log.warning(
            "Cancelling protection to close %s; the position is unprotected from here",
            signal.symbol,
            extra={
                "event": _EVENT_CLOSE_WINDOW_OPEN,
                "symbol": signal.symbol,
                "venue_order_list_id": position.venue_order_list_id,
                "quantity": sell_quantity,
                "candle_time": candle.close_time.isoformat(),
            },
        )

        started_at = utc_now()
        if not await self._cancel_protection(
            signal,
            position,
            candle,
            # Bound as an ``int`` at the one site that proved it is not ``None``,
            # so the narrowing travels with the value rather than being
            # re-established -- or asserted -- further down.
            venue_order_list_id=position.venue_order_list_id,
            started_at=started_at,
        ):
            return

        # RULING 4: RE-QUERY AFTER THE CANCEL. The plan's reads were taken
        # BEFORE it and cannot see a leg that filled DURING it -- which is the
        # one state that makes selling wrong, because the position would already
        # be closed. Section 4b places the confirm after the cancel for exactly
        # this, and `-2011` cannot distinguish already-cancelled from
        # already-filled, so the cancel's own response can never serve.
        legs, _failures = await self._confirm_protective_legs(position, started_at=started_at)
        confirmed = plan_close(legs, booked=position.booked_exit_order_ids)
        if confirmed.action is not CloseAction.SELL:
            _log.warning(
                "Close abandoned after cancel for %s: %s",
                signal.symbol,
                confirmed.action.value,
                extra={
                    "event": _EVENT_CLOSE_ABANDONED,
                    "symbol": signal.symbol,
                    "decision": confirmed.action.value,
                    "detail": confirmed.reason,
                    "candle_time": candle.close_time.isoformat(),
                },
            )
            # The legs are gone and nothing was sold. On ALREADY_CLOSED the
            # venue closed the position for us and the reconciler books it; on
            # HALT the state is unknown. Either way protection no longer rests,
            # so this is the naked state whether or not a sell was attempted.
            self._go_naked(signal, position, candle, _CLOSE_REFUSALS[confirmed.action])
            return

        await self._sell_and_book(signal, position, candle, started_at=started_at)

    async def _held_when_unknown(self, position: Position) -> Decimal | None:
        """``min(bought, the venue's free base rounded down to the lot step)``; ``None`` if unreadable.

        **M5o P171 (R-OI-1 (5)).** The owner's ruling, verbatim: *"With held unknown (entry pending
        settlement), a SELL that must proceed sells min(bought, the venue's free base rounded down
        to the lot step), and booking waits under R-OG."* Held is unknown when the entry's fills
        could not be read, so the base fee is unknown and the account may hold less than was
        bought; the venue's free base is the only bound there is.

        **BOUNDED, by a fresh share of the dispatch deadline, and BEFORE every write** (the caller
        reads it ahead of the cancel): a refused budget or a failed read answers ``None`` and the
        close refuses with nothing sent. The balance is the account's free base for this symbol's
        base asset; a base the account does not list is zero.
        """
        symbol = position.symbol
        now = utc_now()
        bounds = self._budget.bounds_for_next_call(started_at=now, now=now)
        if bounds is None:
            return None
        try:
            balances = await self._client.get_balances(
                timeout_s=bounds.timeout_s, attempts=bounds.attempts
            )
        except Exception as exc:
            self._log_failure("held-unknown-balances", symbol, exc)
            return None
        base = base_asset_of(symbol, self._portfolio.quote_asset)
        free = next((balance.free for balance in balances if balance.asset == base), Decimal(0))
        info = self._symbol_infos.get(symbol)
        step = info.effective_step_size if info is not None else Decimal(0)
        return min(position.quantity, round_step_size(free, step))

    async def _settle_entry_before_sale(self, position: Position) -> None:
        """R-OG step one: read a pending entry's fills ONCE, before the cancel. Never raises.

        **ONLY A POSITION WHOSE ENTRY IS** ``PENDING_SETTLEMENT`` **IS READ**, which is
        the state H1 gave to "the entry filled and its fills were never read". It keys on
        that state and not on ``entry_fill_price``, because the tree keeps ONE cost-basis
        predicate (``classify_bookability``) and a second copy of it is what
        ``test_bookability_criterion_census`` exists to refuse. A position that already
        has its basis is not read.

        **ONE ATTEMPT, NO WAIT** -- ``SINGLE_ATTEMPT``, bounded by what remains of a
        dispatch budget that starts here -- and **A FAILURE IS NOT AN OBSTACLE**: the
        exit is never blocked by missing bookkeeping (R-OG), so any outcome but a settled
        one returns and the sequence goes on to the cancel and the sell. If the basis is
        still unknown when the sale fills, it is recorded as a pending booking instead.

        **THE COST IS UNMEASURED AND IS NOT A TERM OF THE COHERENCE VALIDATOR**: at most
        the two reads of one settlement, once per close of a position still pending, on a
        path where the position is protected. It is charged to the candle pipeline like
        every other dispatch call.
        """
        if position.entry_settlement is not EntrySettlementState.PENDING_SETTLEMENT:
            return
        symbol = position.symbol
        quote_asset = self._portfolio.quote_asset
        started_at = utc_now()
        try:
            parts = (
                None
                if position.order_list_id is None
                else parse_list_client_order_id(position.order_list_id)
            )
            outcome = await settle_entry(
                self._client,
                symbol,
                client_order_id=client_order_id(
                    symbol,
                    position.entry_bar_time,
                    OrderListLeg.WORKING,
                    generation=0 if parts is None else parts.generation,
                ),
                base_asset=base_asset_of(symbol, quote_asset),
                quote_asset=quote_asset,
                bounds=lambda: self._budget.bounds_for_next_call(
                    started_at=started_at, now=utc_now()
                ),
                policy=SINGLE_ATTEMPT,
            )
            if outcome.status is SettlementStatus.SETTLED and outcome.settlement is not None:
                settlement = outcome.settlement
                self._portfolio.complete_entry_settlement(symbol, settlement)
                # M5o P168 (R-OH-2 (1)): parts sold while the cost was unknown are booked as
                # soon as it is known, before this close's own sale is.
                for booked in self._portfolio.complete_pending_parts(symbol, now=utc_now()):
                    _log.warning(
                        "%s: a pending part was COMPLETED, its entry cost now known",
                        symbol,
                        extra={
                            "event": _EVENT_PENDING_PART_COMPLETED,
                            "symbol": symbol,
                            "net_proceeds": booked.net,
                            "allocated_cost": booked.cost,
                            "realised": booked.realised,
                            **entry_fee_fields(position, self._portfolio),
                        },
                    )
                _log.info(
                    "Entry settled at the moment of its close",
                    extra={
                        "event": _EVENT_ENTRY_SETTLED_AT_CLOSE,
                        "symbol": symbol,
                        "order_id": settlement.order_id,
                        "quantity": settlement.quantity,
                        "quote_total": settlement.quote_quantity,
                        "price": settlement.price,
                        "fill_count": settlement.fill_count,
                        "fees": ",".join(f"{fee.asset}={fee.amount}" for fee in settlement.fees),
                    },
                )
        except Exception as exc:  # the exit is never blocked by missing bookkeeping
            self._log_failure("close-entry-settlement", symbol, exc)

    async def _cancel_protection(
        self,
        signal: Signal,
        position: Position,
        candle: Candle,
        *,
        venue_order_list_id: int,
        started_at: datetime,
    ) -> bool:
        """Cancel the whole list. ``True`` to continue, ``False`` to stop.

        **ONE CALL, NOT THREE.** MEASURED at M5c: cancelling one leg
        auto-cancelled the others and the follow-up cancels returned ``-2011``.
        A close path driving three cancels to success would treat its own normal
        teardown as two errors.

        **``-2011`` IS NORMAL AND CONTINUES.** It means the list was already
        terminal -- and it cannot say whether that was a cancel or a FILL, which
        demand opposite actions. That ambiguity is not resolved here and must
        not be: the caller re-queries the legs immediately after, which is the
        only thing that separates them.

        **ANY OTHER FAILURE STOPS, AND PROTECTION IS LEFT IN PLACE.** The venue
        state is unknown, so selling could sell against a live stop. `CRITICAL`
        rather than a warning because entries are not blocked by this -- the
        position keeps whatever protection it has and nothing marks it -- so the
        log line is the only thing an operator gets.
        """
        bounds = self._budget.bounds_for_next_call(started_at=started_at, now=utc_now())
        if bounds is None:
            self._refuse(signal, _REASON_NO_BUDGET, candle)
            return False

        try:
            await self._client.cancel_order_list(
                position.symbol,
                venue_order_list_id,
                timeout_s=bounds.timeout_s,
                attempts=bounds.attempts,
            )
        except OrderNotFoundError:
            # `-2011`: already terminal. NORMAL, and the re-query decides what
            # it meant. Logged at INFO because it is an expected teardown
            # outcome rather than a fault.
            _log.info(
                "Order list for %s was already terminal at cancel",
                signal.symbol,
                extra={
                    "event": _EVENT_CLOSE_CANCEL_TERMINAL,
                    "symbol": signal.symbol,
                    "venue_order_list_id": venue_order_list_id,
                    "candle_time": candle.close_time.isoformat(),
                },
            )
            return True
        except Exception as exc:  # dispatch must never raise
            _log.critical(
                "Cancel failed for %s; the venue state is unknown and nothing was sold",
                signal.symbol,
                extra={
                    "event": _EVENT_CLOSE_CANCEL_FAILED,
                    "symbol": signal.symbol,
                    "venue_order_list_id": position.venue_order_list_id,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "candle_time": candle.close_time.isoformat(),
                },
            )
            self._release_close(signal.symbol)
            self._refuse(signal, _REASON_CLOSE_CANCEL_FAILED, candle)
            return False
        return True

    async def _sell_and_book(
        self, signal: Signal, position: Position, candle: Candle, *, started_at: datetime
    ) -> None:
        """Send the MARKET sell and book what it returns. Never raises.

        **THE SELL IS `MARKET`**, which section 4b rules as *"the one place the
        design accepts unbounded slippage for certainty of exit"* -- a limit
        that missed would leave the position held AND unprotected, which is the
        state this whole sequence exists to minimise.

        **IT CARRIES A DERIVABLE CLIENT ID**, so a timed-out sell is resolvable
        by querying the id we WOULD have sent. C1 built that derivation; this is
        its first caller.

        **THE QUOTE TOTAL IS THE VENUE'S, NEVER A DERIVED PRICE** -- its own
        total, or from 3b-2b the sum of the order's own fills when it gave none.
        Booking takes `exit_quote_total`, because recovering a price by dividing
        is MEASURED lossy -- run 3's own shape round-trips to a 28-digit
        residual, and `_dump_money` writes such a residual into
        `data/state.json` verbatim.

        **THE TAIL'S ORDER IS THE LADDER'S -- `A > P > C > Q`, the project
        owner's Decision 1.** The sell is classified FIRST, on its own
        response's total. A PARTIAL fill fails closed into `_go_naked` with
        ZERO calls after the sell. **ANNOTATED AT M5o P166 (H5, R-OH): THAT
        SENTENCE IS NO LONGER TRUE.** The tail is `_handle_sale` now; a partial
        sale is SETTLED once and its executed part BOOKED, the position is kept
        and the remainder is sold one attempt per bar by `_complete_exit`.
        `_go_naked` is reached by a sale that executed NOTHING (the guard above
        `_handle_sale`). A COMPLETE fill against a position carrying
        no `entry_fill_price` was dropped UNBOOKED by `_sold_unbooked`, priced
        or not -- the owner's PIN-1 -- until M5o P163, and is RECORDED now: it is
        SETTLED once like any other, and `_record_pending_booking` carries its
        figures on the position as a persisted pending booking (R-OG, which
        supersedes PIN-1 for this branch). The requery still waits until P and
        C are decided (PIN-2). A COMPLETE fill the response did not
        price is re-read by its close id; then every remaining fill is SETTLED
        once, and a fill still unpriced takes its total from the settlement's
        summed fills (the 3b ruling). A settlement waiting may cure is DEFERRED
        to `_resolve_close` -- for an unpriced fill too, by the owner's Decision
        2, which removed `_sold_unpriced` -- one waiting cannot cure is HELD
        (R2), and everything else books through `require_bookable`. The
        partial guard precedes the cost-basis branch -- `M5i-043`.
        MEASURED, three states driven through the pre-B-i tree: a partial fill
        with no cost basis reaches `_go_naked` with `close_partial_fill` and
        that is CORRECT, because base remains at the venue and the manual sale
        it instructs is the right action for the remainder. Reversing the two
        would convert that correct line into a claim the position was fully
        sold.

        **IT HAD THREE UNTIL B6, AND THE FIRST TWO WERE ONE.** An unpriced whole
        fill shared the partial's exit, so it inherited a line saying the
        position was still open and telling an operator to sell base that was
        already gone. One guard caught both because there is nothing safe to
        book either way; that is still true, and it was never a reason to give
        them one NAME. `M5i-098`.

        **AND UNTIL 3b-2a THE REQUERY RAN BEFORE THE CLASSIFICATION**, with
        `Q` ahead of `P`, so an unpriced PARTIAL sell reached `_sold_unpriced`,
        whose line says *"THE SELL FILLED IN FULL"* and *"DO NOT SELL THIS BASE
        AGAIN -- the whole position executed"* -- false for a partial, whose
        remainder is still at the venue. Classifying first sends it to
        `_go_naked`, where "still open" is true. `_sold_unpriced` itself was
        removed at 3b-2b.

        **WHAT IT REPLACED WAS NOT A WORDING DEFECT** -- `M5i-045`. Before B-i
        this state fell through to `_book_close`, where `close_position` raised
        `ValueError` from `_realised_from_total` and the handler reported
        `close_book_failed`. MEASURED: the POSITION SURVIVED, in memory, for
        base already sold. Its legs were cancelled, so the classifier answers
        `DIVERGED` and re-stamps it every pass -- `POSITION_STALE` never fires,
        nothing books it, and `UNKNOWN` outside `_TRUSTED_PROTECTION` refuses
        entries PORTFOLIO-WIDE until a restart. That is `_go_naked`'s
        self-refreshing trap arriving without `_go_naked` being called.
        """
        bounds = self._budget.bounds_for_next_call(started_at=started_at, now=utc_now())
        if bounds is None:
            self._go_naked(signal, position, candle, _REASON_NO_BUDGET)
            return

        # M5o P171 (R-OI-1 (4)): the quantity is the CLOSE RECORD's (held, or the bounded free
        # base for an unknown held), written before the cancel, so the sale and the record that
        # tracks it cannot disagree; a sale reached without one sells what is held.
        pending = self._pending.get(position.symbol)
        request = OrderRequest(
            symbol=position.symbol,
            side=OrderSide.SELL,
            type=OrderType.MARKET,
            quantity=pending.quantity
            if isinstance(pending, PendingClose)
            else position.sellable_quantity,
            client_order_id=close_client_order_id(
                position.symbol, position.entry_bar_time, generation=_CLOSE_GENERATION
            ),
        )
        try:
            # **THE SELL IS THE ONE CALL IN THIS SEQUENCE NOT BOUNDED BY `D`,
            # AND THE REASON IS THE PORT.** `ExchangeClient.create_order` takes
            # a request and nothing else -- no `timeout_s`, no `attempts` --
            # where the ADAPTER's own method accepts both. So the bounds
            # computed above cannot be handed to it, and the sell runs under the
            # client's default policy instead.
            #
            # **THE BOUND ON THE PATH THAT MATTERS IS 10.0s, NOT 43.5s** --
            # `M5h-352`. This comment used to end at `CLAUDE.md`'s 43.5s worst
            # case, which reads as though that figure bounds the TIMEOUT path.
            # It does not. `idempotent=False` narrows retries to
            # `RateLimitError`, so a connection timeout takes ONE attempt and
            # the bound is `requests_timeout_s` = 10.0s -- already over
            # `dispatch_deadline_s = 9.0`, with no retry at all. 43.5s is
            # reachable only on FOUR CONSECUTIVE RATE LIMITS, which is a
            # different path and a rarer one.
            #
            # `CLAUDE.md` is not wrong and needs no correction: it states 43.5s
            # as the worst case for a WRITE, names `RateLimitError` as the
            # measurement's basis, and already observes that a write exceeds
            # `D` with no retry at all. What was wrong was quoting its figure
            # here, where the surrounding sentence is about the timeout.
            #
            # Not widened here: the port change is a separate decision and this
            # commit is authorised for one port method. Named rather than left
            # for a reader to discover, because "the sequence is bounded" is
            # true of three calls out of four and the fourth is the write.
            order = await self._client.create_order(request)
        except Exception as exc:  # dispatch must never raise
            self._log_failure("close-sell", signal.symbol, exc)
            # **THE PREDICATE IS THE MARKER, AND IT IS DELIBERATELY WIDE.**
            # `ClientRefusalError` means *no request left this process*, so the
            # sell provably did not happen: nothing rests, and the naked,
            # operator-only state `_go_naked` describes is the true one.
            # EVERYTHING ELSE retains, including outcomes the venue plainly
            # rejected.
            #
            # Wide on purpose, and the asymmetry decides it. Over-retaining
            # costs ONE query and ONE log line, because retention is
            # SINGLE-SHOT -- `_resolve_close`'s `finally` releases the record on
            # every branch, so a record held for an order that does not exist is
            # gone one bar later. Under-retaining discards the only tracking
            # handle for a position that MAY BE LIVE, and there is no third
            # option: `ExchangeAPIError` is produced BOTH by an unclassified
            # venue rejection AND by `BinanceRequestException`, which the
            # library raises only after a 2xx whose body will not parse -- the
            # most ambiguous outcome there is. `translate_binance_error` says so
            # at its own site and marks the split UNRULED, and `.code` cannot
            # separate them either.
            #
            # ANNOTATED BY THE FEE COMMIT: "retention is SINGLE-SHOT" still
            # holds for the record this branch retains when the sell did not
            # fill. A sell that FILLED and whose settlement cannot be read is
            # kept up to `_SETTLEMENT_RETRY_BARS` of the symbol's own candles.
            if isinstance(exc, ClientRefusalError):
                self._go_naked(signal, position, candle, _REASON_CLOSE_SELL_FAILED)
            else:
                self._go_naked_retaining(signal, position, candle)
            return

        # **CLASSIFIED FIRST, ON THE SELL'S OWN TOTAL -- the project owner's
        # Decision 1.** `A > P > C > Q`: the partial and cost-basis facts are
        # decided before this method spends another venue call, so each exits
        # below with ZERO calls after the sell. Until 3b-2a the requery ran
        # first and the predicate was fed its answer; an unpriced partial then
        # classified `NO_QUOTE_TOTAL` and reached `_sold_unpriced`.
        if order.filled_quantity <= 0:
            # THE SELL EXECUTED NOTHING (an `EXPIRED` or `CANCELED` answer). This is not a
            # partial execution, so R-OH does not reach it: protection is cancelled, the whole
            # position is still held and unprotected, and `_go_naked` is exactly right -- as it
            # was when this branch was the partial's (ANNOTATED AT M5o P166: it answered
            # `PARTIAL_FILL` for zero executed because `0 != position.quantity`).
            self._go_naked(signal, position, candle, _REASON_CLOSE_PARTIAL_FILL)
            return
        await self._handle_sale(position, candle, order=order, bounds=bounds)

    async def _handle_sale(
        self, position: Position, candle: Candle, *, order: Order, bounds: CallBounds
    ) -> None:
        """What a sale of ``position``'s base that EXECUTED something does to the books. Never raises.

        **THE TAIL OF** :meth:`_sell_and_book`, **FACTORED OUT AT M5o P166 (H5)** so the
        remainder's sale (:meth:`_complete_exit`) takes the same road as the first: classify
        on the sale's own response (``A > P > C > Q``), settle its fills once, then book a
        complete sale through ``close_position``, record one whose cost basis is unknown as a
        pending booking, hold what the ledger cannot subtract, defer what waiting may cure --
        and, new, BOOK A PARTIAL SALE'S EXECUTED PART (R-OH (1)). Nothing about the other rows
        changed; ``signal`` became ``position.symbol``, which is all the tail ever read of it.

        ``order.filled_quantity`` is positive: the caller handles an unexecuted sale.
        """
        total = order.filled_quote_quantity
        verdict = classify_bookability(
            position=position,
            filled_quantity=order.filled_quantity,
            filled_quote_quantity=total,
        )

        if verdict.outcome is BookabilityOutcome.PARTIAL_FILL:
            # P. R-OH (1), WHICH SUPERSEDES RULING 5. This branch FAILED CLOSED into
            # `_go_naked` until M5o P166 because a partial fill "CANNOT BE REPRESENTED":
            # `close_position` deletes the whole entry. `Portfolio.book_partial_exit` is the
            # representation: the part's own fills are settled once (the one call P may spend,
            # as Q's was), booked with its own realised figure against its allocated share of
            # the entry cost (P167, R-OH-1 (1); it read "booked as cash against an accumulated
            # cost basis" under P166), and the position keeps the rest. The record is RELEASED -- this sale is accounted -- and the
            # remainder is sold on the symbol's next bar by `_complete_exit`. A settlement
            # that cannot be read is deferred exactly as a complete sale's is, and a fee this
            # ledger cannot subtract holds the position (R2).
            settled = await self._settle(
                position.symbol, order_id=order.order_id, executed_quantity=order.filled_quantity
            )
            if isinstance(settled, HeldExit):
                self._hold_close(
                    position,
                    settled,
                    candle,
                    site="sell",
                    quantity=order.filled_quantity,
                    quote_total=total,
                )
                return
            if not isinstance(settled, ExitSettlement):
                self._defer_settlement(
                    position.symbol, position, candle, order=order, total=total, failure=settled
                )
                return
            if self._book_settled_part(
                position, order=order, settlement=settled, candle=candle, site="sell"
            ):
                self._release_close(position.symbol)
            return

        # B-i. A COMPLETE sell against a position with NO COST BASIS (`NO_COST_BASIS`)
        # is NOT decided here any more: it falls through to the settlement fetch below
        # and is RECORDED, not dropped (R-OG). **THE LADDER STILL PUTS `NO_COST_BASIS`
        # AFTER `PARTIAL_FILL`** -- `M5i-043` -- so a partial fill with no cost basis
        # answered `PARTIAL_FILL` and left above, where `_go_naked`'s "still open" and
        # "sell the base by hand" are TRUE because base remains at the venue. Reaching
        # here means the sell was COMPLETE, so telling the operator to sell again would
        # instruct a SECOND sale of an asset already gone -- `M5i-035` measured exactly
        # that when the two were collapsed.
        #
        # **IT NO LONGER SPENDS ZERO CALLS.** The project owner's PIN-1 (*"Route
        # directly to `_sold_unbooked` (drop position, zero venue calls)"*) is
        # SUPERSEDED for this branch by R-OG: a sale is never dropped from the books, and
        # the figures that will book it are the sale's own fills, which one settlement
        # fetch reads. R6 forbids a query made to search for an explanation; settling a
        # fill the venue has CONFIRMED is not one. A requery by close id is still not
        # made (PIN-2): the settlement supplies the total when the venue gave none.

        if verdict.outcome is BookabilityOutcome.NO_QUOTE_TOTAL:
            # Q, and only now: P and C are decided. P-c's fallback, kept (G):
            # `newOrderRespType` is set NOWHERE in this tree, so the response
            # type is the venue's default and the shape is DOCUMENTED rather
            # than measured here -- the only MARKET payload this repository
            # holds is a hand-written fixture. So the total is not assumed: the
            # sell is re-read by the id it was sent under, and a priced re-read
            # re-takes the verdict. An unpriced one leaves it Q, and the
            # settlement below supplies the total from the order's own fills.
            requeried = await self._requery_sell_total(position, bounds)
            if requeried is not None:
                total = requeried
                verdict = classify_bookability(
                    position=position,
                    filled_quantity=order.filled_quantity,
                    filled_quote_quantity=total,
                )

        # THE ONE SETTLEMENT FETCH, on every path that reaches here -- priced by
        # the venue, or Q. A missing total spends no call of its own: the fills
        # the fee needs are the fills that sum to the total.
        settled = await self._settle(
            position.symbol, order_id=order.order_id, executed_quantity=order.filled_quantity
        )
        if isinstance(settled, HeldExit):
            # R2: TERMINAL, AND NOT A DEFERRAL. The record written before the
            # cancel is KEPT -- so the close_pending guard refuses a second sell
            # -- and the position is KEPT, held. No `_refuse`: the close
            # succeeded. `quote_total` is the venue's when it gave one, and the
            # hold line omits it otherwise.
            self._hold_close(
                position,
                settled,
                candle,
                site="sell",
                quantity=order.filled_quantity,
                quote_total=total,
            )
            return
        if not isinstance(settled, ExitSettlement):
            # SITE A DEFERS ON EVERY FAILURE WAITING MAY CURE -- transport,
            # empty, incomplete. Ruled by the project owner: the sell SUCCEEDED,
            # so nothing is dropped here; the record is kept and
            # `_resolve_close` settles it on the next bar, where the one place a
            # filled close is dropped decides. A fee this ledger cannot subtract,
            # or a fill that is not a sell, is R2's hold, above.
            #
            # **AND SO DOES Q, BY THE PROJECT OWNER'S DECISION 2**, verbatim:
            # *"Deprecate and remove `_sold_unpriced`. Route any trade query
            # failure or incomplete fill resolution at Site A directly through
            # the standard deferral pathway to Site B under the in-memory N = 5
            # bar retention ceiling."* `total` is then `None` and the deferral
            # line omits it.
            self._defer_settlement(
                position.symbol, position, candle, order=order, total=total, failure=settled
            )
            return
        if verdict.outcome is BookabilityOutcome.NO_COST_BASIS:
            # R-OG: THE SALE FILLED, ITS FIGURES ARE SETTLED, AND THE ENTRY'S COST BASIS IS
            # STILL UNKNOWN (the pre-sale read in `_execute_close` did not cure it). The
            # exit was never blocked; the BOOKING waits, recorded on the position and
            # persisted, until reconciliation reads the entry. The close record is
            # released only past a successful record: a refused one is HELD instead,
            # which keeps the record and says so at CRITICAL -- the sale is never silent.
            self._warn_if_totals_disagree(position.symbol, total, settled, candle, site="sell")
            if self._record_pending_booking(
                position,
                candle,
                order=order,
                total=total,
                settlement=settled,
                site="sell",
                basis_known=False,
            ):
                self._release_close(position.symbol)
            return
        if verdict.outcome is BookabilityOutcome.NO_QUOTE_TOTAL:
            # THE 3b RULING: *"sum an order's fills' quote_quantity to supply a
            # missing total, and re-classify."* `settle_exit` has already shown
            # those fills account for the whole executed quantity.
            verdict = classify_bookability(
                position=position,
                filled_quantity=order.filled_quantity,
                filled_quote_quantity=total,
                fills_total=settled.quote_quantity,
            )
        else:
            self._warn_if_totals_disagree(
                position.symbol, verdict.total, settled, candle, site="sell"
            )
        # THE ONE GUARD between the re-classification and the ledger write. Until
        # 3b-2b this fall-through was unguarded here: it booked whatever the
        # re-taken verdict carried, safe only because the ladder's order made it
        # BOOKABLE.
        #
        # **P-3c (the owner's P94): A RAISE HERE IS HELD AND REPORTED, NEVER LEFT TO
        # ESCAPE.** The sell has already filled, so nothing above can be undone
        # and a bare raise reaches the engine's handler as a `collaborator_failed`
        # far from the close it interrupted, with the close record kept and the
        # position neither held nor booked. The inputs to the verdict -- the
        # sell's own executed quantity and quote total, and the settlement's fills
        # -- exist only AFTER the sell, so the check cannot move before it
        # (`M5l-239`); this catches it instead. Unreachable under the ruled ladder.
        try:
            booked_total, source = require_bookable(verdict)
        except ValueError as exc:
            self._hold_unbookable_close(
                position, candle, order=order, total=total, failure=exc, site="sell"
            )
            return
        self._book_close(
            position.symbol,
            position,
            candle,
            total=booked_total,
            source=source,
            order=order,
            settlement=settled,
        )
        self._release_close(position.symbol)

    async def _settle(
        self, symbol: str, *, order_id: str, executed_quantity: Money
    ) -> ExitSettlement | HeldExit | Exception:
        """One order's fills, settled -- or a HOLD, or the failure waiting may cure.

        Never raises those. Bounded by ``settlement_bounds`` --
        ``reconcile_deadline_s`` at one attempt -- and not by the dispatch
        budget. Exactly one value, and the caller branches on WHICH: an
        ``ExchangeError`` or ``FeeFillsIncompleteError`` may cure by waiting
        and comes back as the exception; any other ``FeeUnresolvableError`` --
        a fee in an asset this ledger cannot subtract, or a fill that is not a
        sell -- cannot, and comes back as the :class:`HeldExit` to hold (R2).
        """
        try:
            trades = await self._client.get_my_trades(
                symbol,
                order_id=order_id,
                timeout_s=self._settlement_bounds.timeout_s,
                attempts=self._settlement_bounds.attempts,
            )
        except ExchangeError as exc:
            return exc
        try:
            return settle_exit(
                trades,
                order_id=order_id,
                quote_asset=self._portfolio.quote_asset,
                executed_quantity=executed_quantity,
            )
        except FeeFillsIncompleteError as exc:
            return exc
        except FeeUnresolvableError as exc:
            return held_exit(trades, order_id=order_id, error=exc)

    def _held(self, symbol: str) -> bool:
        """Whether this symbol's position is HELD (R2): its exit filled and cannot be booked."""
        position = self._portfolio.positions.get(symbol)
        return position is not None and position.settlement_hold

    def _booking_owed(self, symbol: str) -> bool:
        """Whether this symbol's position carries a PENDING BOOKING (R-OG): sold, not yet booked."""
        position = self._portfolio.positions.get(symbol)
        return position is not None and position.pending_booking is not None

    def _hold_close(
        self,
        position: Position,
        held: HeldExit,
        candle: Candle,
        *,
        site: str,
        quantity: Money,
        quote_total: Money | None,
    ) -> None:
        """R2 at the executor: hold the position, KEEP the close record, say it once.

        ``hold_settlement`` marks the position and writes ``UNKNOWN`` to its
        protection. The retention count is cleared, because a held close is not
        a deferral and must never time out into the unbooked drop. The record
        is kept, so ``dispatch``'s close_pending guard refuses a second sell,
        and ``__call__`` skips it before any venue call.
        """
        position.hold_settlement()
        self._settlement_deferrals.pop(position.symbol, None)
        _log.critical(
            HOLD_MESSAGE,
            position.symbol,
            extra={
                "event": EVENT_SETTLEMENT_HELD,
                "symbol": position.symbol,
                "site": site,
                "candle_time": candle.close_time.isoformat(),
                **hold_fields(
                    held,
                    quote_asset=self._portfolio.quote_asset,
                    quantity=quantity,
                    quote_total=quote_total,
                ),
            },
        )

    def _hold_unbookable_close(
        self,
        position: Position,
        candle: Candle,
        *,
        order: Order,
        total: Money | None,
        failure: ValueError,
        site: str,
    ) -> None:
        """P-3c: the sell FILLED and the booking guard refused it. HOLD, KEEP the record, say it once.

        **ONE HOLD FOR BOTH SITES, and ``site`` says which** (``"sell"`` from
        ``_sell_and_book``, ``"resolution"`` from ``_resolve_close``: the
        vocabulary ``exit_settlement_held`` and ``close_settlement_deferred``
        already use for these two places). It is required, with no default, so a
        caller cannot forget to say. From M5l P95 (C55, ``M5l-240``) Site B
        calls it too.

        The same mechanism as :meth:`_hold_close` -- ``hold_settlement`` marks the
        position and writes ``UNKNOWN`` to its protection, the retention count is
        cleared, and the close record is KEPT so ``dispatch``'s close_pending
        guard refuses a second sell and ``__call__`` skips it -- with a CRITICAL
        of its OWN, because ``HeldExit`` cannot describe it: its ``cause`` has two
        members and ``require_bookable``'s refusal is neither (``M5l-212``'s
        shape, and C47's answer to it). ``failure`` is the guard's own message,
        which names the verdict's outcome and reason. ``quote_total`` is OMITTED
        when the venue gave none, never ``null``.
        """
        position.hold_settlement()
        self._settlement_deferrals.pop(position.symbol, None)
        fields: dict[str, object] = {
            "event": _EVENT_CLOSE_UNBOOKABLE_HELD,
            "symbol": position.symbol,
            "site": site,
            "order_id": order.order_id,
            "executed_qty": order.filled_quantity,
            "close_client_order_id": close_client_order_id(
                position.symbol, position.entry_bar_time, generation=_CLOSE_GENERATION
            ),
            "error_type": type(failure).__name__,
            "error": str(failure),
            "candle_time": candle.close_time.isoformat(),
            "resolution": (
                "THE SELL FILLED and THE BOOKING GUARD REFUSED IT. NOTHING WAS BOOKED. THE BASE "
                "IS ALREADY SOLD: DO NOT SELL IT BY HAND. The position is HELD in memory with "
                "untrusted protection and its close record is kept, so a second sell is refused "
                "and ENTRIES ARE REFUSED PORTFOLIO-WIDE until an operator acts. "
                "A restart re-settles from the record: the boot books it if the fills now read, "
                "and otherwise refuses the boot (then use the release tool)."
            ),
        }
        if total is not None:
            fields["quote_total"] = total
        _log.critical(
            "%s: the close sell FILLED and the booking guard refused it -- NOTHING WAS BOOKED and "
            "the position is HELD until an operator acts",
            position.symbol,
            extra=fields,
        )

    def _defer_settlement(
        self,
        symbol: str,
        position: Position,
        candle: Candle,
        *,
        order: Order,
        total: Money | None,
        failure: Exception | None,
    ) -> None:
        """The sell FILLED and its settlement is not readable yet: keep, mark, say so.

        ``symbol`` replaced ``signal`` at M5o P166 (H5), when :meth:`_handle_sale` was factored
        out so the remainder's sale, which has no signal, takes the same road; the method only
        ever read ``signal.symbol``.

        Nothing is booked and nothing is dropped. The ``PendingClose`` written
        before the cancel stays in memory and on disk, so the next candle's
        ``_resolve_close`` re-reads the sell by its derived id and settles it,
        within ``_SETTLEMENT_RETRY_BARS`` of the symbol's own candles.
        Protection is marked ``UNKNOWN`` for ``_go_naked_retaining``'s reason: it
        was cancelled before the sell, and that refuses entries meanwhile.

        **No ``_refuse``**, for ``_record_pending_booking``'s reason (and, before M5o
        P163, ``_sold_unbooked``'s): the close SUCCEEDED. And the CLOSE guard in ``dispatch`` refuses a second close on
        this symbol while the record is held.

        **FROM 3b-2b IT ALSO TAKES A SELL THE VENUE DID NOT PRICE**, by the
        project owner's Decision 2: its fills are both the fee and the total,
        so one unreadable settlement leaves both unknown and Site B supplies
        both. ``total`` is then ``None`` and ``quote_total`` is OMITTED from the
        line, never written null.
        """
        position.protection = ProtectionState.UNKNOWN
        self._settlement_deferrals.setdefault(symbol, 0)
        held_record = self._pending.get(symbol)
        extra: dict[str, object] = {
            "event": _EVENT_CLOSE_SETTLEMENT_DEFERRED,
            "symbol": symbol,
            "site": "sell",
            "order_id": order.order_id,
            "executed_qty": order.filled_quantity,
            "close_client_order_id": close_client_order_id(
                position.symbol,
                position.entry_bar_time,
                generation=_CLOSE_GENERATION if held_record is None else held_record.generation,
            ),
            "error_type": None if failure is None else type(failure).__name__,
            "error": None if failure is None else str(failure),
            "candle_time": candle.close_time.isoformat(),
        }
        if total is not None:
            # OMITTED WHEN ABSENT, never null -- Decision 2's unpriced input.
            extra["quote_total"] = total
        _log.warning(
            "%s close sell FILLED and its fee is not yet settled; the record is kept and "
            "settlement is retried at resolution",
            symbol,
            extra=extra,
        )

    def _warn_if_totals_disagree(
        self,
        symbol: str,
        venue_total: Money | None,
        settlement: ExitSettlement,
        candle: Candle,
        *,
        site: str,
    ) -> None:
        """H: ONE WARNING when the venue's total and the fills' sum differ. The venue's is booked.

        Called on the venue path only, after a settlement succeeded, at both
        executor sites -- ``site`` says which. On the fills path the booked
        figure IS the sum and there is nothing to compare. ``venue_total`` is
        ``Money | None`` only because the verdict carries it that way.
        """
        if venue_total is None or settlement.quote_quantity == venue_total:
            return
        _log.warning(
            DISAGREE_MESSAGE,
            symbol,
            extra={
                "event": EVENT_QUOTE_TOTALS_DISAGREE,
                "symbol": symbol,
                **disagreement_fields(
                    order_id=settlement.order_id,
                    venue_total=venue_total,
                    fills_total=settlement.quote_quantity,
                    quote_asset=self._portfolio.quote_asset,
                    site=site,
                ),
                "candle_time": candle.close_time.isoformat(),
            },
        )

    async def _requery_sell_total(self, position: Position, bounds: CallBounds) -> Money | None:
        """The sell's quote total, read back by the id we sent. ``None`` if not.

        Its own method so the fallback is one call with one failure mode, and so
        a reader can see that the total is never invented -- it is either the
        venue's or absent.
        """
        # The id of the sale in hand: the record's generation (a remainder's attempt number),
        # `_CLOSE_GENERATION` for the first sale, which has the same record.
        sold_record = self._pending.get(position.symbol)
        try:
            sold = await self._client.get_order(
                position.symbol,
                client_order_id=close_client_order_id(
                    position.symbol,
                    position.entry_bar_time,
                    generation=_CLOSE_GENERATION if sold_record is None else sold_record.generation,
                ),
                timeout_s=bounds.timeout_s,
                attempts=bounds.attempts,
            )
        except Exception as exc:  # never raises; the caller fails closed
            self._log_failure("close-sell-requery", position.symbol, exc)
            return None
        return sold.filled_quote_quantity

    def _book_close(
        self,
        symbol: str,
        position: Position,
        candle: Candle,
        *,
        total: Money,
        source: TotalSource,
        order: Order,
        settlement: ExitSettlement,
    ) -> bool:
        """Credit, accrue and delete -- the bot's own exit reaching the ledger.

        ``total`` is the venue's own quote total, or the sum of the order's own
        fills when the venue gave none; ``source`` says which, and both of this
        method's lines carry it through ``quote_total_fields`` (3b-2b).

        **IT RETURNS WHETHER IT WROTE. Option 3, half (i).** ``True`` only past
        the write; ``False`` from the ``except``. The verdict is what lets a
        CALLER report the booking as a CONSEQUENCE rather than predict it, which
        is `M5h-371`'s fix -- and this method never had that defect, because its
        own success line already sits past the write (`M5i-010`).

        **SO THIS RETURN IS FOR SYMMETRY AND FOR (ii), NOT FOR A CALLER TODAY.**
        `_sell_and_book` emits no resolution label and ignores it, so nothing
        here changes behaviour. It is typed now rather than later because the
        two booking methods are one contract and a verdict on only one of them
        is the drift this file keeps finding.

        **A `bool` RATHER THAN A VALUE OBJECT, deliberately.** `CLAUDE.md`
        requires a frozen object carrying its reason where a refusal has
        REASONS to carry -- `SizingDecision` is the worked case. This has one:
        the write landed, or it raised and the exception is already logged at
        this site with its type and message. A second carrier would duplicate
        what the CRITICAL beside it holds.

        **THE SECOND BOOKING PATH, AND DELETION IS WHAT KEEPS THEM APART.**
        `_book_exits` books venue-triggered fills from a `ProtectionAssessment`;
        this books a sell the bot itself sent, which that path can never see --
        cancelled legs classify `DIVERGED` and carry no `ExitFill`. Both end in
        `close_position`, which deletes the symbol, and
        `reconcile_open_positions` builds its work list from `open_positions` --
        so whichever books first makes the other structurally blind.

        **THIS IS THE BOOKING DELETION. THE OTHER ONE DOES NOT BOOK.**
        `_drop_position_unbooked` also removes from `portfolio.positions`, and
        credits nothing: it is the C5c resolution letting go of a record whose
        cost basis no longer exists. Named at both sites rather than at one,
        because a second way to remove from a collection is the second-source-
        of-truth shape `CLAUDE.md` warns about, and a reader who opens only one
        of them would not know the other was there.

        **THAT OTHER ONE HAD TWO CALLERS UNTIL M5o P163, AND THE SECOND WAS ON THIS
        PATH.** `_sold_unbooked` sat between this method and `_go_naked` in
        `_sell_and_book`'s tail: a complete sell whose position carries no
        `entry_fill_price` was dropped there instead of reaching here. It is gone
        (R-OG): that sale is now RECORDED on the position by
        `_record_pending_booking` and booked later through `close_position`. The
        deletion inventory is TWO paths still, and `_drop_position_unbooked`'s only
        callers are `_resolve_close`'s own branches.
        """
        try:
            realised = self._portfolio.close_position(
                position.symbol, exit_quote_total=total, now=utc_now(), fee=settlement.fee
            )
        except Exception as exc:
            # The credit may have landed and the accrual raised -- the C12
            # residual, and this is a second caller of it. A position the
            # portfolio still holds survives, so the failure is visible and
            # repeating rather than silent; if it holds none, `close_position`
            # raised `PositionNotHeldError` before writing anything (P-3e).
            _log.critical(
                "Booking the close of %s failed after the sell landed",
                symbol,
                extra={
                    "event": _EVENT_CLOSE_BOOK_FAILED,
                    "symbol": symbol,
                    **quote_total_fields(total, source),
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )
            return False

        _log.info(
            "Closed %s",
            symbol,
            extra={
                "event": _EVENT_CLOSE_BOOKED,
                "symbol": symbol,
                **quote_total_fields(total, source),
                **entry_total_fields(position.entry_quote_total),
                **entry_fee_fields(position, self._portfolio),
                "realised": realised,
                # `order_id` and `quantity` are the settlement's, EQUAL BY
                # CONSTRUCTION to `order.order_id` and `order.filled_quantity`,
                # which this line used to log: `_settle` hands `settle_exit`
                # both, and it filters on the first and refuses unless the
                # fills sum to the second.
                **settlement_fields(settlement, order_created_at=order.created_at),
                "candle_time": candle.close_time.isoformat(),
            },
        )
        return True

    def _record_pending_booking(
        self,
        position: Position,
        candle: Candle,
        *,
        order: Order,
        total: Money | None,
        settlement: ExitSettlement | None,
        site: str,
        basis_known: bool,
    ) -> bool:
        """The sell COMPLETED and is not yet in the books: record it as OWED. **R-OG, R-OG-1.**

        **TWO CALLERS' WORTH OF REASONS, ONE RECORD.** The sale is owed either because the
        position has no cost basis (``basis_known`` False: the entry leg is unread) or,
        from R-OG-1 (a), because the sale's OWN fills could not be read within
        ``_SETTLEMENT_RETRY_BARS`` of the symbol's bars (``settlement`` is ``None``: the
        sale leg is unread). The sale's order id and executed quantity are known from the
        moment the sell answered, so an unreadable sale is RECORDED rather than dropped; the
        reconciliation driver reads each leg that is owed and books when both are measured.
        ``basis_known`` is the verdict the caller already took from ``classify_bookability``
        (anything but ``NO_COST_BASIS``), carried here so this method does not ask a second
        question of the position about its cost basis: the tree still has ONE predicate.

        **IT REPLACES** ``_sold_unbooked``, which dropped the position and booked
        nothing. The project owner's ruling R-OG, verbatim: *"an exit is never blocked
        by missing bookkeeping, and a sale is never dropped from the books"*. The sale's
        own figures -- order id, quantity, quote total, fee beside its asset, fill count
        and time -- are carried on the position as a :class:`PendingBooking`, which the
        store persists, and the position STAYS in the portfolio, counted, with
        ``UNKNOWN`` protection so entries are refused while a booking is owed. The
        reconciliation driver reads the entry's fills each bar of the symbol and books
        the sale through ``Portfolio.close_position`` when they read.

        **THE TOTAL IS THE VENUE'S WHEN IT GAVE ONE, AND THE SUM OF THE ORDER'S OWN
        FILLS WHEN IT DID NOT** -- the 3b ruling -- and ``total_source`` says which, as
        every booking line does. Nothing is divided.

        **IT RETURNS WHETHER IT RECORDED.** ``False`` means ``Portfolio`` refused the
        record (a quantity that is not the position's, a second booking) and the
        position has been HELD instead through :meth:`_hold_unbookable_close`, which
        keeps the close record, so the caller must NOT release it. Nothing is
        ever silent: a sale that could be neither recorded nor held would be the drop
        this method exists to end.

        **THE ATTEMPT COUNT RESTARTS AT THE SALE.** ``entry_settlement_attempts`` counted
        the failures before the sale, and a position already at the ceiling would
        otherwise be abandoned the moment it was sold. The ceiling now bounds the
        attempts made SINCE the sale. And a position whose settlement state read
        ``SETTLED`` with no basis is set ``PENDING_SETTLEMENT``, because that state is
        what the driver's retry keys on and ``complete_entry_settlement`` requires.

        **IT DOES NOT CALL** ``_refuse``, for ``_go_naked``'s opposite reason: the close
        SUCCEEDED, the position is flat at the venue and the signal got what it asked for.
        The tree still has exactly two ways a position leaves ``positions``; this adds a
        third STATE and no third deletion.
        """
        booked_total: Money | None
        source: TotalSource | None
        sale: SaleSettlement | None
        if settlement is not None:
            booked_total = total if total is not None else settlement.quote_quantity
            source = "venue" if total is not None else "fills"
            sale = SaleSettlement(
                fee=settlement.fee,
                filled_at=settlement.filled_at,
                fill_count=settlement.fill_count,
            )
            quantity = settlement.quantity
        else:
            # The sale's fills are unread: the venue's own total if it gave one (the mapper
            # reads a negative one as absent), else none -- both or neither, never a zero.
            booked_total = total
            source = None if total is None else "venue"
            sale = None
            quantity = order.filled_quantity
        booking = PendingBooking(
            order_id=order.order_id,
            quantity=quantity,
            quote_total=booked_total,
            total_source=source,
            settlement=sale,
            order_created_at=order.created_at,
        )
        try:
            self._portfolio.record_pending_booking(position.symbol, booking)
        except ValueError as exc:
            self._hold_unbookable_close(
                position, candle, order=order, total=total, failure=exc, site=site
            )
            return False
        if not basis_known:
            if position.entry_settlement is not EntrySettlementState.PENDING_SETTLEMENT:
                position.entry_settlement = EntrySettlementState.PENDING_SETTLEMENT
            position.entry_settlement_attempts = 0
        # Each leg's ceiling bounds the attempts made SINCE the sale, counted apart.
        position.sale_settlement_attempts = 0
        owed_fields: dict[str, object] = {}
        if booked_total is not None and source is not None:
            # `owed_*`, NOT `quote_total`: nothing is booked yet, and `quote_total` with its
            # source means the figure `close_position` was handed (the booking-line census
            # holds that key to the booking emitters).
            owed_fields = {"owed_quote_total": booked_total, "owed_quote_total_source": source}
        if sale is not None:
            waits_for = "the entry's fills"
        elif basis_known:
            waits_for = "the sale's own fills"
        else:
            waits_for = "the sale's fills and the entry's fills"
        _log.warning(
            "%s: the close sell FILLED and %s -- the sale is RECORDED and will be booked when "
            "%s read",
            position.symbol,
            "its fills could not be read" if sale is None else "its cost basis is unknown",
            waits_for,
            extra={
                "event": _EVENT_CLOSE_BOOKING_PENDING,
                "symbol": position.symbol,
                "site": site,
                "close_client_order_id": close_client_order_id(
                    position.symbol, position.entry_bar_time, generation=_CLOSE_GENERATION
                ),
                **owed_fields,
                **pending_booking_fields(booking),
                "candle_time": candle.close_time.isoformat(),
                "resolution": (
                    "THE SELL FILLED AND IS RECORDED. DO NOT SELL THIS BASE BY HAND. The "
                    "position stays in the portfolio with untrusted protection, so ENTRIES ARE "
                    "REFUSED PORTFOLIO-WIDE until it is booked. Each leg that is not yet read "
                    f"({waits_for}) is read on each bar of this symbol and the sale is booked "
                    "when both are read; after a bounded number of attempts on a leg one "
                    "CRITICAL is raised naming it and the record is kept for an operator, "
                    "never deleted. A restart keeps the record."
                ),
            },
        )
        return True

    # -- R-OH: a partly executed exit ---------------------------------------
    def _book_settled_part(
        self,
        position: Position,
        *,
        order: Order,
        settlement: ExitSettlement,
        candle: Candle,
        site: str,
    ) -> bool:
        """R-OH (1): book ONE executed part of ``order`` against ``position``. Never raises. ``True`` if booked.

        **THE EXECUTOR'S CALLER OF** ``Portfolio.book_partial_exit`` **(the driver and the boot are
        the others).** The part's own fills were settled by the caller, so ``settlement`` carries
        the fee and, when the venue priced nothing, the total. The booked total is the VENUE's when
        it gave one and the sum of the order's own fills otherwise, as for a whole sale, and one
        ``WARNING`` names both when they differ. **Idempotent by order id**: a part already booked
        returns ``True`` and writes nothing, because the same order may be read again.

        A raise from the ledger is a ``CRITICAL`` and ``False``, with the position as it was: the
        operation refuses before it writes. The state is then retried by whatever read the order
        (Site B's next bar, the driver's next pass), which is the same retry a whole sale gets.
        """
        symbol = position.symbol
        if order.order_id in position.booked_exit_order_ids:
            return True
        venue_total = order.filled_quote_quantity
        total = settlement.quote_quantity if venue_total is None else venue_total
        source: TotalSource = "fills" if venue_total is None else "venue"
        self._warn_if_totals_disagree(symbol, venue_total, settlement, candle, site=site)
        try:
            booking = self._portfolio.book_partial_exit(
                symbol,
                order_id=order.order_id,
                quantity=order.filled_quantity,
                quote_total=total,
                fee=settlement.fee,
                now=utc_now(),
            )
        except Exception as exc:
            _log.critical(
                "Booking an executed part of the exit of %s failed",
                symbol,
                extra={
                    "event": _EVENT_EXIT_PART_BOOK_FAILED,
                    "symbol": symbol,
                    "site": site,
                    "order_id": order.order_id,
                    "executed_qty": order.filled_quantity,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )
            return False
        _log.warning(
            "%s: booked an executed part of its exit; the rest is sold one attempt per bar",
            symbol,
            extra={
                "event": _EVENT_EXIT_PART_BOOKED,
                "site": site,
                "symbol": symbol,
                "remaining_quantity": position.quantity,
                "exited_quantity": position.exited_quantity,
                "net_proceeds": booking.net,
                "allocated_cost": booking.cost,
                "realised": booking.realised,
                "pending_part": booking.pending,
                "exited_net_quote": position.exited_net_quote,
                **entry_fee_fields(position, self._portfolio),
                **quote_total_fields(total, source),
                **settlement_fields(settlement, order_created_at=order.created_at),
                "candle_time": candle.close_time.isoformat(),
            },
        )
        self._persist_quietly(tuple(self._pending.values()), symbol)
        return True

    async def _correct_protections(self, candle: Candle, *, started_at: datetime) -> None:
        """R-OI-1 (6): re-protect a position whose legs rest for more than it holds. Never raises.

        **ON THE SYMBOL'S OWN CANDLE, ONE POSITION**, like :meth:`_complete_exits`, and from the
        position's state alone: a position opened at dispatch, one whose pending entry settled
        late and one restored at boot all carry ``entry_held`` and ``protective_quantity``, so one
        check on the next bar covers every way held can come to be below what the legs rest for.
        A symbol with a record in flight is left to that record.
        """
        position = self._portfolio.positions.get(candle.symbol)
        if position is None or candle.symbol in self._pending or not needs_correction(position):
            return
        try:
            await self._correct_protection(position, candle, started_at=started_at)
        except Exception as exc:  # a candle handler: never raises
            self._log_failure("correct-protection", candle.symbol, exc)

    async def _correct_protection(
        self, position: Position, candle: Candle, *, started_at: datetime
    ) -> None:
        """Cancel the oversized list, place an OCO for what is held, else sell what is held.

        In order, and each step refuses to begin rather than abandoning a write in flight: the
        cancel (ONE call, ``-2011`` meaning already terminal); a re-read of the legs, which must
        plan ``SELL`` (a leg that filled while cancelling is the reconciler's to book, never sold
        against); up to :data:`CORRECTION_ATTEMPT_LIMIT` placements of an OCO at the NEXT
        generation, which a timed-out one retries under the same ids (a duplicate is refused by
        the venue, measured for a live list at section 8 of ``docs/QC_PROTECTIVE_ORDERS.md``); and,
        if none lands, the ruling's fallback, the ``MARKET`` sell of held through the close
        sequence's own sell-and-book. A stop-only position has no OCO to place and goes straight
        to that sale (``execution/correction.py``'s module docstring says why).

        **NOTHING IS PROTECTED BETWEEN THE CANCEL AND A LANDED PLACEMENT**, and the window is this
        bar's. A crash inside it leaves a position with no legs and a boot that restores it as
        cancelled protection with the base free, which sells it (``RestoreAndClose``).
        """
        symbol = position.symbol
        venue_list_id = position.venue_order_list_id
        if venue_list_id is None:  # pragma: no cover - needs_correction proved it
            return
        plan = plan_correction(position)
        signal = Signal(
            symbol=symbol,
            action=SignalAction.CLOSE,
            price=candle.close,
            timestamp=candle.close_time,
        )
        _log.warning(
            "Correcting %s's protection: its legs rest for %s and the account holds %s",
            symbol,
            position.protective_quantity,
            plan.held,
            extra={
                "event": _EVENT_CORRECTION_STARTED,
                "symbol": symbol,
                "protective_quantity": position.protective_quantity,
                "held": plan.held,
                "generation": plan.generation,
                "stop_only": plan.oco is None,
                "candle_time": candle.close_time.isoformat(),
            },
        )

        bounds = self._budget.bounds_for_next_call(started_at=started_at, now=utc_now())
        if bounds is None:
            return  # refused to BEGIN; the position is untouched and the next bar retries
        try:
            await self._client.cancel_order_list(
                symbol, venue_list_id, timeout_s=bounds.timeout_s, attempts=bounds.attempts
            )
        except OrderNotFoundError:
            pass  # already terminal; the re-read below says whether that was a cancel or a fill
        except Exception as exc:
            if symbol not in self._correction_alarmed:
                self._correction_alarmed.add(symbol)
                _log.critical(
                    "Cancel failed while correcting %s's protection; its oversized legs stay",
                    symbol,
                    extra={
                        "event": _EVENT_CORRECTION_CANCEL_FAILED,
                        "symbol": symbol,
                        "venue_order_list_id": venue_list_id,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                        "candle_time": candle.close_time.isoformat(),
                    },
                )
            return
        self._correction_alarmed.discard(symbol)

        legs, _failures = await self._confirm_protective_legs(position, started_at=started_at)
        confirmed = plan_close(legs, booked=position.booked_exit_order_ids)
        if confirmed.action is not CloseAction.SELL:
            # A leg filled (or the venue's answer is unknown) while the cancel went through: the
            # position may already be closed, so nothing is placed or sold. The legs are gone
            # either way, which is the naked state, and the reconciler books a filled leg.
            position.protection = ProtectionState.UNKNOWN
            _log.warning(
                "Protection correction abandoned for %s: %s",
                symbol,
                confirmed.action.value,
                extra={
                    "event": _EVENT_CORRECTION_ABANDONED,
                    "symbol": symbol,
                    "decision": confirmed.action.value,
                    "detail": confirmed.reason,
                    "candle_time": candle.close_time.isoformat(),
                },
            )
            return

        if plan.oco is not None:
            for attempt in range(1, CORRECTION_ATTEMPT_LIMIT + 1):
                placed = await self._place_correction(
                    position, plan.oco, attempt, candle, started_at=started_at
                )
                if placed is not None:
                    self._record_correction(position, plan.generation, plan.held, placed, candle)
                    return
        else:
            _log.warning(
                "%s has no take-profit, so there is no OCO to place; selling what is held",
                symbol,
                extra={
                    "event": _EVENT_CORRECTION_NO_STOP_ONLY,
                    "symbol": symbol,
                    "held": plan.held,
                    "candle_time": candle.close_time.isoformat(),
                },
            )
        await self._correction_fallback_sale(signal, position, candle, plan.held, started_at)

    async def _place_correction(
        self,
        position: Position,
        request: OcoOrderListRequest,
        attempt: int,
        candle: Candle,
        *,
        started_at: datetime,
    ) -> OrderList | None:
        """One bounded placement of the OCO; the list when it landed, ``None`` when it did not."""
        symbol = position.symbol
        bounds = self._budget.bounds_for_next_call(started_at=started_at, now=utc_now())
        if bounds is None:
            return None  # a budget may refuse to BEGIN; the fallback below is still owed
        try:
            return await self._client.create_oco_order_list(
                request, timeout_s=bounds.timeout_s, attempts=bounds.attempts
            )
        except Exception as exc:
            _log.warning(
                "OCO placement attempt %d of %d failed for %s",
                attempt,
                CORRECTION_ATTEMPT_LIMIT,
                symbol,
                extra={
                    "event": _EVENT_CORRECTION_ATTEMPT_FAILED,
                    "symbol": symbol,
                    "attempt": attempt,
                    "generation": request.generation,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "candle_time": candle.close_time.isoformat(),
                },
            )
            return None

    def _record_correction(
        self,
        position: Position,
        generation: int,
        held: Decimal,
        placed: OrderList,
        candle: Candle,
    ) -> None:
        """The new legs are the position's: its list identity, quantity and residue, then persisted.

        The venue's numeric list id is what a later close cancels by, and a non-numeric one (which
        no payload measured has ever carried) leaves ``None``, so a close refuses by name rather
        than cancelling a list it cannot address. ``protection`` goes to ``UNKNOWN``: the reconciler
        confirms the new legs rest, as it does for every placement, and until then committed risk
        is not priced off them.
        """
        symbol = position.symbol
        position.order_list_id = list_client_order_id(
            symbol, position.entry_bar_time, generation=generation
        )
        position.venue_order_list_id = _venue_list_id(placed)
        position.protective_quantity = held
        position.record_held(held, Decimal(0), position.entry_substep)
        position.protection = ProtectionState.UNKNOWN
        _log.warning(
            "Protection corrected for %s: legs now rest for %s under generation %d",
            symbol,
            held,
            generation,
            extra={
                "event": _EVENT_CORRECTION_PLACED,
                "symbol": symbol,
                "quantity": held,
                "generation": generation,
                "list_client_order_id": position.order_list_id,
                "venue_order_list_id": position.venue_order_list_id,
                "candle_time": candle.close_time.isoformat(),
            },
        )
        self._persist_quietly(tuple(self._pending.values()), symbol)

    async def _correction_fallback_sale(
        self,
        signal: Signal,
        position: Position,
        candle: Candle,
        held: Decimal,
        started_at: datetime,
    ) -> None:
        """R-OI-1 (6)'s fallback: *"complete the exit by a MARKET sell of held"*, booked as any close.

        The legs are already cancelled and re-read as unexecuted, so what is left of the close
        sequence is the durable record (before the sell, as every close writes it), the sell and
        the booking, which :meth:`_sell_and_book` owns. A record that cannot be written refuses
        the sale with nothing sent, exactly as a CLOSE does; the position is then unprotected
        and says so.
        """
        symbol = position.symbol
        record = PendingClose(
            symbol=symbol,
            entry_bar_time=position.entry_bar_time,
            generation=_CLOSE_GENERATION,
            quantity=held,
        )
        if self._persist_pending is not None:
            try:
                self._persist_pending((*self._pending.values(), record))
            except Exception as exc:
                self._log_failure("persist-correction-sale", symbol, exc)
                position.protection = ProtectionState.UNKNOWN
                return
        self._pending[symbol] = record
        position.protection = ProtectionState.UNKNOWN
        _log.warning(
            "No protection could be placed for %s; selling %s at market",
            symbol,
            held,
            extra={
                "event": _EVENT_CORRECTION_FALLBACK,
                "symbol": symbol,
                "quantity": held,
                "candle_time": candle.close_time.isoformat(),
            },
        )
        await self._sell_and_book(signal, position, candle, started_at=started_at)

    async def _complete_exits(self, candle: Candle, *, started_at: datetime) -> None:
        """R-OH (2): on a symbol's own candle, sell the remainder of its position if a part was sold. Never raises.

        **ONE ATTEMPT PER BAR OF THE SYMBOL**, which is what makes the bound a count of bars and
        keeps a thin book from being hit again inside the minute it just failed. A position is due
        when it has sold a part, is not held, owes no booking and has no record in flight (a
        sale in flight is resolved by ``_resolve_close``, which books it and leaves the rest to
        the next bar).
        """
        position = self._portfolio.positions.get(candle.symbol)
        if position is None or position.exited_quantity <= 0:
            return
        if position.settlement_hold or position.pending_booking is not None:
            return
        if candle.symbol in self._pending:
            return
        try:
            await self._complete_exit(position, candle, started_at=started_at)
        except Exception as exc:  # a candle handler: never raises
            self._log_failure("complete-exit", candle.symbol, exc)

    async def _complete_exit(
        self, position: Position, candle: Candle, *, started_at: datetime
    ) -> None:
        """One attempt to finish an exit whose executed part is booked. R-OH (2), (3) and (4).

        In order: the bound (spent attempts hold the position, once, at ``CRITICAL``); the dust
        test (a remainder the venue would refuse closes the position, no trade invented); on the
        FIRST attempt only, a re-read of the protective legs, which must plan ``SELL`` so the bot
        never sells against a leg that may still execute (H5's HALT); then the sale itself under a
        derivable client id (generation = the attempt number), recorded durably BEFORE it is sent
        like every close, counted when it is sent so an attempt of unknown outcome still counts,
        and handled by :meth:`_handle_sale` exactly as the first sale is. A sale that executed
        nothing is a spent attempt. Nothing here re-sends blind: an attempt whose outcome is
        unknown keeps its record, and ``_resolve_close`` asks the venue by the id.
        """
        symbol = position.symbol
        if position.remainder_attempts >= REMAINDER_ATTEMPT_LIMIT:
            self._hold_remainder(position, candle)
            return
        # M5o P171 (R-OI-1 (4)): *"remainder sale and dust close use held less sold"*. What is left
        # to sell is what the account HOLDS of the remainder, not what was bought less sold: an
        # entry's base fee comes off the base, so the last lot may be dust where the old figure
        # read a sellable lot. Equal at a zero fee.
        decision = plan_remainder(
            position.sellable_quantity,
            price=candle.close,
            symbol_info=self._symbol_infos.get(symbol),
        )
        if decision.kind is RemainderKind.DUST:
            self._close_dust(position, candle, reason=decision.reason)
            return
        if position.remainder_attempts == 0:
            legs, _failures = await self._confirm_protective_legs(position, started_at=started_at)
            confirmed = plan_close(legs, booked=position.booked_exit_order_ids)
            if confirmed.action is not CloseAction.SELL:
                # NOT an attempt: nothing was sent. Said once per bar at WARNING, so an
                # operator sees why a position that sold a part is still held.
                _log.warning(
                    "%s: the remainder is not sold yet, the protective legs do not plan SELL: %s",
                    symbol,
                    confirmed.reason,
                    extra={
                        "event": _EVENT_REMAINDER_WAITING,
                        "symbol": symbol,
                        "decision": confirmed.action.value,
                        "detail": confirmed.reason,
                        "candle_time": candle.close_time.isoformat(),
                    },
                )
                return
        bounds = self._budget.bounds_for_next_call(started_at=started_at, now=utc_now())
        if bounds is None:
            return  # refused to BEGIN, and not an attempt
        attempt = position.remainder_attempts + 1
        record = PendingClose(
            symbol=symbol,
            entry_bar_time=position.entry_bar_time,
            generation=attempt,
            quantity=decision.quantity,
        )
        if self._persist_pending is not None:
            try:
                self._persist_pending((*self._pending.values(), record))
            except Exception as exc:
                self._log_failure("persist-remainder", symbol, exc)
                return  # nothing was sent, so nothing was spent
        self._pending[symbol] = record
        position.record_remainder_attempt()
        request = OrderRequest(
            symbol=symbol,
            side=OrderSide.SELL,
            type=OrderType.MARKET,
            quantity=decision.quantity,
            client_order_id=close_client_order_id(
                symbol, position.entry_bar_time, generation=attempt
            ),
        )
        _log.warning(
            "%s: selling the remainder, attempt %d of %d",
            symbol,
            attempt,
            REMAINDER_ATTEMPT_LIMIT,
            extra={
                "event": _EVENT_REMAINDER_SENT,
                "symbol": symbol,
                "attempt": attempt,
                "limit": REMAINDER_ATTEMPT_LIMIT,
                "quantity": decision.quantity,
                "remaining_quantity": position.quantity,
                "exited_quantity": position.exited_quantity,
                "candle_time": candle.close_time.isoformat(),
            },
        )
        try:
            order = await self._client.create_order(request)
        except Exception as exc:
            self._log_failure("remainder-sell", symbol, exc)
            if isinstance(exc, ClientRefusalError):
                # Nothing left this process, so the attempt is spent and the record goes.
                self._release_close(symbol)
            # Anything else may have reached the venue: the record is KEPT and
            # `_resolve_close` asks for the sale by its id next bar. It never re-sends.
            return
        if order.filled_quantity <= 0:
            self._release_close(symbol)
            _log.warning(
                "%s: the remainder's sale executed nothing (%s); the attempt is spent",
                symbol,
                order.status.value,
                extra={
                    "event": _EVENT_REMAINDER_UNFILLED,
                    "symbol": symbol,
                    "attempt": attempt,
                    "status": order.status.value,
                    "candle_time": candle.close_time.isoformat(),
                },
            )
            return
        await self._handle_sale(position, candle, order=order, bounds=bounds)

    def _hold_remainder(self, position: Position, candle: Candle) -> None:
        """R-OH (4): the attempts are spent. HOLD the position, once, at ``CRITICAL``. Never dropped.

        The executed parts are already booked, so the ledger is exactly right for everything that
        happened; what is left is base the bot could not sell. ``hold_settlement`` marks the
        position and writes ``UNKNOWN`` protection: the reconciler stops visiting it (ruling A),
        a ``CLOSE`` is refused (ruling B), and entries stay refused portfolio-wide. The scan skips a
        held position, so this line is said ONCE.
        """
        position.hold_settlement()
        _log.critical(
            "%s: the remainder could not be sold in %d attempts. The executed part is booked; "
            "the rest is HELD and entries are refused until an operator acts",
            position.symbol,
            position.remainder_attempts,
            extra={
                "event": _EVENT_REMAINDER_HELD,
                "symbol": position.symbol,
                "attempts": position.remainder_attempts,
                "limit": REMAINDER_ATTEMPT_LIMIT,
                "exited_quantity": position.exited_quantity,
                "remaining_quantity": position.quantity,
                "exited_net_quote": position.exited_net_quote,
                "resolution": (
                    "SELL THE REMAINING BASE BY HAND, enter the remainder's realised figure by "
                    "hand (the parts' proceeds are already in the balance and each part's "
                    "realised figure is already in the ledger; the remainder's share of the "
                    "entry cost is not), then release the record with "
                    "scripts/release_position.py. A restart is a retry: the attempts are counted "
                    "in memory only."
                ),
                "candle_time": candle.close_time.isoformat(),
            },
        )

    def _close_dust(self, position: Position, candle: Candle, *, reason: str) -> None:
        """R-OH (3): the remainder cannot be sold. Close the position, send nothing, invent no trade.

        The realised figure is the exact remainder of the entry cost the parts were not
        allocated, negated (``Portfolio.close_dust``), so the dust's cost is a loss the ledger
        carries. It is recorded on the ``close_dust_booked`` line and, from M5o P167 (R-OH-1
        (5)), handed to the root's ``record_dust`` writer, which persists it in the list of dust
        closes: the store keeps no trade history and the position is deleted, so that list is the
        durable record H4's base reconciliation reads. **THE WRITER IS CALLED BEFORE THE CLOSE'S
        OWN PERSIST**, so the same save carries the deletion and the dust; a writer that raises is
        a ``CRITICAL`` (``close_dust_record_failed``) naming every figure, and the close stands,
        because the ledger is already right and the position is already gone. A position whose
        cost basis is unknown cannot be closed against it, and is HELD with a ``CRITICAL`` (once:
        the scan skips a held position).
        """
        symbol = position.symbol
        # M5o P171 (R-OI-1 (4)): the dust is the held remainder, the figure the dust decision was
        # handed, so the record of what was closed is what the account holds of it.
        dust = position.sellable_quantity
        closed_at = utc_now()
        try:
            realised = self._portfolio.close_dust(symbol, now=closed_at)
        except Exception as exc:
            position.hold_settlement()
            _log.critical(
                "%s: the dust remainder could not be closed and the position is HELD",
                symbol,
                extra={
                    "event": _EVENT_CLOSE_DUST_FAILED,
                    "symbol": symbol,
                    "dust_quantity": dust,
                    "reason": reason,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "candle_time": candle.close_time.isoformat(),
                },
            )
            return
        _log.warning(
            "%s: closed with %s of dust left unsold: %s",
            symbol,
            dust,
            reason,
            extra={
                "event": _EVENT_CLOSE_DUST_BOOKED,
                "symbol": symbol,
                "dust_quantity": dust,
                "reason": reason,
                "realised": realised,
                "exited_quantity": position.exited_quantity,
                "exited_net_quote": position.exited_net_quote,
                **entry_total_fields(position.entry_quote_total),
                **entry_fee_fields(position, self._portfolio),
                "candle_time": candle.close_time.isoformat(),
            },
        )
        if self._record_dust is not None:
            try:
                self._record_dust(
                    DustClose(
                        symbol=symbol,
                        entry_bar_time=position.entry_bar_time,
                        quantity=dust,
                        reason=reason,
                        realised=realised,
                        closed_at=closed_at,
                    )
                )
            except Exception as exc:
                _log.critical(
                    "%s: the dust close could not be recorded; it is on this line only",
                    symbol,
                    extra={
                        "event": _EVENT_CLOSE_DUST_RECORD_FAILED,
                        "symbol": symbol,
                        "dust_quantity": dust,
                        "reason": reason,
                        "realised": realised,
                        "entry_bar_time": position.entry_bar_time.isoformat(),
                        "closed_at": closed_at.isoformat(),
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                        "candle_time": candle.close_time.isoformat(),
                    },
                )
        self._persist_quietly(tuple(self._pending.values()), symbol)

    def _go_naked(self, signal: Signal, position: Position, candle: Candle, reason: str) -> None:
        """Protection is cancelled and the position is not closed. RULING 6.

        **EVERYTHING BELOW IS SCOPED TO A SELL THAT PROVABLY DID NOT HAPPEN,
        AND ONE BRANCH NO LONGER COMES HERE.** A sell that was SENT and whose
        outcome is unknown goes to `_go_naked_retaining` instead. The argument
        in this docstring -- self-refreshing, operator-only, sell the base by
        hand -- is FALSE there: a pending record survives, so `_resolve_close`
        asks the venue on the next candle, and the base may already be sold.
        The split exists because one method cannot carry both arguments, and
        the wrong one of the two is the one that loses money.

        The sell's `except` routes on `ClientRefusalError`: marked comes here,
        unmarked goes to the sibling. Every OTHER caller of this method -- the
        exhausted budget, the abandoned plan, the partial fill -- is unchanged
        and correctly described below. **ANNOTATED AT M5o P166 (H5, R-OH): "the
        partial fill" LEFT THAT LIST.** A partial sale books its part and keeps
        the position (`_handle_sale`); the caller that stays is a sale that
        executed NOTHING, whose `reason` is still `close_partial_fill`.

        **THE OTHER WRITER OF `protection` IN THIS CLASS IS
        `_retain_position_unprotected`**, which reaches the same state from the
        RESOLUTION path. Neither can call the other: this one takes a `Signal`
        and ends in `_refuse(signal, ...)`, and a resolution is candle-driven
        and has none. Named at both sites so a reader of either knows the other
        exists -- everything below about what the state costs applies equally to
        it.

        **NO SPECULATIVE RETRY.** A second sell could double-sell if the first
        landed and its answer was lost, and nothing here can tell those apart.

        **THE STATE IS SELF-REFRESHING AND DOES NOT RESOLVE IN-PROCESS**, which
        is stated here because "the reconciler will handle it" is the natural
        assumption and it is FALSE. TRACED: the legs are cancelled, so
        `classify_protection` finds them missing and the resolver point-queries
        them; `CANCELED` is terminal and not open, so `_refine` answers
        `DIVERGED` with NO `ExitFill`. Both legs resolve, so nothing is carried,
        so `record_reconciliation` STAMPS the position -- meaning
        `last_reconciled_at` refreshes every pass and `POSITION_STALE` never
        fires either. `_book_exits` books nothing. `DIVERGED` is outside
        `_TRUSTED_PROTECTION`, so committed risk is uncomputable and entries are
        refused PORTFOLIO-WIDE, indefinitely.

        So the exit is an operator: sell the base by hand, then RESTART -- the
        store holds no `Position`, so a fresh boot reseeds from balances and the
        naked position ceases to exist. **That trade's realised P&L is lost**,
        because the sale happens outside the bot and nothing books it.

        `protection = UNKNOWN` rather than `DIVERGED`: the classifier owns
        `DIVERGED` and will write it on the next pass anyway, and `UNKNOWN` is
        what this path actually knows -- whether the position is still held is
        precisely the open question.
        """
        position.protection = ProtectionState.UNKNOWN
        _log.critical(
            "%s is UNPROTECTED and still open; entries are blocked until an operator clears it",
            signal.symbol,
            extra={
                "event": _EVENT_CLOSE_NAKED,
                "symbol": signal.symbol,
                "reason": reason,
                "quantity": position.quantity,
                "venue_order_list_id": position.venue_order_list_id,
                "resolution": (
                    "SELF-REFRESHING: cancelled legs classify DIVERGED every pass, the position "
                    "is re-stamped so POSITION_STALE never fires, and nothing books it. Cleared "
                    "only by selling the base manually and restarting."
                ),
                "candle_time": candle.close_time.isoformat(),
            },
        )
        self._release_close(signal.symbol)
        self._refuse(signal, reason, candle)

    def _go_naked_retaining(self, signal: Signal, position: Position, candle: Candle) -> None:
        """The sell was SENT and its outcome is unknown. **Rulings 1-3.**

        `_go_naked`'s sibling, and the ONE difference in behaviour is that this
        does not call `_release_close`: the `PendingClose` written before the
        cancel stays in memory and on disk, so `__call__`'s resolution loop --
        which iterates every record regardless of origin -- hands it to
        `_resolve_close` on the next candle, where a `get_order` against the
        derived `close_client_order_id` asks the venue what actually happened.

        **A SIBLING RATHER THAN A FLAG ON `_go_naked`, and the reason is its
        DOCSTRING rather than its code.** The two bodies differ by one line;
        the arguments they carry are incompatible. `_go_naked` argues at length
        that the state is self-refreshing, resolves for nobody, and is cleared
        only by an operator selling the base by hand. Every clause of that is
        false here. A flag would leave one method asserting both.

        **WHY IT STILL MARKS `UNKNOWN`. Ruling 3.** The order list was cancelled
        BEFORE the sell was dispatched, so the asset is physically unprotected
        whatever the sell did -- that fact is independent of the sell's outcome
        and is not in question. Marking is also what refuses entries
        portfolio-wide for the one bar until resolution runs, via
        `_TRUSTED_PROTECTION`, and it costs nothing on either resolution branch:
        a confirmed fill drops the position, and an unconfirmed one has
        `_retain_position_unprotected` write the same value again.

        **THE LOG MUST NOT SAY WHAT `_go_naked`'s SAYS, and that is ruling 1's
        whole point rather than a wording preference.** `close_position_naked`
        instructs an operator to sell the base manually. On this branch the sell
        may ALREADY have filled -- the socket expired, or a 2xx would not parse
        -- so following that instruction sells twice. The three claims it must
        not make are each MEASURED false here: the state is not self-refreshing
        (a pending record resolves it), it is not operator-only (the next candle
        acts), and the position is not known to be open (the sell may have
        completed). Its own event name keeps an operator filtering for one from
        finding the other.

        **NO RETRY, unchanged.** Nothing re-sends the sell. The record is a
        handle for ASKING, never for resending -- `_resolve_close` queries and
        logs, and Commit B2 rules what it may do with a confirmed fill.

        **SINGLE-SHOT, and that is what stops retention wedging a symbol.**
        `_resolve_close` releases the record in a `finally` on every branch
        including a failed query, so this holds the symbol for exactly one bar.

        **ANNOTATED BY THE FEE COMMIT: NO LONGER ON EVERY BRANCH.** When the
        re-read finds the sell FILLED and its settlement cannot be read yet,
        the record is KEPT, for up to `_SETTLEMENT_RETRY_BARS` of the symbol's
        own candles, and then dropped at CRITICAL (ANNOTATED AT M5o P164, R-OG-1
        (a): then RECORDED as a pending booking, or as an orphan sale when no
        position is held). Every other branch still
        releases on the first resolution, so for a sell that did NOT fill this
        paragraph stands as written.
        """
        position.protection = ProtectionState.UNKNOWN
        _log.critical(
            "%s close sell is UNCONFIRMED -- the order was sent and the outcome is unknown",
            signal.symbol,
            extra={
                "event": _EVENT_CLOSE_SELL_UNCONFIRMED,
                "symbol": signal.symbol,
                "reason": _REASON_CLOSE_SELL_UNCONFIRMED,
                "quantity": position.quantity,
                "venue_order_list_id": position.venue_order_list_id,
                "close_client_order_id": close_client_order_id(
                    position.symbol, position.entry_bar_time, generation=_CLOSE_GENERATION
                ),
                "resolution": (
                    "DO NOT INTERVENE and DO NOT SELL THIS BASE BY HAND. The sell was sent "
                    "and may have filled. The pending record is RETAINED, and verification "
                    "runs on the next candle: the venue is asked for this close order id and "
                    "the outcome is logged as close_record_resolved. Protection is gone "
                    "either way, so entries are blocked meanwhile. Wait for that line."
                ),
                "candle_time": candle.close_time.isoformat(),
            },
        )
        self._refuse(signal, _REASON_CLOSE_SELL_UNCONFIRMED, candle)

    def _release_close(self, symbol: str) -> None:
        """Drop the pending close now its outcome is known, durably if we can.

        Mirrors `_persist_after_removal`: the in-memory record goes first
        because it gates the next bar's dispatch, and the durable rewrite is
        best-effort because a stale record on disk is self-correcting where a
        stuck in-memory one is not.
        """
        self._pending.pop(symbol, None)
        self._settlement_deferrals.pop(symbol, None)
        self._persist_after_removal(symbol)

    async def _resolve_close(
        self, record: PendingClose, candle: Candle, *, bounds: CallBounds
    ) -> None:
        """Ask the venue what became of a restored close, report it, let it go.

        **THE ACTION IS INVARIANT AND THE QUERY DECIDES NOTHING.** Whatever the
        venue says -- FILLED, absent, or nothing at all because the call raised
        -- this clears the lock from memory and from disk, drops any local
        position UNBOOKED, and emits one CRITICAL carrying what was learned.
        The query enriches the log for an operator doing the accounting by hand;
        it does not select a branch. That is the ruling, and it is what makes
        the escalation safe: there is no answer this code can get wrong.

        **NOTHING IS SOLD AND NOTHING IS BOOKED.** No `create_order`, no
        `close_position`, no `record_realised_pnl`. A position still open at the
        venue is left to the BOOT SNAPSHOTS -- a live order list blocks the
        symbol, and free base above `min_notional` records an unmanaged holding
        -- rather than to a runtime write of `blocked_symbols`, which that
        field's own docstring forbids for the process lifetime.

        **FAIL-SAFE BY CONSTRUCTION, NOT BY CARE.** The clear sits in a
        ``finally``. No exception path, no early return, and no later edit
        inside the body can skip it, which is a different guarantee from three
        call sites each remembering to call it. `_read_close_outcome` already
        swallows its own failure; the ``finally`` is what makes that belt and
        braces rather than a single point.

        **ANNOTATED BY THE FEE COMMIT: THE CLEAR IS NO LONGER UNCONDITIONAL.**
        Two branches skip it deliberately. The sell FILLED and its settlement
        could not be read, so the record is kept for the next bar, under
        `_SETTLEMENT_RETRY_BARS`, and dropped at CRITICAL when that expires
        (ANNOTATED AT M5o P164, R-OG-1 (a): RECORDED as a pending booking when it
        expires, or as an orphan sale when no position is held).
        Or -- R2 -- the sell FILLED and the ledger refused its settlement
        terminally, so the position is HELD and the record kept, and
        `__call__` never resolves it again. The ``finally`` still decides every
        branch, and ``deferred`` and ``kept_held`` default to False, so an
        exception or an early return still releases.

        **TWO POSITION CASES, AND NEITHER IS AN ERROR.** After a restart there
        is no `Position` at all -- it is in-process only and boot reconstructs
        none -- so the drop finds nothing and that is the ORDINARY case. Within
        one process the position is present. "No position found" is not a
        failure and must never be logged as one.

        (ANNOTATED AT M5l P82, C32b-3: "After a restart there is no `Position`
        at all -- boot reconstructs none" is no longer true of a close whose
        position's record is on disk. Boot restores that position when its
        list is still live and leaves the close here, and books or holds a
        close whose sell filled, removing the record, so none reaches here.
        What survives: a close with no record beside it still finds no
        position, and that is still not an error.)

        **THE ACTION IS NO LONGER INVARIANT ON THE CONFIRMED-FILL BRANCH, AND
        THAT IS A DELIBERATE REVERSAL. Ruling 5.** This docstring used to say
        the query decides nothing, and for R1 (no sell) and the retain branch it
        still decides nothing. A confirmed fill against a position still in
        memory now BOOKS: `_book_resolved_close` credits the proceeds and
        accrues the realised P&L through `Portfolio.close_position`.

        **AND THE CRITICAL IS NOW EMITTED LAST, FROM THE ``finally``, WHICH IS
        OPTION 3 HALF (i).** It used to sit in the ``try``, computing its label
        from ``total is not None`` -- the INTENTION to book -- and running before
        any of the branches below. `M5h-371`: a booking that then failed left a
        line already claiming `filled_and_booked`, with a separate
        `close_book_failed` CRITICAL contradicting it two records later. Each
        branch now selects its own :class:`_CloseResolutionText` beside its own
        action, and the booking branch selects between TWO on the verdict
        `_book_resolved_close` returns. **The label can no longer describe an
        intention the write did not carry out.**

        **THE LOG IS THE ``finally``'s LAST STATEMENT, AFTER `_release_close`,
        AND THAT ORDERING IS DELIBERATE** -- `M5i-056`. While the log sat in the
        ``try``, a raise inside it still reached this ``finally`` and the record
        was still cleared. Moving it here removes that protection, so it goes
        after the clear instead: there is nothing left to strand. ``order`` and
        ``failure`` are pre-bound with ``filled`` and ``total`` for the same
        reason -- the ``finally`` reads all four now.

        **R2 IS NOT CONTRADICTED, because R2 rested on a constraint that does
        not hold here.** Its grounds were that after a restart there is no
        `Position` and `PendingCloseRecord` carries no `entry_price`, so the
        figure was UNRECONSTRUCTABLE -- an engineering limit, never a policy of
        forfeiting valid accounting. In-process both are present, so the figure
        is computable and the venue's own quote total is the input -- or, from
        3b-2b, the sum of the order's own fills when the venue gave none. The
        restart case is unchanged and still drops unbooked.

        (ANNOTATED AT M5l P82, C32b-3: "The restart case is unchanged and
        still drops unbooked" is no longer true of a close whose position's
        record is on disk: boot books its filled sell ledger-only, or holds
        it, from the record's requested values and the entry leg's fill. What
        survives: a close with no record beside it still drops unbooked here.)
        """
        symbol = record.symbol
        if self._booking_owed(symbol):
            # R-OG: THE SALE THIS RECORD WOULD RESOLVE IS ALREADY ON THE POSITION as a
            # pending booking -- a close record whose release failed to persist, restored
            # beside a record that carries the booking. Resolving it would read the same
            # sell and try to record it a second time, which `Portfolio` refuses and which
            # would HOLD a position that is merely waiting. It is released, and said.
            self._release_close(symbol)
            _log.info(
                "%s: a pending close record was released; its sale is already recorded as a "
                "pending booking",
                symbol,
                extra={
                    "event": _EVENT_CLOSE_RECORD_BOOKING_OWED,
                    "symbol": symbol,
                    "candle_time": candle.close_time.isoformat(),
                },
            )
            return
        # THE CONSERVATIVE DEFAULT, and it is load-bearing rather than tidy.
        # The `finally` below reads this, so it must be bound before anything
        # that could fail to bind it -- and the value it defaults to is RETAIN,
        # which refuses entries. An unbound-local or a crash therefore lands on
        # the safe branch rather than on the one that lets the bot re-enter.
        filled = False
        # Bound with `filled`, and for the same reason: the `finally` reads it,
        # so it must exist before anything that could fail to bind it. `None`
        # is the conservative value -- it books nothing.
        total: Money | None = None
        # **BOUND HERE FROM OPTION 3, AND FOR THE SAME REASON AS THE TWO ABOVE**
        # -- `M5i-056`. These were bound INSIDE the `try` while the log was
        # there too. The log is now the `finally`'s last statement, so the
        # `finally` reads them, and an unbound local there would raise over the
        # real error instead of reporting it. `_read_close_outcome` is written
        # never to raise; this does not depend on that remaining true.
        order: Order | None = None
        failure: Exception | None = None
        # BOUND BEFORE THE `try` FOR THE SAME REASON, and all three are read in
        # the `finally`. `deferred` is the one new DEFAULT that matters: False
        # releases, which is the existing single-shot behaviour on every path
        # that does not reach a settlement.
        settlement: ExitSettlement | None = None
        settle_failure: Exception | None = None
        deferred = False
        # R2, bound here for the same reason: a HELD close is kept, like a
        # deferred one, and the `finally` reads both.
        held: HeldExit | None = None
        kept_held = False
        # 3b-2b, bound here for the same reason. `fetched` is what the retention
        # branch keys on: a fill the settlement was FETCHED for -- priced by the
        # venue, or not priced at all -- is retained under N = 5 when the fetch
        # fails, never dropped; False is every path that fetches nothing (A, P,
        # C, unconfirmed), which releases as before. `source` travels with
        # `total` into the booking.
        fetched = False
        source: TotalSource | None = None
        # P-3c at Site B (the owner's P95, `M5l-240`): the booking guard's own
        # raise, caught at its one call below. It is NOT a read failure -- a read
        # failure is RETURNED by `_settle` -- so it must never reach the `elif
        # fetched` branch, which would count it toward the five-bar bound, retain
        # it and then release it as `settlement_timeout`.
        refused: ValueError | None = None
        # R-OG, bound here for the same reason: the settled sale of a position with no
        # cost basis, carried to the `finally` to be RECORDED as a pending booking.
        # `None` is every path that settled nothing for that case, which records nothing.
        owed: ExitSettlement | None = None
        # M5o P166 (H5): the settled fills of a sale that executed only PART of the position.
        part: ExitSettlement | None = None
        recorded = False
        # R-OG-1, bound here for the same reason: the verdict's outcome, read in the `finally`
        # by the two branches that must tell a sale with no position (an orphan) from one
        # whose fill is partial (U10's shape, left as it was for H5). `None` is the
        # conservative value: neither is claimed.
        outcome: BookabilityOutcome | None = None
        try:
            order, failure = await self._read_close_outcome(record, bounds=bounds)
            # A FILL IS `executedQty`, NOT THE MERE PRESENCE OF AN ANSWER.
            # `_plan_close` already holds this line -- "Section 4b reads
            # `executedQty`, not merely `status`" -- and the same reasoning
            # binds here: a CANCELED or EXPIRED order comes back as an `Order`
            # and sold nothing, so treating any answer as a fill would drop a
            # position whose base is still at the venue.
            filled = order is not None and order.filled_quantity > 0
            # `order is not None` is NOT one of the four facts -- a TYPE
            # NARROWING, and `M5i-052` is why the predicate has no `order`
            # parameter to carry it. `filled` already implies it, and mypy will
            # not narrow through that intermediate bool.
            if filled and order is not None:
                verdict = self._bookability(symbol, order)
                outcome = verdict.outcome
                # THE FETCH RUNS FOR BOOKABLE AND FOR Q ONLY -- the one call Q
                # may spend (Decision 1). A, P and C are decided without a
                # venue call and reach the drop below; after a restart A still
                # decides, with zero fetches. `total` is the venue's, or None.
                #
                # **R-OG (M5o P163) ADDS `NO_COST_BASIS` TO THE FETCH.** It used to be
                # decided with zero fetches and dropped unbooked; the sale is now
                # RECORDED on the position with the figures its own fills settle, so
                # the settlement is read for it too. A, P stay unfetched. R6 forbids a
                # query made to search for an explanation, and settling a fill the
                # venue has CONFIRMED is not one.
                #
                # **M5o P166 (H5, R-OH (1)) ADDS `PARTIAL_FILL` TO THE FETCH.** It was decided with
                # zero fetches and the position dropped though base remained (`M5o-116`); the
                # part's own fills are now settled once and BOOKED, as a whole sale's are, and the
                # position is kept for the remainder's attempts.
                if verdict.outcome in (
                    BookabilityOutcome.BOOKABLE,
                    BookabilityOutcome.NO_QUOTE_TOTAL,
                    BookabilityOutcome.NO_COST_BASIS,
                    BookabilityOutcome.PARTIAL_FILL,
                ):
                    fetched = True
                    # A `NO_COST_BASIS` or `PARTIAL_FILL` verdict carries no total of its own
                    # (the ladder returns it before the total is read), so the venue's own is
                    # taken off the order; `None` when the venue gave none.
                    total = (
                        order.filled_quote_quantity
                        if verdict.outcome
                        in (BookabilityOutcome.NO_COST_BASIS, BookabilityOutcome.PARTIAL_FILL)
                        else verdict.total
                    )
                    settled = await self._settle(
                        symbol, order_id=order.order_id, executed_quantity=order.filled_quantity
                    )
                    if isinstance(settled, ExitSettlement):
                        if verdict.outcome is BookabilityOutcome.PARTIAL_FILL:
                            part = settled
                        elif verdict.outcome is BookabilityOutcome.NO_COST_BASIS:
                            # R-OG: nothing to guard and nothing to book yet. The
                            # settled sale is carried to the `finally`, which records it.
                            self._warn_if_totals_disagree(
                                symbol, total, settled, candle, site="resolution"
                            )
                            owed = settled
                        else:
                            if verdict.outcome is BookabilityOutcome.NO_QUOTE_TOTAL:
                                # THE 3b RULING: *"sum an order's fills'
                                # quote_quantity to supply a missing total, and
                                # re-classify."*
                                verdict = classify_bookability(
                                    position=self._portfolio.positions.get(symbol),
                                    filled_quantity=order.filled_quantity,
                                    filled_quote_quantity=order.filled_quote_quantity,
                                    fills_total=settled.quote_quantity,
                                )
                            else:
                                self._warn_if_totals_disagree(
                                    symbol, verdict.total, settled, candle, site="resolution"
                                )
                            # THE ONE GUARD between the re-classification and the
                            # ledger write; `settlement` is bound only past it.
                            try:
                                total, source = require_bookable(verdict)
                            except ValueError as exc:
                                refused = exc
                            else:
                                settlement = settled
                    elif isinstance(settled, HeldExit):
                        held = settled
                    else:
                        settle_failure = settled
        finally:
            # **THE QUERY NOW DECIDES THE DROP AND, ON ONE BRANCH, A LEDGER
            # WRITE.** Two commits ago it decided nothing at all. The CLEAR and
            # the CRITICAL are still unconditional on every answer including a
            # failed one; what reads the venue is the choice between booking,
            # dropping and retaining.
            #
            # **EACH BRANCH NOW NAMES ITS OWN TEXT, BESIDE ITS OWN ACTION.**
            # That is `M5h-371`'s fix and the whole of Option 3 half (i): the
            # label is SELECTED HERE, where the write happens, so it cannot
            # describe an intention the write did not carry out. It used to be
            # computed in the `try` from `total is not None` -- the intention to
            # book -- and emitted before any of this ran.
            if total is not None and source is not None and settlement is not None:
                # Confirmed flat, in process, priced by the venue or by the sum
                # of the order's own fills: the capital is back and the trade
                # belongs in the ledger. **THE ONLY BRANCH WITH TWO OUTCOMES**,
                # because it is the only one that writes.
                texts = (
                    _RESOLVED_BOOKED
                    if self._book_resolved_close(
                        symbol,
                        candle,
                        total=total,
                        source=source,
                        settlement=settlement,
                        order_created_at=None if order is None else order.created_at,
                    )
                    else _RESOLVED_BOOK_FAILED
                )
            elif owed is not None and order is not None:
                # R-OG: the sell FILLED, its figures settled, and the position's cost basis
                # is unknown. RECORDED, never dropped: the position stays with a pending
                # booking and the close record is released only past a successful record.
                # A refused record is HELD instead (and says so), which keeps the record.
                owed_position = self._portfolio.positions.get(symbol)
                if owed_position is None:
                    # Unreachable -- a `NO_COST_BASIS` verdict needs a position -- and
                    # RECORDED like every other fact A decides (R-OG-1 (b)), at CRITICAL.
                    texts = (
                        _RESOLVED_ORPHANED
                        if self._hold_orphan_sale(record, candle, order)
                        else _RESOLVED_RELEASED
                    )
                elif self._record_pending_booking(
                    owed_position,
                    candle,
                    order=order,
                    total=total,
                    settlement=owed,
                    site="resolution",
                    basis_known=False,
                ):
                    recorded = True
                else:
                    kept_held = True
            elif part is not None and order is not None:
                # M5o P166 (H5, R-OH (1)): the sale executed only PART of the position. The part
                # is BOOKED against it and the position is KEPT; the record is released because
                # this sale is accounted, and the remainder is `_complete_exit`'s next bar. A
                # refused booking keeps the record (the CRITICAL is `exit_part_book_failed`) and
                # this resolution is retried next bar. With no position there is nothing to
                # book against: an ORPHAN SALE, recorded like every sale with no position.
                part_position = self._portfolio.positions.get(symbol)
                if part_position is None:
                    texts = (
                        _RESOLVED_ORPHANED
                        if self._hold_orphan_sale(record, candle, order)
                        else _RESOLVED_RELEASED
                    )
                elif self._book_settled_part(
                    part_position,
                    order=order,
                    settlement=part,
                    candle=candle,
                    site="resolution",
                ):
                    texts = _RESOLVED_PART_BOOKED
                else:
                    kept_held = True
            elif refused is not None:
                # P-3c AT SITE B (`M5l-240`): the guard refused a FILLED sell. Not a
                # read failure and never counted: `_settlement_deferrals` is not
                # touched here (and `_hold_unbookable_close` clears any entry), so
                # it cannot time out into `settlement_timeout`. HELD like Site A's,
                # with the record KEPT. With no position to hold -- unreachable,
                # since a bookable verdict needs one -- it is released unbooked
                # like every other fact A decides, and still says so at CRITICAL.
                held_position = self._portfolio.positions.get(symbol)
                if held_position is not None and order is not None:
                    self._hold_unbookable_close(
                        held_position,
                        candle,
                        order=order,
                        total=total,
                        failure=refused,
                        site="resolution",
                    )
                    kept_held = True
                else:
                    texts = (
                        _RESOLVED_ORPHANED
                        if self._hold_orphan_sale(record, candle, order)
                        else _RESOLVED_RELEASED
                    )
            elif (
                held is not None
                and order is not None
                and (position := self._portfolio.positions.get(symbol)) is not None
            ):
                # R2: A FEE IN AN ASSET THIS LEDGER CANNOT SUBTRACT, or a fill
                # that is not a sell. Waiting cannot cure it, so it is HELD, not
                # retried and not dropped: the record and the position stay.
                self._hold_close(
                    position,
                    held,
                    candle,
                    site="resolution",
                    quantity=order.filled_quantity,
                    quote_total=total,
                )
                kept_held = True
            elif fetched:
                # SETTLEMENT NOT READABLE YET -- transport, or a fill list that is
                # empty or short (Variant L, ruled by the project owner). Retained
                # under the tracker until `_SETTLEMENT_RETRY_BARS` of the symbol's
                # own candles, then RECORDED (R-OG-1 (a), below) -- it was dropped
                # at CRITICAL as `settlement_timeout` until M5o P164.
                # **KEYED ON `fetched`, NOT ON `total`, from 3b-2b**: a fill the
                # venue did not price has no total until its settlement supplies
                # one, so keying on the total would DROP it here instead of
                # retrying -- the loss Decision 2 routes it to this branch to avoid.
                if self._settlement_deferrals.setdefault(symbol, 0) >= _SETTLEMENT_RETRY_BARS:
                    # R-OG-1 (a): THE BOUND NO LONGER ENDS IN A DROP. The sale's order id and
                    # executed quantity are known, so it is RECORDED on the position with its
                    # own fills unread, and the driver reads them each bar. Only a sale with
                    # no position left to hold it is an orphan.
                    timed_out = self._portfolio.positions.get(symbol)
                    if timed_out is None or order is None:
                        texts = (
                            _RESOLVED_ORPHANED
                            if self._hold_orphan_sale(record, candle, order)
                            else _RESOLVED_RELEASED
                        )
                    elif self._record_pending_booking(
                        timed_out,
                        candle,
                        order=order,
                        total=order.filled_quote_quantity,
                        settlement=None,
                        site="resolution",
                        basis_known=outcome is not BookabilityOutcome.NO_COST_BASIS,
                    ):
                        recorded = True
                    else:
                        kept_held = True
                else:
                    deferred = True
            elif filled:
                # Confirmed flat but not bookable -- no position to price it
                # against (A), decided with zero fetches. A fill with no quote
                # total is FETCHED above and never reaches here, and from M5o P163
                # (R-OG) neither does one with no cost basis (C): it is fetched and
                # RECORDED as a pending booking.
                #
                # R-OG-1: A has no position, so the sale is an ORPHAN and is RECORDED (b).
                # ANNOTATED AT M5o P166 (H5, R-OH): "P is U10's shape and stays as it was --
                # the position is dropped though base remains" IS NO LONGER TRUE. A partial
                # sale is FETCHED above and its part BOOKED, and the position is kept; the
                # drop below is reached by no outcome today and stays as the conservative
                # answer to one the ladder has not named.
                if outcome is BookabilityOutcome.POSITION_ABSENT:
                    texts = (
                        _RESOLVED_ORPHANED
                        if self._hold_orphan_sale(record, candle, order)
                        else _RESOLVED_RELEASED
                    )
                else:
                    self._drop_position_unbooked(symbol)
                    texts = _RESOLVED_RELEASED
            else:
                self._retain_position_unprotected(symbol)
                texts = _RESOLVED_RETAINED
            if kept_held:
                # KEPT and NOT released (R2): the hold's CRITICAL is this bar's
                # line, and `__call__` skips the record from here on.
                pass
            elif deferred:
                # KEPT, and NOT released: the record is the only handle on a sell
                # that filled and is not yet booked. WARNING, not the CRITICAL
                # below, because nothing has been resolved and nothing dropped.
                self._log_settlement_deferred(record, candle, settle_failure)
            elif recorded:
                # R-OG: the sale is on the position as a pending booking, whose own line
                # (`close_booking_pending`) was this bar's record. The close record has done
                # its job and is released; `close_record_resolved` would claim a resolution
                # that dropped something, and nothing was dropped.
                self._release_close(symbol)
            else:
                self._release_close(symbol)
                # **LAST, AND AFTER THE RELEASE** -- `M5i-056`. Moving the log
                # into this `finally` removed the protection the `try` used to
                # give it: a raise in the logger no longer lands on a `finally`
                # that clears the record. Putting it after `_release_close`
                # restores that -- there is nothing left to strand.
                self._log_close_resolved(record, candle, order=order, failure=failure, texts=texts)

    def _log_settlement_deferred(
        self, record: PendingClose, candle: Candle, failure: Exception | None
    ) -> None:
        """One WARNING for a resolved close whose settlement is retried next bar."""
        _log.warning(
            "%s: the close sell FILLED and its settlement could not be read; the record is "
            "kept and retried on this symbol's next candle",
            record.symbol,
            extra={
                "event": _EVENT_CLOSE_SETTLEMENT_DEFERRED,
                "symbol": record.symbol,
                "site": "resolution",
                "close_client_order_id": close_client_order_id(
                    record.symbol, record.entry_bar_time, generation=record.generation
                ),
                "bars_deferred": self._settlement_deferrals.get(record.symbol, 0),
                "error_type": None if failure is None else type(failure).__name__,
                "error": None if failure is None else str(failure),
                "candle_time": candle.close_time.isoformat(),
            },
        )

    def _retain_position_unprotected(self, symbol: str) -> None:
        """Keep the position and mark its protection UNKNOWN. **P2/P4.**

        **WHY IT IS KEPT.** The sell is unconfirmed, so base inventory may still
        be sitting at the venue. Dropping it removed the only in-process record
        of that -- `has_position` went false, `unmanaged_holdings` is a BOOT
        snapshot and knows nothing of inventory that appeared mid-run, and
        nothing else refuses -- so the next signal could open a SECOND entry on
        top of the first. MEASURED before this commit: after a P2/P4 resolution
        `RiskManager.evaluate` returned `approved=True` and an OTOCO list was
        actually placed.

        **WHAT KEEPING IT RESTORES, and the second one is the point.**
        `ALREADY_IN_POSITION` refuses a fresh entry on this symbol, and marking
        protection UNKNOWN puts it outside `_TRUSTED_PROTECTION`, so
        `committed_risk` cannot be summed and `COMMITTED_RISK_UNKNOWN` refuses
        entries PORTFOLIO-WIDE. That breadth is deliberate: an unconfirmed sell
        means the account's true exposure is unknown, and a limit computed from
        a number nobody can compute is worse than a refusal.

        **EXITS STAY PERMITTED.** No limit gates a `CLOSE` -- `CLAUDE.md`: a
        limit that could trap an open position would be a risk rule that
        creates risk -- so the operator, or the strategy, can still close this.

        **THE SECOND `protection` ASSIGNMENT IN THIS CLASS, and it cannot reuse
        the first.** `_go_naked` writes the same value for the in-process naked
        case, but it takes a `Signal` and ends in `_refuse(signal, ...)`; a
        resolution is candle-driven and HAS no signal, so calling it would mean
        fabricating one and logging a refusal against a signal nobody sent.
        Both produce the same state and neither can call the other; each names
        the other so a reader of one knows the other exists.

        **UNKNOWN RATHER THAN DIVERGED**, matching `_go_naked` for its stated
        reason: the classifier owns `DIVERGED` and will write it on the next
        pass anyway. Both are outside `_TRUSTED_PROTECTION`, so the refusal is
        the same either way.

        Absent is ORDINARY here, not an error: after a restart there is no
        `Position` to retain, and the boot snapshots cover that case instead.

        (ANNOTATED AT M5l P82, C32b-3: after a restart a position IS here when
        boot restored it beside its close, the list still live and no sell
        sent, and this keeps it. What survives: a close with no record beside
        it still finds none, and that is still ordinary.)
        """
        position = self._portfolio.positions.get(symbol)
        if position is not None:
            position.protection = ProtectionState.UNKNOWN

    async def _read_close_outcome(
        self, record: PendingClose, *, bounds: CallBounds
    ) -> tuple[Order | None, Exception | None]:
        """The venue's word on the close sell, or the reason there is none.

        The same call `_requery_sell_total` makes, by the same derived id: the
        close ID is pure computation over ``(symbol, entry_bar_time,
        generation)``, which is precisely what lets it run after the process
        that sent the order is gone.

        Returns a pair rather than raising, because BOTH halves reach the log
        and neither changes what happens. Never raises.
        """
        try:
            order = await self._client.get_order(
                record.symbol,
                client_order_id=close_client_order_id(
                    record.symbol, record.entry_bar_time, generation=record.generation
                ),
                timeout_s=bounds.timeout_s,
                attempts=bounds.attempts,
            )
        except Exception as exc:  # never raises; the caller acts regardless
            return None, exc
        return order, None

    def _bookability(self, symbol: str, order: Order) -> BookabilityVerdict:
        """This fill's verdict; its ``total`` is ``None`` when it must not be booked.

        **THE FOUR CONDITIONS NOW LIVE IN `classify_bookability`**, which is
        the single shared predicate option 3 half (ii) delivered. This method
        asks it and returns the verdict whole; `_resolve_close` reads its
        outcome to decide whether to fetch, and its total. It decides nothing
        itself. Read `execution/bookability.py` for
        the facts and their canonical order `A > P > C > Q`, the project
        owner's Decision 1. What remains here is the history, because it is
        this method's.

        **IT WAS `_bookable_total` UNTIL 3b-2a** and returned the bare total,
        with a leading ``order is None`` return that was a type narrowing and
        not one of the four facts (`M5i-052`). It now takes a non-optional
        ``Order`` and the narrowing sits at its one call site.

        **THE POSITION MUST BE IN MEMORY**, because it carries the cost basis.
        `close_position` prices realised P&L off `entry_fill_price`, and after a
        restart there is no `Position` and `PendingCloseRecord` carries none --
        so the figure is unreconstructable rather than merely unknown. That is
        the restart case and it still drops unbooked.

        **AND THE POSITION MUST CARRY THAT COST BASIS**, which is a SEPARATE
        condition from being in memory and was missing until M5i. A `Position`
        is constructed with `entry_fill_price=None` whenever the working-leg
        query failed or the FOK expired -- `_open_position` says so and calls
        such a position UNBOOKABLE -- so "in memory" and "priceable" are two
        facts, and this method checked only the first.

        **WHAT THAT COST, MEASURED at M5i phase 1b.** The fill was judged
        bookable, `booked=True` reached the log, and the CRITICAL read
        `filled_and_booked` with *"DO NOT enter this trade by hand -- the
        ledger already carries it"*. `close_position` then raised `ValueError`
        from `_realised_from_total` BEFORE crediting anything;
        `_book_resolved_close` caught it and emitted `close_book_failed`. So
        the ledger was short a real trade and the operator had been told not to
        fix it -- a permanent under-report, the one direction a control may not
        err in. `M5i-001`.

        **IT IS DECIDED BEFORE THE CALL RATHER THAN CAUGHT FROM THE RAISE.**
        Until (ii)b that was a property each of the three sites held
        separately; it is now a property of the one predicate they share. A
        refusal decided before the call yields the right label; an exception
        caught after it yields a label already emitted and wrong.

        **THE FILL MUST BE WHOLE.** `close_position` deletes the entire entry
        and credits one total; there is no partial-close path and no way to say
        "0.3 of 0.5 sold". Booking a partial would delete a position whose base
        is still at the venue and credit proceeds for it -- a corrupted ledger
        in the direction nobody notices. Ruling 5 in `_sell_and_book` fails
        closed on exactly this and so does this path.

        **THE TOTAL MUST BE THE VENUE'S.** `filled_quote_quantity` is
        `cummulativeQuoteQty` carried verbatim, and `None` there means the venue
        did not report it -- kept distinct from a genuine zero by that field's
        own design. Deriving a total by multiplying `average_price` is refused:
        it reintroduces the quotient error the exchange's own accounting does
        not have, and `CLAUDE.md` records a stop booked at its trigger
        under-reporting 137.36 of 241.15 USDT across three exits. **From 3b-2b
        there is one fallback, and it is the venue's too**: `_resolve_close`
        fetches the order's fills and supplies their summed `quote_quantity`
        as `fills_total` -- the 3b ruling -- so a fill this method answers
        `NO_QUOTE_TOTAL` for is settled and re-classified rather than dropped.
        """
        return classify_bookability(
            position=self._portfolio.positions.get(symbol),
            filled_quantity=order.filled_quantity,
            filled_quote_quantity=order.filled_quote_quantity,
        )

    def _book_resolved_close(
        self,
        symbol: str,
        candle: Candle,
        *,
        total: Money,
        source: TotalSource,
        settlement: ExitSettlement,
        order_created_at: datetime | None,
    ) -> bool:
        """Book a resolved close. **Ruling 5, and the R2 reversal lives here.**

        ``total`` is the venue's own quote total, or from 3b-2b the sum of the
        order's own fills when the venue gave none; ``source`` says which, and
        both of this method's lines carry it through ``quote_total_fields``.

        **IT TAKES THE WHOLE SETTLEMENT, NOT ITS FEE.** It used to take ``fee``
        alone, so its ``close_booked`` line carried fee and fee_asset and none
        of the fill detail the sell site's line carries for the same event
        (``M5k-066``). It books with ``settlement.fee`` and logs through
        ``settlement_fields``, the field set all three booking lines share;
        ``order_created_at`` is the re-read sell's record time, OMITTED when
        the venue sent none.

        **IT RETURNS WHETHER IT WROTE, AND THAT IS WHAT CLOSES `M5h-371`.**
        ``True`` only past `close_position`; ``False`` from the ``except``.
        `_resolve_close` reads it to SELECT the resolution text, so the label is
        now a consequence of the write rather than a prediction made before it.
        Two paragraphs down this docstring used to end *"the log line has already
        been emitted by then, claiming the trade was booked"* -- that is the
        defect, and it is gone: the log is now emitted AFTER this returns.

        **THIS IS THE ONE PLACE THE RESOLUTION PATH MOVES A FIGURE**, and it does
        not contradict R2 -- it retires the constraint R2 rested on. R2 said the
        resolution books nothing *because the figure was unreconstructable*:
        after a restart there is no `Position` and the record carries no
        `entry_price`. That is an engineering limit, not a policy of forfeiting
        valid accounting, and it simply does not hold when the position is in
        memory. Where it still holds -- the restart case -- nothing changed.
        (ANNOTATED AT M5l P82, C32b-3: the restart case with the position's
        record on disk no longer holds it. Boot books that close's filled sell
        itself, ledger-only; this path still books nothing after a restart.)

        **NO THIRD DELETION PATH.** This deletes through
        `Portfolio.close_position`, which is the SAME path `_book_close` uses
        for the live close, so the tree still has exactly two ways a position
        leaves `positions`:

        * `close_position` -- credits, accrues, deletes. `_book_close` for the
          bot's own completed sell, and this for one confirmed a bar later.
        * `_drop_position_unbooked` -- deletes and credits NOTHING, for a fill
          that cannot be priced.

        **IT CANNOT REUSE `_book_close`**, for the reason `_retain_position_-
        unprotected` cannot reuse `_go_naked`: that one takes a `Signal` and
        logs against it, and a resolution is candle-driven and has none.
        Fabricating a signal to reach it would log a decision nobody made.

        **THE C12 RESIDUAL IS INHERITED, not introduced.** `close_position`
        credits `free_quote` before accruing, so an accrual that raises leaves
        the proceeds credited and the position present -- visible and repeating
        rather than silent. `_book_close` carries the same residual and says so;
        this is its second caller.

        **THAT SENTENCE USED TO END DIFFERENTLY, and the change is the commit.**
        It read *"Note the log line has already been emitted by then, claiming
        the trade was booked, so a failure here is reported by this CRITICAL
        rather than by that one."* True when written and false now: the
        resolution line is emitted after this method returns and reads
        `_RESOLVED_BOOK_FAILED` on this branch. Corrected in place because it is
        a claim about the tree. The CRITICAL here still fires -- it carries the
        exception, which the resolution line does not -- so the failure is
        reported TWICE and agrees with itself, where before it was reported
        twice and contradicted itself.

        **A SYMBOL THE PORTFOLIO NO LONGER HOLDS (P-3e, M5l P94).**
        ``close_position`` raises ``PositionNotHeldError`` for it, where it used
        to return ``Decimal(0)`` -- and this method then logged the resolved
        close as BOOKED and returned ``True`` with nothing written (``M5k-073``).
        The raise lands in the ``except`` below: the CRITICAL fires with
        ``error_type=PositionNotHeldError``, the method returns ``False``, and
        the caller selects ``_RESOLVED_BOOK_FAILED``, never the booked label.
        Reaching it is unreachable in practice -- a bookable verdict requires the
        position. **The wording that said "the position survives" was untrue of
        THIS case until M5l P95 (``M5l-233``)**; the CRITICAL, ``_RESOLVED_BOOK_FAILED``'s
        message and its resolution now say that a position the portfolio STILL
        HOLDS survives, and that a portfolio holding none had nothing written.
        """
        # READ BEFORE THE BOOKING: `close_position` deletes the position, and the
        # booking line carries the entry term it was computed from (P-3h).
        held_position = self._portfolio.positions.get(symbol)
        entry_quote_total = None if held_position is None else held_position.entry_quote_total
        entry_fee_line: dict[str, object] = (
            {} if held_position is None else entry_fee_fields(held_position, self._portfolio)
        )
        try:
            realised = self._portfolio.close_position(
                symbol, exit_quote_total=total, now=utc_now(), fee=settlement.fee
            )
        except Exception as exc:
            _log.critical(
                "Booking the resolved close for %s FAILED; a position the portfolio still holds "
                "survives, and the ledger may be short this trade",
                symbol,
                extra={
                    "event": _EVENT_CLOSE_BOOK_FAILED,
                    "symbol": symbol,
                    **quote_total_fields(total, source),
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "candle_time": candle.close_time.isoformat(),
                },
            )
            return False
        _log.critical(
            "Booked the resolved close for %s",
            symbol,
            extra={
                "event": _EVENT_CLOSE_BOOKED,
                "symbol": symbol,
                **quote_total_fields(total, source),
                **entry_total_fields(entry_quote_total),
                **entry_fee_line,
                "realised": realised,
                **settlement_fields(settlement, order_created_at=order_created_at),
                "candle_time": candle.close_time.isoformat(),
            },
        )
        return True

    def _hold_orphan_sale(self, record: PendingClose, candle: Candle, order: Order | None) -> bool:
        """A filled sell with NO position to book it against is RECORDED, not dropped. R-OG-1 (b).

        Hands the composition root an :class:`OrphanSale` to persist and hold, and returns
        ``True`` for the caller to select ``_RESOLVED_ORPHANED``; the SELECTION stays in
        ``_resolve_close``, the one site that turns state into text. The ledger is not
        touched: with no position there is no cost basis, so nothing can be booked, and an
        invented one would write a plausible wrong figure. **It removes nothing from
        ``portfolio.positions``**, because there is nothing to remove; it is NOT a third
        deletion path. An answer with no order at all (impossible on the branches that
        reach here, which all rest on a fill) takes the old release and returns ``False``.
        """
        if order is None:
            self._drop_position_unbooked(record.symbol)
            return False
        orphan = OrphanSale(
            symbol=record.symbol,
            order_id=order.order_id,
            client_order_id=(
                order.client_order_id
                or close_client_order_id(
                    record.symbol, record.entry_bar_time, generation=record.generation
                )
            ),
            quantity=order.filled_quantity,
            quote_total=order.filled_quote_quantity,
            order_time=order.created_at or candle.close_time,
        )
        if self._record_orphan is not None:
            try:
                self._record_orphan(orphan)
            except (
                Exception
            ) as exc:  # the release below must still run; the CRITICAL has the figures
                _log.critical(
                    "%s: recording the orphan sale %s failed; its figures are in the line below",
                    record.symbol,
                    orphan.order_id,
                    extra={
                        "event": _EVENT_ORPHAN_RECORD_FAILED,
                        "symbol": record.symbol,
                        "order_id": orphan.order_id,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    },
                )
        return True

    def _drop_position_unbooked(self, symbol: str) -> None:
        """Forget a position WITHOUT booking it. **The second deletion path.**

        **`close_position` BOOKS AND THIS ONE DOES NOT**, and that is the whole
        distinction between the two sites that delete from
        `portfolio.positions`:

        * `Portfolio.close_position` -- credits the proceeds, accrues realised
          P&L, then deletes. Reached from `_book_close` for the bot's own
          completed sell and from `_book_resolved_close` for one confirmed a bar
          later. Two callers, ONE deletion path.
        * here -- deletes and credits NOTHING. TWO callers from M5i commit 3b:
          `_resolve_close`'s `finally`, and `_sold_unbooked` on the live close
          path. Still ONE deletion path; only the caller count moved.
          (ANNOTATED AT M5o P163, R-OG: `_sold_unbooked` is gone, so the only
          callers are `_resolve_close`'s own branches, and a sale whose cost
          basis is unknown no longer reaches this method from either path: it
          is recorded as a pending booking and the position stays. What survives:
          this method credits nothing and is not a booking.)

        A second way to remove from a collection is the "second source of truth"
        shape `CLAUDE.md` warns about, so it is named at both sites rather than
        left for a reader to infer from which one they happened to open.

        **THIS IS NOW THE UNPRICEABLE-FILL PATH, AND THE JUSTIFICATION BELOW IS
        REWRITTEN RATHER THAN LEFT STANDING.** It used to read *"IT CANNOT BOOK,
        AND THAT IS STRUCTURAL RATHER THAN CHOSEN"*, on the grounds that after a
        restart there is no position and `PendingCloseRecord` carries no
        `entry_price`. That argument is sound for the restart case and was
        MEASURED false for the in-process one, where the `Position` and its
        `entry_fill_price` are both present -- `M5h-364`. Keeping the old prose
        beside ruling 5's behaviour would ship the stale-justification defect
        this project keeps finding, so it is corrected in place: it is a claim
        about the tree, and annotate-never-delete governs findings.

        **WHAT REACHES HERE NOW, all five unbookable and for different
        reasons.** The first three are `_bookability`'s refusals that fetch
        nothing on the RESOLUTION path; the fourth is B-i on the LIVE close
        path; the fifth is a settlement that did not arrive within
        `_SETTLEMENT_RETRY_BARS`. A claim about the tree, so it is corrected in
        place rather than annotated -- the list read "all three" until M5i
        commit 3a added the fourth and 3b the fifth, "all five" until R2, while
        the settlement timeout and a fee this ledger cannot subtract both
        reached here unlisted, and "all six" until 3b-2b, which took the fill
        the venue did not price off it: that one is settled and booked from
        the order's own fills, and reaches here only through the timeout.

        * no `Position` in memory -- the RESTART case, where the cost basis is
          unreconstructable and the old argument holds exactly as written;
        * a PARTIAL fill -- `close_position` deletes the whole entry and credits
          one total, so booking it would credit proceeds for base still held
          (ANNOTATED AT M5o P166, H5: UNTIL P166 -- a partial sale's part is now
          booked and the position kept, so no caller drops one here);
        * the position is present and carries NO `entry_fill_price`, so it is in
          memory and still unpriceable -- two facts, `M5i-001` (UNTIL M5o P163:
          R-OG records that sale as a pending booking and keeps the position);
        * from `_sold_unbooked`, that same absent cost basis on a sell this
          process just sent and watched complete (UNTIL M5o P163, as above;
          the method is deleted);
        * and a confirmed fill whose settlement stayed unreadable for
          `_SETTLEMENT_RETRY_BARS` of the symbol's own candles -- priced by the
          venue or not.

        In all five the proceeds are in the CRITICAL line instead when the
        venue reported them, and otherwise in the order's own trades at the
        venue, for an operator to enter by hand.

        **NO LONGER UNCONDITIONAL.** It ran on every answer until M5h-321a;
        it then ran on every CONFIRMED FILL, and from ruling 5 it runs on the
        confirmed fills that cannot be priced. The unconfirmed answers go to
        `_retain_position_unprotected` instead, because dropping a position
        whose base may still be at the venue is what let a second entry through.
        That paragraph describes the RESOLUTION caller and is unchanged by B-i.

        **ABSENT IS ORDINARY FROM ONE CALLER AND IMPOSSIBLE FROM THE OTHER**, so
        the tolerance is kept and its scope is now stated. After a restart there
        is no `Position` to drop and `_resolve_close` reaches here anyway -- see
        that method. (`_sold_unbooked` held the `Position` it just sold, so a
        miss there would have meant something removed it mid-sequence; it is gone
        as of M5o P163.) The `pop` still tolerates a miss, because a deletion
        helper that raises inside a dispatch path buys nothing the enclosing
        handler would not swallow.
        """
        self._portfolio.positions.pop(symbol, None)

    def _log_close_resolved(
        self,
        record: PendingClose,
        candle: Candle,
        *,
        order: Order | None,
        failure: Exception | None,
        texts: _CloseResolutionText,
    ) -> None:
        """One CRITICAL carrying everything the manual accounting needs.

        CRITICAL rather than WARNING: the bot is dropping a record of money it
        moved, and no later pass will revisit it. `Decimal` crosses ``extra=``
        directly per the money rule; the datetime goes as ``.isoformat()`` and
        the exception as its type and message, because neither is on the
        whitelist that may cross unconverted.

        **THE THREE OUTCOMES MUST BE TELLABLE APART FROM THE LINE ALONE**, and
        one CRITICAL saying only "resolved" would not manage it. They ask
        different things of the operator. A confirmed fill that was BOOKED asks
        nothing -- the ledger carries the trade and the line is a record. A
        confirmed fill that was NOT booked means a trade is missing from the
        ledger, so the work is bookkeeping. An unconfirmed one means inventory
        may still be at the venue and the bot has just stopped trading
        everything, so the work is to look at the account. `outcome` carries the
        discriminator and `resolution` spells out what follows from it.

        **THE BOOKED BRANCH EXISTS BECAUSE THE OLD TEXT BECAME FALSE**, not to
        add a label. It read *"NOTHING WAS BOOKED by this bot ... enter the
        executed quantity and quote total below by hand"*, and under ruling 5
        an operator following that would enter a trade the ledger already holds
        -- the double-entry counterpart of B1's double-sell, reached the same
        way, by acting on a line that describes the previous design.

        **AND THE COMMIT THAT WROTE THAT PARAGRAPH LEFT THE HEADLINE SAYING THE
        VERY THING IT CONDEMNS.** `outcome` and `resolution` were corrected;
        the ``_log.critical`` message was not, and went on reading *"a restored
        close record was resolved and DROPPED UNBOOKED"* on every branch --
        including the booked one, where an operator reading the headline would
        make the entry the resolution forbids two fields away. `M5i-007`,
        MEASURED: the three were observed disagreeing inside one record.

        **SO THE THREE FIELDS ARE NOW ONE VALUE**, :class:`_CloseResolutionText`,
        selected by ONE ternary. A branch cannot update two of them and miss the
        third, because there are no longer three things to update.

        **THAT COLLAPSES TWO DISCRIMINATORS TO ONE, AND THAT IS THE POINT OF
        DOING IT HERE RATHER THAN LATER.** This method used to evaluate the
        ``booked``/``filled`` chain TWICE -- once for `outcome`, once for
        `resolution` -- so it already held two copies before a third was
        contemplated (`M5i-014`). The eventual fix for `M5h-371` makes the
        discriminator a CONSEQUENCE of the write rather than a prediction of it;
        whatever shape that takes, it now has ONE expression to convert in this
        method instead of two, and cannot convert one and leave the other.

        **THAT FIX IS OPTION 3, IT HAS LANDED, AND THE ONE EXPRESSION MOVED
        RATHER THAN MULTIPLIED.** This method no longer discriminates at all: it
        takes a :class:`_CloseResolutionText` and renders it. The selection sits
        in `_resolve_close`'s ``finally``, beside the write whose answer it
        reads, because a label computed anywhere else is a PREDICTION -- which
        is exactly what `M5h-371` was. `M5i-014`'s constraint is honoured by
        RELOCATION, not by extension: there is still exactly one site that turns
        state into text, and this method is no longer it.

        **WHAT THIS NO LONGER FAILS TO FIX.** The paragraph here used to warn
        that *"the label itself can still lie"* -- the booked `resolution`
        asserting credited proceeds and accrued P&L while `_book_resolved_close`
        swallowed its own failure. That is closed: the booking returns a verdict
        and a failed write selects `_RESOLVED_BOOK_FAILED`, which claims neither.
        Corrected in place because it is a claim about the tree. `M5i-001` and
        `M5i-008` are closed with it on this path. What remains open is `(ii)`,
        the shared bookability predicate, which is a different obligation.

        **``restored`` WAS DROPPED BECAUSE NOTHING HERE CAN KNOW IT**
        (`M5i-011`). :class:`PendingClose` carries no provenance field, and the
        two sites that build one -- ``modes.py``'s boot restore and
        `_execute_close` -- produce identical objects; ``restored_pending`` is
        flattened into ``_pending`` with no marker surviving. A string asserting
        provenance the code cannot determine is a different defect from one
        asserting an outcome it got wrong, and it was false on all three
        branches rather than one. The replacement says "a pending close record",
        which is true of both doors.

        **FOUR OUTCOMES NOW, NOT THREE**, and the fourth is not a relabelling.
        `_RESOLVED_BOOK_FAILED` describes a state the other three cannot: the
        write was ATTEMPTED and failed, so the position SURVIVES and the ledger
        may be half-applied. `M5h-370`/W1 named that state as one nothing could
        distinguish -- V2, booking never ran, and V5, booking ran and wrote
        nothing, leave identical portfolio state. The label is what separates
        them, and it is the reason this method's three-way ternary could not
        simply have grown a fourth branch here.
        """
        extra: dict[str, object] = {
            "event": _EVENT_CLOSE_RESOLVED,
            "symbol": record.symbol,
            "quantity": record.quantity,
            "entry_bar_time": record.entry_bar_time.isoformat(),
            "generation": record.generation,
            "close_client_order_id": close_client_order_id(
                record.symbol, record.entry_bar_time, generation=record.generation
            ),
            "candle_time": candle.close_time.isoformat(),
            "outcome": texts.outcome,
            "resolution": texts.resolution,
        }
        if order is not None:
            extra["status"] = order.status.value
            extra["executed_qty"] = order.filled_quantity
            if order.filled_quote_quantity is not None:
                # OMITTED WHEN ABSENT, NEVER NULL -- the rule `hold_fields`
                # already keeps for the same key. Until 3b-2a an order the venue
                # never priced wrote `quote_total` as null here.
                extra["quote_total"] = order.filled_quote_quantity
        if failure is not None:
            extra["error_type"] = type(failure).__name__
            extra["error"] = str(failure)
        _log.critical(texts.message, record.symbol, extra=extra)

    async def _confirm_protective_legs(
        self, position: Position, *, started_at: datetime
    ) -> tuple[tuple[LegReport, ...], dict[str, str]]:
        """Point-query each REQUESTED protective leg. Reads only; never raises.

        Returns the reports and, separately, the error type per leg that could
        not be read -- separately because `LegReport` is the DECISION's input and
        an exception's type is not something the decision may branch on. It
        belongs in the log beside the null, not in the value the table reads.

        The ids are derived, not remembered: Q-C section 6 makes a generation-0
        leg id pure computation over ``(symbol, entry_bar_time, leg)``, and
        `Position` carries the bar. **`generation` is 0 and is NOT read off the
        position, because `Position` does not carry one** -- the same constant
        `reconcile_open_positions` uses, for the same reason: nothing in this
        tree computes a non-zero generation yet, and the first re-placement is
        what arms it.

        **ANNOTATED AT M5o P171 (R-OI-1 (6)): THE PARAGRAPH ABOVE IS NO LONGER TRUE, AND THE
        RE-PLACEMENT IT NAMED HAS LANDED.** The settlement correction places a position's legs at
        the next generation, so the generation is read from the position's own list id
        (``list_generation``, parsed, the owner's Q9 at M5l P78) and is 0 only for a list never
        re-placed. **What survives:** the ids are derived and never remembered, and ``Position``
        still carries no generation field of its own.
        """
        requested = [
            (OrderListLeg.STOP_LOSS, position.stop_loss),
            (OrderListLeg.TAKE_PROFIT, position.take_profit),
        ]
        reports: list[LegReport] = []
        failures: dict[str, str] = {}
        # **THE QUANTITY THE LEGS WERE PLACED FOR, NOT THE QUANTITY LEFT** (M5o P166, R-OH): a
        # position that has booked a part holds less than its legs protected, and comparing a
        # leg's executed quantity with the remainder would read an executed part as a full fill.
        #
        # **ANNOTATED AT M5o P171 (R-OI-1 (4)): "THE QUANTITY THE LEGS WERE PLACED FOR" IS THE
        # POSITION'S ``protective_quantity`` WHEN IT HAS ONE.** The owner's ruling: *"executor.py:4829
        # reads protective_quantity."* A netted leg rests for less than was bought, so comparing its
        # executed quantity with `quantity + exited_quantity` read a FULL fill of the leg as partial.
        # With no netting the legs rest for the whole entry and the old figure stands.
        opened = (
            position.protective_quantity
            if position.protective_quantity is not None
            else position.quantity + position.exited_quantity
        )

        for leg, level in requested:
            if level is None:
                # Never requested, so there is no id and nothing to ask. Not a
                # failure and not an unreadable leg -- it is absent from the
                # report set entirely, which is what keeps `plan_close`'s
                # unreadable row about legs that were actually asked for.
                continue

            bounds = self._budget.bounds_for_next_call(started_at=started_at, now=utc_now())
            if bounds is None:
                # The sequence is spent. REFUSED TO BEGIN, never abandoned
                # mid-flight -- and the leg is reported unreadable rather than
                # skipped, so the decision sees a hole instead of a clean set.
                failures[leg.value] = "budget_exhausted"
                reports.append(LegReport(leg=leg.value, executed=None, requested=opened))
                continue

            try:
                order = await self._client.get_order(
                    position.symbol,
                    client_order_id=client_order_id(
                        position.symbol,
                        position.entry_bar_time,
                        leg,
                        # M5o P171 (R-OI-1 (6)): the legs' generation is the LIST's, parsed from
                        # the position's own list id, so a corrected position's legs (generation
                        # 1) are read under their own ids. Zero for every list never re-placed.
                        generation=list_generation(position),
                    ),
                    timeout_s=bounds.timeout_s,
                    attempts=bounds.attempts,
                )
            except Exception as exc:  # dispatch must never raise; see the module docstring
                self._log_failure("close-confirm", position.symbol, exc)
                failures[leg.value] = type(exc).__name__
                reports.append(LegReport(leg=leg.value, executed=None, requested=opened))
                continue

            reports.append(
                LegReport(
                    leg=leg.value,
                    executed=order.filled_quantity,
                    requested=opened,
                    status=order.status.value,
                    order_id=order.order_id,
                )
            )

        return tuple(reports), failures

    def _refuse(self, signal: Signal, reason: str, candle: Candle) -> None:
        _log.warning(
            "Dispatch refused",
            extra={
                "event": _EVENT_REFUSED,
                "symbol": signal.symbol,
                "action": signal.action.value,
                "reason": reason,
                "candle_time": candle.close_time.isoformat(),
            },
        )

    @staticmethod
    def _log_failure(phase: str, symbol: str, exc: Exception) -> None:
        _log.error(
            "Executor phase failed",
            extra={
                "event": "collaborator_failed",
                "phase": phase,
                "symbol": symbol,
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
        )
