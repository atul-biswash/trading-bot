"""Drive the reconciliation pass from the candle subscription, within a budget.

**This is the caller ``reconciliation.py`` deliberately does not contain.** That
module's docstring places driving outside it in those words; this is where it
lives, because driving is execution's job and a budget is the driver's to set.

**It subscribes to CANDLES, not to signals.** Reconciliation runs over every
UNHELD open position on *any* pair's candle, so staleness is bounded by the
shortest configured timeframe rather than by the slowest position's -- and
``on_signal`` skips quiet bars, which is most of them. That places this on the
provider's ``_notify`` layer, the middle of the three isolation layers, and its
isolation is what contains a failure here rather than the engine's.

**A HELD position is the exception, by the project owner's ruling A.** One
whose exit filled and could not be booked (``Position.settlement_hold``) is left
out of the pass entirely -- no enumeration, no point query, no settlement, no
stamp -- so the bound above does not reach it: its stamp ages until
``risk.max_position_staleness_s`` refuses entries as ``POSITION_STALE``.

**It must never raise**, for the reason the signal handler must not: a
subscriber that raises is caught and logged by ``_notify`` with no structured
fields, once per bar, forever, and no counter anywhere quarantines it. So each
phase gets its own ``try`` and its own name in the log line.

**IT ALSO BOOKS THE EXITS IT OBSERVES**, and that is a third phase rather than
a detail of the second. Seven trades closed at the venue before this existed and
none was booked: ``Portfolio.close_position`` had ZERO callers in ``src/``, so
``record_realised_pnl`` -- whose only call site is inside it -- never ran, and
``realised_today`` returned ``Decimal(0)`` forever while the daily-loss limit
wore its name and measured nothing but committed risk. The driver is where
booking belongs because it is the object that already holds the ``Portfolio``,
already receives every assessment and already owns the durable write; the two
classifiers stay pure. See :meth:`ReconciliationDriver._book_exits`.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Final

from trading_bot.core.enums import EntrySettlementState, ProtectionState
from trading_bot.core.exceptions import (
    ExchangeError,
    FeeFillsIncompleteError,
    FeeUnresolvableError,
)

# A PRIVATE name, imported across modules deliberately. The alternative is a
# second definition of "which protection states may be trusted", and two
# sources of truth for that is the drift this project guards hardest against --
# the whitelist decides whether a position counts as uncomputable, which
# decides whether entries are refused portfolio-wide. Note the useful
# consequence: admitting `ACTIVE` to it later quiets this warning for healthy
# positions automatically, because the line and the refusal are then keyed off
# the same fact. Making it public is a `core/` decision and is not taken here.
from trading_bot.core.portfolio import _TRUSTED_PROTECTION, held_exit, settle_exit
from trading_bot.exchange.ids import (
    OrderListLeg,
    client_order_id,
    parse_list_client_order_id,
)
from trading_bot.execution.bookability import (
    SETTLEMENT_RETRY_LIMIT,
    BookabilityOutcome,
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
from trading_bot.execution.dispatch_budget import CallBounds
from trading_bot.execution.reconciliation import (
    reconcile_open_positions,
    resolve_unresolved_legs,
)
from trading_bot.execution.settlement import (
    DEFAULT_RETRY,
    SINGLE_ATTEMPT,
    SettlementStatus,
    base_asset_of,
    settle_entry,
)
from trading_bot.utils.helpers import timeframe_to_ms, utc_now
from trading_bot.utils.logger import get_logger

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import Mapping, Sequence
    from decimal import Decimal

    from trading_bot.config.models import AppConfig
    from trading_bot.core.interfaces import ExchangeClient
    from trading_bot.core.models import Candle, ExitSettlement, PendingBooking, Position
    from trading_bot.core.portfolio import Ledger, Portfolio
    from trading_bot.execution.bookability import TotalSource
    from trading_bot.execution.commission import CommissionRateBook
    from trading_bot.execution.reconciliation import ExitFill, ProtectionAssessment

    #: Writes the accrued ledger durably. **Raising means the write did NOT
    #: happen**, and the caller must treat the ledger as unpersisted.
    #:
    #: A callable rather than an imported module, so ``execution/`` never
    #: depends on ``persistence/``: `CLAUDE.md` has outer layers "depend inward
    #: only", and the composition root is the one layer permitted to know both.
    #: The argument is ``core.portfolio.Ledger``, an INWARD type this module
    #: may name; ``store.LedgerRecord`` never crosses this boundary.
    #:
    #: It is also what keeps the whole-file ``store.save`` safe -- the root owns
    #: the pending set this driver never sees, and carries it across every
    #: ledger write.
    LedgerWriter = Callable[[Ledger], None]

__all__ = ["ReconciliationBudget", "ReconciliationDriver"]

_log = get_logger(__name__)

#: The ``event`` values, one constant each so a rename cannot leave the
#: emitter and its test disagreeing silently. Mirrors ``engine/modes.py``.
_EVENT_PASS = "reconciliation_pass"
_EVENT_UNTRUSTED = "reconciliation_untrusted"
_EVENT_PHASE_FAILED = "reconciliation_phase_failed"
_EVENT_BOOKED = "exit_booked"
_EVENT_BOOK_REFUSED = "exit_book_refused"
#: M5o H5 (R-OH): an executed part of a terminal protective leg was booked (WARNING), or the ledger
#: refused it (CRITICAL). The same two names the executor emits at its own sites.
_EVENT_EXIT_PART_BOOKED = "exit_part_booked"
_EVENT_EXIT_PART_BOOK_FAILED = "exit_part_book_failed"
_EVENT_PENDING_PART_COMPLETED = "exit_pending_part_completed"
_EVENT_LEDGER_UNWRITABLE = "ledger_unwritable"
_EVENT_EXIT_UNBOOKABLE = "exit_unbookable"
#: A bookable exit whose settlement could not be read or used this pass. The
#: position is KEPT and the next pass retries -- up to ``SETTLEMENT_RETRY_LIMIT``
#: failed passes (P-3b), then it is HELD; WARNING, like a refusal.
_EVENT_SETTLEMENT_DEFERRED = "exit_settlement_deferred"
#: M5o H1. A position that opened with its entry fills unread was settled on a later
#: pass: INFO, with the failed attempts it took.
_EVENT_ENTRY_SETTLED_LATE = "entry_settled_late"
#: A reconciliation pass tried to read a pending entry's fills and could not. WARNING.
_EVENT_ENTRY_RETRY_FAILED = "entry_settlement_retry_failed"
#: The attempt ceiling was reached, so retrying stops. CRITICAL, once: the position is
#: protected and trades on, with no cost basis, until an operator or a restart.
_EVENT_ENTRY_ABANDONED = "entry_settlement_abandoned"
#: R-OG: the sale a position was owed could not be booked within
#: `ENTRY_SETTLEMENT_ATTEMPT_LIMIT` attempts since the sale, and the record is HELD.
_EVENT_BOOKING_ABANDONED = "close_booking_abandoned"
#: The executor's own booking event, `close_booked` -- a pending sale booked later is
#: still the bot's own close -- so the census tools read one event for both.
_EVENT_CLOSE_BOOKED = "close_booked"
#: R-OG: booking a pending sale raised. The booking is still owed; nothing was written.
_EVENT_PENDING_BOOK_FAILED = "close_pending_booking_failed"
_PHASE_ENTRY_SETTLEMENT = "entry_settlement"

#: **The attempt ceiling for a pending entry: the executor's own attempts plus one per
#: pass for ``SETTLEMENT_RETRY_LIMIT`` passes** (3 + 5 = 8), the exit settlement's
#: bound reused and not a new number. At the ceiling the driver stops retrying and says
#: so once at CRITICAL (M5o-051). The owner may overrule it (OR-4, section 11 reading 4).
ENTRY_SETTLEMENT_ATTEMPT_LIMIT: Final = DEFAULT_RETRY.max_attempts + SETTLEMENT_RETRY_LIMIT

#: What one entry-settlement attempt can cost in calls: the order read and the first
#: page of its fills. A second page (an order of more than 1000 fills) is not counted.
_ENTRY_SETTLEMENT_CALLS: Final = 2
#: What one attempt to read a recorded SALE's own fills costs: the one ``get_my_trades`` by its
#: order id (R-OG-1 (a)). The order itself is not re-read: the sell answered, so its id and
#: executed quantity are what the booking already holds.
_SALE_SETTLEMENT_CALLS: Final = 1
#: The ceiling on failed reads of EACH leg of a pending booking, counted apart, since the sale.
_LEG_LIMIT: Final = ENTRY_SETTLEMENT_ATTEMPT_LIMIT
_EVENT_SALE_SETTLED_LATE = "sale_settled_late"
_EVENT_SALE_RETRY_FAILED = "sale_settlement_retry_failed"
#: P-3b: the ONE CRITICAL a position's ``SETTLEMENT_RETRY_LIMIT``-th failed
#: settlement pass emits, beside ``Position.hold_settlement()``. Its OWN event,
#: not ``exit_settlement_held``: that one is the terminal-fee hold, fed by a
#: ``HeldExit`` this does not widen, and its text says a restart re-derives the
#: hold from the fills -- which would be false for an exit whose fills do not read.
_EVENT_SETTLEMENT_TIMEOUT_HELD = "settlement_timeout_held"
#: The clause an UNPRICED exit's failure lines carry (P-3a, the owner's P92-5):
#: the venue gave no quote total, so the fills this read could not deliver are
#: the only source of one. A priced exit's failure lines do not say it.
_UNPRICED_CLAUSE = (
    "the venue gave no quote total for this exit, so its fills are the only source of one"
)
#: What an operator is told when the bound is reached. **THE LAST SENTENCE IS THE
#: OWNER'S, VERBATIM** (P92-1): a restart is the hold's only retry.
_TIMEOUT_HELD_RESOLUTION = (
    "THE EXIT FILLED and ITS SETTLEMENT COULD NOT BE READ in {limit} passes. NOTHING WAS "
    "BOOKED. THE BASE IS ALREADY SOLD: DO NOT SELL IT BY HAND. The position is HELD in "
    "memory with untrusted protection and is no longer reconciled, so ENTRIES ARE REFUSED "
    "PORTFOLIO-WIDE until an operator acts -- as committed risk unknown at first, then as "
    "a stale position once it ages. "
    "A restart re-settles from the record: the boot books it if the fills now read, and "
    "otherwise refuses the boot (then use the release tool)."
)
#: P-3i: the calls one phase spent, said once when settlement made any, because
#: a settlement fetch runs outside ``max_calls`` and nothing else reports it.
_EVENT_PHASE_CALLS = "reconciliation_phase_calls"

#: What each refusal MEANS HERE, appended to the fact `classify_bookability`
#: states. `M5i-068`: the fact is shared and the consequence is not. The
#: partial-fill clause is TRUE at this site -- `_refuse_booking` leaves the
#: position present and untrusted -- and FALSE at `_sell_and_book`, where
#: `_go_naked` cancels protection, so a shared module must not carry it.
#:
#: A TOTAL MAPPING rather than a chain of ``if``s, the shape `_CLOSE_REFUSALS`
#: already uses: a member added to `BookabilityOutcome` raises `KeyError` at
#: this site rather than silently taking a default clause. `BOOKABLE` is absent
#: because it is not a refusal, and `POSITION_ABSENT` because every pair here
#: comes from `portfolio.open_positions`; either arriving is a `KeyError` that
#: names the bug rather than a sentence that hides it. **`NO_QUOTE_TOTAL` is
#: absent from 3b-2b**, because it is no longer refused here: it spends the one
#: settlement fetch and books from the order's own fills instead.
_BOOK_REFUSAL_CONSEQUENCE: Final[dict[BookabilityOutcome, str]] = {
    BookabilityOutcome.PARTIAL_FILL: (
        " -- so it is not booked and the position keeps its untrusted protection"
    ),
    BookabilityOutcome.NO_COST_BASIS: "",
}

_PHASE_COMMISSION = "commission_refresh"
_PHASE_PASS = "reconciliation_pass"
_PHASE_RESOLUTION = "leg_resolution"
_PHASE_BOOKING = "exit_booking"


def _owed_total_fields(booking: PendingBooking) -> dict[str, Decimal | str]:
    """The total a pending sale is owed, under ``owed_*`` keys, or nothing while it is unknown.

    ``owed_quote_total`` and its source are what a line that only DESCRIBES an owed sale
    says; ``quote_total`` with ``quote_total_source`` is reserved for the figure
    ``close_position`` was handed (the booking-line census holds it to the emitters). An
    UNMEASURED sale whose venue gave no total has none yet, and then both are OMITTED.
    """
    if booking.quote_total is None or booking.total_source is None:
        return {}
    return {
        "owed_quote_total": booking.quote_total,
        "owed_quote_total_source": booking.total_source,
    }


def _unresolved_legs(results: Sequence[tuple[Position, ProtectionAssessment]]) -> int:
    """How many protective legs the assessments still carry as unresolved."""
    return sum(len(assessment.unresolved) for _position, assessment in results)


#: A clock, injected. Shaped exactly like ``risk.manager.Clock`` and
#: deliberately NOT imported from there: ``execution/`` taking a dependency on
#: ``risk/`` for a type alias buys nothing, since nothing else here needs that
#: module and the alias carries no behaviour. A shared clock type belongs in
#: ``core/``, which both layers already import; moving it there is a domain-layer
#: decision rather than this module's, so the duplication is recorded instead of
#: made someone else's problem.
_Clock = Callable[[], datetime]


@dataclass(frozen=True, slots=True)
class ReconciliationBudget:
    """What one reconciliation phase may spend, derived from config.

    **A frozen dataclass rather than a pydantic model.** Every field is derived
    from config that ``AppConfig`` has already validated, so a validator here
    would re-check what the config layer guarantees, and no field is money.
    That is ``LiveSystem``'s reasoning in the module that constructs this one.
    It also avoids adding a **fourth** private ``_Frozen`` base to a tree whose
    existing three are a recorded open item -- growing that count in passing is
    exactly the drift the item exists to notice.

    **The total is a CALL COUNT, and the count is the guarantee.** The coherence
    validator reserves ``max_open_positions x reconcile_deadline_s`` for
    reconciliation and every call is bounded by ``reconcile_deadline_s``, so the
    reservation admits exactly ``max_open_positions`` calls. The pass and the
    point queries share that, met with equality and never exceeded.

    (ANNOTATED AT M5l P89, C41, P-3o: the count is ``RiskConfig.
    reconcile_call_cap``, ``max(max_open_positions, L + 1)``, and the coherence
    validator reserves ``reconcile_deadline_s`` for exactly that many calls.
    Where this paragraph says ``max_open_positions``, read the cap; they are the
    same number whenever ``max_open_positions >= L + 1``. What survives: the
    count is the guarantee, and the pass and the point queries share it.)
    """

    #: How stale a position's stamp must be before it is re-read. The shortest
    #: enabled timeframe: the driver fires on any pair's candle, so a shorter
    #: interval would re-read on a bar that taught it nothing.
    dedup_interval: timedelta
    #: Total calls the whole phase may make, pass plus point queries.
    #:
    #: **ANNOTATED BY THE FEE COMMIT: THE PHASE NOW ALSO SETTLES, OUTSIDE THIS
    #: COUNT.** Booking fetches one ``get_my_trades`` per bookable exit,
    #: bounded by ``timeout_s`` at ``attempts``, and nothing here counts it;
    #: the coherence validator's third term reserves its time instead. So "the
    #: whole phase" above is the pass, the point queries AND settlement, and
    #: this field bounds only the first two.
    #:
    #: (ANNOTATED AT M5l P89, C43, P-3i: settlement is still outside this count,
    #: but it is no longer unreported. A phase that made a settlement fetch logs
    #: ``reconciliation_phase_calls`` with ``pass_calls``, ``point_queries``,
    #: ``settlements`` and this field, so the overrun is the sum against it.
    #: What survives: nothing bounds the count of settlements but the coherence
    #: check's time term, and request weight is not tracked.)
    max_calls: int
    #: Bound on ONE call, in seconds.
    timeout_s: float
    #: Attempts per call.
    attempts: int

    @classmethod
    def from_config(
        cls, config: AppConfig, *, timeframes: Mapping[str, str]
    ) -> ReconciliationBudget:
        """Derive the budget from validated config and the boot's timeframe map.

        ``timeframes`` is what ``_pair_timeframes`` already built, so the
        shortest bar is derived once. Re-deriving it from ``trading.pairs``
        would duplicate that function's duplicate-symbol and empty-set refusals
        beside it, and two refusals for one condition drift apart.

        **``attempts = 1`` is FORCED, and what makes it safe is different from
        what makes it forced.** Forced: ``attempts x timeout_s <= T_recon``
        admits exactly one attempt at the full deadline, and splitting
        ``T_recon`` into a per-attempt share would be a tail claim the samples
        cannot support: P59's 300 readings came from one session on one host
        (``M5l-039``, maximum 0.467 s), which says nothing about a second
        attempt's share on another day.
        Safe: **the retry is not removed, it moves to the CADENCE.** A transient
        connection failure leaves the position's stamp where it was, so it stays
        due and is re-read on the next bar. The retry still exists; it is one
        bar long instead of 3.5 s of backoff.

        (CORRECTED AT M5l P89, C41, ``M5l-090``: this sentence read *"leaves the
        position unstamped, so it sorts first"*, which is true only of a
        position that has never been stamped. A failed read leaves the stamp it
        came in with, and that stamp keeps ageing, so the position remains due
        and sorts ahead of every position the pass did stamp -- but behind a
        never-stamped one, which a position opening on a freed slot is
        (``M5l-088``).)

        **THAT COVERS THE PASS AND NOT THE RESOLVER.** An unstamped position is
        re-read next bar, so a failed enumeration costs one cycle. A failed
        POINT QUERY leaves that leg unqueried, and under the all-or-nothing
        behaviour recorded as ``M5e-053`` a position whose single leftover call
        fails may never complete rather than waiting a bar -- because the next
        cycle re-derives the same leg order and spends the same one call on the
        same first leg. "One bar long" is a statement about the pass only. The
        L-leg reservation closes it by making resolution complete a position in
        one cycle.

        Two alternatives are rejected rather than unconsidered. ``attempts = 2``
        at ``timeout_s = 1.25`` clears the observed slow mode but is the tail
        claim above. Budgeting point queries *additionally* to
        ``max_open_positions x reconcile_deadline_s`` would break the only
        guarantee the coherence validator computes, and break it silently.
        (Read ``reconcile_call_cap`` for ``max_open_positions`` there, from
        M5l P89, C41, P-3o.)

        :raises ValueError: ``timeframes`` is empty. That is a programming
            error rather than a config one -- ``_pair_timeframes`` refuses an
            empty enabled-pair set at boot, with a message naming
            ``config.yaml``, before this is reached.
        """
        if not timeframes:
            raise ValueError(
                "ReconciliationBudget.from_config needs at least one timeframe; an empty "
                "enabled-pair set is refused at boot by _pair_timeframes, so reaching here "
                "with none means the root was bypassed."
            )
        shortest_ms = min(timeframe_to_ms(timeframe) for timeframe in timeframes.values())
        return cls(
            dedup_interval=timedelta(milliseconds=shortest_ms),
            max_calls=config.risk.reconcile_call_cap,
            timeout_s=config.risk.reconcile_deadline_s,
            attempts=1,
        )


class ReconciliationDriver:
    """Runs the pass and the resolver on every candle, and never raises.

    The candle is a **trigger, not a subject**: its symbol is ignored, because
    reconciliation visits every UNHELD open position on any pair's bar. It is
    carried into the failure log so an operator can tell which bar a failure
    fell on.

    A HELD position (``Position.settlement_hold``) is visited on no bar at all,
    by the project owner's ruling A: ``reconcile_open_positions`` leaves it out
    of the due set.
    """

    def __init__(
        self,
        *,
        portfolio: Portfolio,
        client: ExchangeClient,
        budget: ReconciliationBudget,
        clock: _Clock = utc_now,
        persist_ledger: LedgerWriter | None = None,
        persist_positions: Callable[[], None] | None = None,
        commission_rates: CommissionRateBook | None = None,
    ) -> None:
        self._portfolio = portfolio
        self._client = client
        self._budget = budget
        self._clock = clock
        #: **M5o P170 (H4, R-OI (1)): THE HOURLY COMMISSION-RATE REFRESH RIDES THIS HANDLER.** The
        #: driver is candle subscriber ZERO, so a refresh here precedes the executor's decision on
        #: the same bar; it is not a fourth subscriber because the engine's hook is pinned at
        #: index 2 (``M5o-317``). ``None`` means do not refresh, which keeps every existing
        #: construction unchanged. The book never raises, and the call is wrapped anyway.
        self._commission_rates = commission_rates
        #: Writes the accrued ledger durably. ``None`` means DO NOT PERSIST,
        #: and that default is what keeps every existing construction and test
        #: byte-for-byte unchanged. The composition root supplies the real
        #: writer.
        #:
        #: **`_book_exits` CALLS IT**, once per pass that booked anything. It
        #: was a mechanism with no caller for exactly one commit -- the same
        #: shape `OrderExecutor.persist_pending` had at C8 -- and this is the
        #: caller arriving.
        self._persist_ledger = persist_ledger
        #: **M5o P166 (H5, R-OH (1)): WRITES THE STATE WHEN A PART IS BOOKED.** A part books no
        #: realised figure, so the ledger may not exist yet and ``persist_ledger`` (which takes
        #: one) cannot carry it; the position's own change (its quantity, its proceeds, its
        #: booked order id) is what must reach disk, and the composition root supplies a writer
        #: of the whole state. ``None`` means DO NOT PERSIST, as for the ledger's.
        self._persist_positions = persist_positions

    async def __call__(self, candle: Candle) -> None:
        """One reconciliation phase. A ``CandleHandler``; never raises.

        **One clock reading, passed to both phases.** A two-phase
        reconciliation records the cycle it belongs to rather than the moment
        its second half happened to finish, and the pass's dedup arithmetic and
        the resolver's stamp then agree by construction instead of by luck.

        **A failed pass SKIPS the resolver; it does not call it with an empty
        tuple.** The two are distinguished by CONTROL FLOW, not by a value: the
        exception path returns. An empty tuple handed to the resolver is
        indistinguishable from a successful pass with nothing to resolve, which
        is the fake-default rule one level up -- an empty enumeration is a real
        classification, so the honest signal for "no answer" is never a value
        that also means something else.

        A failed *resolver* is different: the pass has already written what it
        learned, so its verdicts are reported unsharpened rather than
        discarded.
        """
        if self._commission_rates is not None:
            try:
                await self._commission_rates.refresh_if_due()
            except Exception as exc:  # the book never raises; this driver must not either
                self._log_phase_failure(_PHASE_COMMISSION, candle, exc)

        now = self._clock()

        try:
            assessments = await reconcile_open_positions(
                portfolio=self._portfolio,
                client=self._client,
                now=now,
                dedup_interval=self._budget.dedup_interval,
                max_calls=self._budget.max_calls,
                timeout_s=self._budget.timeout_s,
                attempts=self._budget.attempts,
            )
        except Exception as exc:  # the driver must never raise; see the docstring
            self._log_phase_failure(_PHASE_PASS, candle, exc)
            return

        if not assessments:
            # Nothing was due. Silent on purpose: this fires every bar on every
            # pair, and a line per quiet bar is how an operator learns to skim
            # the ones that mean something.
            #
            # R-OG: A POSITION CARRYING A PENDING BOOKING IS NEVER DUE (it is sold, and
            # its cancelled legs have nothing to compare), so a pass can come back empty
            # with a sale still owed to the books. Its settlement is serviced here, with
            # the whole call cap unspent.
            await self._service_pending_bookings_safely(
                candle, now=now, spare=self._budget.max_calls
            )
            return

        # Sound only because the pass makes exactly one call per returned
        # assessment, which its own tests pin.
        remainder = self._budget.max_calls - len(assessments)
        point_queries: int | None
        try:
            reported: Sequence[
                tuple[Position, ProtectionAssessment]
            ] = await resolve_unresolved_legs(
                assessments=assessments,
                client=self._client,
                max_queries=remainder,
                now=now,
                timeout_s=self._budget.timeout_s,
                attempts=self._budget.attempts,
            )
            # Every leg the resolver queried leaves `unresolved`, and every leg
            # it did not reach is carried back, so the difference IS the number
            # of point queries made. Derived rather than counted, because the
            # resolver returns assessments and not a tally, and a figure read
            # off the budget (`remainder`) is headroom, not work (`M5g-085`).
            point_queries = _unresolved_legs(assessments) - _unresolved_legs(reported)
        except Exception as exc:  # the driver must never raise; see the docstring
            self._log_phase_failure(_PHASE_RESOLUTION, candle, exc)
            reported = assessments
            # Unknown: the resolver may have made some queries before it raised.
            point_queries = None

        self._report(reported, queries=remainder)

        # M5o H1: A PENDING ENTRY SETTLEMENT IS RETRIED HERE, BEFORE BOOKING, so that a
        # cost basis cured on this pass can book an exit that filled on the same pass
        # (U13's chain, closed from the other end). It spends only what the pass left
        # of its `max_calls`: the enumeration and the point queries came first, and an
        # unknown point-query count (a failed resolver) leaves nothing to spend. So the
        # coherence validator's `calls x T_recon` term is unchanged by construction.
        spare = remainder - point_queries if point_queries is not None else 0
        spent = 0
        try:
            spent = await self._retry_entry_settlements(reported, now=now, spare=spare)
        except Exception as exc:  # the driver must never raise; see the docstring
            self._log_phase_failure(_PHASE_ENTRY_SETTLEMENT, candle, exc)
            # How much it spent before it raised is unknown, so it leaves nothing.
            spent = spare
        # R-OG: A SALE OWED TO THE BOOKS IS SERVICED FROM WHAT THE ENTRY RETRIES LEFT, so a
        # pending booking can never spend more of the pass than the cap allows.
        await self._service_pending_bookings_safely(candle, now=now, spare=spare - spent)

        # BOOKING RUNS AFTER RESOLUTION, and the ordering is forced by where an
        # `ExitFill` can come from. There are two fill sites: one inside
        # `classify_protection`, for a protective leg the enumeration still
        # shows, and one inside the resolver's `_refine`, for a leg ABSENT from
        # the enumeration that a point query finds `FILLED`. A stop that
        # triggered and left the book is the second -- run 3's own shape -- so
        # booking ahead of the resolver would miss the commonest real exit.
        # `reported` is the resolver's output on the success path and the
        # pass's on the resolver-failure path, so one call covers both.
        #
        # AFTER `_report`, not before, because `_report` describes what
        # RECONCILIATION observed and booking is the response to it. A pass that
        # saw a filled stop genuinely did see untrusted protection; the warning
        # is true, and the booking line that follows says what was done about it.
        try:
            settlements = await self._book_exits(reported, now=now)
        except Exception as exc:  # the driver must never raise; see the docstring
            self._log_phase_failure(_PHASE_BOOKING, candle, exc)
        else:
            if settlements:
                self._log_phase_calls(
                    pass_calls=len(assessments),
                    point_queries=point_queries,
                    settlements=settlements,
                )

    async def _retry_entry_settlements(
        self,
        results: Sequence[tuple[Position, ProtectionAssessment]],
        *,
        now: datetime,
        spare: int,
    ) -> int:
        """Retry the entry settlement of every pending position this pass visited, within ``spare`` calls.

        **IT RETURNS THE CALLS IT SPENT**, which the caller subtracts from the pass's
        spare before servicing the sales owed to the books (R-OG).

        **ONE ATTEMPT PER POSITION PER PASS, NO WAIT**: the retry is the next pass, as the
        reconciler's own reads are (`ReconciliationBudget`'s ``attempts = 1``). Positions
        are taken in the order the pass already sorted them, oldest stamp first, and
        each costs :data:`_ENTRY_SETTLEMENT_CALLS` of ``spare``; when the spare is
        used up the rest wait for the next pass without counting an attempt.

        **A HELD POSITION IS NOT VISITED** (ruling A) and one at
        :data:`ENTRY_SETTLEMENT_ATTEMPT_LIMIT` is not retried. Persisted once at the
        end if anything changed, through the ledger writer when a ledger exists.
        """
        spent = 0
        changed = False
        try:
            for position, _assessment in results:
                if spare - spent < _ENTRY_SETTLEMENT_CALLS:
                    break
                if (
                    position.entry_settlement is not EntrySettlementState.PENDING_SETTLEMENT
                    or position.settlement_hold
                    or position.entry_settlement_attempts >= ENTRY_SETTLEMENT_ATTEMPT_LIMIT
                    or self._portfolio.positions.get(position.symbol) is not position
                ):
                    continue
                spent += _ENTRY_SETTLEMENT_CALLS
                await self._retry_one_entry(position, now=now)
                changed = True
        finally:
            if changed:
                self._persist_state()
        return spent

    async def _service_pending_bookings_safely(
        self, candle: Candle, *, now: datetime, spare: int
    ) -> None:
        """:meth:`_service_pending_bookings`, with the driver's never-raises contract."""
        try:
            await self._service_pending_bookings(candle, now=now, spare=spare)
        except Exception as exc:  # the driver must never raise; see the docstring
            self._log_phase_failure(_PHASE_ENTRY_SETTLEMENT, candle, exc)

    async def _service_pending_bookings(self, candle: Candle, *, now: datetime, spare: int) -> None:
        """Read each leg a PENDING BOOKING is owed and book the sale when both are read. R-OG.

        **A PENDING BOOKING IS A SALE THAT FILLED AND IS NOT YET IN THE BOOKS**
        (``Position.pending_booking``). The position stays in the portfolio, sold, with
        cancelled legs, and ``reconcile_open_positions`` leaves it out of its due set. It
        is owed up to TWO measurements (R-OG-1 (a)): the SALE's own fills, read by the
        sale's own order id (:meth:`_settle_sale_leg`, :data:`_SALE_SETTLEMENT_CALLS` of
        ``spare``), and the ENTRY's fills by H1's mechanism (:meth:`_retry_one_entry`,
        :data:`_ENTRY_SETTLEMENT_CALLS`). Each is ONE attempt per bar OF THE POSITION'S
        OWN SYMBOL (``candle.symbol``), the cadence without any cross-pass state in the
        driver (M5e). **The sale is booked only when both are measured**
        (:meth:`_book_pending`), in the step that measures the last of them, and once.

        **THE CEILING IS** :data:`ENTRY_SETTLEMENT_ATTEMPT_LIMIT` **FAILED ATTEMPTS ON EACH
        LEG, COUNTED APART** (``sale_settlement_attempts`` and ``entry_settlement_attempts``;
        the executor restarts both when it records the sale). At a leg's ceiling one
        ``CRITICAL`` naming the leg is raised and that leg is simply no longer read:
        **the record is HELD for an operator, never deleted** -- it keeps counting against
        ``max_open_positions``, keeps refusing entries, and is persisted. A restart gives
        it a fresh set of attempts.
        """
        spent = 0
        changed = False
        try:
            for position in tuple(self._portfolio.open_positions):
                booking = position.pending_booking
                if booking is None or position.symbol != candle.symbol or position.settlement_hold:
                    continue
                # R-OG-1 (a): THE SALE LEG FIRST, BY ITS OWN ORDER ID. One call.
                if not booking.measured and position.sale_settlement_attempts < _LEG_LIMIT:
                    if spare - spent < _SALE_SETTLEMENT_CALLS:
                        break
                    spent += _SALE_SETTLEMENT_CALLS
                    await self._settle_sale_leg(position)
                    changed = True
                # THEN THE ENTRY LEG, by H1's mechanism. Two calls.
                if (
                    position.entry_settlement is EntrySettlementState.PENDING_SETTLEMENT
                    and position.entry_settlement_attempts < _LEG_LIMIT
                ):
                    if spare - spent < _ENTRY_SETTLEMENT_CALLS:
                        break
                    spent += _ENTRY_SETTLEMENT_CALLS
                    await self._retry_one_entry(position, now=now)
                    changed = True
                else:
                    # The entry is measured (or its ceiling is spent, and `_book_pending`
                    # then declines): a sale leg just measured is the last thing the
                    # booking waited for, or the sale was measured on an earlier bar.
                    self._book_pending(position, now=now)
                    changed = changed or self._portfolio.positions.get(position.symbol) is None
        finally:
            if changed:
                self._persist_state()

    async def _settle_sale_leg(self, position: Position) -> None:
        """One attempt to read the SALE's own fills by its own order id. R-OG-1 (a). Never raises those.

        ``get_my_trades(order_id=...)`` is one call (documented weight 5), bounded as the
        pass's own reads are: ``reconcile_deadline_s`` at one attempt, the retry being the
        symbol's next bar. A settled sale is written by ``Portfolio.complete_sale_settlement``,
        the one writer of the leg, and a venue total that the fills do not sum to gets the
        driver's usual ``exit_quote_totals_disagree`` WARNING (the venue's is the one booked).
        A failure waiting can cure (the exchange family, an incomplete fill list) counts one
        on ``Position.sale_settlement_attempts``, and the ceiling raises ONE ``CRITICAL``
        naming the sale leg. A fee in another asset, or a fill that is not a sell, is terminal
        (R2): the position is HELD at once, as every other settlement the ledger refuses.
        """
        booking = position.pending_booking
        if booking is None:
            return
        symbol = position.symbol
        try:
            trades = await self._client.get_my_trades(
                symbol,
                order_id=booking.order_id,
                timeout_s=self._budget.timeout_s,
                attempts=self._budget.attempts,
            )
        except ExchangeError as exc:
            self._count_sale_failure(position, f"{type(exc).__name__}: {exc}")
            return
        try:
            settled = settle_exit(
                trades,
                order_id=booking.order_id,
                quote_asset=self._portfolio.quote_asset,
                executed_quantity=booking.quantity,
            )
        except FeeFillsIncompleteError as exc:
            self._count_sale_failure(position, str(exc))
            return
        except FeeUnresolvableError as exc:
            held = held_exit(trades, order_id=booking.order_id, error=exc)
            position.hold_settlement()
            _log.critical(
                HOLD_MESSAGE,
                symbol,
                extra={
                    "event": EVENT_SETTLEMENT_HELD,
                    "symbol": symbol,
                    "site": "pending_booking",
                    **hold_fields(
                        held,
                        quote_asset=self._portfolio.quote_asset,
                        quantity=booking.quantity,
                        quote_total=booking.quote_total,
                    ),
                },
            )
            return
        if booking.quote_total is not None and booking.quote_total != settled.quote_quantity:
            _log.warning(
                DISAGREE_MESSAGE,
                symbol,
                extra={
                    "event": EVENT_QUOTE_TOTALS_DISAGREE,
                    "symbol": symbol,
                    **disagreement_fields(
                        order_id=booking.order_id,
                        venue_total=booking.quote_total,
                        fills_total=settled.quote_quantity,
                        quote_asset=self._portfolio.quote_asset,
                        site="pending_booking",
                    ),
                },
            )
        try:
            self._portfolio.complete_sale_settlement(symbol, settled)
        except ValueError as exc:
            # An anomaly (another quantity, another order): counted and reported, never raised.
            self._count_sale_failure(position, f"{type(exc).__name__}: {exc}")
            return
        _log.info(
            "Sale settlement completed on a later pass",
            extra={
                "event": _EVENT_SALE_SETTLED_LATE,
                "symbol": symbol,
                "order_id": booking.order_id,
                "failed_attempts": position.sale_settlement_attempts,
                "fill_count": settled.fill_count,
            },
        )

    def _count_sale_failure(self, position: Position, failure: str) -> None:
        """Count one failed read of the sale leg; at the ceiling, say so once at CRITICAL."""
        booking = position.pending_booking
        before = position.sale_settlement_attempts
        position.sale_settlement_attempts = before + 1
        _log.warning(
            "Sale settlement is still pending",
            extra={
                "event": _EVENT_SALE_RETRY_FAILED,
                "symbol": position.symbol,
                "failed_attempts": position.sale_settlement_attempts,
                "limit": _LEG_LIMIT,
                "failure": failure,
            },
        )
        if before < _LEG_LIMIT <= position.sale_settlement_attempts and booking is not None:
            _log.critical(
                "%s's sale %s could not be measured in %d attempts since it was recorded, and "
                "the record is HELD for an operator",
                position.symbol,
                booking.order_id,
                position.sale_settlement_attempts,
                extra={
                    "event": _EVENT_BOOKING_ABANDONED,
                    "symbol": position.symbol,
                    "leg": "sale",
                    "failed_attempts": position.sale_settlement_attempts,
                    "limit": _LEG_LIMIT,
                    "failure": failure,
                    **_owed_total_fields(booking),
                    **pending_booking_fields(booking),
                    "resolution": (
                        "THE BASE IS ALREADY SOLD: DO NOT SELL IT BY HAND. The sale is recorded "
                        "on the position in data/state.json by its order id; its fills could not "
                        "be read. OPERATOR: read this order's trades at the venue and enter the "
                        "trade by hand, then release the record with scripts/release_position.py; "
                        "a restart retries the read with a fresh set of attempts."
                    ),
                },
            )

    async def _retry_one_entry(self, position: Position, *, now: datetime) -> None:
        """One attempt to read one pending entry's fills; settle it, or count the failure."""
        quote_asset = self._portfolio.quote_asset
        parts = (
            None
            if position.order_list_id is None
            else parse_list_client_order_id(position.order_list_id)
        )
        failure: str
        try:
            outcome = await settle_entry(
                self._client,
                position.symbol,
                client_order_id=client_order_id(
                    position.symbol,
                    position.entry_bar_time,
                    OrderListLeg.WORKING,
                    generation=0 if parts is None else parts.generation,
                ),
                base_asset=base_asset_of(position.symbol, quote_asset),
                quote_asset=quote_asset,
                bounds=lambda: CallBounds(
                    timeout_s=self._budget.timeout_s, attempts=self._budget.attempts
                ),
                policy=SINGLE_ATTEMPT,
            )
            if outcome.status is SettlementStatus.SETTLED and outcome.settlement is not None:
                settlement = outcome.settlement
                self._portfolio.complete_entry_settlement(position.symbol, settlement)
                _log.info(
                    "Entry settlement completed on a later pass",
                    extra={
                        "event": _EVENT_ENTRY_SETTLED_LATE,
                        "symbol": position.symbol,
                        "order_id": settlement.order_id,
                        "quantity": settlement.quantity,
                        "quote_total": settlement.quote_quantity,
                        "price": settlement.price,
                        "fill_count": settlement.fill_count,
                        "failed_attempts": position.entry_settlement_attempts,
                        "fees": ",".join(f"{fee.asset}={fee.amount}" for fee in settlement.fees),
                    },
                )
                # M5o P168 (R-OH-2 (1)): the parts sold while the cost was unknown are booked
                # FIRST, in this same step, so a sale owed to the books completes against a
                # cost that already carries their shares. `_complete_parts` never raises.
                self._complete_parts(position, now=now)
                if position.pending_booking is not None:
                    # R-OG: the entry's fills now read, so the sale it was owed is booked in
                    # this same step. `_book_pending` never raises.
                    self._book_pending(position, now=now)
                return
            failure = (
                outcome.failure
                if outcome.failure is not None
                else "the venue reports the entry order executed nothing"
            )
            counted = max(outcome.attempts, 1)
        except ValueError as exc:
            # The base asset of an odd symbol, or a settlement the ledger refused (a
            # quantity that is not the position's): an anomaly counted as a failed
            # attempt and reported, never raised out of the pass.
            failure = f"{type(exc).__name__}: {exc}"
            counted = 1

        before = position.entry_settlement_attempts
        position.entry_settlement_attempts = before + counted
        _log.warning(
            "Entry settlement is still pending",
            extra={
                "event": _EVENT_ENTRY_RETRY_FAILED,
                "symbol": position.symbol,
                "failed_attempts": position.entry_settlement_attempts,
                "limit": ENTRY_SETTLEMENT_ATTEMPT_LIMIT,
                "failure": failure,
            },
        )
        if before < ENTRY_SETTLEMENT_ATTEMPT_LIMIT <= position.entry_settlement_attempts:
            if position.pending_booking is not None:
                # R-OG: the position is SOLD and the sale is owed to the books. The record is
                # HELD for an operator -- kept, persisted, counted, refusing entries -- and
                # never deleted. Its own event, because the position is not protected and
                # trading: it is a sale waiting for a number.
                booking = position.pending_booking
                _log.critical(
                    "%s's sale is NOT BOOKED: the entry's fills could not be read in %d "
                    "attempts since the sale, and the record is HELD for an operator",
                    position.symbol,
                    position.entry_settlement_attempts,
                    extra={
                        "event": _EVENT_BOOKING_ABANDONED,
                        "symbol": position.symbol,
                        "leg": "entry",
                        "failed_attempts": position.entry_settlement_attempts,
                        "limit": ENTRY_SETTLEMENT_ATTEMPT_LIMIT,
                        "failure": failure,
                        # R-OH-2 (1): parts sold while the cost was unknown wait on the same read.
                        "pending_parts": len(position.pending_parts),
                        **_owed_total_fields(booking),
                        **pending_booking_fields(booking),
                        "resolution": (
                            "THE BASE IS ALREADY SOLD: DO NOT SELL IT BY HAND. The sale is "
                            "recorded on the position in data/state.json with the venue's own "
                            "figures above, and the position keeps refusing entries. OPERATOR: "
                            "read the entry order's fills at the venue and enter the trade by "
                            "hand, then release the record with scripts/release_position.py; a "
                            "restart retries the entry read with a fresh set of attempts."
                        ),
                    },
                )
                return
            if position.pending_parts:
                # M5o P168 (R-OH-2 (1)): "after the bound, one CRITICAL and the record is held,
                # never dropped". The position sold part of itself while its cost was unknown;
                # its figures wait for this read, its remainder is the executor's to sell, and
                # it is NOT protected, so the generic line below ("stays protected") would be
                # false. HELD: kept, persisted, counted, refusing entries, and the remainder is
                # no longer sold by the bot. A restart retries the read with a fresh set.
                position.hold_settlement()
                _log.critical(
                    "%s's %d pending part(s) are NOT BOOKED: the entry's fills could not be "
                    "read in %d attempts, and the record is HELD for an operator",
                    position.symbol,
                    len(position.pending_parts),
                    position.entry_settlement_attempts,
                    extra={
                        "event": _EVENT_BOOKING_ABANDONED,
                        "symbol": position.symbol,
                        "leg": "entry",
                        "failed_attempts": position.entry_settlement_attempts,
                        "limit": ENTRY_SETTLEMENT_ATTEMPT_LIMIT,
                        "failure": failure,
                        "pending_parts": len(position.pending_parts),
                        "pending_quantity": sum(
                            (part.quantity for part in position.pending_parts), Decimal(0)
                        ),
                        "pending_net_quote": sum(
                            (part.net_quote for part in position.pending_parts), Decimal(0)
                        ),
                        "remaining_quantity": position.quantity,
                        "resolution": (
                            "THE PARTS ARE SOLD AND THEIR CASH IS IN THE BALANCE. The record is "
                            "kept on disk with the parts pending and keeps refusing entries; the "
                            "remainder is NOT sold by the bot while it is held. OPERATOR: read "
                            "the entry order's fills at the venue, sell the remainder by hand "
                            "and enter the trade, then release the record with "
                            "scripts/release_position.py; a restart retries the entry read with "
                            "a fresh set of attempts."
                        ),
                    },
                )
                return
            _log.critical(
                "%s's entry settlement is abandoned after %d failed attempts; the position "
                "stays protected and trades with NO COST BASIS, and a close will RECORD the "
                "sale as a pending booking (R-OG) and retry the entry read",
                position.symbol,
                position.entry_settlement_attempts,
                extra={
                    "event": _EVENT_ENTRY_ABANDONED,
                    "symbol": position.symbol,
                    "failed_attempts": position.entry_settlement_attempts,
                    "limit": ENTRY_SETTLEMENT_ATTEMPT_LIMIT,
                    "failure": failure,
                    "resolution": (
                        "OPERATOR: read the entry order's fills at the venue; a restart "
                        "re-reads the entry order at boot and may restore a cost basis."
                    ),
                },
            )

    def _complete_parts(self, position: Position, *, now: datetime) -> None:
        """Book the realised figure of every part the position sold while its cost was unknown. **Never raises.**

        R-OH-2 (1). Called by the step that gives the position its cost, one line each at
        ``WARNING`` so an operator sees the loss land on the day it became knowable. A failure
        is ``CRITICAL`` and leaves the parts pending, retried by whatever settles next.
        """
        if not position.pending_parts:
            return
        try:
            done = self._portfolio.complete_pending_parts(position.symbol, now=now)
        except Exception as exc:
            _log.critical(
                "Completing the pending part(s) of %s failed; they are still owed to the books",
                position.symbol,
                extra={
                    "event": _EVENT_EXIT_PART_BOOK_FAILED,
                    "symbol": position.symbol,
                    "site": "entry_settlement",
                    "pending_parts": len(position.pending_parts),
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )
            return
        for booked in done:
            _log.warning(
                "%s: a pending part was COMPLETED, its entry cost now known",
                position.symbol,
                extra={
                    "event": _EVENT_PENDING_PART_COMPLETED,
                    "symbol": position.symbol,
                    "net_proceeds": booked.net,
                    "allocated_cost": booked.cost,
                    "realised": booked.realised,
                    **entry_fee_fields(position, self._portfolio),
                },
            )

    def _book_pending(self, position: Position, *, now: datetime) -> None:
        """Book the sale a position was owed, now its entry has settled. R-OG. **Never raises.**

        It goes through ``Portfolio.complete_pending_booking``, which books by
        ``close_position`` -- the ONE writer of the credit, the deletion and the realised
        accrual -- with the booking's own total and fee. The line it emits is the
        executor's own ``close_booked`` (the sale was the bot's own close), with the
        sale's fields from the persisted booking and ``booked_after_pending`` marking
        that the booking waited for the entry. A failure is ``CRITICAL`` and leaves the
        position and its booking exactly as they were: the booking is still owed, the
        next bar tries again, and ``complete_pending_booking`` refuses before it writes.
        """
        booking = position.pending_booking
        if booking is None:
            return
        if not booking.measured or position.entry_settlement is not EntrySettlementState.SETTLED:
            # R-OG-1 (a): booked only when BOTH legs are measured. Waiting is not a failure:
            # the leg still owed is read on a bar of this symbol, and says so when it cannot.
            return
        entry_quote_total = position.entry_quote_total
        entry_fee_line = entry_fee_fields(position, self._portfolio)
        try:
            quote_total, total_source = booking.figures()
            realised = self._portfolio.complete_pending_booking(position.symbol, now=now)
        except Exception as exc:
            _log.critical(
                "Booking the pending sale of %s failed; it is still owed to the books",
                position.symbol,
                extra={
                    "event": _EVENT_PENDING_BOOK_FAILED,
                    "symbol": position.symbol,
                    **_owed_total_fields(booking),
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )
            return
        _log.info(
            "Closed %s",
            position.symbol,
            extra={
                "event": _EVENT_CLOSE_BOOKED,
                "symbol": position.symbol,
                **quote_total_fields(quote_total, total_source),
                **entry_total_fields(entry_quote_total),
                **entry_fee_line,
                "realised": realised,
                **pending_booking_fields(booking),
                "booked_after_pending": True,
            },
        )

    def _persist_state(self) -> None:
        """Write the open positions' records after a settlement state change. Never raises.

        Through the ledger writer, which needs a ledger: with none accrued yet there is
        nothing to hand it, and the change reaches disk at the next save of any kind.
        A stale ``pending_settlement`` on disk is the CONSERVATIVE direction, and the
        boot's own read of the entry order cures it (``M5o-050``).
        """
        ledger = self._portfolio.ledger
        if self._persist_ledger is None or ledger is None:
            return
        try:
            self._persist_ledger(ledger)
        except Exception as exc:
            _log.error(
                "A settlement state change could not be persisted",
                extra={
                    "event": _EVENT_LEDGER_UNWRITABLE,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )

    def _report(
        self,
        results: Sequence[tuple[Position, ProtectionAssessment]],
        *,
        queries: int,
    ) -> None:
        """One summary line, and one warning line if anything is untrusted.

        **PER PASS, NOT PER POSITION, and that is the whole design.** A
        persistently unresolved position is a persistent condition, and
        repeating it once per position per bar is precisely what Q-B site 4's
        deferred design exists to avoid -- it escalates a *self-clearing*
        condition at a **distinct marker** and promotes it to terminal only
        after N cycles, on the grounds that escalating a self-clearing
        condition at the same level as a terminal one is how a ``CRITICAL``
        line stops being read. Until that escalation exists, one warning per
        pass naming every affected symbol is the honest interim: an operator
        gets the whole picture once rather than a fragment repeatedly.

        **This is the first consumer of the reasons the pass returns.** They
        cannot be recovered from a written ``Position``, which is why the pass
        hands them back, and a portfolio-wide refusal is exactly the situation
        an operator is owed a cause for.

        **Counts by state cross as a SINGLE STRING FIELD.** The ``extra=``
        whitelist admits only ``str``/``int``/``float``/``bool``/``None``/
        ``Decimal``; a mapping would reach the JSON sink as an object and the
        plain sink as a Python ``repr`` via ``default=str``, which is the
        two-sink disagreement the whitelist exists to prevent. Enum members
        cross as ``.value`` for the same reason.
        """
        counts = Counter(assessment.state.value for _position, assessment in results)
        _log.info(
            "Reconciled %d position(s)",
            len(results),
            extra={
                "event": _EVENT_PASS,
                "positions": len(results),
                "calls": len(results),
                "queries": queries,
                "states": ",".join(f"{state}={n}" for state, n in sorted(counts.items())),
            },
        )

        untrusted = [
            (position, assessment)
            for position, assessment in results
            if assessment.state not in _TRUSTED_PROTECTION
        ]
        if not untrusted:
            return
        _log.warning(
            "%d position(s) carry protection this bot does not trust",
            len(untrusted),
            extra={
                "event": _EVENT_UNTRUSTED,
                "count": len(untrusted),
                "symbols": ",".join(position.symbol for position, _a in untrusted),
                "detail": "; ".join(assessment.reason for _p, assessment in untrusted),
            },
        )

    def _log_phase_calls(
        self, *, pass_calls: int, point_queries: int | None, settlements: int
    ) -> None:
        """One line for a phase that made settlement calls, which ``max_calls`` does not count.

        **P-3i (``M5k-060``).** ``max_calls`` bounds the enumeration and the point
        queries, and a settlement fetch runs outside it, so one phase may make up
        to ``max_calls`` plus one call per bookable exit. The coherence check's
        third term reserves the TIME for that; this makes the COUNT visible: the
        three figures are the three phases, and their sum against ``max_calls`` is
        the overrun. Emitted only when settlement made a call, because a phase
        with none cannot exceed the cap and this fires per bar otherwise.

        ``point_queries`` is ABSENT, not null, when the resolver failed and the
        count is unknown. **Request weight is NOT tracked here**: the port returns
        no response headers, so a call is counted and never weighed, and that half
        of P-3i stays open.
        """
        fields: dict[str, object] = {
            "event": _EVENT_PHASE_CALLS,
            "pass_calls": pass_calls,
            "settlements": settlements,
            "max_calls": self._budget.max_calls,
        }
        if point_queries is not None:
            fields["point_queries"] = point_queries
        _log.info(
            "Reconciliation phase made %d settlement call(s) outside its call cap",
            settlements,
            extra=fields,
        )

    async def _book_exits(
        self,
        results: Sequence[tuple[Position, ProtectionAssessment]],
        *,
        now: datetime,
    ) -> int:
        """Book every COMPLETE protective fill this pass saw, then save once.

        **Returns the number of settlement fetches it MADE** -- the
        ``get_my_trades`` calls, one per ``_settle`` -- so the caller can say how
        many calls the phase spent outside ``max_calls`` (P-3i). It returns
        nothing if it raises, and the caller logs the phase failure instead.

        **THE DRIVER BOOKS, AND NEITHER CLASSIFIER DOES.** ``classify_protection``
        and ``_refine`` are pure functions over what the venue reported: they
        take no ``Portfolio``, hold no clock and write nothing, which is what
        lets them be tested over fabricated payloads with no state at all.
        Booking mutates the ledger, credits ``free_quote`` and deletes a
        position -- so it belongs to the object that already holds the
        ``Portfolio``, already receives every assessment, and already owns the
        durable write. Moving it into a classifier would give a pure function a
        portfolio argument and a persistence side effect, which is two seams
        broken to save one loop.

        **IDEMPOTENCY IS BY DELETION -- no flag and no memo.**
        ``reconcile_open_positions`` builds its work list from
        ``portfolio.open_positions``, which reads ``self.positions.values()``
        afresh on every call. ``close_position`` removes the symbol from
        ``positions``, so the next pass cannot enumerate it, cannot assess it
        and cannot hand it back here. A "already booked" flag would be a second
        source of truth for a fact the portfolio already expresses by the
        position's absence, and it would go stale the moment anything else
        closed a position.

        **THE SIX STATES, all decided here.** A fill with a quote total, a
        complete quantity and a known cost basis is BOOKED. A fill whose
        ``filled_quote_quantity`` is ``None`` is SETTLED and, from 3b-2b,
        BOOKED from the sum of its order's own fills -- that absence means *a
        leg filled and the venue gave no total*, which is a different fact from
        ``exit_fill is None`` and must not pass silently; a supply that cannot
        be read skips the position and the next pass retries it, **up to
        ``SETTLEMENT_RETRY_LIMIT`` failed passes, when it is HELD** (P-3b,
        ``_settle``). A PARTIAL
        fill is not booked: it keeps ``UNKNOWN``, which is today's behaviour,
        and the existing ``COMMITTED_RISK_UNKNOWN`` interlock refuses
        portfolio-wide. **ANNOTATED AT M5o P166 (H5, R-OH (1)): THAT IS TRUE OF A
        LIVE PARTIAL LEG ONLY.** A partly executed leg that is TERMINAL
        (``ExitFill.terminal``) has its own fills settled once and its executed part
        BOOKED (``_book_part``: ``Portfolio.book_partial_exit``; **ANNOTATED AT P167,
        R-OH-1 (1): it realises the part's figure against its share of the entry cost now,
        and so NEEDS the cost basis, where it read "no realised figure, no cost basis
        needed"**); the executor sells the remainder. A leg whose order id is
        already among the position's ``booked_exit_order_ids`` is skipped ahead of the
        classification. **"Nothing else fetches: a diverged, partial or cost-basis-less
        exit makes no call" below is likewise untrue of a terminal partial leg**, which
        spends the one settlement fetch. No ``exit_fill`` at all on a healthy state is the
        ordinary pass and says nothing. No ``exit_fill`` at all on
        ``DIVERGED`` is the sixth: the requested legs are terminal, no leg
        reported a fill, and the position may describe base the account no
        longer holds -- see :meth:`_escalate_unbookable_divergence`. And a
        position with no ``entry_fill_price`` is REFUSED -- checked HERE rather
        than caught from ``close_position``, so ``unrealized_pnl``'s raise is
        never used as control flow.

        **THE COMPLETENESS TEST IS ``!=``, NOT ``<``.** They differ only on an
        over-fill, which the venue cannot produce: a leg's ``executedQty``
        cannot exceed its ``origQty``, and that is the position's quantity.
        ``<`` would BOOK such a fill; ``!=`` refuses it. The unreachable state
        gets the conservative answer without inventing a row for it. Exponent
        does not enter into it -- ``Decimal`` compares numerically, so
        ``0.02257`` and ``0.02257000`` are equal here and differ only where a
        division is involved.

        **THE ORPHAN CHECK GUARDS A CURRENTLY-UNREACHABLE STATE.** An orphan is
        an order list resting at the venue with no ``Position`` tracking it, so
        it has nothing to pair with an assessment: every entry in ``results``
        came from ``portfolio.open_positions``, and orphans bypass this
        structurally rather than by a test. The check exists for the future edit
        that routes one here anyway -- it refuses loudly instead of calling
        ``close_position`` for a symbol the portfolio does not hold -- which
        returned ``Decimal(0)`` and looked like a clean no-op until M5l P93, and
        now raises ``PositionNotHeldError`` (P-3e) -- or for one it holds under
        a DIFFERENT object, which would book that one. A ``raise`` and not an
        ``assert``, which vanishes under ``-O``; the caller's ``try`` turns it
        into a logged phase failure, so the driver's never-raise contract holds.

        **ONE SAVE PER PASS, AFTER ALL BOOKINGS.** ``store.save`` is whole-file
        and fsync'd -- ~41.6 ms median on this volume -- and a pass can close
        more than one position, so a save per booking pays that cost per
        position for a file whose final content is identical.

        **APPLY, THEN SAVE, and the residual is named rather than implied.**
        Memory is authoritative and the disk write follows it. On a crash
        BETWEEN the two, disk is one pass stale -- and nothing revisits it,
        because the position is already gone from ``positions`` and no later
        pass can enumerate it. The realised figure for that trade is lost. The
        alternative, saving before applying, writes a ledger the portfolio does
        not hold and is stale in the direction that UNDER-reports nothing but
        over-reports a booking that then failed; neither ordering is free, and
        this one keeps the durable file a subset of what actually happened.

        **THE C12 RESIDUAL, AND THIS COMMIT IS WHAT ARMS IT.**
        ``close_position`` credits ``free_quote`` before it accrues, so an
        accrual that raises leaves the proceeds credited and the position alive
        -- and the next pass would credit them again. That was recorded as
        acceptable partly because NOTHING CALLED ``close_position``. This method
        is that caller. It is documented rather than closed: reaching it needs a
        non-finite total, which ``Money`` is what rejects, and the surviving
        position makes the failure visible and repeating rather than silent.

        **SETTLEMENT, by the project owner's rulings at M5k.** A bookable exit
        fetches its order's fills -- ``get_my_trades`` for that order id, exactly
        once, at ``reconcile_deadline_s`` and one attempt -- immediately before
        ``close_position``, and books net of the fee
        :func:`~trading_bot.core.portfolio.settle_exit` sums from them. **So
        does an exit the venue did not price** (3b-2b): the same one fetch, and
        its fills' summed ``quote_quantity`` supplies the missing total before
        the fill is re-classified. Nothing else fetches: a diverged, partial or
        cost-basis-less exit makes no call, and neither does a pass with no
        fill. A fetch that raises
        from the exchange family, or a fill list the ledger refuses as
        INCOMPLETE, SKIPS that position at WARNING and the loop goes on; the
        position survives, so the next pass retries -- **each such pass counts
        on ``Position.failed_settlement_passes``, and the
        ``SETTLEMENT_RETRY_LIMIT``-th HOLDS the position at ``CRITICAL``
        (``settlement_timeout_held``) instead of skipping it again** (P-3b: the
        retry was unbounded until M5l P93). A settlement the ledger
        refuses TERMINALLY -- a fee in an asset it cannot subtract, or a fill
        that is not a sell -- HOLDS the position instead, at CRITICAL, and no
        later pass visits it (R2 with ruling A); it too survives, and the loop
        goes on. Anything else propagates to ``_PHASE_BOOKING`` with
        its traceback. **The save runs in a ``finally``**, so exits booked
        earlier in a pass are persisted even when a later one raises -- which
        the orphan guard's ``raise`` used to prevent.
        """
        booked = 0
        parts = 0
        settlements = 0
        try:
            for position, assessment in results:
                fill = assessment.exit_fill
                if fill is None:
                    if assessment.state is ProtectionState.DIVERGED:
                        self._escalate_unbookable_divergence(position, assessment)
                    continue

                if self._portfolio.positions.get(position.symbol) is not position:
                    raise ValueError(
                        f"{position.symbol} reached exit booking without being the portfolio's own "
                        "position for that symbol. An orphan has no Position and cannot arrive here; "
                        "reaching this means a caller now pairs assessments with something other than "
                        "portfolio.open_positions, and booking it would raise PositionNotHeldError or book a "
                        "different position than the one assessed"
                    )

                # M5o P166 (H5, R-OH (1)): A LEG WHOSE EXECUTED PART IS ALREADY BOOKED IS NOT READ
                # AGAIN. It must precede the classification, and the reason is a state the
                # classification cannot see: once the part is booked the position's quantity has
                # FALLEN, so a leg that executed exactly what is left (0.01 of 0.02, then 0.01
                # held) would classify as a COMPLETE exit and be booked a second time through
                # `close_position`. Protection stays `UNKNOWN`, so entries stay refused; the
                # remainder is the executor's, on the symbol's own candle.
                if fill.order_id in position.booked_exit_order_ids:
                    continue

                # **ROWS 2, 3 AND 5 ARE NOW ONE CALL.** They asked three of
                # `classify_bookability`'s four facts in the order `Q > P > C`,
                # which the five pins at `61919ce` measured before (ii) could
                # reorder it and which the predicate held canonically until
                # 3b-2a; it now reads `A > P > C > Q`, by the project owner's
                # Decision 1, and every refusal here still makes no call. Row 4
                # above is NOT among them and is not absorbed: `ExitFill` states that
                # *no leg reported a fill* and *a leg filled and the venue gave no
                # quote total* are different facts, and collapsing them would lose
                # the only signal separating "no exit" from "an exit I cannot book".
                #
                # `POSITION_ABSENT` cannot arrive here: every pair comes from
                # `portfolio.open_positions`, and the orphan guard above has already
                # established this IS the portfolio's own position.
                verdict = classify_bookability(
                    position=position,
                    filled_quantity=fill.filled_quantity,
                    filled_quote_quantity=fill.filled_quote_quantity,
                )
                if verdict.outcome is BookabilityOutcome.NO_QUOTE_TOTAL:
                    # Row 2, CURED (3b-2b). A, P and C are clear (Decision 1), so
                    # this is the ONE call a missing total may spend -- the same
                    # settlement fetch a priced exit makes. `_settle` reports its
                    # own failure (deferred, incomplete or HELD) and returns None.
                    settlements += 1
                    settlement = await self._settle(position.symbol, fill)
                    if settlement is None:
                        continue
                    verdict = classify_bookability(
                        position=position,
                        filled_quantity=fill.filled_quantity,
                        filled_quote_quantity=fill.filled_quote_quantity,
                        fills_total=settlement.quote_quantity,
                    )
                elif verdict.outcome is BookabilityOutcome.PARTIAL_FILL and fill.terminal:
                    # M5o P166 (H5, R-OH (1)): A PARTLY EXECUTED LEG THAT CAN EXECUTE NO MORE.
                    # Its own fills are settled ONCE and the executed part is BOOKED
                    # (`Portfolio.book_partial_exit`: cash credited, quantity reduced, and from
                    # P167 (R-OH-1 (1)) the part's own realised figure booked against its share
                    # of the entry cost; ANNOTATED AT P168 (R-OH-2 (1)): a position without a
                    # cost books the part as a PENDING part, its cash and quantity now and its
                    # figure when the entry settles, where P167 refused and retried it). This
                    # is U10's shape, three times in S4. The
                    # driver books and never sells: the remainder is the executor's, which
                    # re-reads the legs before it sends anything. A leg that is still live falls
                    # to the refusal below, exactly as before (H5's HALT).
                    settlements += 1
                    settlement = await self._settle(position.symbol, fill)
                    if settlement is None:
                        continue
                    if self._book_part(position, fill, settlement, now=now):
                        parts += 1
                    continue
                elif verdict.total is None:
                    # **THE FACT COMES FROM THE PREDICATE; THE CONSEQUENCE IS
                    # OURS** -- `M5i-068`. Each refusing row keeps the clause it
                    # already carried, VERBATIM. Row 2's -- *the position is closed
                    # at the venue with nothing booked* -- left with row 2's
                    # refusal at 3b-2b: a missing total spends its one call above
                    # instead. The partial-fill clause is true HERE, where a
                    # refusal leaves the position present and untrusted, and is
                    # the exact inverse at `_sell_and_book`, where `_go_naked`
                    # cancels protection -- so it is appended at the caller and
                    # never written into `execution/bookability.py`.
                    self._refuse_booking(
                        position.symbol,
                        fill.order_id,
                        verdict.reason + _BOOK_REFUSAL_CONSEQUENCE[verdict.outcome],
                    )
                    continue
                else:
                    settlements += 1
                    settlement = await self._settle(position.symbol, fill)
                    if settlement is None:
                        continue
                    self._warn_if_totals_disagree(position.symbol, verdict.total, settlement)

                # Row 1. THE TOTAL PASSES STRAIGHT THROUGH -- the venue's own, or
                # the sum of the order's own fills, and never a division into a
                # unit price and a re-multiplication. MEASURED, that round trip is
                # lossy: run 3's own shape, 0.02257000 against 35.38691640, returns
                # a delta of -1E-26, and `_dump_money` writes such a residual into
                # `data/state.json` verbatim. `require_bookable` is the one guard
                # between the re-classification above and the ledger write.
                total, source = require_bookable(verdict)
                realised = self._portfolio.close_position(
                    position.symbol,
                    exit_quote_total=total,
                    now=now,
                    fee=settlement.fee,
                )
                booked += 1
                self._log_booked(
                    position.symbol,
                    fill,
                    settlement,
                    total=total,
                    source=source,
                    realised=realised,
                    entry_quote_total=position.entry_quote_total,
                    entry_fee_line=entry_fee_fields(position, self._portfolio),
                )
        finally:
            self._persist_booked(booked)
            self._persist_parts(parts, booked)
        return settlements

    async def _settle(self, symbol: str, fill: ExitFill) -> ExitSettlement | None:
        """The exit's fills, settled -- or ``None``, having said why. Never raises those.

        Catches the exchange family around the FETCH only, and
        ``FeeUnresolvableError`` around the SETTLEMENT only. A fetch failure
        and ``FeeFillsIncompleteError`` each COUNT one failed pass on the
        position (``failed_settlement_passes``) and skip it at WARNING for the
        next pass -- **until the count reaches ``SETTLEMENT_RETRY_LIMIT``**
        (P-3b, the owner's P92-1 and P92-2), when the position is HELD and one
        CRITICAL, ``settlement_timeout_held``, says so instead of the WARNING.
        Any OTHER ``FeeUnresolvableError`` is terminal (R2): the position is
        HELD at once, one CRITICAL says so, and ruling A keeps every later pass
        away from it. Anything else -- a programming error, a malformed record
        the mapper refuses -- propagates to ``_PHASE_BOOKING`` with its
        traceback.

        **An UNPRICED exit's failure lines say so** (P-3a, P92-5): a fill with
        no ``filled_quote_quantity`` carries ``_UNPRICED_CLAUSE``, so an
        operator can tell a failed supply from a failed settlement of a priced
        exit. A priced exit's lines do not carry it.
        """
        try:
            trades = await self._client.get_my_trades(
                symbol,
                order_id=fill.order_id,
                timeout_s=self._budget.timeout_s,
                attempts=self._budget.attempts,
            )
        except ExchangeError as exc:
            failed = self._count_failed_pass(symbol, fill, reason=f"{type(exc).__name__}: {exc}")
            if failed is None:
                return None
            fields: dict[str, str | int] = {
                "event": _EVENT_SETTLEMENT_DEFERRED,
                "symbol": symbol,
                "order_id": fill.order_id,
                "error_type": type(exc).__name__,
                "error": str(exc),
                "failed_passes": failed,
                "limit": SETTLEMENT_RETRY_LIMIT,
            }
            message = "Settlement fetch for %s failed; it is retried next pass"
            if fill.filled_quote_quantity is None:
                message += f" ({_UNPRICED_CLAUSE})"
            _log.warning(message, symbol, extra=fields)
            return None
        try:
            return settle_exit(
                trades,
                order_id=fill.order_id,
                quote_asset=self._portfolio.quote_asset,
                executed_quantity=fill.filled_quantity,
            )
        except FeeFillsIncompleteError as exc:
            # WAITING CAN CURE THIS (Variant L), so it is refused at WARNING and
            # the next pass retries it -- but it COUNTS, and the limit-th one holds.
            failed = self._count_failed_pass(symbol, fill, reason=str(exc))
            if failed is None:
                return None
            reason = f"{exc} -- so it is not booked and the position keeps its untrusted protection"
            if fill.filled_quote_quantity is None:
                reason += f"; {_UNPRICED_CLAUSE}"
            self._refuse_booking(
                symbol,
                fill.order_id,
                reason,
                failed_passes=failed,
                limit=SETTLEMENT_RETRY_LIMIT,
            )
            return None
        except FeeUnresolvableError as exc:
            # R2: WAITING CANNOT. One fetch -- the one just made -- one CRITICAL,
            # then HOLD on the Position. Ruling A's filter in
            # `reconcile_open_positions` is what makes this the LAST pass that
            # sees the position: nothing is remembered here (M5e).
            position = self._portfolio.positions.get(symbol)
            if position is None:
                # Unreachable: the orphan guard ran before settlement. Refused,
                # not held, because there is nothing to hold.
                self._refuse_booking(symbol, fill.order_id, str(exc))
                return None
            held = held_exit(trades, order_id=fill.order_id, error=exc)
            position.hold_settlement()
            _log.critical(
                HOLD_MESSAGE,
                symbol,
                extra={
                    "event": EVENT_SETTLEMENT_HELD,
                    "symbol": symbol,
                    "site": "reconciliation",
                    **hold_fields(
                        held,
                        quote_asset=self._portfolio.quote_asset,
                        quantity=fill.filled_quantity,
                        quote_total=fill.filled_quote_quantity,
                    ),
                },
            )
            return None

    def _count_failed_pass(self, symbol: str, fill: ExitFill, *, reason: str) -> int | None:
        """Count one failed settlement pass; HOLD at the limit. P-3b.

        Returns the new count while the position is still being retried, and
        ``None`` when THIS pass reached ``SETTLEMENT_RETRY_LIMIT``: the
        position is held (``hold_settlement`` writes the untrusted protection
        first and the mark last), one ``CRITICAL`` has said so, and the caller
        emits nothing more. A held position is not reconciled again (ruling
        A), so the count is never read after this.

        **The ``CRITICAL`` is its own event and does not widen ``HeldExit``**
        (the owner's P92-1): that value's ``fees`` cannot be empty and its
        ``cause`` has two members, and an exit whose fills do not read has no
        fees to name. ``reason`` is the failure that was this pass's, as the
        WARNING would have worded it. ``quote_total`` is OMITTED when the venue
        gave none -- never ``null`` -- and ``reason`` then ends with the P-3a
        clause, as the WARNING lines' text does.

        A symbol with no position is unreachable here (the orphan guard ran
        first) and returns ``0``: nothing is counted, nothing is held, and the
        caller's line is the one the old code wrote.
        """
        position = self._portfolio.positions.get(symbol)
        if position is None:
            return 0
        failed = position.record_failed_settlement()
        if failed < SETTLEMENT_RETRY_LIMIT:
            return failed
        position.hold_settlement()
        fields: dict[str, Decimal | str | int] = {
            "event": _EVENT_SETTLEMENT_TIMEOUT_HELD,
            "symbol": symbol,
            "site": "reconciliation",
            "order_id": fill.order_id,
            "quantity": fill.filled_quantity,
            "failed_passes": failed,
            "limit": SETTLEMENT_RETRY_LIMIT,
            "reason": reason,
            "resolution": _TIMEOUT_HELD_RESOLUTION.format(limit=SETTLEMENT_RETRY_LIMIT),
        }
        if fill.filled_quote_quantity is not None:
            fields["quote_total"] = fill.filled_quote_quantity
        else:
            fields["reason"] = f"{reason}; {_UNPRICED_CLAUSE}"
        _log.critical(
            "%s: an exit FILLED and its settlement could not be read in %d passes -- NOTHING WAS "
            "BOOKED and the position is HELD until an operator acts",
            symbol,
            SETTLEMENT_RETRY_LIMIT,
            extra=fields,
        )
        return None

    def _warn_if_totals_disagree(
        self, symbol: str, venue_total: Decimal | None, settlement: ExitSettlement
    ) -> None:
        """H: ONE WARNING when the venue's total and the fills' sum differ. The venue's is booked.

        Called on the venue path only, after a settlement succeeded; on the
        fills path the booked figure IS the sum, and there is nothing to
        compare. ``venue_total`` is ``Money | None`` only because the verdict
        carries it that way; on this path it is present.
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
                    site="reconciliation",
                ),
            },
        )

    @staticmethod
    def _log_booked(
        symbol: str,
        fill: ExitFill,
        settlement: ExitSettlement,
        *,
        total: Decimal,
        source: TotalSource,
        realised: Decimal,
        entry_quote_total: Decimal | None,
        entry_fee_line: Mapping[str, object],
    ) -> None:
        """One line per booked exit, carrying the settlement it was booked net of.

        ``entry_fee_line`` is :func:`~trading_bot.execution.booking_line.entry_fee_fields` of the
        position, taken by the caller BEFORE the booking (M5o P168, H3): this method is static and
        holds no portfolio, and the line must say whether the entry's commission was netted.

        **``entry_quote_total`` is the position's** (P-3h, P92-8): the entry
        term the realised figure was computed from, omitted when the position
        had none -- see ``entry_total_fields``.

        ``venue_time`` is GONE from this line: it was the order record's
        creation time under a name ruled misleading at R3. ``order_created_at``
        carries that value under its own name, and ``filled_at`` is the venue's
        matching-engine time from the fills.

        **The settlement's fields come from ``settlement_fields``**, the one
        field set all three booking lines share. ``order_id`` and ``quantity``
        are the settlement's, EQUAL BY CONSTRUCTION to ``fill.order_id`` and
        ``fill.filled_quantity``, which this line used to log: ``settle_exit``
        is given both, filters on the first and refuses unless the fills sum to
        the second. ``order_created_at`` is OMITTED when the leg's record
        carried no timestamp; it was ``null`` until then.

        **``quote_total`` travels with ``quote_total_source``** (3b-2b), both
        from ``quote_total_fields``: the venue's own total, or the sum of the
        order's own fills when the venue gave none.
        """
        _log.info(
            "Booked exit for %s",
            symbol,
            extra={
                "event": _EVENT_BOOKED,
                "symbol": symbol,
                **quote_total_fields(total, source),
                **entry_total_fields(entry_quote_total),
                **entry_fee_line,
                "realised": realised,
                **settlement_fields(settlement, order_created_at=fill.order_created_at),
            },
        )

    def _book_part(
        self, position: Position, fill: ExitFill, settlement: ExitSettlement, *, now: datetime
    ) -> bool:
        """R-OH (1): book ONE executed part of a terminal, partly executed protective leg. Never raises.

        The driver's caller of ``Portfolio.book_partial_exit`` (the executor's own sale and the
        boot are the others). The total is the venue's when it gave one and the sum of the leg's
        own fills otherwise, and one ``WARNING`` names both when they differ. A raise from the
        ledger is a ``CRITICAL`` and ``False`` with the position as it was, so the next pass
        retries it; an order already booked never reaches here (the caller skips it).
        """
        symbol = position.symbol
        venue_total = fill.filled_quote_quantity
        total = settlement.quote_quantity if venue_total is None else venue_total
        source: TotalSource = "fills" if venue_total is None else "venue"
        self._warn_if_totals_disagree(symbol, venue_total, settlement)
        try:
            booking = self._portfolio.book_partial_exit(
                symbol,
                order_id=fill.order_id,
                quantity=fill.filled_quantity,
                quote_total=total,
                fee=settlement.fee,
                now=now,
            )
        except Exception as exc:
            _log.critical(
                "Booking an executed part of the exit of %s failed",
                symbol,
                extra={
                    "event": _EVENT_EXIT_PART_BOOK_FAILED,
                    "symbol": symbol,
                    "site": "reconciliation",
                    "order_id": fill.order_id,
                    "executed_qty": fill.filled_quantity,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )
            return False
        _log.warning(
            "%s: a protective leg executed only part of the position and expired; the part is "
            "BOOKED and the remainder is sold by the executor",
            symbol,
            extra={
                "event": _EVENT_EXIT_PART_BOOKED,
                "site": "reconciliation",
                "symbol": symbol,
                "remaining_quantity": position.quantity,
                "exited_quantity": position.exited_quantity,
                "net_proceeds": booking.net,
                "allocated_cost": booking.cost,
                "realised": booking.realised,
                "pending_part": booking.pending,
                **entry_fee_fields(position, self._portfolio),
                "exited_net_quote": position.exited_net_quote,
                **quote_total_fields(total, source),
                **settlement_fields(settlement, order_created_at=fill.order_created_at),
            },
        )
        return True

    def _persist_parts(self, parts: int, booked: int) -> None:
        """Write the state once if this pass booked a part and no realised booking has already written it.

        A realised booking's ``persist_ledger`` writes the whole state, positions included, so a
        pass that booked both needs no second write. **ANNOTATED AT M5o P167 (R-OH-1 (1)): A PART
        IS A REALISED BOOKING NOW**, and the whole-state writer reads the ledger live, so it
        carries the part's figure. **WITH NO SUCH WRITER WIRED NOTHING IS WRITTEN, ON PURPOSE:**
        C3 of P167 fell back to the ledger writer here, and C6 removed the fallback, because it made
        the wiring's absence harmless and so unpinnable (`TestTheReconcilersPartReachesDisk` in
        `tests/unit/test_modes.py` fails when the root drops the wiring), and because a second
        writer path nobody asked for is a second thing to keep true. Never raises: a stale file
        here is one pass behind and self-corrects at the next write (the executor's remainder
        attempt writes the same state on the same bar).
        """
        if parts == 0 or booked > 0 or self._persist_positions is None:
            return
        try:
            self._persist_positions()
        except Exception as exc:
            _log.critical(
                "Booked parts could not be persisted; the state on disk is one pass stale",
                extra={
                    "event": _EVENT_LEDGER_UNWRITABLE,
                    "booked": parts,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )

    def _persist_booked(self, booked: int) -> None:
        """Save the ledger once, if this pass booked anything. Called from a ``finally``."""
        ledger = self._portfolio.ledger
        if booked == 0 or self._persist_ledger is None or ledger is None:
            # `ledger is None` is mypy narrowing, not a branch: `booked > 0`
            # means `record_realised_pnl` ran, and it assigns `self.ledger`
            # unconditionally. The same shape that method's own body uses.
            return
        try:
            self._persist_ledger(ledger)
        except Exception as exc:
            # CRITICAL, and a level above the executor's persist failures
            # deliberately. Those refuse before the venue call and cost one
            # trade; this one happens AFTER the position is gone from memory,
            # so there is nothing left to refuse and no pass that can retry --
            # the apply-then-save residual, arriving.
            _log.critical(
                "Booked exits could not be persisted; the ledger on disk is one pass stale",
                extra={
                    "event": _EVENT_LEDGER_UNWRITABLE,
                    "booked": booked,
                    "realised_pnl": ledger.realised_pnl,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )

    @staticmethod
    def _refuse_booking(
        symbol: str, order_id: str | None, reason: str, **fields: str | int
    ) -> None:
        """One line for a fill that was seen and not booked.

        ``fields`` are extra structured fields for the one caller that has them
        (P-3b's ``failed_passes`` and ``limit``); the four keys the line always
        carries cannot be overridden by them.

        ``WARNING`` rather than ``CRITICAL``: every refusal here leaves the
        position PRESENT and untrusted, so the committed-risk interlock is
        already refusing entries portfolio-wide and the condition is both
        visible and self-announcing on the next pass. Q-B reserves ``CRITICAL``
        for a log line AND a halt, and a halt flag does not exist.
        """
        _log.warning(
            "Exit fill for %s was not booked",
            symbol,
            extra={
                **fields,
                "event": _EVENT_BOOK_REFUSED,
                "symbol": symbol,
                "order_id": order_id,
                "reason": reason,
            },
        )

    @staticmethod
    def _escalate_unbookable_divergence(
        position: Position, assessment: ProtectionAssessment
    ) -> None:
        """One line for a position whose requested legs are terminal and unpriced.

        ``CRITICAL`` rather than the ``WARNING`` :meth:`_refuse_booking` uses,
        and the difference is WHAT IS UNKNOWN rather than how bad it is. A
        refusal there saw a fill and could not price it, so the position is
        known to have closed. Here no leg reported a fill at all, so nothing
        establishes that the position is still held -- the ledger and the
        account may have parted, and only an operator can say which.

        **Q-B section 1 defines ``CRITICAL`` as a log line AND a halt flag on
        ``Portfolio``.** No halt flag exists anywhere in ``src/``; this emits
        the log line alone. That departure is RATIFIED by ruling rather than
        repaired here, and it is the shape the ten existing ``_log.critical``
        sites in ``src/`` already take.

        **IT FIRES ON EVERY PASS WHILE THE CONDITION HOLDS.** The
        transition-only alternative needs a latch and no field can serve as
        one: the pass re-stamps ``Position.protection`` from the venue in its
        first phase, before this method is reached, so the previous pass's
        value is already gone. Q-B site 4's N-cycle promotion is the honest
        suppression and it is blocked on the halt flag.
        """
        _log.critical(
            "%s has no protection resting and no fill to book; the ledger and the account "
            "may have parted",
            position.symbol,
            extra={
                "event": _EVENT_EXIT_UNBOOKABLE,
                "symbol": position.symbol,
                "state": assessment.state.value,
                "quantity": position.quantity,
                "venue_order_list_id": position.venue_order_list_id,
                "reason": assessment.reason,
                "resolution": (
                    "OPERATOR ONLY: no leg reported a fill, so there is nothing to price and "
                    "nothing is booked. The position is retained and stays untrusted, so "
                    "entries are refused portfolio-wide until it is reconciled by hand."
                ),
            },
        )

    def _log_phase_failure(self, phase: str, candle: Candle, exc: Exception) -> None:
        """Report a phase that raised, naming which one and which bar.

        ``exc`` crosses as its type name and its ``str``, never as the object:
        the same ``extra=`` whitelist as above.
        """
        _log.exception(
            "Reconciliation phase %s failed on %s/%s; continuing",
            phase,
            candle.symbol,
            candle.timeframe,
            extra={
                "event": _EVENT_PHASE_FAILED,
                "phase": phase,
                "symbol": candle.symbol,
                "timeframe": candle.timeframe,
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
        )
