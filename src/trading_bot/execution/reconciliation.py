"""Classify a position's protection from what rests at the venue, and record it.

**Three layers, and the split is deliberate.**
:func:`classify_protection` is PURE -- no I/O, no config, no clock, no
``Position``: it takes requested levels and a compare set and returns a frozen
verdict carrying its reason. :func:`reconcile_open_positions` is the pass
around it: it reads, classifies, and writes.
:func:`resolve_unresolved_legs` performs the point queries a verdict asks for.
**Driving all of it from the candle subscription is what does not live here** --
that belongs to :mod:`trading_bot.execution.reconciliation_driver`.

*(This paragraph read "Two layers" and placed the point queries outside the
module until M5e. It was falsified by the commit that added
:func:`resolve_unresolved_legs` to this file, and stayed wrong through four
milestones' worth of correct deferrals -- correct because the defect armed
nothing, which is exactly why it would have deferred indefinitely.)*

The pure half is what makes the impure half testable without a venue, and
keeping the classification decidable from data alone is why it is worth the
extra function.

**Keyed off what was REQUESTED, never off what is absent.** Divergence is
"protection was requested and does not rest", not "no legs are resting" -- so a
position with nothing requested is not diverged, and a requested leg that has
vanished is not diverged either. It is *unresolved*, which is a different
answer and a weaker one.

**Why this module rather than ``core/``.** The compare set carries
:class:`~trading_bot.exchange.ids.ClientOrderIdParts`, and ``core/`` may not
import an outer layer. It is also not risk policy: nothing here decides what to
do about a verdict, only what the verdict is.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal, assert_never

from pydantic import BaseModel, ConfigDict

from trading_bot.core.enums import OrderStatus, ProtectionState
from trading_bot.core.exceptions import ContractViolationError, OrderNotFoundError
from trading_bot.core.interfaces import ExchangeClient
from trading_bot.core.models import Money, Order, Position
from trading_bot.core.portfolio import Portfolio
from trading_bot.exchange.ids import (
    ClientOrderIdParts,
    OrderListLeg,
    client_order_id,
    parse_client_order_id,
)
from trading_bot.execution.correction import list_generation

_log = logging.getLogger(__name__)

__all__ = [
    "ExitFill",
    "ProtectionAssessment",
    "UnresolvedLeg",
    "classify_protection",
    "reconcile_open_positions",
    "resolve_unresolved_legs",
]

#: P-3m's deferral line: one per due position the per-pass call cap left unread.
_EVENT_DEFERRED = "reconciliation_deferred"
_DEFERRED_REASON_CALL_CAP = "call_cap"

#: **REMOVED AT M5o P171 (R-OI-1 (6)); this block recorded the assumption it removes.** It read
#: *"The generation every position is reconciled at, because there is nowhere to read one from:
#: ``Position`` carries no generation field and nothing in ``src/`` has ever produced a generation
#: above zero... It is WRONG the moment a re-placement happens... The first re-placement arms it."*
#: The settlement correction is that first re-placement, so the pass reads the generation from the
#: position's own list id (``execution.correction.list_generation``, the owner's Q9 at M5l P78):
#: a leg resting under generation 1 is found under generation 1, and one never re-placed reads 0.


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class UnresolvedLeg(_Frozen):
    """A requested leg that is absent from the compare set, and how to resolve it.

    **Absence is not an answer.** A leg missing from ``get_open_orders`` may
    never have been placed, may have been cancelled, or may have filled, and
    MEASURED at M5e: after a cancel the enumeration returned ``[]`` while a
    point query by ``origClientOrderId`` still reported ``CANCELED``. The two
    endpoints are different instruments and only the second separates those
    cases.

    So this names the query rather than guessing its result. The identifier is
    derived by pure computation from the same seeds that generated it, which is
    what makes a classifier able to say "ask about *this*" without any I/O.
    """

    leg: OrderListLeg
    client_order_id: str


class ExitFill(_Frozen):
    """A protective leg that reported a fill, as the venue reported it.

    **Every field is something the VENUE REPORTED**, which is the exact mirror
    of ``PendingPlacement``'s line -- *"Every field is something WE REQUESTED,
    never something the venue reported."* Between them the two types draw the
    same boundary from opposite sides, and this one carries only what booking
    needs to compute a realised figure.

    **NOT the whole ``Order``, and that is the ruling rather than economy.**
    An assessment carrying a venue object would become a second source of
    truth for venue state -- the shape ``OrderListEntry`` already refuses when
    it declines to duplicate what a client order id encodes. Four fields is
    what booking needs; a fifth invites a reader to consult this instead of
    the venue. **ANNOTATED AT M5o P166 (H5): THERE IS A FIFTH, ``terminal``**, and it is
    not venue state held for consultation but the one bit of the order's status the booking
    of a PARTLY executed leg needs: whether the leg can execute more. It is derived from
    the order by ``_exit_fill`` at the moment of the read.

    **``filled_quote_quantity`` MAY BE ``None`` WHILE THIS OBJECT EXISTS, and
    the two absences are different facts.** ``ProtectionAssessment.exit_fill``
    being ``None`` says *no leg reported a fill*. This field being ``None``
    says *a leg filled and the venue gave no quote total for it*. Booking must
    branch on that: the first means nothing happened, the second means a
    position closed and cannot be priced, which has to refuse and escalate
    rather than pass silently. Collapsing them would lose the only signal that
    separates "no exit" from "an exit I cannot book" -- the same
    absent-versus-zero distinction ``persistence.store`` documents as
    load-bearing for the ledger.

    ``order_created_at`` is the exchange's own timestamp for the ORDER RECORD --
    ``to_order`` derives it from the first of ``transactTime``, ``time`` and
    ``updateTime`` the payload carries, and on a point query for a resting leg
    that is ``time``, the order's CREATION. It is neither a client clock nor
    the fill time. **It was named ``venue_time`` until the fee commit**, a name
    ruled misleading at R3; the true fill time is ``myTrades.time``, which the
    booking now fetches and logs as ``filled_at``. ``None`` when the payload
    carried no timestamp.
    """

    #: The venue's numeric order id for the filled leg.
    order_id: str
    #: Base quantity the venue reports as executed. Never ``None``: ``Order``
    #: defaults it to zero, and this object is built only when it exceeds it.
    filled_quantity: Money
    #: The venue's own quote-currency total. ``None`` is a real, distinct
    #: state -- see the class docstring.
    filled_quote_quantity: Money | None
    #: The venue's ORDER-RECORD timestamp (creation, for a resting leg), never
    #: ours and never the fill time.
    order_created_at: datetime | None = None
    #: **M5o P166 (H5, R-OH): WHETHER THE LEG IS TERMINAL** -- it can execute no more. The only
    #: reader is the driver's booking of a PARTLY executed leg, which books the executed part of a
    #: terminal one and leaves a live one as it always did (H5's HALT: never act on a leg that may
    #: still execute). **Defaults to ``False``, the cheap error**: a leg whose state nothing
    #: stated is read as live, which refuses to book and costs a pass, where a wrongly terminal
    #: one would book a part and let the remainder be sold against a leg still working.
    terminal: bool = False


class ProtectionAssessment(_Frozen):
    """What is known about one position's protection, and why.

    A verdict is a **value carrying its reason**, never an exception and never a
    bare enum: "the stop rests one tick low" and "the stop is not there at all"
    are different facts that would otherwise arrive as the same word.

    ``unresolved`` is non-empty only for :attr:`ProtectionState.UNKNOWN` reached
    through absence, and it is the caller's work list.

    ``exit_fill`` is the FACT behind one particular ``UNKNOWN``: a protective
    leg reported a fill. **It adds a fact to a verdict and moves no verdict** --
    ``state`` and ``reason`` are what they were before it existed, because the
    fill price being carried does not make the state trustworthy. Nothing reads
    it yet; booking is a later commit.
    """

    state: ProtectionState
    reason: str
    unresolved: tuple[UnresolvedLeg, ...] = ()
    exit_fill: ExitFill | None = None


def _exit_fill(order: Order) -> ExitFill:
    """Build the fill record from an order the caller has already judged filled.

    **The caller decides WHETHER a leg filled; this only records WHAT.** Both
    fill sites share one discriminator -- ``status is FILLED or
    filled_quantity > 0`` -- and duplicating it here would be a second copy of
    a predicate that must not drift.

    ``filled_quote_quantity`` is copied through including its ``None``, which
    is a real state and not a gap; see :class:`ExitFill`.
    """
    return ExitFill(
        order_id=order.order_id,
        filled_quantity=order.filled_quantity,
        filled_quote_quantity=order.filled_quote_quantity,
        order_created_at=order.created_at,
        terminal=order.status.is_closed,
    )


def _requested(
    stop_loss: Decimal | None, take_profit: Decimal | None
) -> dict[OrderListLeg, Decimal]:
    """The protective legs that were asked for, by leg code.

    The working leg is deliberately absent: it is the entry, not protection, and
    it is *expected* to leave the book when it fills.
    """
    asked: dict[OrderListLeg, Decimal] = {}
    if stop_loss is not None:
        asked[OrderListLeg.STOP_LOSS] = stop_loss
    if take_profit is not None:
        asked[OrderListLeg.TAKE_PROFIT] = take_profit
    return asked


def classify_protection(
    *,
    symbol: str,
    entry_bar_time: datetime,
    generation: int,
    quantity: Decimal,
    stop_loss: Decimal | None,
    take_profit: Decimal | None,
    resting: Sequence[tuple[ClientOrderIdParts, Order]],
) -> ProtectionAssessment:
    """Compare requested protection against what rests, and say what is known.

    ``resting`` is the symbol's own ``tb1-`` compare set. Legs belonging to
    another bar or another generation are ignored here rather than filtered by
    the caller, so a caller reading one symbol cannot accidentally attribute a
    neighbouring position's legs to this one.

    **The compared set, and its two deliberate exclusions.** Existence, status,
    ``executedQty``, ``origQty``, the **client order id** and the trigger price
    are compared. ``price`` and ``timeInForce`` on a stop-market leg are
    **server defaults and are excluded entirely** -- comparing them manufactures
    divergence on every pass.

    **``orderListId`` IS NOT COMPARED, and the reason is a defect this function
    shipped with.** It used to be, against ``Position.order_list_id`` -- and
    those are two different identifier spaces. ``to_order`` builds
    ``Order.order_list_id`` from the venue's numeric ``orderListId`` (``255471``
    in the first live run), while both writers of ``Position.order_list_id``
    store the ``listClientOrderId`` **we** derived (``tb1-BTCUSDT-...-0-L``).
    Both are ``str | None``, so no type could see it: every correctly protected
    position read ``DIVERGED`` on the healthy path, which is the interlock
    firing on the case it exists to bless.

    **The trigger is compared NUMERICALLY.** The venue pads what it returns --
    ``"40917.83"`` comes back ``"40917.83000000"`` -- so a string comparison
    would report divergence every cycle on protection that is perfectly correct.
    ``Order.stop_price`` is already ``Decimal`` and ``Decimal`` equality is
    numeric, which is the whole mechanism; it is stated because it is invisible.

    :returns: a frozen verdict. Never raises for an ordinary venue state -- an
        unreadable one is a value, because a reconciler that raised on a state
        it did not expect would take the pass down with it.
    """
    asked = _requested(stop_loss, take_profit)
    mine = {
        parts.leg: order
        for parts, order in resting
        if parts.symbol == symbol
        and parts.entry_bar_time == entry_bar_time
        and parts.generation == generation
    }

    if not asked:
        # `ABSENT_BY_DESIGN` asserts that no protection is EXPECTED, which is
        # the off-switch for the divergence detector on this position. Assert it
        # only when nothing of ours rests either; legs resting under a position
        # that asked for none is a story nobody has established, and switching
        # the detector off over it is exactly the silent wrong value.
        protective = {leg: order for leg, order in mine.items() if leg is not OrderListLeg.WORKING}
        if protective:
            return ProtectionAssessment(
                state=ProtectionState.UNKNOWN,
                reason=(
                    f"no protection was requested for {symbol}, yet "
                    f"{len(protective)} protective leg(s) rest under our own ids"
                ),
            )
        return ProtectionAssessment(
            state=ProtectionState.ABSENT_BY_DESIGN,
            reason=f"no protective levels were requested for {symbol}",
        )

    # A fill is refused rather than interpreted, and BEFORE any price
    # comparison, so a filled leg carrying a stale trigger is not mislabelled a
    # price divergence. Nothing in this tree has ever observed a filled
    # protective leg -- the fill path is UNMEASURED -- so the honest answer is
    # that the story is not established. `UNKNOWN` is untrusted, which refuses
    # entries: reversible, and it makes the missing measurement visible in
    # behaviour instead of hiding it inside an assumption.
    #
    # SCOPED TO PROTECTIVE LEGS, AND THE WORKING LEG IS THE REASON. `-W` is the
    # entry: by the time a `Position` exists it has filled BY DEFINITION. Judged
    # by the rule above it would make every correctly protected position read
    # `UNKNOWN`, which is untrusted, which counts uncomputable, which refuses
    # every entry portfolio-wide -- the interlock firing on the healthy path.
    #
    # The scoping is correct under BOTH answers to the open question of whether
    # a filled leg stays visible to `get_open_orders`, which is why it needs no
    # measurement: if filled legs remain visible it prevents that refusal, and
    # if they vanish the working leg is never in the compare set and the skip is
    # inert. It changes behaviour only in the case that would be broken.
    #
    # Scoped by LEG rather than by what was asked for, so an unrequested `-SL`
    # or `-TP` reporting a fill still refuses. That is the conservative side.
    # Annotated rather than inferred: without it the `is not WORKING` test
    # narrows the key type to the two remaining members, and a `for` target is
    # FUNCTION-scoped, so the narrowed binding collides with the plain
    # `OrderListLeg` the later loops assign to the same name.
    protective_legs: dict[OrderListLeg, Order] = {
        leg: order for leg, order in mine.items() if leg is not OrderListLeg.WORKING
    }
    for leg, order in sorted(protective_legs.items(), key=lambda item: item[0].value):
        if order.status is OrderStatus.FILLED or order.filled_quantity > 0:
            return ProtectionAssessment(
                state=ProtectionState.UNKNOWN,
                reason=(
                    f"{symbol} leg {leg.value} reports status {order.status.value} with "
                    f"{order.filled_quantity} executed; the fill PRICE is unmeasured, so this "
                    "state is refused rather than interpreted"
                ),
                # THE FACT, CARRIED. The verdict and the reason are unchanged
                # -- this adds what booking will need without asserting the
                # state is trustworthy. **AT MOST ONE PER ASSESSMENT, and the
                # `return` is why**: this loop stops at the first filled leg,
                # and OCO semantics mean a triggered stop cancels its target,
                # so two protective legs cannot report filled at once.
                exit_fill=_exit_fill(order),
            )

    missing = tuple(
        UnresolvedLeg(
            leg=leg,
            client_order_id=client_order_id(symbol, entry_bar_time, leg, generation=generation),
        )
        for leg in sorted(asked, key=lambda leg: leg.value)
        if leg not in mine
    )
    if missing:
        return ProtectionAssessment(
            state=ProtectionState.UNKNOWN,
            reason=(
                f"{symbol} requested leg(s) "
                f"{', '.join(item.leg.value for item in missing)} are absent from what rests; "
                "absence is never-placed, cancelled or filled and only a point query separates "
                "them"
            ),
            unresolved=missing,
        )

    for leg in sorted(asked, key=lambda leg: leg.value):
        order = mine[leg]
        wanted = asked[leg]
        if order.stop_price != wanted:
            return ProtectionAssessment(
                state=ProtectionState.DIVERGED,
                reason=(
                    f"{symbol} leg {leg.value} rests at trigger {order.stop_price} where "
                    f"{wanted} was requested"
                ),
            )
        if order.quantity != quantity:
            return ProtectionAssessment(
                state=ProtectionState.DIVERGED,
                reason=(
                    f"{symbol} leg {leg.value} rests for {order.quantity} where {quantity} "
                    "was requested"
                ),
            )
        # WHOLE-STRING, where `mine` matched decomposed components. That is the
        # whole of what this adds: `mine` is keyed on `parts.symbol`,
        # `parts.entry_bar_time` and `parts.generation` from a PARSED id, so a
        # generator and parser that disagreed -- one rendering what the other
        # would not produce -- would agree on the components and differ on the
        # string. Nothing else in the pass would notice.
        #
        # WHAT THIS ASSUMES, and it is not unconditionally true: that a leg
        # carrying our derived client order id belongs to the list WE placed.
        # Q-C section 6 measures the limit of that -- *"a client order id is
        # unique against LIVE orders only; a terminal order's id is RELEASED and
        # immediately reusable"* -- so the assumption holds while our list is
        # live and fails once it terminates and the id is reused.
        #
        # THE FALSIFIER IS OBSERVED, not hypothetical. `execution/resolution.py`
        # records a census in those words: *"14 order lists carrying 12 distinct
        # `listClientOrderId` values, with one id mapping to THREE lists"*. If a
        # released-then-reused leg id ever surfaces alongside a live one, only
        # the venue's numeric `orderListId` separates them -- and this function
        # does not carry it, because `Position` does not. That is the open
        # question S2 would have closed and this shape does not.
        expected_id = client_order_id(symbol, entry_bar_time, leg, generation=generation)
        if order.client_order_id != expected_id:
            return ProtectionAssessment(
                state=ProtectionState.DIVERGED,
                reason=(
                    f"{symbol} leg {leg.value} rests under client order id "
                    f"{order.client_order_id} where {expected_id} was requested; this leg is "
                    f"not the one this position placed. It sits on venue list "
                    f"{order.order_list_id} -- query that list before cancelling anything"
                ),
            )

    pending = tuple(
        leg.value
        for leg in sorted(asked, key=lambda leg: leg.value)
        if mine[leg].status is OrderStatus.PENDING_NEW
    )
    if pending:
        return ProtectionAssessment(
            state=ProtectionState.PENDING,
            reason=(
                f"{symbol} leg(s) {', '.join(pending)} are accepted and not yet activated; "
                "a pending leg becomes live only when the working order fills"
            ),
        )

    return ProtectionAssessment(
        state=ProtectionState.ACTIVE,
        reason=f"{symbol}: every requested protective leg rests at its requested trigger",
    )


def _is_due(position: Position, *, now: datetime, dedup_interval: timedelta) -> bool:
    """Whether this position's stamp is old enough to re-read.

    **Passes are deduplicated by ``last_reconciled_at``**: a position is
    re-read only once its stamp is older than the interval the driver supplies,
    so two pairs whose bars close on the same minute pay for one pass and not
    two.

    **``None`` re-reads, and that is a DEDUP decision only.** An unstamped
    position has never been read; re-reading it costs one call and cannot be
    wrong. What ``None`` should mean for the STALENESS REFUSAL -- maximally
    stale, exempt until first stamped, or stamped at construction -- is a
    separate ruling, reserved, and untouched here. Nothing in this function is
    precedent for it.

    The interval is a parameter rather than a constant because it derives from
    the shortest enabled timeframe, which is config the driver holds.
    """
    if position.last_reconciled_at is None:
        return True
    return now - position.last_reconciled_at > dedup_interval


def _compare_set(orders: Sequence[Order], *, symbol: str) -> list[tuple[ClientOrderIdParts, Order]]:
    """Re-parse each order's identifier and pair it back up.

    The port returns orders alone, because the parsed form lives in a module
    ``core`` may not import. Parsing here is the cost of that, and it is pure
    string work over a list already bounded by the venue's open-order count.

    **An unparseable identifier is a CONTRACT VIOLATION, not a market state.**
    The implementation filters by parsing, so every order reaching here parses
    by construction; one that does not means our adapter is broken or an
    implementation does not honour the port. That is our bug, and this project
    keeps our bugs in a family a caller can catch as a class rather than
    disguising them as refusals.

    **Raising mid-pass is survivable, which is what makes it the right answer
    rather than merely the correctly classified one.** An abort leaves the
    positions already visited written and the rest untouched, so those keep old
    stamps, go stale, and refuse entries -- which is IDENTICAL to a pass cut
    short by its budget, a designed normal state rather than a novel one. And
    because positions are visited oldest stamp first, the loss falls on the
    FRESHEST, which is the one that could best afford to wait.
    """
    found: list[tuple[ClientOrderIdParts, Order]] = []
    for order in orders:
        parts = parse_client_order_id(order.client_order_id or "")
        if parts is None:
            raise ContractViolationError(
                f"{symbol}: get_own_open_orders returned an order whose client order id "
                f"does not parse: {order.client_order_id!r}. The implementation filters by "
                "parsing, so this is our bug rather than a venue state."
            )
        found.append((parts, order))
    return found


async def reconcile_open_positions(
    *,
    portfolio: Portfolio,
    client: ExchangeClient,
    now: datetime,
    dedup_interval: timedelta,
    max_calls: int,
    timeout_s: float | None,
    attempts: int | None,
) -> tuple[tuple[Position, ProtectionAssessment], ...]:
    """Read what rests, classify every due position, and record the verdict.

    **One call per symbol.** Section 7 prices the compare set at "one call per
    symbol, amortised across every position on that symbol", and this pass is
    literally that -- the point query that resolves an absent leg is a separate,
    visible budget line rather than a phase hidden inside this one.

    **Positions are visited OLDEST STAMP FIRST**, so a pass cut short by the
    budget always advances the stalest one instead of starving a fixed tail.
    Unstamped positions sort first, having waited longest by definition.

    **Returns the assessments, not just the states.** The reason and the
    unresolved legs cannot be recovered from a written ``Position``: resolving
    an absent leg would have to re-derive the whole classification, escalation
    needs a cause for its detail, and an operator facing a portfolio-wide
    refusal is owed one. Nothing is logged here -- the driver decides what is
    worth saying.

    (ANNOTATED AT M5l P89, C42, P-3m: *"Nothing is logged here"* is no longer
    true of ONE line. A due position the call cap leaves unread is logged at
    ``INFO`` as ``reconciliation_deferred``, with ``symbol``, ``reason`` =
    ``call_cap``, ``calls_used`` and ``max_calls``, one line per deferred
    position, because the driver sees only what is returned and a deferred
    position is not in it. What survives: every verdict, and what to say
    about it, is still the driver's.)

    ``now`` is WALL CLOCK. Candle time cannot be used: staleness must count
    every bar that never arrived because the feed dropped, and a bar that never
    arrived contributes no timestamp, so a candle clock freezes exactly during
    the outage that makes the ledger least trustworthy.

    **``max_calls`` bounds the WHOLE reconciliation phase, not this pass.**
    The coherence validator reserves ``max_open_positions x
    reconcile_deadline_s`` for reconciliation, and every call is bounded by
    ``reconcile_deadline_s``, so the reservation admits exactly
    ``max_open_positions`` calls. That reservation is met with equality and
    never exceeded: what this pass does not spend is what
    :func:`resolve_unresolved_legs` may.

    **The pass makes EXACTLY ONE call per returned assessment**, which is why
    the caller can derive the remainder as ``max_calls - len(results)`` with no
    counter to keep in step. The loop is written against ``len(results)``
    rather than a parallel tally so the invariant is structural rather than
    remembered.

    **``timeout_s`` and ``attempts`` are REQUIRED and nullable**, not defaulted.
    ``None`` means the implementation's own policy and is a legitimate answer;
    what is not legitimate is a caller that never considered the question,
    because omitting them silently inherits the client-wide policy -- four
    attempts at ``exchange.requests_timeout_s``, tens of seconds -- inside a
    slot reserved at ``reconcile_deadline_s``. That failure is silent and
    blows the only guarantee the coherence validator computes, so every call
    site says something, as ``RiskAssessment.stage`` does. No number is chosen
    here; budgets are the driver's.

    **It reserves what the FIRST unresolved position NEEDS -- its ``L``
    outstanding legs -- once a leg has been seen unresolved.** Positions are
    keyed by symbol on ``Portfolio``, so at the position limit the pass would
    otherwise consume the entire budget and leave the resolver zero -- every
    cycle, and precisely when there is most protection to verify. Dedup does
    not help: a deduped position produces no assessment, so the call it frees
    and the resolution that call would fund never coexist.

    The reservation is CONDITIONAL, and that is what makes it free. At steady
    state nothing is unresolved, so the pass spends every call; holding calls
    back unconditionally would tax reconciliation permanently for a resolver
    with no work to do. It also cannot starve the pass to nothing: ``reserved``
    is assigned only *after* a call returns, so before the first call it is
    zero and ``0 + 0 >= max_calls`` is false for any positive budget.

    **Reserving exactly ONE call was this rule's first form, and it left a
    LIVELOCK.** Recorded rather than replaced silently, because the earlier
    reasoning was sound and only its quantity was wrong. Resolution is
    all-or-nothing -- the ``missing`` tuple is re-derived in fixed leg order
    every cycle and the budget is spent from the front, so one reserved call
    re-queries the same first leg forever and a two-leg position never
    completes. Never completing means never stamped, means sorting first
    forever, means the healthy positions behind it are never read at all.

    **Completing an ``L``-leg position costs ``1 + L`` calls**: one enumeration
    to discover it, ``L`` point queries to resolve it. So this rule closes the
    livelock exactly when ``max_calls >= L + 1``, and below that no scheme
    respecting ``total <= max_calls`` can -- that is arithmetic rather than a
    weakness in the rule. See ``docs/NEXT_MILESTONE.md`` item 13 for the config
    relation this implies, which nothing validates.

    .. note::

       **ANNOTATED AT M5l (C20b): "which nothing validates" IS NO LONGER TRUE.**
       ``max_calls`` is ``max_open_positions``, and config load now refuses
       ``max_open_positions < L + 1``, with ``L`` the enabled protective legs,
       in ``AppConfig._check_the_call_cap_can_complete_a_position``.
       MEASURED below it: at one call, neither a stop-only nor a
       stop-and-target position is ever completed, and its exit is never
       booked (``M5l-087``). **What survives:** the arithmetic above, and that
       the call cap and the position limit are one number. Decoupling them is
       P-3o's.

    .. note::

       **ANNOTATED AT M5l P89 (C41, P-3o): THE NOTE ABOVE IS SUPERSEDED, AND SO
       IS ITS PHRASE "the call cap and the position limit are one number".**
       ``max_calls`` is ``RiskConfig.reconcile_call_cap``, ``max(
       max_open_positions, L + 1)``; the refusal in
       ``AppConfig._check_the_call_cap_can_complete_a_position`` is removed,
       because the cap is at least ``L + 1`` by construction. The first
       paragraph's *"``max_open_positions x reconcile_deadline_s``"* reads the
       cap too, the two being equal whenever ``max_open_positions >= L + 1``.
       **What survives:** the arithmetic, the livelock argument, and that this
       function spends exactly one call per returned assessment.

    **``L`` is DISCOVERED BY VISITING, not predicted**, and the reservation
    takes effect from the next iteration. It protects work already identified
    rather than work forecast, which is what lets it exist without lookahead.
    One asymmetric case follows and self-corrects: a first unresolved position
    discovered *last* sets ``reserved`` after every call is spent, so the
    resolver may get nothing that cycle -- but that position is not stamped, so
    next cycle it sorts ahead of everything this pass stamped and, unless a
    never-stamped position sorts ahead of it, is discovered on call one.

    **A position whose assessment carries unresolved legs is NOT stamped.** It
    keeps ``protection`` -- the verdict is real and untrusted either way -- and
    keeps the stamp it came in with. Never stamped, that is ``None``, which is
    maximally stale. Stamped before, it is the old stamp, which this pass did
    not refresh and which keeps ageing (``M5l-076``). Either way the position
    is still due next cycle and sorts ahead of every position this pass
    stamped, behind only a never-stamped one -- the case a position opening on
    a freed slot creates (``M5l-088``) -- so the reservation fires early enough
    to fund it. The stamp is the state; nothing here remembers anything
    between passes. See
    :meth:`~trading_bot.core.models.Position.record_partial_reconciliation`.

    :raises ContractViolationError: an order came back with an identifier that
        does not parse. See :func:`_compare_set` for why aborting is safe.
    """
    due = sorted(
        (
            position
            for position in portfolio.open_positions
            # RULING A (the project owner, M5k): a HELD position -- its exit
            # filled and cannot be booked, R2 -- is not reconciled. No
            # enumeration, no point query, no settlement; it spends none of
            # `max_calls` and its stamp stops, so it goes stale by design and
            # refuses entries as POSITION_STALE once it does.
            #
            # R-OG (M5o P163): A POSITION CARRYING A PENDING BOOKING IS NOT RECONCILED
            # EITHER. It is SOLD -- its legs were cancelled by the close that sold it -- so
            # the classifier would read it `DIVERGED` and re-stamp it every pass, and the
            # stamp would hide that a sale is still owed to the books. The driver's
            # `_service_pending_bookings` reads its ENTRY instead. Its stamp ages, so
            # `POSITION_STALE` refuses entries once it passes the bound, as for a held one.
            if not position.settlement_hold
            and position.pending_booking is None
            and _is_due(position, now=now, dedup_interval=dedup_interval)
        ),
        key=lambda position: (
            position.last_reconciled_at is not None,
            position.last_reconciled_at or now,
        ),
    )

    results: list[tuple[Position, ProtectionAssessment]] = []
    reserved = 0
    for index, position in enumerate(due):
        # ONE condition, not two branches. With `reserved` at zero this IS the
        # plain cap; with `reserved` at L it IS the reservation. The earlier
        # form was a disjunction because the reserved quantity was fixed at
        # one; making it a quantity collapses both halves into the same
        # arithmetic -- how many calls this pass may still spend.
        #
        # The guarantee falls out of it: the loop continues only while
        # `len(results) + reserved < max_calls`, so it ends with
        # `len(results) <= max_calls - reserved`, so the remainder the caller
        # derives is at least `reserved`. Total stays at or under `max_calls`.
        if len(results) + reserved >= max_calls:
            # P-3m: every due position the cap leaves unread is SAID, one line
            # each, so a deferral no longer looks like a pass over fewer
            # positions. Logged here, where the cap is, because the driver sees
            # only what was returned and a deferred position is not in it.
            for deferred in due[index:]:
                _log.info(
                    "Reconciliation of %s deferred: the call cap is spent",
                    deferred.symbol,
                    extra={
                        "event": _EVENT_DEFERRED,
                        "symbol": deferred.symbol,
                        "reason": _DEFERRED_REASON_CALL_CAP,
                        "calls_used": len(results),
                        "max_calls": max_calls,
                    },
                )
            break
        orders = await client.get_own_open_orders(
            position.symbol, timeout_s=timeout_s, attempts=attempts
        )
        assessment = classify_protection(
            symbol=position.symbol,
            entry_bar_time=position.entry_bar_time,
            generation=list_generation(position),
            # M5o P170 (H4, R-OI (2)): the legs were REQUESTED for the netted quantity when the
            # position carries one, so that is what a resting leg is compared with; a leg
            # resting for the whole quantity against it is oversized and `DIVERGED`.
            quantity=(
                position.quantity
                if position.protective_quantity is None
                else position.protective_quantity
            ),
            stop_loss=position.stop_loss,
            take_profit=position.take_profit,
            resting=_compare_set(orders, symbol=position.symbol),
        )
        if assessment.unresolved:
            position.record_partial_reconciliation(protection=assessment.state)
            # FIRST-WINS, not accumulate and not last-wins. Reserving for every
            # unresolved position would shrink the pass until it read almost
            # nothing, and completing them one at a time is what makes progress
            # monotone: each cycle finishes one position, stamps it, and frees
            # its share for the next.
            if reserved == 0:
                reserved = len(assessment.unresolved)
        else:
            position.record_reconciliation(protection=assessment.state, at=now)
        results.append((position, assessment))
    return tuple(results)


#: The states a point-query answer can produce -- NARROWER than
#: :class:`ProtectionState` on purpose.
#:
#: The narrowing is what makes the exhaustiveness guard in the precedence walk
#: possible at all: over the full enum mypy can prove nothing about which
#: members a fold must handle. Adding a member here without extending that walk
#: fails the type check, which is the whole point.
_ResolvedState = Literal[ProtectionState.UNKNOWN, ProtectionState.DIVERGED]


def _refine(
    leg: OrderListLeg, order: Order, *, symbol: str
) -> tuple[_ResolvedState, str, ExitFill | None]:
    """What one point-query answer means for the leg it was asked about.

    **One discriminator rather than a list of statuses**, so a status nobody has
    classified still lands somewhere defensible: ``OrderStatus.is_open`` is a
    blacklist of terminal states, and its unclassified members default to OPEN
    -- which here means UNKNOWN, which refuses. The reversible direction.

    THE OPEN MEASUREMENT: DOES A TRIGGERED STOP CARRY ``average_price``?
    ---------------------------------------------------------------------
    **THIS SECTION DESCRIBED A TREE THAT NO LONGER EXISTS, AND THE OPEN
    QUESTION BELOW SURVIVED IT UNCHANGED. ``M5i-023``.** It read *"this
    function ... discards the one field that would let the exit be booked"*
    and *"the exit price is already carried and already thrown away"*, on the
    grounds that ``average_price`` had ZERO readers in ``src/``, that the
    branch below read ``status`` and ``filled_quantity`` only, and that
    ``Portfolio.record_realised_pnl`` was reachable solely from
    ``close_position``, *"which has no caller"*. Every one of those was true at
    M5g's run 3 and none is true now: this function returns an
    :class:`~trading_bot.core.models.ExitFill` built by :func:`_exit_fill` --
    as does :func:`classify_protection`'s own filled-leg branch --
    ``close_position`` has three callers, and ``average_price`` is read by
    ``OrderExecutor._entry_fill_price``.

    **WHY THE PROSE OUTLIVED THE FACT, and it is a MECHANISM rather than an
    oversight -- ``M5i-025``.** It was written in the tense of a shape arriving
    before its writer, which this project does deliberately and declares in
    four docstrings. The writer lands in a later commit, and nothing schedules
    the sentence that then has to move. Two of those four were stale when
    surveyed.

    **WHAT RUN 3 MEASURED, kept because it is a venue fact and nothing else
    holds it.** A ``STOP_LOSS`` leg reported ``FILLED`` with ``0.02257000``
    executed on nine consecutive passes, the account realised ``-35.38691640``
    USDT, and nothing in ``src/`` recorded any of it. **That gap is closed.
    The measurement it motivated is not**, and the rest of this section is
    unchanged because it was never about the gap.

    **What booking actually reads, which narrows the question rather than
    retiring it.** ``to_order`` derives ``average_price`` as
    ``cummulativeQuoteQty / executedQty``, and the booking path deliberately
    takes the quote TOTAL rather than that quotient -- a division does not
    round-trip. So the exit price is no longer the missing piece; what is still
    unknown is whether the venue populates the total at all on a leg IT
    triggered, rather than one we placed and filled:

        **On a TRIGGERED stop-market leg, does the venue populate
        ``cummulativeQuoteQty``, so that ``average_price`` is non-``None``?**

    DOCUMENTED, NOT MEASURED. ``GET /api/v3/order`` is documented to return
    ``cummulativeQuoteQty``; whether it is non-zero for a leg the venue
    triggered -- rather than one we placed and filled -- has never been
    observed here, and run 3 could not answer it because nothing read the
    field.

    **Why it must be answered BEFORE any exit booking, not alongside it.**
    The obvious shortcut is to book at the requested trigger price, which
    needs no measurement. Run 3 refutes it: entry-to-stop implies
    ``0.02257 x (80756.69 - 79141.56) = 36.45`` and the account moved
    ``35.39``. Booking the trigger is wrong by roughly 3% here, and in a
    gapping market it errs by UNDER-reporting the loss -- the one direction a
    risk control may not take.

    **It arms on the next run that fills**, and cannot be taken before one:
    it needs a live stop the venue triggers. Recorded here rather than in
    ``docs/NEXT_MILESTONE.md`` because that file is rewritten at every
    rotation, which is how ``M5f-092`` was nearly lost.
    """
    if order.status is OrderStatus.FILLED or order.filled_quantity > 0:
        return (
            ProtectionState.UNKNOWN,
            f"{symbol} leg {leg.value} reports {order.status.value} with "
            f"{order.filled_quantity} executed; the fill PRICE is unmeasured, so this state is "
            "refused rather than interpreted",
            # The fact, carried. State and reason are unchanged.
            _exit_fill(order),
        )
    if order.status.is_open:
        return (
            ProtectionState.UNKNOWN,
            f"{symbol} leg {leg.value} is INSTRUMENT DISAGREEMENT: absent from the enumeration "
            f"and {order.status.value} on a point query. Two views of one leg disagree, and "
            "nothing measured says which to believe, so neither is acted on",
            None,
        )
    return (
        ProtectionState.DIVERGED,
        f"{symbol} leg {leg.value} was requested and does not rest: the point query reports "
        f"{order.status.value}",
        None,
    )


async def resolve_unresolved_legs(
    *,
    assessments: Sequence[tuple[Position, ProtectionAssessment]],
    client: ExchangeClient,
    max_queries: int,
    now: datetime,
    timeout_s: float | None,
    attempts: int | None,
) -> tuple[tuple[Position, ProtectionAssessment], ...]:
    """Resolve absent legs by point query, within a cap.

    **Beside the pass, not inside it.** Section 7 budgets the compare set at one
    call per symbol and the pass stays literally that; these queries are a
    separate, visible budget line the driver decides to spend. Folding them in
    would make one call per symbol quietly mean one plus however many legs
    happened to be missing.

    **``max_queries`` is a parameter and no number is chosen here.** It is a
    budget, and budgets in this project are the driver's to set. The same is
    true of ``timeout_s`` and ``attempts``, which are required and nullable for
    the reason given on :func:`reconcile_open_positions`. ``now`` is the same
    instant the pass used: one clock reading per cycle, so a two-phase
    reconciliation records the cycle it belongs to rather than the moment its
    second half happened to finish.

    **This function does NOT write to the positions**, deliberately. Every state
    it can return is untrusted exactly as the ``UNKNOWN`` the pass already wrote
    is untrusted, so the ledger's answer to "may this stop be priced" does not
    change -- only the REPORT sharpens. Writing would also re-stamp
    ``last_reconciled_at`` and reset a dedup clock the pass has just set.

    .. note::

       **SUPERSEDED in its second half, and annotated rather than rewritten,
       because its first half is still the reason this is safe.**

       What SURVIVES: every state returned here is untrusted, so writing one
       changes no risk answer. That is what makes the write below harmless
       rather than merely convenient.

       What FAILED: *"would also re-stamp ``last_reconciled_at`` and reset a
       dedup clock the pass has just set"*. The pass no longer sets a stamp on
       a position carrying unresolved legs -- it writes protection alone -- so
       for exactly the positions reaching the write below there is no clock to
       reset. **This is a justification that went stale when a fact
       established elsewhere moved**, which is why it is annotated at its own
       site instead of being quietly deleted.

       **So this function writes in ONE case: a position whose every
       outstanding leg it actually queried.** That is the second half of a
       two-phase reconciliation, and the stamp records the phase that
       completed it. A position with legs left over is still not stamped, and
       the legs are carried back in ``unresolved`` so the caller can tell "all
       queried" from "the budget ran out" -- a distinction that previously
       existed only in the reason prose, where nothing could act on it.

    **Only ``OrderNotFoundError`` is caught, and the principle generalises past
    this function.** It is an ANSWER: the venue saying the order does not exist.
    Everything else -- a transport failure, a rate limit, a contract violation --
    is a FAILURE TO GET AN ANSWER, and turning one of those into a verdict would
    be exactly what the classifier already refuses to do with absence. A verdict
    must rest on something the venue said. This is the precedent the executor's
    recovery behaviours inherit: catch answers, propagate failures.

    Per leg, so one leg's outcome cannot discard another's. The function may
    raise; the driver above it is what must not.

    **Where legs disagree, the WEAKER answer wins.** A position with one leg
    provably gone and another unresolved is not a position we understand, so it
    reports ``UNKNOWN`` rather than ``DIVERGED`` -- and ``DIVERGED`` is what
    section 7 answers with re-placement, which should not run on partial
    knowledge.
    """
    budget = max_queries
    refined: list[tuple[Position, ProtectionAssessment]] = []

    for position, assessment in assessments:
        if not assessment.unresolved:
            refined.append((position, assessment))
            continue

        states: list[_ResolvedState] = []
        reasons: list[str] = []
        carried: list[UnresolvedLeg] = []
        #: At most one leg can report filled -- OCO cancels the sibling -- so
        #: this holds the first and only. Kept as a plain binding rather than a
        #: list because a second would be a state nothing in this design can
        #: produce, and a list would invite a reader to handle one.
        fill: ExitFill | None = None
        for item in assessment.unresolved:
            if budget <= 0:
                states.append(ProtectionState.UNKNOWN)
                reasons.append(
                    f"{position.symbol} leg {item.leg.value} was NOT YET QUERIED -- the point-query "
                    "budget was exhausted before reaching it, so nothing is known about it beyond "
                    "its absence from the enumeration"
                )
                # Carried back rather than left to the prose. "Every leg was
                # queried" and "the budget ran out" are different facts with
                # different consequences -- only the first may stamp -- and a
                # caller cannot act on a distinction that exists only in a
                # sentence.
                carried.append(item)
                continue
            budget -= 1
            try:
                order = await client.get_order(
                    position.symbol,
                    client_order_id=item.client_order_id,
                    timeout_s=timeout_s,
                    attempts=attempts,
                )
            except OrderNotFoundError as exc:
                states.append(ProtectionState.DIVERGED)
                reasons.append(
                    f"{position.symbol} leg {item.leg.value} was requested and the venue has no "
                    f"such order ({exc}). Note this cannot distinguish never-placed from "
                    "placed-and-since-purged; order retention is unmeasured"
                )
                continue
            state, reason, leg_fill = _refine(item.leg, order, symbol=position.symbol)
            states.append(state)
            reasons.append(reason)
            if leg_fill is not None and fill is None:
                fill = leg_fill

        # THE WEAKER ANSWER WINS, and the walk is explicit so a third state
        # cannot slip through it. The previous form -- UNKNOWN if UNKNOWN is
        # present else DIVERGED -- hardcoded the two states `_refine` produces
        # and would have silently converted any third to DIVERGED. Safe in
        # direction, since DIVERGED is untrusted, and silent, which is the part
        # that matters: nothing would have reported the collapse.
        #
        # `assert_never` is a TYPE assertion, not defensive branching. Its
        # branch is provably unreachable under mypy, so widening
        # `_ResolvedState` fails the GATE rather than producing a wrong verdict
        # at runtime. That is the opposite of the harm the no-`UNCLASSIFIED`
        # rule names -- it forbids an unreachable enum member because one
        # "would invite defensive branching on a state the domain forbids", and
        # this makes such branching impossible to add without mypy objecting.
        verdict: _ResolvedState = ProtectionState.DIVERGED
        for candidate in states:
            if candidate is ProtectionState.UNKNOWN:
                verdict = ProtectionState.UNKNOWN
            elif candidate is ProtectionState.DIVERGED:
                continue
            else:
                assert_never(candidate)
        outcome = ProtectionAssessment(
            state=verdict, reason="; ".join(reasons), unresolved=tuple(carried), exit_fill=fill
        )
        # The completing half of a two-phase reconciliation, and it stamps
        # only when there is nothing left outstanding. A position with legs
        # carried forward is not stamped: it keeps None if it was never
        # stamped, or an old stamp that keeps ageing if it was (M5l-076). Either
        # way it is visited ahead of every position this pass stamped next
        # cycle, behind only a never-stamped one -- which is what funds the
        # query it did not get this time.
        if not carried:
            position.record_reconciliation(protection=verdict, at=now)
        refined.append((position, outcome))

    return tuple(refined)
