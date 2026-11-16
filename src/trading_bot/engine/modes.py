"""Mode wiring -- the composition root for a live exchange connection.

:func:`live_system` assembles the collaborators the LIVE/TESTNET path needs --
REST client, per-pair exchange filters, portfolio, market-data provider, engine,
risk manager and :class:`IntentLogger` -- hands them back as a frozen
:class:`LiveSystem`, and tears them down in the reverse order. It is the only
place in ``src/`` that knows how the pieces fit together, which is what keeps
``live_engine`` mode-agnostic.

**This root dispatches orders.** The signal chain is :class:`IntentLogger`
THEN :class:`~trading_bot.execution.executor.OrderExecutor`: the executor was
chained AFTER the logger rather than replacing it, so every ``risk_refused``
and ``intent_dispatched`` record survives -- including for the signals the
executor then refuses to dispatch. The two answer different questions, what the
risk layer decided and what execution did about it.

The executor is also a CANDLE subscriber, registered after the reconciler and
before the engine's own hook, so each bar runs reconcile, then resolve any
ambiguous placement, then decide.

Not re-exported from ``trading_bot.engine``
-------------------------------------------
``engine/__init__.py`` names ``live_engine`` only. Importing this module pulls
in pandas, NumPy and (on the un-injected path) ``python-binance``/``aiohttp``,
so re-exporting it would put the whole data stack on the import path of anything
that merely wants the engine's types. ``main.py`` imports it deferred, exactly
as it already defers ``live_engine``.

LIVE and TESTNET only -- and why that is a refusal, not a prohibition
---------------------------------------------------------------------
:func:`live_system` refuses a mode for which ``is_live_connection`` is false.
That is a statement about what has been *built*, not about what is allowed:
``paper`` needs ``paper/simulator.py`` and ``backtest`` needs
``backtesting/engine.py``, and both are still docstring-only stubs. There is no
composition root for them yet, so the honest failure is an immediate
:class:`~trading_bot.core.exceptions.ConfigError` naming the missing piece,
rather than a signed REST call failing several steps later with an exchange
error code that says nothing about the real cause.

Boot order: all I/O before any socket exists
--------------------------------------------
0. Mode check -- pure, and before the client exists at all.
0a. The durable store, read before the instance lock and before every venue
   call. A missing store is a normal first boot; a corrupt one REFUSES, because
   a state file we cannot parse cannot say whether an order list is resting at
   the venue. Numbered ``0a`` rather than renumbering 1 to 12, following the
   ``3a`` already below.
1. REST client (injected, or built from settings).
2. Pair contexts -- the *pure* duplicate-symbol check first, so a config
   mistake costs no network round trip, then one ``get_symbol_info`` per
   distinct symbol.
2a. (M5o P170, H4.) The commission rate of every enabled symbol, read once, and the eighth
   boot refusal if neither source answers for one. Before any restored state is read or written.
3. One ``get_balances``, shared by steps 3a and 4 -- two reads could disagree
   if a balance moved between them.
3a. Portfolio, seeded from that snapshot **and from step 0a's ledger** -- the
   one fact the account cannot re-supply, since no trade-history method is
   declared on the port. Restored unconditionally; a stale one reads as zero
   without being discarded.
4. Unmanaged base holdings, from the same snapshot, then one ``get_ticker``
   per candidate asset. Warns; never refuses.
5. Market-data provider (this is the first step that can open a WebSocket).
6. Engine, 7. risk manager, 8. intent logger, 9. the executor,
   10. the one signal handler, 11. the reconciliation driver and 12. the
   executor, both subscribed to candles in that order.

Steps 11 and 12 register on ``provider.on_candle`` **before this function
yields**, and ``TradingEngine.start`` registers its own candle hook only when
``run()`` is called afterwards. Since ``_notify`` fans out in registration
order, the reconciler is always subscriber ZERO and the executor subscriber ONE
-- **reconcile, resolve, then decide** -- so the same bar's ``evaluate`` reads a
ledger this pass has just refreshed, any ambiguous placement from the previous
bar is settled out of THIS bar's fresh budget before a new one can be sent, and
the reserved reconciliation floor is spent before anything else on the bar. That
ordering is a consequence of *where* the registrations happen, so it is pinned
by tests rather than by a comment alone.

Steps 0 to 3 are the fail-fast: every boot refusal is raised there, before the
first socket at step 5, so a refusal has exactly one REST client to unwind and
never a half-open feed. Step 4 is the exception that proves the shape -- it is
I/O on the same side of the socket, and it only warns.

**There are SEVEN boot refusals, and they are not homogeneous** -- which is why
they were documented as four until M5b's rotation and as five until the store
gained a reader. Five raise ``ConfigError`` here: a mode with no composition
root, an empty enabled-pair set, a duplicate symbol on two timeframes, a quote
asset the account does not hold, and every enabled pair blocked
(:func:`_require_something_tradeable`). The sixth is a symbol the exchange does
not know, which **propagates** out of ``get_symbol_info`` inside
:func:`_prime_pairs`. The seventh is a corrupt store, which propagates out of
``store.load`` at step 0a as
:class:`~trading_bot.persistence.store.StoreCorruptError`.

Counting ``raise ConfigError`` sites therefore finds five and misses two, and
the two it misses are of DIFFERENT kinds: one is a refusal this file does not
write, the other is not a ``ConfigError`` at all -- nothing is wrong with the
configuration, and telling an operator to check ``config.yaml`` would send them
to the wrong file. Both are refusals; neither is greppable from here.

**ANNOTATED AT M5o P170 (H4, R-OI (1)): "SEVEN" IS NO LONGER THE COUNT.** An EIGHTH refusal
exists: :class:`~trading_bot.core.exceptions.CommissionRateUnavailableError`, raised by
``CommissionRateBook.read_all`` right after the quote-asset check when neither the per-symbol
commission endpoint nor the account's ``commissionRates`` answers for an enabled symbol. It
propagates out of that call, like the unknown symbol and the corrupt store, and it is not a
``ConfigError`` for the same reason. It precedes every restored-state read and write, so it changes
nothing on disk. (Later refusals this docstring does not count -- the held and unresolvable
records -- were added by M5l and M5o and are listed where they are raised.)

**ANNOTATED AT M5o P171 (the second prompt of that number; H7 preparation): ONE MORE REFUSAL, AND
IT IS A ``ConfigError``.** ``exchange.testnet_commission_rate_override`` set under any mode but
``testnet`` is refused by :func:`_require_testnet_for_rate_override`, called straight after the
mode check, so it is pure and ahead of the store read, the lock, the client and every venue call.

Ownership: this root closes the client unconditionally
------------------------------------------------------
``BufferedMarketDataProvider`` closes a client only when it built one itself
(``owns_client = client is None``), because an injected client belongs to its
caller. This root is that caller, and it has no caller of its own -- so it
closes what it hands over, injected or not. That inverts the convention
deliberately: without it an injected client is closed by nobody, on the success
path *and* on the path where the stream fails to build. ``close()`` is
idempotent, and it has to be already -- ``AsyncClient.create`` calls
``close_connection()`` in its own ``except`` before re-raising.

Teardown is nested, not one ``finally``
---------------------------------------
Three scopes, each opened immediately after the object it releases is bound:
client -> provider -> engine. A single ``finally`` naming ``engine`` would raise
``UnboundLocalError`` when the boot fails at step 2, 3 or 4, masking the real
error with a bookkeeping one. Nesting also makes the ordering structural rather
than remembered: the engine stops (which stops the provider, which stops the
stream) strictly before the client closes.

The portfolio is a boot snapshot
--------------------------------
It is built at step 3 and written once more at step 4, where
:func:`_snapshot_unmanaged_holdings` records the base the account already held.
**The executor mutates it once a placement lands.** Recording a
:class:`~trading_bot.core.models.Position` also debits its cost from
``free_quote``, so this is a ledger rather than a photograph. Realised P&L and
cooldowns still do not move it -- nothing closes a position yet -- so what the
boot snapshot supplies is the STARTING balance, not the running one.

The log schema
--------------
Three events -- ``risk_refused``, ``intent_dispatched``, ``collaborator_failed``
-- with a fixed field set each. Absent fields are **absent, not null**. Money
crosses as ``Decimal`` (both sinks render it exactly). Enums cross as
``.value``: a ``str, Enum`` member reaches the JSON sink as its string value but
the text sink as ``str(member)`` -- ``"BUY"`` versus ``"SignalAction.BUY"`` --
so passing the member itself makes the two sinks disagree about the same field.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from contextlib import ExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Final, assert_never

from trading_bot.core.assessment import EntryIntent, ExitIntent
from trading_bot.core.enums import (
    EntrySettlementState,
    OrderSide,
    PositionSide,
    ProtectionState,
    SignalAction,
    TradingMode,
)
from trading_bot.core.exceptions import (
    ConfigError,
    FeeFillsIncompleteError,
    FeeUnresolvableError,
    OrderNotFoundError,
    TradingBotError,
)
from trading_bot.core.interfaces import (
    Dispatcher,
    ExchangeClient,
    MarketDataProvider,
    MarketDataStream,
    SignalHandler,
)
from trading_bot.core.models import (
    Fee,
    FeeBlock,
    PendingBooking,
    PendingPart,
    Position,
    SaleSettlement,
    Signal,
)
from trading_bot.core.portfolio import DaySummary, Ledger, Portfolio, held_exit, settle_exit
from trading_bot.engine.live_engine import TradingEngine
from trading_bot.exchange.ids import (
    OrderListLeg,
    list_client_order_id,
    parse_client_order_id,
    parse_close_client_order_id,
    parse_list_client_order_id,
)
from trading_bot.exchange.ids import client_order_id as derived_leg_id
from trading_bot.exchange.ids import close_client_order_id as derived_close_id
from trading_bot.execution.base_reconciliation import BASE_RECONCILE_INTERVAL_S, BaseReconciler
from trading_bot.execution.bookability import (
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
    quote_total_fields,
    settlement_fields,
)
from trading_bot.execution.commission import COMMISSION_REFRESH_INTERVAL, CommissionRateBook
from trading_bot.execution.dispatch_budget import CallBounds, DispatchBudget
from trading_bot.execution.executor import (
    OrderExecutor,
    Pending,
    PendingClose,
    PendingPlacement,
    _venue_list_id,
)
from trading_bot.execution.reconciliation_driver import (
    ReconciliationBudget,
    ReconciliationDriver,
)
from trading_bot.execution.restoration import (
    BookExit,
    BookPart,
    CloseDust,
    DropExpired,
    DropNotPlaced,
    Gone,
    HoldSymbol,
    RefuseBoot,
    Restore,
    RestoreAndClose,
    classify,
    close_sell_id,
    reads_needed,
    refuse_disabled,
)
from trading_bot.persistence import store
from trading_bot.risk.manager import PairContext, RiskAssessment, RiskManager
from trading_bot.utils.helpers import utc_now
from trading_bot.utils.instance_lock import acquire as acquire_instance_lock
from trading_bot.utils.logger import get_logger

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        Collection,
        Iterable,
        Mapping,
        Sequence,
    )
    from datetime import date, datetime

    from trading_bot.config.settings import Settings
    from trading_bot.core.models import (
        Balance,
        Candle,
        DustClose,
        ExitSettlement,
        HeldExit,
        Money,
        Order,
        OrderList,
        OrphanSale,
    )
    from trading_bot.execution.bookability import TotalSource

_log = get_logger(__name__)

__all__ = ["IntentLogger", "LiveSystem", "live_system"]

#: The three ``event`` values. One constant per event so a rename cannot leave
#: the emitter and its test disagreeing silently.
#: The boot-time order-list scan's two events. Its own names rather than reusing
#: a refusal event: this fires once at boot, before any signal exists, and an
#: operator filtering for `risk_refused` is looking at a different moment.
_EVENT_BOOT_BLOCKED = "boot_symbol_blocked"
_EVENT_BOOT_FOREIGN_SYMBOL = "boot_live_list_unconfigured_symbol"
#: The excluded-holdings SUMMARY, emitted once per boot and only when non-empty.
#: It has an event name where the per-asset lines it replaced had none, because
#: the whole point of collapsing them is that this one is machine-findable.
_EVENT_BOOT_EXCLUDED = "boot_assets_excluded"

_EVENT_RISK_REFUSED = "risk_refused"
_EVENT_INTENT_DISPATCHED = "intent_dispatched"
_EVENT_COLLABORATOR_FAILED = "collaborator_failed"
#: An open position whose record the store cannot be given. Its own name
#: because it is a DURABILITY loss rather than a refusal: the position trades
#: and exits normally, and only a restart would lose it.
_EVENT_POSITION_UNRECORDED = "position_record_skipped"
#: P-3k's boot resolution (C32a): one line per record it restores, drops or
#: finds gone, then one summary. Their own names, because an operator looking
#: for what a restart did with a position should not have to filter the other
#: boot events to find it.
_EVENT_POSITION_RESTORED = "boot_position_restored"
_EVENT_POSITION_DROPPED = "boot_position_dropped"
_EVENT_POSITION_GONE = "boot_position_gone"
_EVENT_POSITIONS_RESOLVED = "boot_positions_resolved"
#: A protective fill made while the bot was down, booked at boot (C32b-1).
_EVENT_EXIT_BOOKED = "boot_exit_booked"
#: A restored position whose protection is gone and whose base is held (R3).
_EVENT_POSITION_UNPROTECTED = "boot_position_unprotected"
#: M5o H5 (R-OH): a protective leg executed only PART of the position and expired while the
#: bot was down; the boot booked the part ledger-only and restored the rest. WARNING, once per
#: record per boot.
_EVENT_BOOT_PART_BOOKED = "boot_part_booked"
_EVENT_BOOT_PENDING_PART_COMPLETED = "boot_pending_part_completed"
#: M5o P168 (R-OH-2 (2)): a part-sold record whose remainder is below the lot step was closed as
#: DUST at boot. WARNING, once per record per boot.
_EVENT_BOOT_DUST_CLOSED = "boot_dust_closed"
#: R-OG: a record carrying a PENDING BOOKING was restored. The sale happened; only its
#: booking is owed. WARNING, once per record per boot.
_EVENT_BOOKING_RESTORED = "boot_booking_restored"
#: R-OG-1 (b): a filled SELL of ours that no persisted record accounts for, found by the
#: boot's listing of its own recent orders. CRITICAL, once per order: the next boot finds it
#: in the file.
_EVENT_ORPHAN_SALE = "boot_orphan_sale"
#: The listing's summary, INFO, on every boot that read it.
_EVENT_ORPHAN_SCAN = "boot_orphan_scan"
#: The listing was not run because the file holds no save time. INFO, once.
_EVENT_ORPHAN_SCAN_SKIPPED = "boot_orphan_scan_skipped"
#: The venue's own limit on `GET /api/v3/allOrders`, DOCUMENTED: *"The time between
#: `startTime` and `endTime` can't be longer than 24 hours."*
_ORPHAN_SCAN_WINDOW: Final = timedelta(hours=24)
#: The most one page returns, DOCUMENTED (*"max: 1000"*). A page this full may be truncated,
#: so it is CONTINUED by order id (R-OG-2 (c)); until P165 it refused the boot instead.
_ORPHAN_SCAN_LIMIT: Final = 1000
#: How many pages one window may take before the scan gives up and refuses the boot: 50
#: pages of 1,000 orders is 50,000 orders in at most 24 hours on one pair, which no honest
#: run reaches, and a venue that never returns a short page must not loop the boot for ever.
#: A bound chosen from reasoning, not measured (`M5o-151`).
_ORPHAN_SCAN_MAX_PAGES: Final = 50
#: R-OG-2 (b): how often the scan watermark is written when nothing else has written it.
#: *"persisted at least hourly, quiet runs included"*, so a restart after a run with no trade
#: scans about an hour and not the whole run.
_WATERMARK_INTERVAL_S: Final = 3600.0
#: How long the watermark waits to retry after a failed save, before its next attempt.
_WATERMARK_RETRY_S: Final = 60.0
#: A save of the watermark failed. WARNING; retried after `_WATERMARK_RETRY_S`.
_EVENT_WATERMARK_FAILED = "watermark_save_failed"
#: The commission-rate refresh loop caught a failure the book itself did not (R-OI-1 (2)).
_EVENT_COMMISSION_LOOP_FAILED = "commission_refresh_loop_failed"
_EVENT_BASE_LOOP_FAILED = "base_reconcile_loop_failed"
#: The boot site's `resolution` for a held exit. It names the record kept on
#: disk, where `hold_fields`' own text names the position held in memory.
_BOOT_HOLD_RESOLUTION = (
    "THE EXIT FILLED WHILE THE BOT WAS DOWN and IT CANNOT BE BOOKED: the fees field "
    "names what the venue charged. NOTHING WAS BOOKED. THE BASE IS ALREADY SOLD: DO NOT "
    "SELL IT BY HAND. Its record is KEPT on disk with no position, and the symbol is "
    "BLOCKED, so this boot and every later one hold it until an operator enters the "
    "trade by hand and releases the record: python scripts/release_position.py "
    "--symbol <SYMBOL>"
)

#: The release tool (C34), named by every message that leaves a record on disk.
#: A test pins that these agree with the script's own ``COMMAND``.
_RELEASE_COMMAND = "python scripts/release_position.py --symbol <SYMBOL>"
_RELEASE_HINT = (
    f"To release a record once it is resolved at the venue (stop the bot first): {_RELEASE_COMMAND}"
)

#: Names used in ``collaborator`` on a ``collaborator_failed`` line.
_COLLABORATOR_RISK = "risk_manager"
_COLLABORATOR_INTENT_LOGGER = "intent_logger"
_COLLABORATOR_EXECUTOR = "order_executor"


@dataclass(frozen=True, slots=True, eq=False)
class LiveSystem:
    """The assembled live collaborators, built and torn down by :func:`live_system`.

    A frozen dataclass rather than a pydantic model: every field is a live
    collaborator rather than a domain value, so validation would have nothing to
    validate and would need ``arbitrary_types_allowed`` to say so. ``eq=False``
    because identity is the only meaningful equality for stateful objects, and
    ``slots=True`` so a mistyped attribute raises instead of silently sticking.

    ``client`` and ``provider`` are typed as their ports so a scripted fake
    satisfies them. ``risk`` is the **concrete** :class:`RiskManager` even
    though ``evaluate`` is now on the port: the root builds the concrete object
    and hands it over, and widening this field's type would buy nothing the
    port does not already guarantee.
    """

    settings: Settings
    client: ExchangeClient
    provider: MarketDataProvider
    engine: TradingEngine
    risk: RiskManager
    portfolio: Portfolio
    pairs: Mapping[str, PairContext]
    intent_logger: IntentLogger
    reconciler: ReconciliationDriver
    executor: OrderExecutor
    #: R-OG-2 (b): the hourly watermark writer, a task cancelled when the root tears down, and
    #: the save it makes (the same call as every other persistence site, callable on demand).
    #: Defaults, so a caller that builds the dataclass by hand is unchanged.
    watermark: asyncio.Task[None] | None = None
    save_state: Callable[[], None] | None = None
    #: M5o P170 (H4, R-OI (1)): each enabled symbol's predicted taker commission rate, read at
    #: boot and re-read hourly by the reconciliation driver. Nothing multiplies by it yet.
    commission_rates: CommissionRateBook | None = None
    #: M5o P171 (R-OI-1 (2)): the task that refreshes ``commission_rates`` hourly; cancelled when
    #: the root tears down. It is the book's only refresher: no candle handler holds the book.
    commission_refresh: asyncio.Task[None] | None = None
    #: M5o P172 (step 3(e), R-OI (5)): the read-only comparison of the venue's base with the books,
    #: and the timer task that runs it hourly and after each exit. Never an action.
    base_reconciler: BaseReconciler | None = None
    base_reconcile: asyncio.Task[None] | None = None


# --------------------------------------------------------------------------
# Observability
# --------------------------------------------------------------------------
#: Written into ``stage`` when a refusal reaches the logger without one. The
#: value is a fixed literal rather than a :class:`RefusalStage` member because
#: it is not a category of refusal -- it is this pipeline reporting on itself.
_STAGE_UNSET = "unset"


def _common_fields(signal: Signal, pairs: Mapping[str, PairContext]) -> dict[str, object]:
    """The fields every event carries, in schema order.

    ``timeframe`` is the one field that can be absent: ``Signal`` has no
    timeframe, so it is resolved through ``pairs`` -- and a signal refused for
    :attr:`~trading_bot.core.enums.RefusalStage.UNKNOWN_PAIR` is by definition
    not in ``pairs``. That resolution is single-valued only because a duplicate
    symbol refuses the boot (see :func:`_pair_timeframes`).

    ``action`` crosses as ``.value`` and ``signal_ts`` as an explicit
    ``isoformat()`` rather than leaning on the JSON sink's ``default=str``
    catch-all.
    """
    fields: dict[str, object] = {"symbol": signal.symbol}
    context = pairs.get(signal.symbol)
    if context is not None:
        fields["timeframe"] = context.timeframe
    fields["action"] = signal.action.value
    fields["signal_ts"] = signal.timestamp.isoformat()
    return fields


class IntentLogger:
    """Records the intent stream. Dispatches nothing, and is no longer last.

    **The executor is chained after this**, so "terminal collaborator" -- which
    this docstring said until the executor landed -- is now false. What remains
    true is the half that matters here: this object performs no venue I/O and
    decides nothing, it records.

    Owns the whole ``risk_refused`` / ``intent_dispatched`` schema, so a field
    name has exactly one definition and one test. The signal handler owns only
    ``collaborator_failed``, which cannot live here -- it has to survive this
    object being the thing that broke.
    """

    def __init__(self, *, pairs: Mapping[str, PairContext]) -> None:
        self._pairs = pairs

    async def record(self, signal: Signal, assessment: RiskAssessment) -> None:
        """Emit one line for ``assessment``: the intent, or the stage it died at."""
        intent = assessment.intent
        if intent is not None:
            # `approved` and `intent is not None` are equivalent by
            # RiskAssessment's validator; branching on the intent is what narrows
            # the Optional for the type checker without an assert.
            extra: dict[str, object] = {"event": _EVENT_INTENT_DISPATCHED}
            extra.update(_common_fields(signal, self._pairs))
            extra["side"] = intent.side.value
            extra["quantity"] = intent.quantity
            if isinstance(intent, EntryIntent):
                extra["order_type"] = "LIMIT"
                # `entry` is the price actually sent and `reference` the candle
                # close, so applied slippage is visible in one record rather
                # than inferred from two.
                extra["entry"] = intent.entry_limit
                extra["reference"] = intent.reference_price
                if intent.levels.stop_loss is not None:
                    extra["stop"] = intent.levels.stop_loss
                if intent.levels.take_profit is not None:
                    extra["take_profit"] = intent.levels.take_profit
            else:
                # No `entry`, no `reference`: "at what price" is genuinely
                # unknown until it fills, and a field that would have to lie is
                # omitted rather than nulled.
                extra["order_type"] = "MARKET"
            _log.info(
                "Intent %s %s %s",
                intent.side.value,
                intent.quantity,
                intent.symbol,
                extra=extra,
            )
            return

        # RiskAssessment's validator binds `stage` to `approved`, so a refusal
        # always carries one -- but that link is a runtime invariant and mypy
        # cannot derive it from `intent is None` above. Hence a real branch
        # rather than an assert.
        #
        # Deliberately logged, not raised, and NOT an `assert`. This method runs
        # inside the signal handler, which must never raise: an exception here
        # becomes an unstructured traceback once per bar forever, because the
        # engine's consecutive-failure counter is fed from _evaluate and never
        # from _emit. `assert` is doubly wrong -- it also vanishes under -O. The
        # state is unreachable through the domain; if it ever happens the
        # pipeline is broken, and the honest response is a loud line, not a
        # crash in the one component whose job is to report.
        stage = assessment.stage
        label = stage.value if stage is not None else _STAGE_UNSET
        level = logging.INFO if stage is not None else logging.ERROR

        extra = {"event": _EVENT_RISK_REFUSED}
        extra.update(_common_fields(signal, self._pairs))
        extra["stage"] = label
        decision = assessment.decision
        rule = decision.rule if decision is not None else None
        if rule is not None:
            extra["rule_fired"] = rule.value
        extra["reason"] = assessment.reason
        _log.log(level, "Risk refused %s at %s", signal.symbol, label, extra=extra)


def _log_collaborator_failure(
    collaborator: str, signal: Signal, exc: Exception, pairs: Mapping[str, PairContext]
) -> None:
    """Report a collaborator that raised, naming which one it was."""
    extra: dict[str, object] = {"event": _EVENT_COLLABORATOR_FAILED}
    extra.update(_common_fields(signal, pairs))
    extra["collaborator"] = collaborator
    extra["error_type"] = type(exc).__name__
    extra["error"] = str(exc)
    _log.exception(
        "Collaborator %s failed for %s; continuing", collaborator, signal.symbol, extra=extra
    )


def _build_signal_handler(
    *,
    risk: RiskManager,
    intent_logger: IntentLogger,
    portfolio: Portfolio,
    pairs: Mapping[str, PairContext],
    executor: Dispatcher | None = None,
) -> SignalHandler:
    """The one handler registered on the engine: the adapter, and the chain.

    **The executor CHAINS AFTER the intent logger; it does not replace it.**
    The logger owns the whole ``risk_refused`` / ``intent_dispatched`` schema
    and records every assessment, approved or not -- including the ones the
    executor then refuses to dispatch. Replacing it would delete the only
    record of a refused signal, and the two answer different questions: what
    the risk layer decided, and what execution did about it. ``executor`` is
    optional so a caller that wants the decision path without dispatch -- every
    test of this chain that predates the executor -- gets exactly the old
    behaviour. It is typed as a
    :class:`~trading_bot.core.interfaces.Dispatcher`, which the live
    :class:`~trading_bot.execution.executor.OrderExecutor` satisfies structurally
    and a simulated executor can too (the owner's R-U).

    ``SignalHandler`` is a coroutine taking only a signal, while
    ``RiskManager.evaluate`` is synchronous and needs a portfolio. This closure
    is that adapter, and the only place the boot-snapshot portfolio is supplied.

    **It must never raise.** ``TradingEngine._emit`` catches with a bare
    ``except Exception`` and ``_log.exception`` and no structured fields, so
    anything escaping here becomes an unstructured traceback -- once per bar,
    forever, because the engine's consecutive-failure counter is fed from
    ``_evaluate`` and never from ``_emit``, so no pair would ever be
    quarantined. Each collaborator therefore gets its own ``try``, and its own
    name in the log line.

    **Bounded I/O, not none.** Handlers are awaited sequentially from
    ``_on_candle``, itself awaited from the provider's ``_notify`` on the
    stream's dispatch task, so handler latency is charged directly to the
    candle pipeline. The rule is a budget, not an abstinence: the pipeline must
    never be blocked by latency we do not bound ourselves. **This handler now
    awaits venue writes**: it calls ``executor.dispatch``, which may place an
    order list and, on an ambiguous outcome, leaves a record for the next bar to
    resolve. The bound is the executor's own
    :class:`~trading_bot.execution.dispatch_budget.DispatchBudget`, derived from
    ``risk.dispatch_deadline_s`` -- a budget it sets itself, which is what the
    rule above requires.
    """

    async def handle(signal: Signal, candle: Candle) -> None:
        try:
            assessment = risk.evaluate(signal, portfolio=portfolio)
        except Exception as exc:  # the handler must never raise; see the docstring
            _log_collaborator_failure(_COLLABORATOR_RISK, signal, exc, pairs)
            return

        try:
            await intent_logger.record(signal, assessment)
        except Exception as exc:  # the handler must never raise; see the docstring
            _log_collaborator_failure(_COLLABORATOR_INTENT_LOGGER, signal, exc, pairs)

        if executor is None:
            return
        try:
            await executor.dispatch(signal, assessment, candle)
        except Exception as exc:  # the handler must never raise; see the docstring
            _log_collaborator_failure(_COLLABORATOR_EXECUTOR, signal, exc, pairs)

    return handle


# --------------------------------------------------------------------------
# Boot steps
# --------------------------------------------------------------------------
def _require_live_connection_mode(settings: Settings) -> None:
    """Refuse a mode that has no composition root yet.

    Not a prohibition -- a statement about what exists. ``paper`` needs
    ``paper/simulator.py`` and ``backtest`` needs ``backtesting/engine.py``, and
    both are docstring-only stubs today.
    """
    if settings.mode.is_live_connection:
        return
    raise ConfigError(
        f"No composition root exists for mode '{settings.mode.value}' yet. live_system "
        "assembles the LIVE/TESTNET collaborators (REST client, market-data feed, risk "
        f"manager); '{settings.mode.value}' needs a simulator that is still a stub "
        "(paper/simulator.py, backtesting/engine.py). Run with mode 'testnet' to "
        "exercise this path."
    )


def _require_testnet_for_rate_override(settings: Settings) -> None:
    """Refuse ``exchange.testnet_commission_rate_override`` under any mode but ``testnet``.

    **M5o P171 (the second prompt of that number; H7 preparation).** The override replaces the
    venue's commission rate with an operator's, so that the netting paths of H4 run on a Testnet
    that charges nothing. On a real venue it would size every protective leg and every
    affordability check on a rate the venue does not charge, so it is refused there, before any
    lock, store read, client or venue call: pure, and the second thing ``live_system`` does.

    ``LIVE`` is the only other mode that reaches here (``PAPER`` and ``BACKTEST`` are refused by
    :func:`_require_live_connection_mode` first), and ``LIVE`` is refused at every entry point
    already; this is the second refusal, naming the key, so a config carrying the override cannot
    be pointed at a real venue by a mode change alone. The mode is read from ``settings`` and not
    from the config because ``BOT_MODE`` and the CLI override the config's.
    """
    override = settings.config.exchange.testnet_commission_rate_override
    if override is None or settings.mode is TradingMode.TESTNET:
        return
    raise ConfigError(
        "exchange.testnet_commission_rate_override is set to "
        f"{override} but the mode is '{settings.mode.value}': the override is for Testnet only, "
        "because a configured rate must never size an order on a venue that charges its own. "
        "Remove the key, or run with mode 'testnet'."
    )


def _restore_pending(state: store.PersistedState | None) -> tuple[Pending, ...]:
    """Map stored records back into the executor's own type, field for field.

    **The exact reverse of the forward mapping in :func:`live_system`**, and it
    lives here for the same reason that one does: ``CLAUDE.md`` has outer layers
    depend inward only, and the composition root is the single layer permitted
    to know both ``execution/`` and ``persistence/``. ``execution/`` imports no
    store, and ``persistence/`` imports no executor; the two types meet in this
    file and nowhere else.

    Pure, and takes the loaded state rather than reading it, so the mapping is
    exercisable without a file. ``None`` -- a first boot with no store -- maps
    to an empty tuple, which is the same value the executor defaults to.

    **What a restored record is NOT.** It is not evidence that anything rests
    at the venue; see :meth:`~trading_bot.execution.executor.OrderExecutor.__init__`.
    Nothing here queries, and nothing here decides.
    """
    if state is None:
        return ()
    return tuple(
        PendingClose(
            symbol=record.symbol,
            entry_bar_time=record.entry_bar_time,
            generation=record.generation,
            quantity=record.quantity,
        )
        if record.kind == "close"
        else PendingPlacement(
            symbol=record.symbol,
            entry_bar_time=record.entry_bar_time,
            generation=record.generation,
            quantity=record.quantity,
            entry_limit=record.entry_limit,
            stop_loss=record.stop_loss,
            take_profit=record.take_profit,
            protective_quantity=record.protective_quantity,
        )
        for record in state.pending
    )


def _restore_ledger(state: store.PersistedState | None) -> Ledger | None:
    """Map the stored ledger back into the domain's own type, field for field.

    The sibling of :func:`_restore_pending` and here for the identical reason:
    ``core/`` may not import ``persistence/``, so ``store.LedgerRecord`` and
    ``core.portfolio.Ledger`` -- two types carrying the same two fields -- meet
    in this file and nowhere else.

    **RESTORED UNCONDITIONALLY. No date filtering at boot**, and that is the
    ruling rather than an omission. A ledger dated yesterday is not stale data
    to be discarded: :func:`~trading_bot.core.portfolio._ledger_is_stale`
    already derives ``Decimal(0)`` for a prior day on the READ side, so an old
    ledger is harmless and self-correcting the moment it is read. Filtering it
    here would instead lose a SAME-DAY restart's accruals -- the amnesia this
    piece exists to end -- and would do so silently, because the discarded
    figure has no other record.

    Boot performs no write. The restored value is handed to
    :func:`_seed_portfolio` and the store is untouched until the first
    placement.

    ``None`` -- no store, or a store that has never accrued -- maps to ``None``,
    which is the same value ``Portfolio.ledger`` defaults to. **Absent, not
    zero:** a ``Ledger`` carrying ``Decimal(0)`` says accruals netted out on a
    day that was traded, and that is a different fact this mapping must not
    flatten.

    **``trades_count`` CROSSES HERE TOO, and it did not until C3.** The field
    was on the record and this mapping ignored it, so every restart reset the
    day's close count to zero while carrying its total across intact -- the
    total right and the count wrong, on the same object, from the same file.
    Nothing reported it because the domain's own default is ``0``.
    """
    if state is None or state.ledger is None:
        return None
    return Ledger(
        realised_pnl=state.ledger.realised_pnl,
        pnl_date=state.ledger.pnl_date,
        trades_count=state.ledger.trades_count,
    )


def _to_day_record(summary: DaySummary) -> store.DayRecord:
    """One completed day, domain shape into store shape.

    The outbound sibling of :func:`_restore_history` and the day-level twin of
    :func:`_to_record`. It lives here for the reason all of them do: ``core/``
    may not import ``persistence/``, so ``core.portfolio.DaySummary`` and
    ``store.DayRecord`` -- two frozen types carrying the same two fields under
    the same two names -- meet in this file and nowhere else.

    The field names were mirrored deliberately when ``DaySummary`` was written,
    which is what keeps this a rename of nothing.
    """
    return store.DayRecord(realised=summary.realised, trades_count=summary.trades_count)


class _UnrecordablePositionError(ValueError):
    """An open position whose list id cannot supply its record's ``generation``."""


def _to_position_record(position: Position) -> store.PositionRecord:
    """One open position into its store shape: what was REQUESTED, and nothing else.

    The position-level sibling of ``_to_record`` in :func:`live_system`, and
    here for the reason every mapping in this file is: ``core/`` may not import
    ``persistence/``, and ``persistence/`` may not import ``exchange/``, whose
    id parser this needs. The composition root is the one layer that knows all
    three.

    **``generation`` IS PARSED FROM OUR OWN LIST ID**, by the project owner's
    Q9 at M5l P78: ``Position`` carries no generation, and the list id it does
    carry was computed from one. ``entry_limit`` is ``entry_price``, which
    ``OrderExecutor._open_position`` sets from the requested limit.

    **Raises** :class:`_UnrecordablePositionError`, naming the defect, when the
    list id is absent, is not one of ours, or names another symbol. The caller
    decides what that costs; see :func:`_position_records`.
    """
    list_id = position.order_list_id
    if list_id is None:
        raise _UnrecordablePositionError("it carries no list client order id")
    parts = parse_list_client_order_id(list_id)
    if parts is None:
        raise _UnrecordablePositionError(f"its list client order id {list_id!r} is not ours")
    if parts.symbol != position.symbol:
        raise _UnrecordablePositionError(
            f"its list client order id {list_id!r} names {parts.symbol}, not {position.symbol}"
        )
    return store.PositionRecord(
        kind="position",
        symbol=position.symbol,
        entry_bar_time=position.entry_bar_time,
        generation=parts.generation,
        # R-OH: the record's quantity stays what was REQUESTED, the whole entry, so the
        # classifier's comparisons against a leg's `origQty` are unchanged; the position's
        # current quantity is the record's less what was sold in parts.
        quantity=position.quantity + position.exited_quantity,
        entry_limit=position.entry_price,
        stop_loss=position.stop_loss,
        take_profit=position.take_profit,
        # M5o P170 (H4, R-OI (2)): requested, so persisted; `None` is the whole quantity.
        protective_quantity=position.protective_quantity,
        # M5o P171 (R-OI-1 (4)): the residue is persisted; the held quantity is re-derived at boot.
        entry_dust=position.entry_dust,
        settlement=position.entry_settlement.value,
        settlement_attempts=position.entry_settlement_attempts,
        pending_booking=_to_booking_record(position.pending_booking),
        sale_settlement_attempts=position.sale_settlement_attempts,
        exited_quantity=position.exited_quantity,
        exited_net_quote=position.exited_net_quote,
        booked_exit_order_ids=position.booked_exit_order_ids,
        exited_cost=position.exited_cost,
        pending_parts=tuple(
            store.PendingPartRecord(
                order_id=part.order_id, quantity=part.quantity, net_quote=part.net_quote
            )
            for part in position.pending_parts
        ),
        entry_fees=(
            None
            if position.entry_fees is None
            else tuple(
                store.FeeRecord(amount=fee.amount, asset=fee.asset) for fee in position.entry_fees
            )
        ),
    )


def _to_booking_record(booking: PendingBooking | None) -> store.PendingBookingRecord | None:
    """A position's pending booking into its store shape: the sale's figures, flat.

    ``persistence/`` holds its own shapes, so the fee's amount and asset are written
    beside each other and nothing is converted: every amount is carried exactly.
    """
    if booking is None:
        return None
    settlement = booking.settlement
    return store.PendingBookingRecord(
        order_id=booking.order_id,
        quantity=booking.quantity,
        quote_total=booking.quote_total,
        total_source=booking.total_source,
        settlement=(
            None
            if settlement is None
            else store.SaleSettlementRecord(
                fee_amount=settlement.fee.amount,
                fee_asset=settlement.fee.asset,
                filled_at=settlement.filled_at,
                fill_count=settlement.fill_count,
            )
        ),
        order_created_at=booking.order_created_at,
    )


def _from_booking_record(record: store.PendingBookingRecord) -> PendingBooking:
    """The inverse of :func:`_to_booking_record`: the sale's figures back, exact."""
    settlement = record.settlement
    return PendingBooking(
        order_id=record.order_id,
        quantity=record.quantity,
        quote_total=record.quote_total,
        total_source=record.total_source,
        settlement=(
            None
            if settlement is None
            else SaleSettlement(
                fee=Fee(amount=settlement.fee_amount, asset=settlement.fee_asset),
                filled_at=settlement.filled_at,
                fill_count=settlement.fill_count,
            )
        ),
        order_created_at=record.order_created_at,
    )


def _closed_dust_records(
    portfolio: Portfolio, *, held: Sequence[store.DustCloseRecord] = ()
) -> tuple[store.DustCloseRecord, ...]:
    """The sub-step base this process's closes left, in the store's shape. M5o P172, R-OI-2 (2).

    ``Portfolio.closed_dust`` is appended by the ledger's own deleting methods and never pruned,
    so the file each save writes carries every one of them beside the executor's remainder dust
    and the list the file already held at boot. LIVE from the portfolio like the ledger, because
    a close goes through no writer of the root's.

    **``held`` is the list the caller already carries, and a record in it is not returned.** The
    boot's own save writes the sub-step dust of the exits it booked, and the closures are then
    seeded from that save, so the same record reaches them twice: once in the seed and once here.
    Equality is exact (a frozen model), and no two closes share a symbol, a bar and an instant.
    """
    return tuple(
        record
        for dust in portfolio.closed_dust
        if (
            record := store.DustCloseRecord(
                symbol=dust.symbol,
                entry_bar_time=dust.entry_bar_time,
                quantity=dust.quantity,
                reason=dust.reason,
                realised=dust.realised,
                closed_at=dust.closed_at,
            )
        )
        not in held
    )


def _fee_block_records(portfolio: Portfolio) -> tuple[store.FeeBlockRecord, ...]:
    """The portfolio's third-asset fee blocks in the store's shape, in symbol order. M5o P172.

    LIVE from the portfolio like the ledger, because a block is written by whichever path settles
    an entry (the executor, the driver, the boot) and none of them goes through a writer of the
    root's. A block this process never wrote and the file held at boot is restored into the
    portfolio first, so it rides every save and no save can clear one.
    """
    return tuple(
        store.FeeBlockRecord(symbol=symbol, asset=block.asset, entry_bar_time=block.entry_bar_time)
        for symbol, block in sorted(portfolio.fee_blocks.items())
    )


def _position_records(
    positions: Iterable[Position], *, reported: set[str]
) -> tuple[store.PositionRecord, ...]:
    """The records of every position given, SKIPPING one that cannot have a record.

    **SKIP, NEVER FAIL THE SAVE** -- the project owner's ruling R-B at M5l P79
    (``M5l-118``). ``Position.order_list_id`` is optional and is filled from
    the venue's echo of our list id; a ``None`` has never been observed. A
    failed save would be the costlier answer: every writer serialises every
    open position, so one unrecordable position would refuse the ``CLOSE``'s
    record write -- blocking its exit -- and every entry and ledger write with
    it. Skipped, the position trades and exits normally and loses only its
    durability, which is where every position stood before C30.

    **ONE ``CRITICAL`` PER SYMBOL PER PROCESS.** ``reported`` is owned by the
    caller, which is the composition root, and one root runs per process. Every
    save serialises every open position, so logging per save would repeat the
    same line on every write for the position's lifetime.

    A held position is an open position and keeps its record (the owner's
    Q5(b)): nothing here reads ``settlement_hold``.
    """
    records: list[store.PositionRecord] = []
    for position in positions:
        try:
            records.append(_to_position_record(position))
        except _UnrecordablePositionError as exc:
            if position.symbol in reported:
                continue
            reported.add(position.symbol)
            _log.critical(
                "%s: this open position has NO durable record, because %s. It trades "
                "and exits normally, and it will not survive a restart.",
                position.symbol,
                exc,
                extra={
                    "event": _EVENT_POSITION_UNRECORDED,
                    "symbol": position.symbol,
                    "defect": str(exc),
                    "list_client_order_id": position.order_list_id,
                },
            )
    return tuple(records)


def _restore_history(state: store.PersistedState | None) -> dict[date, DaySummary]:
    """Completed days from the store, back into the domain's own type.

    **RESTORED IN FULL, WITH NO PRUNE AND NO DATE FILTER**, for the reason
    :func:`_restore_ledger` applies none either. The bound is the DOMAIN's and
    is applied at the roll -- see ``core.portfolio._pruned_history`` -- so
    trimming here would drop days the portfolio would then re-add from nothing,
    or worse, drop them permanently on a file the domain never re-derives.

    An empty mapping is returned for an absent store, which is what
    :attr:`Portfolio.daily_history` defaults to anyway. There is no
    absent-versus-empty distinction to preserve here: a day appears only when
    it ENDS with a booking in it, so "no completed days" and "no file" are the
    same fact about history and are not the same fact about the ledger.
    """
    if state is None:
        return {}
    return {
        day: DaySummary(realised=record.realised, trades_count=record.trades_count)
        for day, record in state.daily_history.items()
    }


def _restore_lifetime(state: store.PersistedState | None) -> Money | None:
    """The lifetime accumulator from the store, preserving ABSENT versus ZERO.

    **NOT A BARE PASSTHROUGH, and the reason is the same one
    :func:`_restore_ledger` states for the ledger itself: absent is not zero.**
    ``None`` means no day has ever rolled -- the bot has not yet completed a UTC
    day with a booking in it. ``Decimal(0)`` means days HAVE rolled and their
    realised totals netted out to nothing. Those are different facts about the
    account, and a mapping that flattened either into the other would report a
    bot that has never closed a day as one that closed several and broke even.

    Written as an explicit function rather than ``state.lifetime_realised`` at
    the call site so the distinction has somewhere to be stated and something
    to fail. A passthrough expression carries the same value and documents
    nothing, and the next hand to touch it has no reason not to write
    ``or Decimal(0)``.
    """
    if state is None:
        return None
    return state.lifetime_realised


def _pair_timeframes(settings: Settings) -> dict[str, str]:
    """Map each enabled symbol to its timeframe, refusing a duplicate symbol.

    ``RiskManager`` keys its pair contexts by **symbol alone**, with the
    timeframe inside the value, while the engine keys by ``(symbol, timeframe)``.
    Config permits the same symbol on two timeframes, so a plain dict
    comprehension would drop one -- last write wins, no error -- and the manager
    would then compute ATR for both engine pairs off whichever timeframe
    survived. Wrong stops, silently, on a green gate.

    An empty result is refused here too. ``TradingEngine.start`` already rejects
    it -- correctly, since a directly-constructed engine with no strategies is a
    programming error -- but it does so with a bare ``ValueError``, several steps
    later, after a REST client and a WebSocket are already open. ``ValueError``
    is not a :class:`~trading_bot.core.exceptions.TradingBotError`, so it escapes
    ``main``'s handler as a traceback rather than a message. Refusing at the root
    is the same answer delivered earlier, in the vocabulary the operator can act
    on: it names ``config.yaml``. That guard stays where it is; this one is not a
    replacement for it.

    Pure, and run before any network call, so a config mistake costs no round
    trip.
    """
    configured = settings.config.trading.pairs
    enabled = settings.config.trading.enabled_pairs
    if not enabled:
        # Worth distinguishing: "you wrote no pairs" and "you disabled the ones
        # you wrote" look identical from the engine but need opposite fixes, and
        # the second is the one an operator hits after toggling a pair off to
        # debug something and forgetting to toggle it back.
        detail = (
            f"all {len(configured)} configured pair(s) have enabled: false"
            if configured
            else "trading.pairs is empty"
        )
        raise ConfigError(
            f"No enabled trading pairs: {detail}. The bot would connect to the "
            "exchange, seed nothing, and sit silent. Add a pair under "
            "trading.pairs in config.yaml, or set enabled: true on one that is "
            "already there."
        )

    timeframes: dict[str, str] = {}
    for pair in enabled:
        existing = timeframes.get(pair.symbol)
        if existing is not None:
            raise ConfigError(
                f"{pair.symbol} is enabled on two timeframes ({existing} and "
                f"{pair.timeframe}). The risk manager keys its pair context by symbol "
                "alone, so one would silently displace the other and both engine pairs "
                "would size and stop off a single timeframe's ATR. Enable one timeframe "
                f"per symbol in config.yaml, or remove one of the {pair.symbol} entries."
            )
        timeframes[pair.symbol] = pair.timeframe
    return timeframes


async def _prime_pairs(
    client: ExchangeClient, timeframes: Mapping[str, str]
) -> dict[str, PairContext]:
    """Fetch exchange filters for every distinct symbol, once each.

    One round trip per **symbol**, not per pair: ``get_symbol_info`` is memoised
    per client instance on a symbol key. A symbol the exchange does not know
    raises here, at boot, rather than on the first signal hours later.
    """
    pairs: dict[str, PairContext] = {}
    for symbol, timeframe in timeframes.items():
        symbol_info = await client.get_symbol_info(symbol)
        pairs[symbol] = PairContext(timeframe=timeframe, symbol_info=symbol_info)
    return pairs


def _require_one_quote_asset(pairs: Mapping[str, PairContext], quote_asset: str) -> None:
    """Refuse the boot when an enabled pair is quoted in another asset (P-3g).

    **One quote asset, because three things assume it and none checks.** The
    portfolio holds ONE quote balance, ``Portfolio.quote_asset``. Settlement
    subtracts a fee from a quote total only if the fee is in that asset
    (``settle_exit``'s ``quote_asset`` argument and ``close_position``'s fee
    guard), sizing divides ``equity`` -- a figure in that asset -- by a price,
    and ``Portfolio.equity`` adds ``free_quote`` to ``quantity x mark``. A pair
    quoted in EUR on a USDT portfolio would pass every one of them: the
    arithmetic is ``Decimal`` against ``Decimal``, so it succeeds silently and
    books a plausible number in the wrong currency, which is the class of error
    the money rule exists to prevent one level down.

    **At the boot, not at config load, because the quote asset is not known
    there.** ``config.yaml`` carries a symbol such as ``BTCEUR``, and only the
    venue's own ``exchangeInfo`` says what it is quoted in; guessing it from the
    symbol's suffix would be writing a second source of truth. So this runs on
    what :func:`_prime_pairs` fetched, immediately after it and ahead of every
    other venue call and of everything that reads the store against the venue.
    The boot makes no venue write at all -- every order is the executor's, on a
    candle -- so "before any write" holds with every boot step still to come.

    Compared against ``trading.base_currency``, upper-cased on both sides: that
    is the value :func:`_seed_portfolio` puts on the portfolio, which does not
    exist yet at this point in the boot. A pair on a symbol not enabled is never
    primed and so never refused; disabling it is the remedy the message names.

    :raises ConfigError: any primed pair's venue-reported quote asset differs.
    """
    wanted = quote_asset.upper()
    foreign = {
        symbol: context.symbol_info.quote_asset.upper()
        for symbol, context in pairs.items()
        if context.symbol_info.quote_asset.upper() != wanted
    }
    if not foreign:
        return
    detail = ", ".join(f"{symbol} (quote asset {asset})" for symbol, asset in foreign.items())
    raise ConfigError(
        f"Enabled pair(s) {detail} are not quoted in the portfolio's quote asset, "
        f"{wanted} (trading.base_currency). Settlement, sizing and fees assume one "
        "quote asset, so a pair quoted in another would be booked, sized and netted in "
        "the wrong currency without any error. Disable the pair(s) in config.yaml, or "
        "set trading.base_currency to the asset they are quoted in."
    )


def _seed_portfolio(
    balances: Sequence[Balance],
    *,
    quote_asset: str,
    ledger: Ledger | None = None,
    daily_history: dict[date, DaySummary] | None = None,
    lifetime_realised: Money | None = None,
) -> Portfolio:
    """Build the boot-snapshot portfolio from the account's quote balance.

    **``ledger`` is the ONE field that does NOT come from the venue**, and that
    asymmetry is the whole of why it is a parameter. Free balance, positions
    and unmanaged holdings are all re-derivable from the account at boot;
    realised P&L is not, because no trade-history method is declared on the
    port and attributing P&L needs entry prices of positions that no longer
    exist. It is therefore the only thing a restart genuinely forgets, and the
    only reason the store holds it.

    (ANNOTATED AT M5l P83, C33: the store also holds one record per open
    position now, requested values only, which boot resolves against the venue
    before anything reads it (P-3k). What survives: the ledger is still the one
    FIGURE the venue cannot re-supply, and the records carry no figure at all.)

    Defaulting to ``None`` keeps every caller that predates the restore
    unchanged, and ``None`` is what ``Portfolio.ledger`` defaults to anyway --
    absent, meaning nothing has ever been booked.

    **Takes a snapshot rather than reading one, and shares it with
    :func:`_snapshot_unmanaged_holdings`.** The boot reads ``get_balances`` once
    and hands the same sequence to both. Two reads is not merely a wasted round
    trip: a balance moving between them would leave the seeded portfolio and the
    unmanaged-holdings snapshot describing **different accounts**, and every
    equity figure derived afterwards would be a blend of two instants. One read
    makes that unrepresentable rather than unlikely.

    That also makes this function pure -- no client, no I/O, no await -- so the
    quote-matching rules below can be exercised against a list of balances.

    From the exchange, never from config: both ``initial_balance`` fields are
    ``float`` *and* belong to backtest/paper, so that route is dead twice over.
    ``Balance.free`` is already ``Money``, parsed from the wire string with
    ``Decimal(str(...))``, so this opens no new float boundary.

    (ANNOTATED AT M5m P105, C1: *"both ``initial_balance`` fields are ``float``"* is
    no longer true of ``BacktestConfig.initial_balance``, which is ``Decimal`` from
    load. What survives: the route is still dead, since neither field belongs to a
    live account, and ``PaperTradingConfig.initial_balance`` is still ``float``.)

    Both sides are upper-cased before matching, here rather than upstream.
    ``base_currency`` does carry a validator -- ``TradingConfig._upper`` in
    ``config/models.py``, a ``field_validator`` that upper-cases it at parse --
    so the value arriving here is normalised already. That is defence in depth
    and not the reason this is correct.

    **This paragraph used to assert that no such validator existed. That was
    FALSE, and it carried no weight**, which is worth separating: the conclusion
    was never "no validator exists" but "this code is correct STANDING ALONE",
    and not depending on a validator two layers away is exactly what that means.
    ``TradingConfig._upper``'s own docstring says the same thing from the other
    side -- *"The composition root normalises both sides itself and does not
    depend on this -- correctness there must not rest on a validator two layers
    away."* So the two files agreed on the substance while disagreeing on the
    fact.

    This function remains ``base_currency``'s only consumer: ``live_system``
    reads it once to pass it here, and nothing else in ``src/`` touches it. The
    **normalised** form is what lands on the portfolio, because it is
    interpolated into refusal messages and future code will compare against it.

    (ANNOTATED AT M5l P88, C40, P-3g: *"``base_currency``'s only consumer"* is
    no longer true. ``live_system`` reads it a second time, earlier in the boot, to
    pass it to :func:`_require_one_quote_asset`, which compares it against every
    primed pair's venue-reported quote asset. Both consumers normalise it
    themselves, as this paragraph requires. What survives: this function is
    still the only one that puts it on the portfolio.)

    ``get_balances`` returns every asset including zero balances, so an absent
    entry means genuinely absent -- a configured quote asset the account does not
    hold -- and refuses the boot. A zero balance is a valid, non-refusing state.
    """
    normalised = quote_asset.upper()
    for balance in balances:
        if balance.asset.upper() == normalised:
            # ONE CONSTRUCTION, not construct-then-assign. `Portfolio` carries
            # `validate_assignment=True`, so seeding the ledger afterwards
            # would be a second validated write and would leave the object
            # briefly existing without the record it is supposed to boot with.
            # C3 added two more restored fields and they go into this SAME
            # call for that reason -- three restored values assigned after
            # construction would be three such windows instead of one.
            #
            # `daily_history` is normalised to `{}` here rather than passed
            # through: the field carries a dict FACTORY default, so `None` is
            # not a value it accepts. `lifetime_realised` passes through
            # untouched because `None` IS one of its values -- never accrued,
            # as distinct from accrued to zero.
            return Portfolio(
                quote_asset=normalised,
                free_quote=balance.free,
                ledger=ledger,
                daily_history=daily_history if daily_history is not None else {},
                lifetime_realised=lifetime_realised,
            )
    raise ConfigError(
        f"trading.base_currency is {quote_asset!r} but the account reports no "
        f"{normalised} balance entry. get_balances() returns every asset, including "
        "zero balances, so an absent entry means the exchange does not recognise "
        "this asset for this account -- check base_currency in config.yaml against "
        "the environment the credentials belong to."
    )


async def _snapshot_unmanaged_holdings(
    client: ExchangeClient,
    *,
    balances: Sequence[Balance],
    pairs: Mapping[str, PairContext],
    portfolio: Portfolio,
) -> None:
    """Record material base holdings the account had before this bot started.

    **``balances`` is the boot's single account read, shared with
    :func:`_seed_portfolio`.** This function used to take its own, and the two
    reads could disagree if a balance moved between them -- leaving the seeded
    portfolio and this snapshot describing different accounts. The ``client`` is
    still needed, for the per-asset ticker below.

    **Counted toward equity, never adopted as positions.** Adopting would give
    a holding no entry price, no stop and no requested protection -- the
    terminal stopless state, manufactured at every boot -- and would eventually
    have the bot sell an asset a human bought. Ignoring them is worse:
    ``has_position`` would be ``False`` whatever the account holds, so a ``BUY``
    would pass ``ALREADY_IN_POSITION`` and pyramid onto the holding, sized
    against an equity that excludes the thing it is adding to.

    **Priced over REST, deliberately.** The provider exists to serve the live
    path and its buffers are empty until ``start()``, which runs after the
    composition root has yielded -- so ``last_candle`` has nothing at boot. One
    read-only ticker per candidate asset costs a round trip and keeps this
    entire step ahead of any socket, which is where the other four boot
    refusals live.

    **Taken before any ``Position`` exists, and that timing is the argument.**
    Measuring unmanaged base later would count base held by positions the bot
    opened: ``equity`` would double-count it and the refusal would mislabel,
    reporting an unmanaged holding where the truth is ``ALREADY_IN_POSITION``.

    **ANNOTATED AT M5l P81 (C32a): "before any ``Position`` exists" IS NO
    LONGER TRUE.** P-3k's boot resolution runs first and may restore positions
    from the store. The argument survives by an exclusion instead of by
    timing: a symbol the portfolio already holds a position on is skipped
    here, so its base is counted once, by the position (I5).

    ``total`` and ``free`` answer different questions and both are used.
    Equity asks what the account **owns**, so the recorded quantity is ``total``
    -- locked base is owned, and excluding it understates the denominator every
    sizing decision divides by. Materiality asks whether this is **dust**, and
    dust is defined by sellability: a holding worth less than ``min_notional``
    cannot be sold at all. Locked base is not sellable, so only ``free`` counts
    toward clearing that threshold. The asymmetry is safe both ways -- a holding
    whose free portion is dust does not block the symbol, which is right,
    because the locked portion is committed to somebody else's resting order.
    """
    quote = portfolio.quote_asset
    # Base asset -> the symbol that prices it, restricted to pairs quoted in the
    # portfolio's currency: a BTCEUR pair cannot value a BTC holding for a
    # USDT-denominated account. Two enabled pairs sharing a base asset *and* the
    # quote asset would let the last one win here; the exchange does not offer
    # such a duplicate, and `_pair_timeframes` already refuses duplicate symbols.
    #
    # ANNOTATED AT M5l P88 (C40, P-3g): the restriction below excluded a pair
    # quoted elsewhere SILENTLY, and nothing refused one. From C40 the boot
    # refuses such a pair before it reaches here (`_require_one_quote_asset`),
    # so the filter excludes nothing on a booted system and stays as defence in
    # depth. What survives: the reason the restriction is correct.
    by_base = {
        context.symbol_info.base_asset: symbol
        for symbol, context in pairs.items()
        if context.symbol_info.quote_asset == quote
    }

    # Collected, then reported ONCE below. Per-asset WARNING lines put 501 of
    # them into run 2's 609-line log -- 82.3% of the run, and 501 of its 503
    # WARNING lines -- so a B2 block line would have sat among them at an
    # adjacent level, and the silence-as-pass check B2 relies on was unreadable
    # (`M5g-080`, `M5g-076`).
    excluded: list[str] = []

    for balance in balances:
        asset = balance.asset.upper()
        # The quote asset is already `free_quote`; counting it here would
        # double it into equity outright.
        if asset == quote or balance.total <= 0:
            continue

        symbol = by_base.get(asset)
        if symbol is None:
            excluded.append(asset)
            # DEBUG, not WARNING, and the QUANTITY is why this detail is worth
            # keeping but not worth announcing. This branch runs precisely
            # because no enabled pair quoted in `quote` prices the asset, so
            # the amount cannot be valued here at all: 501 such quantities
            # cannot be summed and do not bound the equity error. The ASSET
            # NAME is the half an operator can act on -- it says what to enable
            # -- so the full list stays available under `logging.level: DEBUG`
            # rather than being sampled into the summary, where an arbitrary
            # five of five hundred would read as the whole set.
            _log.debug(
                "%s: holding of %s is EXCLUDED FROM EQUITY -- no enabled %s pair, so it "
                "cannot be priced. Equity is understated by its value.",
                asset,
                balance.total,
                quote,
            )
            continue
        if symbol in portfolio.positions:
            # RESTORED AT BOOT (P-3k, I5). Its base belongs to the position, and
            # counting it again here would double it into equity and block a
            # symbol the bot is managing.
            continue

        price = (await client.get_ticker(symbol)).last
        if balance.free * price < pairs[symbol].symbol_info.min_notional:
            continue  # dust: too small to sell, so it must not block the pair

        portfolio.unmanaged_holdings[symbol] = balance.total
        # WARNING, once, at boot -- never CRITICAL. This is an ordinary state of
        # a shared account and will be true on many boots; escalating it would
        # train an operator to skim the level that carries the one condition
        # nothing can resolve.
        _log.warning(
            "%s: the account held %s %s at boot that this bot did not open. It is counted "
            "toward equity and THE BOT WILL NOT TRADE OR SELL IT. Entries on %s are "
            "excluded while it remains.",
            symbol,
            balance.total,
            asset,
            symbol,
        )

    # ONE line, and only when there is something to say. A line reporting zero
    # exclusions would fire on every healthy boot forever, which is the banner
    # this collapse exists to remove rather than relocate -- and it is the same
    # silence-as-pass convention the B2 scan beside it already uses.
    #
    # WARNING and NOT downgraded, deliberately. On a faucet-funded Testnet
    # account this fires every boot and looks structural; on a live account it
    # fires only when the operator holds something the bot cannot price, which
    # is genuinely exceptional. Lowering the level to suit the development
    # environment would hide a real degradation in the one that matters --
    # equity is the denominator of every sizing decision AND of the daily-loss
    # threshold. The volume was the defect; the level was not.
    #
    # **NO ASSET NAME CROSSES THIS LINE**, which is what makes it unbreakable by
    # a name like `这是测试币` -- measured on this account in run 2. Only a count
    # and the quote asset appear, both plain types the `extra=` whitelist admits.
    if excluded:
        _log.warning(
            "%d asset(s) are EXCLUDED FROM EQUITY -- no enabled %s pair prices them, so "
            "equity is UNDERSTATED by their combined value, which cannot be computed here. "
            "Set logging.level to DEBUG for the per-asset list.",
            len(excluded),
            quote,
            extra={
                "event": _EVENT_BOOT_EXCLUDED,
                "excluded_count": len(excluded),
                "quote_asset": quote,
            },
        )


# --------------------------------------------------------------------------
# The root
# --------------------------------------------------------------------------
#: List statuses from which nothing further can happen. **A BLACKLIST, and it
#: is deliberately NOT ``resolution._is_live``.**
#:
#: That helper is a WHITELIST of live states (``EXECUTING``, ``EXEC_STARTED``),
#: so a status nobody has classified reads as *terminal* -- the permissive
#: direction, which is right for its caller: ``resolve_placement`` asks *"did my
#: write land and is it working"*, and answering "not live" costs a re-query.
#:
#: This asks the opposite question -- *"is it safe to trade this symbol"* -- and
#: under fail-closed an unrecognised status must BLOCK. So the default has to
#: invert, and the only way to invert it is to test TERMINAL rather than negate
#: LIVE. ``_is_live`` is not reused and not changed: it has other callers whose
#: direction is correct for them.
#:
#: Two definitions answering opposite questions with opposite defaults, on
#: purpose. Neither is a copy of the other.
_TERMINAL_LIST_STATUSES = frozenset({"ALL_DONE", "REJECT"})


async def _read_order_lists(client: ExchangeClient) -> list[OrderList] | TradingBotError:
    """The boot's ONE ``get_all_order_lists``, or the error that stopped it.

    Read once and handed to both of its consumers -- P-3k's resolution and
    :func:`_snapshot_live_order_lists` -- so they cannot disagree about which
    lists exist. A failure is returned rather than raised because the two
    consumers answer it differently: the resolution refuses the boot (Q6(a)),
    the snapshot blocks every symbol.
    """
    try:
        return await client.get_all_order_lists()
    except TradingBotError as exc:
        return exc


async def _watermark_loop(
    save: Callable[[], None],
    *,
    clock: Callable[[], datetime],
    sleep: Callable[[float], Awaitable[None]],
    interval_s: float,
    last: datetime | None,
) -> None:
    """Write the state at least every ``interval_s``, for ever, until cancelled. R-OG-2 (b).

    **THE WATERMARK IS ``PersistedState.saved_at``**, which ``store.save`` stamps on every
    write; the boot scan lists orders created since it. Every real save moves it, so a run that
    trades keeps it fresh. A QUIET run writes nothing, so without this a three-day run with no
    trade leaves the file three days old and the next boot scans three days (``M5o-144``).
    This is the writer: ``save`` is the same call every other persistence site makes (the
    pending set read from the executor, the ledger, history, positions and orphan sales read
    LIVE), so the watermark never writes a thinner file than a trade would.

    ``last`` is the file's ``saved_at`` at boot, or ``None`` when it has none: if the file is
    already an interval old the first save is immediate, which is what advances the watermark
    after a long gap. **A failed save never ends the loop:** it is a WARNING and is retried
    after :data:`_WATERMARK_RETRY_S`, and ``last`` does not move, so no failure can make the
    watermark LOOK newer than it is. ``sleep`` and ``clock`` are injected so a test runs three
    days in a moment. A timer and not a candle subscriber, because the candle handlers' order
    is pinned (reconciler, executor, engine) and a dead feed must not be able to stop the
    watermark from being written.
    """
    while True:
        wait = 0.0 if last is None else interval_s - (clock() - last).total_seconds()
        if wait > 0:
            await sleep(wait)
        try:
            save()
        except Exception as exc:  # the loop must outlive one failed write
            _log.warning(
                "The scan watermark could not be saved; retrying",
                extra={
                    "event": _EVENT_WATERMARK_FAILED,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                    "retry_s": _WATERMARK_RETRY_S,
                },
            )
            await sleep(_WATERMARK_RETRY_S)
            continue
        last = clock()


async def _commission_refresh_loop(
    book: CommissionRateBook,
    *,
    sleep: Callable[[float], Awaitable[None]],
    interval_s: float,
) -> None:
    """Refresh the commission rates every ``interval_s``, for ever, until cancelled. R-OI-1 (2).

    **THE ONLY CALLER OF ``refresh_if_due``, AND IT IS A TIMER ON PURPOSE.** The owner ruled that
    the refresh *"runs only on the timer task, off every dispatch path, so it needs no
    coherence-validator term; any dispatch path awaiting it is a defect"*. A candle handler that
    awaited it would charge up to two calls' worth of latency to the candle pipeline once an hour;
    this task charges it to nobody. The book is read by the executor synchronously
    (``rate_for``), so a refresh in flight never delays a dispatch. ``sleep`` is injected so a
    test runs a day in a moment. The book never raises; the ``try`` is a second line, because a
    loop that dies silently is how a rate goes stale with no alarm to say so.
    """
    while True:
        await sleep(interval_s)
        try:
            await book.refresh_if_due()
        except Exception as exc:  # the loop must outlive one failed refresh
            _log.error(
                "The commission-rate refresh loop caught an unexpected failure",
                extra={
                    "event": _EVENT_COMMISSION_LOOP_FAILED,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )


async def _base_reconcile_loop(reconciler: BaseReconciler, *, interval_s: float) -> None:
    """Compare the venue's base with the books hourly and after each exit, until cancelled. R-OI (5).

    **A TIMER TASK, SO NO DISPATCH PATH AWAITS IT.** ``reconciler.wait`` returns when the interval
    passes (``"hourly"``) or when a booking asked for a check (``"exit"``, set by the portfolio's
    exit listener, which only sets a flag). The check reads balances and logs; it never writes and
    never acts on what it finds. The ``try`` is a second line: ``check`` handles a failed read
    itself, and a loop that dies silently is a comparison nobody runs and nobody is told is missing.
    """
    while True:
        trigger = await reconciler.wait(interval_s)
        try:
            await reconciler.check(trigger)
        except Exception as exc:  # the loop must outlive one failed check
            _log.error(
                "The base reconciliation loop caught an unexpected failure",
                extra={
                    "event": _EVENT_BASE_LOOP_FAILED,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )


def _scan_windows(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """``[start, end]`` cut into pieces the venue's 24-hour limit on ``allOrders`` accepts."""
    windows: list[tuple[datetime, datetime]] = []
    cursor = start
    while cursor < end:
        piece_end = min(cursor + _ORPHAN_SCAN_WINDOW, end)
        windows.append((cursor, piece_end))
        cursor = piece_end
    return windows


class _ScanPagingError(Exception):
    """One window of the boot's listing could not be read completely. R-OG-2 (c).

    Carries the calls spent on it, so the scan's count is honest on a refusal, and the reason
    in words an operator can act on. It is raised inside this module and turned into the
    boot-refusing ``ConfigError`` by :func:`_scan_orphan_sales`.
    """

    def __init__(self, reason: str, calls: int) -> None:
        super().__init__(reason)
        self.reason = reason
        self.calls = calls


def _order_id_key(order: Order) -> tuple[int, int, str]:
    """Ascending numeric order id; a non-numeric id (a test's) sorts after the numeric ones."""
    return (0, int(order.order_id), "") if order.order_id.isdigit() else (1, 0, order.order_id)


async def _list_window(
    client: ExchangeClient,
    symbol: str,
    window_start: datetime,
    window_end: datetime,
    *,
    deadline_s: float,
) -> tuple[list[Order], int]:
    """Every order created in ``[window_start, window_end]``, paged by order id. R-OG-2 (c).

    The first page is the windowed query at the venue's limit. A FULL page is not an error:
    it is continued with ``from_order_id`` set to the last id plus one and NO times (the
    combination with a window is not documented as supported, ``M5o-146``), collecting until
    a short page or the first order created after the window's end (ids ascend with creation
    time, DOCUMENTED). Returns the orders and the calls spent. **PAGING FAILS** -- and raises
    :class:`_ScanPagingError` -- on a failed call, on a continuation whose first id does not
    exceed the id it was asked from, on ids that do not strictly ascend or are not numeric
    (checked wherever a cursor depends on them: a full page and every continuation), and on
    more than :data:`_ORPHAN_SCAN_MAX_PAGES` pages. Each is a window whose completeness cannot
    be vouched for, and the caller refuses the boot.
    """
    orders: list[Order] = []
    calls = 0
    previous_last: int | None = None
    page: list[Order] = []
    while True:
        if calls >= _ORPHAN_SCAN_MAX_PAGES:
            raise _ScanPagingError(
                f"more than {_ORPHAN_SCAN_MAX_PAGES} pages for one window, so it cannot be "
                "vouched for",
                calls,
            )
        calls += 1
        try:
            if previous_last is None:
                page = await client.get_all_orders(
                    symbol,
                    start_time=window_start,
                    end_time=window_end,
                    limit=_ORPHAN_SCAN_LIMIT,
                    timeout_s=deadline_s,
                    attempts=1,
                )
            else:
                page = await client.get_all_orders(
                    symbol,
                    from_order_id=str(previous_last + 1),
                    limit=_ORPHAN_SCAN_LIMIT,
                    timeout_s=deadline_s,
                    attempts=1,
                )
        except TradingBotError as exc:
            raise _ScanPagingError(
                f"page {calls} failed ({type(exc).__name__}: {exc})", calls
            ) from exc
        # The shape of the ids matters only where a CURSOR depends on it: a full page (its last
        # id is the next request) and every continuation. A short first page is the whole
        # window whatever order it came in, so it is not held to the cursor's rules.
        ids: list[int] = []
        if previous_last is not None or len(page) >= _ORPHAN_SCAN_LIMIT:
            if not all(order.order_id.isdigit() for order in page):
                raise _ScanPagingError(f"page {calls} holds a non-numeric order id", calls)
            ids = [int(order.order_id) for order in page]
            if any(later <= earlier for earlier, later in itertools.pairwise(ids)):
                raise _ScanPagingError(f"page {calls} does not ascend by order id", calls)
            if previous_last is not None and ids and ids[0] <= previous_last:
                raise _ScanPagingError(
                    f"page {calls} did not advance past order id {previous_last}", calls
                )
        past_the_end = False
        for order in page:
            if previous_last is not None and (
                order.created_at is not None and order.created_at > window_end
            ):
                past_the_end = True
                break
            orders.append(order)
        if past_the_end or len(page) < _ORPHAN_SCAN_LIMIT:
            return orders, calls
        previous_last = ids[-1]


async def _scan_orphan_sales(
    client: ExchangeClient,
    *,
    restored: store.PersistedState | None,
    symbols: Collection[str],
    now: datetime,
    deadline_s: float,
) -> tuple[store.OrphanSaleRecord, ...]:
    """The boot's listing of its own recent orders: a filled SELL of ours that no record accounts for. R-OG-1 (b).

    **WHAT IT FINDS.** For every enabled pair, every order the venue lists as created since
    the file was last SAVED (``saved_at``, schema 5), in windows of at most 24 hours, that is
    a SELL, executed something, and carries one of OUR identifiers: a close sell, or a
    protective leg. **Recognised by PARSING with the ``exchange/ids`` parsers, never by
    prefix** -- ``tb1-garbage`` passes ``startswith("tb1-")`` and fails the parser -- so a
    sale without our ids (``clear_testnet_holdings``, a human) is ignored by design.

    **ACCOUNTED FOR is BY SALE ORDER ID, and every filled SELL of ours maps to exactly one
    record or is an orphan** (R-OG-2 (d)). A record claims a sale outright by the order id it
    carries: a held orphan, or a pending booking. A position record or a pending record
    carries no sale id, so it holds SLOTS for the client ids it derives (the close sell and
    the two protective legs), and each slot absorbs ONE sale: the lowest-numbered filled SELL
    carrying that id. A second sale carrying an already-absorbed id has no record left to
    speak for it and is an ORPHAN, flagged by its own order id. (Until P165 a record of the
    same symbol and entry bar spoke for EVERY sale of its ids, so a second sale of a recorded
    position was never flagged: ``M5o-130``.) Which of two sales sharing a derived id is the
    record's own cannot be read from the listing, so the lowest id is taken as its own and the
    operator is given the other (``M5o-147``). An orphan is one ``CRITICAL`` and one
    ``OrphanSaleRecord``, held for the operator, blocking nothing, and not reported again at
    the next boot because it is then in the file.

    **PAGING FAILS, NOT FILLS** (R-OG-2 (c)). A window that comes back full is continued by
    order id (:func:`_list_window`) and is not an error. **A READ THAT FAILS REFUSES THE
    BOOT** (the Q6(a) family), and so does a page that does not advance, ids that do not
    ascend, or a window of more than :data:`_ORPHAN_SCAN_MAX_PAGES` pages: losing the window
    is the one error that cannot be undone, because the next save moves ``saved_at`` past it.
    A file with no ``saved_at`` -- every file written before schema 5 -- has no window to
    read, so the scan is skipped, once, and says so. **Weight (DOCUMENTED): 20 per call**,
    one call per pair per window plus one per extra page.
    """
    if restored is None or restored.saved_at is None:
        _log.info(
            "Boot scan for orphan sales skipped: the store holds no save time to start the window",
            extra={"event": _EVENT_ORPHAN_SCAN_SKIPPED, "reason": "no_saved_at"},
        )
        return ()
    windows = _scan_windows(restored.saved_at, now)
    seen: dict[str, Order] = {}
    failed: list[str] = []
    calls = 0
    pages = 0
    for symbol in sorted(symbols):
        for window_start, window_end in windows:
            try:
                listed, used = await _list_window(
                    client, symbol, window_start, window_end, deadline_s=deadline_s
                )
            except _ScanPagingError as exc:
                calls += exc.calls
                failed.append(
                    f"  {symbol}, {window_start.isoformat()} to {window_end.isoformat()}: "
                    f"{exc.reason}"
                )
                continue
            calls += used
            pages += used - 1
            for order in listed:
                seen.setdefault(order.order_id, order)
    if failed:
        raise ConfigError(
            "the boot could not list its own recent orders, so a sale of this bot's that no "
            "record accounts for cannot be ruled out. Refusing rather than guessing:\n"
            + "\n".join(failed)
            + "\nNothing on disk was changed; restart once the venue can be read."
        )
    held_ids = {orphan.order_id for orphan in restored.orphan_sales}
    booked_ids = {
        record.pending_booking.order_id
        for record in restored.positions
        if record.pending_booking is not None
    }
    # R-OG-2 (d): the slots. Each record that carries no sale id holds the client ids it
    # derives, and a set holds each once, so a position and its own pending close share the
    # close sell's slot and neither can absorb two sales.
    free_slots: set[str] = set()
    for held in (*restored.positions, *restored.pending):
        free_slots.add(
            derived_close_id(held.symbol, held.entry_bar_time, generation=held.generation)
        )
        for leg in (OrderListLeg.STOP_LOSS, OrderListLeg.TAKE_PROFIT):
            free_slots.add(
                derived_leg_id(held.symbol, held.entry_bar_time, leg, generation=held.generation)
            )
    found: list[store.OrphanSaleRecord] = []
    for order in sorted(seen.values(), key=_order_id_key):
        if order.side is not OrderSide.SELL or order.filled_quantity <= 0:
            continue
        identifier = order.client_order_id or ""
        parts = parse_close_client_order_id(identifier) or parse_client_order_id(identifier)
        if parts is None or parts.symbol != order.symbol:
            continue
        if order.order_id in held_ids:
            continue
        if order.order_id in booked_ids:
            # A booking IS its position's one sale, so it uses the position's slot for that
            # id; otherwise a SECOND sale carrying the same id would find the slot free and
            # be taken for the record's own.
            free_slots.discard(identifier)
            continue
        if identifier in free_slots:
            free_slots.discard(identifier)  # this record's one sale; a second has none left
            continue
        record = store.OrphanSaleRecord(
            symbol=order.symbol,
            order_id=order.order_id,
            client_order_id=identifier,
            quantity=order.filled_quantity,
            quote_total=order.filled_quote_quantity,
            order_time=order.created_at or now,
            recorded_at=now,
        )
        found.append(record)
        _log.critical(
            "%s: a SELL of this bot's FILLED and no record accounts for it -- RECORDED as an "
            "ORPHAN SALE for the operator",
            order.symbol,
            extra={
                "event": _EVENT_ORPHAN_SALE,
                "symbol": order.symbol,
                "order_id": order.order_id,
                "client_order_id": identifier,
                "quantity": order.filled_quantity,
                **(
                    {}
                    if order.filled_quote_quantity is None
                    else {"quote_total": order.filled_quote_quantity}
                ),
                "order_time": record.order_time.isoformat(),
                "resolution": (
                    "THE SELL FILLED and NOTHING WAS BOOKED: no position or record of this "
                    "bot's accounts for it. It is in data/state.json under orphan_sales, "
                    "blocks nothing and is reported once. That trade is NOT in the ledger -- "
                    "enter it by hand from this line, or from the order's own trades at the "
                    "venue when the quote total is absent, then release the record: "
                    + _RELEASE_COMMAND
                ),
            },
        )
    _log.info(
        "Boot scan for orphan sales: %d pair(s), %d window(s), %d call(s) (%d continuation "
        "page(s)), %d order(s) listed, %d orphan(s)",
        len(symbols),
        len(windows),
        calls,
        pages,
        len(seen),
        len(found),
        extra={
            "event": _EVENT_ORPHAN_SCAN,
            "pairs": len(symbols),
            "windows": len(windows),
            "calls": calls,
            "pages": pages,
            "orders": len(seen),
            "orphans": len(found),
        },
    )
    return tuple(found)


def _snapshot_live_order_lists(
    lists: Sequence[OrderList] | TradingBotError,
    *,
    pairs: Mapping[str, PairContext],
    portfolio: Portfolio,
) -> None:
    """Block any enabled symbol carrying an order list of OURS that still works.

    **FROM C32a IT READS NOTHING ITSELF.** ``lists`` is the boot's one
    enumeration from :func:`_read_order_lists`, or the error it met. And a
    live list whose id is a RESTORED position's own is not blocked: that
    position is watched from here on, so the block's message -- *"Money is
    resting there that this bot is NOT watching"* -- would be false for it
    (``M5l-103``, I5). A live list of ours that no restored position owns is
    still blocked, so orphan detection is kept.

    **The failure this exists to prevent, measured.** ``Position`` is
    in-process only, so a restart forgets it entirely and
    ``reconcile_open_positions`` -- which iterates ``portfolio.open_positions``
    -- is structurally silent about it. Meanwhile the base is *locked* by the
    resting protective legs, so ``balance.free`` is zero, so
    :func:`_snapshot_unmanaged_holdings` reads it as dust and blocks nothing.
    (ANNOTATED AT M5l P81, C32a: "a restart forgets it entirely" is no longer
    true of a position whose record the boot restores; it stays true of a live
    list of ours with no restored position, which is what this still blocks.)
    The bot would then enter again, on top of a live list it does not know
    about. Measured on this account: BTC ``free=0``, ``locked=0.02310000``,
    order list ``255471`` ``EXECUTING``, two legs resting.

    **The ``-2010`` collision does not save a restart.** Two processes on ONE
    bar derive the same client order id and the venue refuses the second. A
    restart signals on a DIFFERENT bar, so ``entry_bar_time`` differs, so the
    ids differ, so both are accepted. The accidental protection that contained
    the concurrent case is absent from the sequential one.

    **ONE call, account-wide**, regardless of how many pairs are enabled --
    ``get_all_order_lists`` enumerates the account and the filtering is local.

    **Recognition is by PARSING, never by prefix.** A raw
    ``startswith("tb1-")`` admits ``tb1-garbage``; a human's order that merely
    starts the same way would refuse a symbol. Only ``symbol`` is matched:
    ``entry_bar_time`` and ``generation`` are recovered by the parser but are
    unverifiable after a restart, because the bar a previous process traded on
    lived only in that process's memory.

    **FAIL CLOSED, and account-wide.** If the enumeration raises, every enabled
    symbol is blocked -- not one. The call is a single account-wide read, so its
    failure carries no symbol-specific information; blocking one would assert
    knowledge about the others that we do not have. A boot that cannot see the
    venue cannot know whether it is about to pyramid.

    Blocks rather than raising, so it is **not** a sixth ``ConfigError`` boot
    refusal: the ruling is to refuse a symbol, not the boot. Whether anything
    remains tradeable is a separate question, answered by the caller.
    """
    if isinstance(lists, TradingBotError):
        exc = lists
        for symbol in pairs:
            portfolio.blocked_symbols[symbol] = (
                "could not enumerate order lists at boot, so whether one of ours is still "
                f"working here is UNKNOWN ({type(exc).__name__}: {exc}). Refusing rather than "
                "assuming: a boot that cannot see the venue cannot know whether it is about "
                "to open a second position on top of a live one"
            )
        _log.error(
            "Order-list enumeration FAILED at boot; every enabled symbol is blocked. "
            "Nothing will be entered until the venue can be read and the bot restarted.",
            extra={
                "event": _EVENT_BOOT_BLOCKED,
                "symbols": ",".join(sorted(pairs)),
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
        )
        return

    for order_list in lists:
        if order_list.list_order_status in _TERMINAL_LIST_STATUSES:
            continue
        parts = parse_list_client_order_id(order_list.list_client_order_id or "")
        if parts is None:
            continue  # not ours: a human's list, or another tool's

        symbol = parts.symbol
        if symbol not in pairs:
            # R-NE: nothing to block. `evaluate` already refuses an unconfigured
            # symbol at `UNKNOWN_PAIR`, so a block here would be a second
            # mechanism for a refusal that already happens. The operator still
            # needs telling -- money is resting there, and re-enabling the pair
            # would make it matter.
            _log.warning(
                "%s carries a live order list of ours (%s) but is not an enabled pair. "
                "Nothing is blocked; enabling this pair while that list works would.",
                symbol,
                order_list.order_list_id,
                extra={
                    "event": _EVENT_BOOT_FOREIGN_SYMBOL,
                    "symbol": symbol,
                    "order_list_id": order_list.order_list_id,
                    "list_client_order_id": order_list.list_client_order_id,
                },
            )
            continue

        held = portfolio.positions.get(symbol)
        if held is not None and held.order_list_id == order_list.list_client_order_id:
            continue  # the restored position's own list: watched, not orphaned (M5l-103)

        portfolio.blocked_symbols[symbol] = (
            f"an order list this bot placed is still working at the venue (venue list "
            f"{order_list.order_list_id}, our id {order_list.list_client_order_id}, status "
            f"{order_list.list_order_status}). Money is resting there that this bot is NOT "
            "watching: the position it belongs to was lost when the previous process ended. "
            "Entries here are refused until that list is cancelled at the venue AND the bot "
            "is restarted"
        )
        _log.error(
            "%s is BLOCKED: a live order list of ours is working at the venue",
            symbol,
            extra={
                "event": _EVENT_BOOT_BLOCKED,
                "symbol": symbol,
                "order_list_id": order_list.order_list_id,
                "list_client_order_id": order_list.list_client_order_id,
                "list_order_status": order_list.list_order_status,
            },
        )


def _require_something_tradeable(
    pairs: Mapping[str, PairContext],
    portfolio: Portfolio,
    *,
    pending: Collection[str],
) -> None:
    """V2: refuse the boot when nothing is left to trade.

    **This is NOT B1.** B1 refuses whenever any live list exists, which would
    stop a two-pair bot over one blocked symbol. This adds no judgement about
    what to block -- it observes what the boot already excluded and says so.
    With two pairs enabled and one excluded it does not fire.

    **Why exit rather than idle.** A bot with every symbol excluded connects,
    seeds history, evaluates strategies and refuses every signal -- indefinitely
    and quietly, among five hundred boot warnings. That is
    ``docs/M5_NUMBERS.md``'s own failure shape: *"the bot looks healthy while
    never trading."* An exit is the one outcome an operator cannot miss.

    It is the family of the five existing boot refusals -- a ``ConfigError``
    raised before the first socket -- and joins them for the same reason: the
    honest failure is immediate and names its cause. It shares that mechanism
    with the corrupt-state refusal rather than adding a second: both raise a
    :class:`~trading_bot.core.exceptions.TradingBotError` subclass, both are
    caught by the one handler in ``main``, and both leave by the same exit.

    **TWO EXCLUSION CAUSES NOW, AND THE SECOND IS A PENDING CLOSE.** ``pending``
    carries the symbols whose restored records the caller judged disqualifying.
    Such a record means this process is holding a lock on that symbol: the
    executor's dispatch guard refuses every entry while one is held, and a
    close's record is not cleared by a restart, because ``Position`` is
    in-process only -- so ``RiskManager`` refuses the CLOSE at
    ``NOTHING_TO_CLOSE`` before anything can reach the path that would release
    it. Left to itself that symbol refuses entries for the life of the process
    while looking perfectly healthy, which is the failure shape above reached by
    a second route this check could not previously see.

    **ANNOTATED BY THE FEE COMMIT: "LEFT TO ITSELF THAT SYMBOL REFUSES ENTRIES
    FOR THE LIFE OF THE PROCESS" DOES NOT DESCRIBE THE EXECUTOR.**
    ``OrderExecutor.__call__`` resolves every restored record on the first
    candle, closes included, and ``_resolve_close`` releases a restored close
    there: with no ``Position`` after a restart, the fill classifies
    ``POSITION_ABSENT`` and the record is dropped unbooked. The lock heals one
    candle after boot. What stands is this check's own reason, one step
    earlier: on a config whose every pair is excluded the boot refuses BEFORE
    that first candle, so the healing path is never reached there.

    (ANNOTATED AT M5l P82, C32b-3: "with no ``Position`` after a restart ...
    the record is dropped unbooked" is no longer true of a close whose
    position's record is on disk. Boot books or holds a close whose sell
    filled and removes its record, removes the record of one it sells again,
    and keeps only the record beside a position it restored on a live list,
    which ``_resolve_close`` releases on the first candle, keeping the
    position. What survives: a close with no record beside it is dropped
    unbooked as described, and the lock still heals one candle after boot.)

    (ANNOTATED AT M5o P164, C5, R-OG-1 (b): "is dropped unbooked as described"
    is no longer true of a close whose sell FILLED. With no position the sale is
    RECORDED as an orphan sale in ``data/state.json`` and held for the
    operator, and the record is still released on the first candle. What
    survives: a close whose sell did not fill is released as described, and the
    lock still heals one candle after boot.)

    **A RESTORED *PLACEMENT* IS NOT IN ``pending``, AND EXCLUDING ONE WOULD
    DEADLOCK THE BOT.** The two locks look alike and behave oppositely. A
    placement lock is SELF-HEALING: ``OrderExecutor.__call__`` resolves it
    against the venue on the first candle and releases it. A close lock is not,
    for the reason above. So refusing to boot over a placement would prevent the
    very tick that clears it -- the bot would refuse, restart, refuse again, and
    the state that caused it could never be reached to resolve. An unrecoverable
    restart loop, produced by the check meant to stop an unproductive one.

    That asymmetry is the whole of the ruling and it is stated HERE rather than
    only at the call site, because the filter is one predicate and a later hand
    widening ``pending`` back to every record would restore the deadlock while
    making the code look more thorough.

    **WHICH KIND IS THE CALLER'S JUDGEMENT, NOT THIS FUNCTION'S.** The filter is
    applied where the symbols are derived; the contract here stays "these
    symbols are not tradeable, and here is why". This function never inspects a
    record, and it never learns that a union of two kinds exists.

    **WHAT A RESOLUTION DOES ABOUT IT IS NOT DECIDED HERE AND IS NOT DESCRIBED
    HERE.** This function observes a restored lock and refuses an unrunnable
    boot; it makes no claim about what any later code does with the record.

    **``pending`` IS REQUIRED AND KEYWORD-ONLY, WITH NO DEFAULT.** An empty
    default would be the value most likely to be wrong and least likely to be
    noticed -- a caller that forgot it would silently restore the old blindness
    and every test would still pass. The same reasoning ``Position.protection``
    carries, one notch weaker because no validator enforces it here.

    **``excluded`` MAPS EVERY NON-TRADEABLE SYMBOL TO ITS OWN REASON, and that
    is what keeps the message renderable.** The reason is taken from the
    collection that caused the exclusion, so a symbol cannot be excluded without
    one. Building the detail line by looking each symbol up in
    ``blocked_symbols`` -- which was correct while that was the ONLY cause --
    raises ``KeyError`` the moment a symbol is excluded for being pending.
    MEASURED before this change: the old expression over a blocked-plus-pending
    set raises ``KeyError: 'ETHUSDT'``, so the refusal could not print itself.

    **THREE CAUSES, AND EACH IS A DIFFERENT WAY THE SYMBOL IS SPOKEN FOR.**

    * ``blocked_symbols`` -- an order list of OURS is still working at the
      venue. Money is committed to a resting order this process does not track.
    * ``pending`` -- a close this bot started is unresolved, so what happened at
      the venue is unknown and the executor holds a lock on the symbol.
    * ``unmanaged_holdings`` -- the account holds base the bot did not open.
      Untracked inventory, counted toward equity and never sold by this bot,
      which ``RiskManager`` refuses entries against at
      ``RefusalStage.UNMANAGED_HOLDING``.

    The third arrived last and was the longest blind: the risk layer refused
    those entries all along, while this gate could not see them, so a
    single-pair bot holding untracked base booted clean and refused every
    signal for ever. Same failure shape as the pending case, by a third route.

    **``unmanaged_holdings`` IS READ HERE AND NEVER WRITTEN.** It stays a BOOT
    snapshot, taken once before any ``Position`` exists, and that timing is its
    own correctness argument -- see the field. Reading it costs nothing;
    writing it at runtime was considered and rejected, because ``equity`` sums
    it and ``NO_MARK_PRICE`` refuses portfolio-wide on anything it cannot price.
    (ANNOTATED AT M5l P81, C32a: "taken once before any ``Position`` exists" is
    no longer true -- boot restores positions first. The snapshot is still
    taken once, at boot, and skips every restored symbol instead.)

    **A RESTORED PLACEMENT IS STILL NOT A CAUSE**, and that ruling survives
    this rewrite deliberately. A placement lock is SELF-HEALING --
    ``OrderExecutor.__call__`` resolves it against the venue on the first
    candle and releases it -- so refusing to boot over one would prevent the
    very tick that clears it: refuse, restart, refuse again, with the causing
    state permanently out of reach. Only a CLOSE reaches ``pending`` above.

    **ANNOTATED AT M5l P81 (C32a): FOR A RESTORED PLACEMENT, "``OrderExecutor
    .__call__`` resolves it against the venue on the first candle" IS NO
    LONGER TRUE**, here and in the paragraph on the deadlock above. The
    owner's Q3(a) resolves every restored placement at boot, before this
    check runs, or refuses the boot. What survives: the first-candle path
    still resolves a placement made ambiguous during a run, and excluding a
    placement here would still deadlock if one ever arrived.

    **A SYMBOL WITH MORE THAN ONE CAUSE REPORTS THE FIRST OF
    blocked > pending > unmanaged**, and the order is by how immediately the
    venue is committed rather than by severity. A working order list is money in
    a live order right now; an unresolved close is a lock over an unknown venue
    state; untracked inventory is an asset sitting still. Each names a different
    action -- cancel it, resolve it, sell or move it -- and the operator should
    be sent to the most immediate one. Reporting all three would make the common
    single-cause line harder to read for a case that needs one action anyway.
    """
    excluded: dict[str, str] = {}
    for symbol in pairs:
        if symbol in portfolio.blocked_symbols:
            excluded[symbol] = portfolio.blocked_symbols[symbol]
        elif symbol in pending:
            excluded[symbol] = (
                "a close this bot started is UNRESOLVED -- a pending close record for this "
                "symbol was restored from the store, so what happened to the position at the "
                "venue is unknown. Entries here are refused while that record is held"
            )
        elif symbol in portfolio.unmanaged_holdings:
            excluded[symbol] = (
                f"the account holds {portfolio.unmanaged_holdings[symbol]} of the base asset "
                "that this bot did not open. It is counted toward equity and the bot will "
                "not trade or sell it; entries here are excluded while it remains"
            )

    tradeable = [symbol for symbol in pairs if symbol not in excluded]
    if tradeable:
        return
    detail = "\n".join(f"  {symbol}: {excluded[symbol]}" for symbol in sorted(pairs))
    raise ConfigError(
        "every enabled pair is excluded, so there is nothing this bot can trade. Stopping "
        "rather than running with no reachable action:\n"
        f"{detail}\n"
        "Cancel any order list listed above at the venue, resolve any unresolved close, sell "
        "or move any untracked base holding, or enable a pair that is not listed, then "
        "restart."
    )


def _refuse_disabled_records(records: Sequence[store.PositionRecord], settings: Settings) -> None:
    """The owner's R5: a position record on a pair that is not enabled refuses the boot.

    Pure, and called before the lock and before any venue call. The enabled
    symbols are read from config directly rather than through
    :func:`_pair_timeframes`, whose own refusals belong where they already run.
    """
    enabled = {pair.symbol for pair in settings.config.trading.enabled_pairs}
    refusals = refuse_disabled(records, enabled)
    if not refusals:
        return
    detail = "\n".join(f"  {refusal.reason}" for refusal in refusals)
    raise ConfigError(
        "the store holds an open position on a pair that is not enabled, so this bot "
        "could restore it but never trade, watch or close it. Refusing rather than "
        f"leaving it unwatched:\n{detail}\n"
        "Enable the pair in config.yaml, or resolve the position at the venue, then "
        f"restart. Nothing on disk was changed. {_RELEASE_HINT}"
    )


def _restored_position(
    source: store.PositionRecord | PendingPlacement,
    decision: Restore | BookExit | RestoreAndClose | BookPart | CloseDust,
) -> Position:
    """The ``Position`` a decision rebuilds: requested values, venue economics.

    The requested values come from the record (R2), and the fill price from
    the working leg the classifier read. ``ProtectionState.UNKNOWN``, as the
    executor builds every position: the reconciler reads the legs on the
    first candle.

    **A ``BookExit`` builds one too, and it never enters the portfolio.** It
    is the cost basis ``Portfolio.book_restored_exit`` prices the exit
    against, and that method refuses a symbol the portfolio holds.
    """
    # R-OD / H1: a record that said a settlement was still owed keeps saying so
    # unless the boot's own read just gave the entry's quote total. A placement
    # source, or a record that said settled, restores settled, as before.
    pending = (
        isinstance(source, store.PositionRecord)
        and source.settlement == EntrySettlementState.PENDING_SETTLEMENT.value
        and decision.entry_quote_total is None
    )
    # R-OH: a record that sold part of itself restores with what is LEFT, and with the parts
    # it remembers, so the remainder is sold once and the realised figure is whole. A
    # placement source has sold nothing.
    exited = source.exited_quantity if isinstance(source, store.PositionRecord) else Decimal(0)
    return Position(
        symbol=source.symbol,
        side=PositionSide.LONG,
        quantity=source.quantity - exited,
        exited_quantity=exited,
        exited_net_quote=(
            source.exited_net_quote if isinstance(source, store.PositionRecord) else Decimal(0)
        ),
        booked_exit_order_ids=(
            source.booked_exit_order_ids if isinstance(source, store.PositionRecord) else ()
        ),
        exited_cost=(
            source.exited_cost if isinstance(source, store.PositionRecord) else Decimal(0)
        ),
        pending_parts=_pending_parts_of(source),
        entry_fees=_entry_fees_of(source),
        entry_price=source.entry_limit,
        entry_fill_price=decision.entry_fill_price,
        # P-3h, from the SAME GET as the price (the owner's R2, "re-fetched at
        # boot by GET of the entry order through its client id"): the venue's
        # own entry total, memory-only on the Position and recorded nowhere.
        entry_quote_total=decision.entry_quote_total,
        entry_bar_time=source.entry_bar_time,
        protection=ProtectionState.UNKNOWN,
        order_list_id=decision.order_list.list_client_order_id,
        venue_order_list_id=_venue_list_id(decision.order_list),
        stop_loss=source.stop_loss,
        take_profit=source.take_profit,
        # M5o P170 (H4, R-OI (2)): the legs were requested for this quantity, whichever record
        # the position is restored from.
        protective_quantity=source.protective_quantity,
        # The record's residue, so a position whose entry is still pending (and so is not
        # derived at restore) does not lose it at the next save. A placement has none.
        entry_dust=source.entry_dust if isinstance(source, store.PositionRecord) else Decimal(0),
        entry_settlement=(
            EntrySettlementState.PENDING_SETTLEMENT if pending else EntrySettlementState.SETTLED
        ),
        entry_settlement_attempts=(
            source.settlement_attempts
            if pending and isinstance(source, store.PositionRecord)
            else 0
        ),
    )


def _owed_position(record: store.PositionRecord) -> Position:
    """The ``Position`` a record that carries a PENDING BOOKING restores to. R-OG.

    **THE SALE ALREADY HAPPENED, SO NOTHING IS CLASSIFIED OR READ.** The classifier asks
    what became of a protective list; this record's list was cancelled by the close that
    sold it, so the answer would be ``Gone`` or a second sell (``RestoreAndClose``) for
    base that is no longer held. The record is partitioned out before ``reads_needed``
    and ``classify`` and rebuilt here from what it carries, with NO venue call and no
    write, and it restores:

    * ``UNKNOWN`` protection, as every restored position, so entries stay refused;
    * ``PENDING_SETTLEMENT`` with ZERO attempts -- the boot is the retry the ceiling
      leaves an operator, and the persisted count belongs to the process that gave up;
    * ``pending_booking_in_balance=True``, because this boot seeded ``free_quote`` from the
      venue AFTER the sale, so the proceeds are in it already: equity must not count the
      position as well, and the booking is ledger-only.

    The list id is rebuilt from the record's own seeds, which is how the entry's working
    leg is found again, so ``_to_position_record`` can persist it back.
    """
    if record.pending_booking is None:
        raise ValueError(f"{record.symbol}'s record carries no pending booking")
    return Position(
        symbol=record.symbol,
        side=PositionSide.LONG,
        quantity=record.quantity - record.exited_quantity,
        exited_quantity=record.exited_quantity,
        exited_net_quote=record.exited_net_quote,
        booked_exit_order_ids=record.booked_exit_order_ids,
        exited_cost=record.exited_cost,
        pending_parts=_pending_parts_of(record),
        entry_fees=_entry_fees_of(record),
        entry_price=record.entry_limit,
        entry_bar_time=record.entry_bar_time,
        protection=ProtectionState.UNKNOWN,
        order_list_id=list_client_order_id(
            record.symbol, record.entry_bar_time, generation=record.generation
        ),
        stop_loss=record.stop_loss,
        take_profit=record.take_profit,
        protective_quantity=record.protective_quantity,
        entry_dust=record.entry_dust,
        entry_settlement=EntrySettlementState.PENDING_SETTLEMENT,
        entry_settlement_attempts=0,
        pending_booking=_from_booking_record(record.pending_booking),
        pending_booking_in_balance=True,
    )


def _pending_parts_of(source: store.PositionRecord | PendingPlacement) -> tuple[PendingPart, ...]:
    """The pending parts a record carries (M5o P168, R-OH-2 (1)); a placement has sold nothing."""
    if not isinstance(source, store.PositionRecord):
        return ()
    return tuple(
        PendingPart(order_id=part.order_id, quantity=part.quantity, net_quote=part.net_quote)
        for part in source.pending_parts
    )


def _entry_fees_of(source: store.PositionRecord | PendingPlacement) -> tuple[Fee, ...] | None:
    """The entry fees a record carries (M5o P168, H3, R-OE); a placement recorded none.

    ``None`` is "never recorded" and is kept as ``None``: it books gross and says so, which is a
    different fact from an empty tuple ("recorded, and there was none"). A restored position's
    fees come from the RECORD, never from the boot's order GET, which carries no fills.
    """
    if not isinstance(source, store.PositionRecord) or source.entry_fees is None:
        return None
    return tuple(Fee(amount=fee.amount, asset=fee.asset) for fee in source.entry_fees)


def _as_held_record(source: store.PositionRecord | PendingPlacement) -> store.PositionRecord:
    """The record a held exit keeps on disk. A pending placement becomes one.

    The owner's Q5(b): a held exit keeps a RECORD and no ``Position``. A
    placement whose list filled and then exited while the bot was down
    (``M5l-104``) is held as the position record it would have become; the two
    carry the same requested values under a different tag.
    """
    if isinstance(source, store.PositionRecord):
        return source
    return store.PositionRecord(
        kind="position",
        symbol=source.symbol,
        entry_bar_time=source.entry_bar_time,
        generation=source.generation,
        quantity=source.quantity,
        entry_limit=source.entry_limit,
        stop_loss=source.stop_loss,
        take_profit=source.take_profit,
        protective_quantity=source.protective_quantity,
        # A placement was never a position, so it holds no residue.
        entry_dust=Decimal(0),
        # A placement carries no settlement state: it was never a position.
        settlement=EntrySettlementState.SETTLED.value,
        settlement_attempts=0,
        pending_booking=None,
        sale_settlement_attempts=0,
        # A placement was never a position, so it has sold nothing.
        exited_quantity=Decimal(0),
        exited_net_quote=Decimal(0),
        booked_exit_order_ids=(),
        exited_cost=Decimal(0),
        pending_parts=(),
        # A placement recorded no fees: it was never a position.
        entry_fees=None,
    )


@dataclass(frozen=True, slots=True)
class _Booking:
    """One exit that filled while the bot was down, settled and ready to book."""

    source: store.PositionRecord | PendingPlacement
    decision: BookExit
    leg: Order
    settlement: ExitSettlement
    total: Money
    total_source: TotalSource
    #: The close sell's client id, when the exit is the bot's own close sell
    #: rather than a leg (C32b-3); ``None`` for a leg.
    sell_id: str | None = None


@dataclass(frozen=True, slots=True)
class _BootPart:
    """One executed part of a protective leg that expired while the bot was down, settled. R-OH."""

    source: store.PositionRecord | PendingPlacement
    decision: BookPart
    leg: Order
    settlement: ExitSettlement
    total: Money
    total_source: TotalSource


@dataclass(frozen=True, slots=True)
class _PartHold:
    """One executed part whose fee the ledger cannot subtract: its symbol is HELD. R-OH-1 (7).

    The owner's ruling, verbatim: *"At boot, a part whose fee cannot be subtracted ... holds that
    symbol (boot_symbol_blocked, CRITICAL) and does not refuse the boot."* Nothing is booked and
    the record is kept unchanged, so the release tool reads exactly what the venue left.
    """

    source: store.PositionRecord | PendingPlacement
    decision: BookPart
    error: str


@dataclass(frozen=True, slots=True)
class _Hold:
    """One exit that filled while the bot was down and cannot be booked (R2, Q5(b))."""

    source: store.PositionRecord | PendingPlacement
    decision: BookExit
    leg: Order
    held: HeldExit


@dataclass(frozen=True, slots=True)
class _BootResolution:
    """What the boot resolution leaves for the rest of the root.

    ``pending`` is what the executor still holds: the restored closes (Q13).
    ``state`` is what the boot saved, or ``None`` when nothing was written.
    ``held`` is every record kept with no ``Position`` (Q5(b)), which every
    later save must carry. ``closes`` names the symbols restored to be SOLD on
    their first candle (R3).
    """

    pending: tuple[Pending, ...]
    state: store.PersistedState | None
    held: tuple[store.PositionRecord, ...]
    closes: tuple[str, ...]


class _BootCloser:
    """R3's synthetic CLOSE: once per symbol, on that symbol's first candle.

    A candle subscriber registered after the executor, so the reconciler and
    the executor's own resolution run first on that bar. It hands the
    executor a ``CLOSE`` and an approved exit, and the executor's own path does
    the rest: read the legs, cancel the list (an ALL_DONE list answers
    ``-2011``, which that path treats as normal), confirm, sell once, book
    through ``close_position``. The credit is right there, unlike a boot
    booking, because the sale comes after the boot's balance read.

    **ONE ATTEMPT PER SYMBOL** (``M5l-137``). If the executor refuses -- a
    budget exhausted, legs that cannot be read -- the position stays restored
    and UNKNOWN, every entry stays refused, and the boot's CRITICAL has told
    the operator; the strategy's own ``CLOSE`` path is still open. A candle
    handler, so it never raises.
    """

    def __init__(
        self,
        *,
        executor: OrderExecutor,
        portfolio: Portfolio,
        pairs: Mapping[str, PairContext],
        symbols: Iterable[str],
    ) -> None:
        self._executor = executor
        self._portfolio = portfolio
        self._pairs = pairs
        self._symbols = set(symbols)

    async def __call__(self, candle: Candle) -> None:
        if candle.symbol not in self._symbols:
            return
        self._symbols.discard(candle.symbol)
        position = self._portfolio.positions.get(candle.symbol)
        if position is None:
            return
        signal = Signal(
            symbol=candle.symbol,
            action=SignalAction.CLOSE,
            timestamp=candle.close_time,
            price=candle.close,
            reason="R3: a restored position whose protection is gone is sold at boot",
        )
        assessment = RiskAssessment(
            symbol=candle.symbol,
            approved=True,
            reason="R3: sell a restored position whose protection is gone",
            stage=None,
            intent=ExitIntent(
                symbol=candle.symbol,
                side=OrderSide.SELL,
                quantity=position.quantity,
                reference_price=candle.close,
            ),
        )
        try:
            await self._executor.dispatch(signal, assessment, candle)
        except Exception as exc:  # a candle handler never raises
            _log_collaborator_failure(_COLLABORATOR_EXECUTOR, signal, exc, self._pairs)


async def _settle_boot_exit(
    client: ExchangeClient,
    source: store.PositionRecord | PendingPlacement,
    decision: BookExit,
    leg: Order,
    *,
    quote_asset: str,
    deadline_s: float,
    portfolio: Portfolio,
    sell_id: str | None = None,
) -> _Booking | _Hold | str:
    """Settle one ``BookExit``: a booking, a hold, or the reason the boot refuses.

    ``sell_id`` is the close sell's client id when the exit is the bot's own
    close sell (C32b-3), carried onto the booking line.

    One ``get_my_trades`` for the filled leg's order, bounded like every boot
    read, then ``settle_exit`` and the bookability ladder the three runtime
    booking sites use. A terminal fee refusal is a HOLD (R2, Q5(b)). A fetch
    that fails, fills that do not yet account for the execution, or an exit
    with no cost basis refuse the boot: each is a record this boot cannot
    resolve (Q6(a)), and each leaves it on disk for the next.
    """
    symbol, list_id = source.symbol, decision.order_list.list_client_order_id
    filled = "its close sell" if decision.leg is None else f"the {decision.leg.value} leg"
    prefix = f"{symbol}, order list {list_id}: {filled} filled while down"
    try:
        trades = await client.get_my_trades(
            symbol, order_id=decision.order_id, timeout_s=deadline_s, attempts=1
        )
    except TradingBotError as exc:
        return f"{prefix}, and its fills could not be read ({type(exc).__name__}: {exc})"
    try:
        settlement = settle_exit(
            trades,
            order_id=decision.order_id,
            quote_asset=quote_asset,
            executed_quantity=leg.filled_quantity,
        )
    except FeeFillsIncompleteError as exc:
        return f"{prefix}, and its fills do not yet account for it ({exc})"
    except FeeUnresolvableError as exc:
        return _Hold(
            source=source,
            decision=decision,
            leg=leg,
            held=held_exit(trades, order_id=decision.order_id, error=exc),
        )
    basis = _restored_position(source, decision)
    # M5o P172 (step 3(b)): the basis is detached, so its held is derived here, or an exit that sold
    # everything the account held reads PARTIAL against the bought quantity and refuses the boot.
    portfolio.derive_held_for(basis)
    verdict = classify_bookability(
        position=basis,
        filled_quantity=leg.filled_quantity,
        filled_quote_quantity=leg.filled_quote_quantity,
    )
    if verdict.outcome is BookabilityOutcome.NO_QUOTE_TOTAL:
        verdict = classify_bookability(
            position=basis,
            filled_quantity=leg.filled_quantity,
            filled_quote_quantity=leg.filled_quote_quantity,
            fills_total=settlement.quote_quantity,
        )
    if verdict.outcome is not BookabilityOutcome.BOOKABLE:
        return f"{prefix}, and it cannot be booked: {verdict.reason}"
    total, total_source = require_bookable(verdict)
    if total_source == "venue" and settlement.quote_quantity != total:
        # THE RUNTIME SITES' WARNING, EXACTLY -- the owner's ruling on draft
        # choice 3 (`M5l-135`). The venue's total is booked and both are named.
        # No `candle_time`: boot has no candle.
        _log.warning(
            DISAGREE_MESSAGE,
            symbol,
            extra={
                "event": EVENT_QUOTE_TOTALS_DISAGREE,
                "symbol": symbol,
                **disagreement_fields(
                    order_id=settlement.order_id,
                    venue_total=total,
                    fills_total=settlement.quote_quantity,
                    quote_asset=quote_asset,
                    site="boot",
                ),
            },
        )
    return _Booking(
        source=source,
        decision=decision,
        leg=leg,
        settlement=settlement,
        total=total,
        total_source=total_source,
        sell_id=sell_id,
    )


async def _settle_boot_part(
    client: ExchangeClient,
    source: store.PositionRecord | PendingPlacement,
    decision: BookPart,
    leg: Order,
    *,
    quote_asset: str,
    deadline_s: float,
) -> _BootPart | _PartHold | str:
    """Settle one ``BookPart``: the part, a hold, or the reason the boot refuses. R-OH.

    One ``get_my_trades`` for the partly executed leg's order, bounded like every boot read, then
    ``settle_exit`` over the quantity the leg executed. A read that fails, fills that do not yet
    account for the execution, and a cost basis the boot could not read REFUSE the boot, each a
    state a restart can cure. **ANNOTATED AT M5o P167 (R-OH-1 (7)): "EVERY FAILURE REFUSES THE
    BOOT, a fee the ledger cannot subtract included" IS NO LONGER TRUE.** A fee in an asset the
    ledger cannot subtract (or a fill that is not a sell) is waiting-cannot-cure, so it is a
    :class:`_PartHold`: the symbol is held, the record kept, the boot does not refuse. The total
    is the venue's when it gave one and the sum of the leg's own fills otherwise, and one
    ``WARNING`` names both when they differ.
    """
    symbol, list_id = source.symbol, decision.order_list.list_client_order_id
    prefix = (
        f"{symbol}, order list {list_id}: the {decision.leg.value} leg executed "
        f"{decision.executed} and expired while down"
    )
    try:
        trades = await client.get_my_trades(
            symbol, order_id=decision.order_id, timeout_s=deadline_s, attempts=1
        )
    except TradingBotError as exc:
        return f"{prefix}, and its fills could not be read ({type(exc).__name__}: {exc})"
    try:
        settlement = settle_exit(
            trades,
            order_id=decision.order_id,
            quote_asset=quote_asset,
            executed_quantity=leg.filled_quantity,
        )
    except FeeFillsIncompleteError as exc:
        return f"{prefix}, and its fills do not yet account for it ({exc})"
    except FeeUnresolvableError as exc:
        return _PartHold(source=source, decision=decision, error=f"{type(exc).__name__}: {exc}")
    # P167 (R-OH-1 (1)) REFUSED HERE a part whose entry price the boot could not read, in the
    # DECIDE phase, because the apply phase cannot refuse the boot. ANNOTATED AT M5o P168
    # (R-OH-2 (1)): NO LONGER. Such a part is booked as a PENDING part (its cash is already in
    # the seeded balance and its figure waits for the entry settlement), so nothing here can
    # refuse over the cost.
    venue_total = leg.filled_quote_quantity
    total = settlement.quote_quantity if venue_total is None else venue_total
    total_source: TotalSource = "fills" if venue_total is None else "venue"
    if venue_total is not None and settlement.quote_quantity != venue_total:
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
                    quote_asset=quote_asset,
                    site="boot",
                ),
            },
        )
    return _BootPart(
        source=source,
        decision=decision,
        leg=leg,
        settlement=settlement,
        total=total,
        total_source=total_source,
    )


async def _resolve_restored(
    client: ExchangeClient,
    *,
    restored: store.PersistedState | None,
    records: tuple[store.PositionRecord, ...],
    pending: tuple[Pending, ...],
    order_lists: list[OrderList] | TradingBotError,
    balances: Sequence[Balance],
    pairs: Mapping[str, PairContext],
    portfolio: Portfolio,
    deadline_s: float,
    unrecorded: set[str],
) -> _BootResolution:
    """P-3k's boot resolution, S3 of the P77 specification under the owner's rulings.

    Resolves every position record and every pending placement against the
    venue, applies each decision, and saves once. Returns the pending records
    the executor still holds -- the closes (Q13) -- the state saved, or
    ``None`` when there was nothing to resolve and nothing was written, and
    the HELD records: exits that filled while down and cannot be booked, kept
    on disk with no ``Position`` (Q5(b)), which every later save must carry.

    **ALL READS ARE GETs.** The one ``get_all_order_lists`` is the caller's.
    Then one ``get_order`` per leg orderId (Q10(b)), one per pending close
    beside a record by its sell's client id (C32b-3), and one
    ``get_my_trades`` per filled exit, each bounded by
    ``risk.reconcile_deadline_s`` at one attempt. A read that fails refuses
    the boot (Q6(a)), naming the record; a sell the venue answers
    ``OrderNotFoundError`` for is absent, which is an answer.

    **A CLOSE BESIDE A RECORD GOES WITH ITS EXIT** (P81 amendment 1's final
    design, C32b-3). Its sell FILLED: the exit is booked ledger-only or held,
    and the close record is removed either way. Its sell absent or unfilled
    with the legs cancelled: ``RestoreAndClose``, and the close record is
    removed, so :class:`_BootCloser`'s sell is the only one. The list still
    live: ``Restore``, and the close record is KEPT for Site B, which finds no
    sell, keeps the position UNKNOWN and releases the record, selling nothing
    and booking nothing (P82's STEP 0(b)).

    **DECIDE, THEN REFUSE, THEN APPLY.** Every decision and every settlement is
    known before anything changes, and every refusal is collected into one
    ``ConfigError``, so a refused boot leaves the portfolio and the disk as
    they were and an operator resolves the list in one pass.

    **``RestoreAndClose`` RESTORES AND IS SOLD LATER** (R3, Q4(b), C32b-2):
    restored UNKNOWN with no debit, one ``boot_position_unprotected``
    CRITICAL, and its symbol returned in ``closes`` for :class:`_BootCloser`
    to sell on that symbol's first candle.

    **BOOKINGS ARE LEDGER-ONLY AND IN FILL-TIME ORDER** (I7, I9). Each goes
    through ``Portfolio.book_restored_exit`` on its fill's UTC day (R4), never
    crediting ``free_quote``, which was seeded after the sale. Ascending fill
    time is what lets a later day's booking roll an earlier one into the
    history rather than absorb it. So the save reads the ledger, the history
    and the lifetime total LIVE from the portfolio.
    """
    placements = tuple(record for record in pending if isinstance(record, PendingPlacement))
    if restored is None or (not restored.positions and not placements):
        return _BootResolution(pending=pending, state=None, held=(), closes=())
    # R-OG: A RECORD THAT CARRIES A PENDING BOOKING IS PARTITIONED OUT before anything is
    # read or classified. Its sale happened; `_owed_position` restores it below with no
    # venue call, and the classifier would otherwise read its cancelled list as `Gone` or
    # as a position to sell a second time.
    owed = tuple(record for record in records if record.pending_booking is not None)
    records = tuple(record for record in records if record.pending_booking is None)
    # Records first, then pending placements: the order `classify` answers in.
    sources: tuple[store.PositionRecord | PendingPlacement, ...] = (*records, *placements)
    # The pending closes BESIDE a record, which the classifier reads with it
    # (C32b-3). A close with no record beside it is Site B's (Q13).
    record_symbols = {record.symbol for record in records}
    beside = tuple(
        record
        for record in pending
        if isinstance(record, PendingClose) and record.symbol in record_symbols
    )
    closing = {close.symbol: close for close in beside}
    sells: dict[str, Order | None] = {}

    orders: list[Order] = []
    lists: list[OrderList] = []
    if sources:
        if isinstance(order_lists, TradingBotError):
            names = ", ".join(source.symbol for source in sources)
            raise ConfigError(
                f"the store holds records to resolve ({names}), and the order-list read "
                f"that resolves them failed ({type(order_lists).__name__}: {order_lists}). "
                "Refusing rather than guessing what rests at the venue. Nothing on disk "
                f"was changed; restart once the venue can be read. {_RELEASE_HINT}"
            )
        plan = reads_needed(records, placements, order_lists, beside)
        owner = {
            entry.order_id: (entry.symbol, order_list.list_client_order_id)
            for order_list in order_lists
            for entry in order_list.orders
        }
        failed: list[str] = []
        for order_id in plan.order_ids:
            symbol, list_id = owner[order_id]
            try:
                orders.append(
                    await client.get_order(
                        symbol, order_id=order_id, timeout_s=deadline_s, attempts=1
                    )
                )
            except TradingBotError as exc:
                failed.append(
                    f"  {symbol}, order list {list_id}: order {order_id} could not be read "
                    f"({type(exc).__name__}: {exc})"
                )
        for symbol, sell_id in plan.sell_reads:
            try:
                sells[sell_id] = await client.get_order(
                    symbol, client_order_id=sell_id, timeout_s=deadline_s, attempts=1
                )
            except OrderNotFoundError:
                # AN ANSWER, NOT A FAILURE: the venue has no such sell.
                sells[sell_id] = None
            except TradingBotError as exc:
                failed.append(
                    f"  {symbol}: its pending close's sell {sell_id} could not be read "
                    f"({type(exc).__name__}: {exc})"
                )
        if failed:
            raise ConfigError(
                "a leg of a restored record could not be read, so what happened to it is "
                "unknown. Refusing rather than guessing:\n"
                + "\n".join(failed)
                + "\nNothing on disk was changed; restart once the venue can be read. "
                + _RELEASE_HINT
            )
        lists = order_lists

    filters = {symbol: context.symbol_info for symbol, context in pairs.items()}
    decisions = classify(
        records, placements, lists, orders, balances, filters, closes=beside, sells=sells
    )
    by_order_id = {order.order_id: order for order in orders}
    by_order_id.update({sell.order_id: sell for sell in sells.values() if sell is not None})

    # DECIDE: every settlement is read, and every refusal known, before any write.
    refusals: list[str] = []
    bookings: list[_Booking] = []
    holds: list[_Hold] = []
    boot_parts: dict[int, _BootPart] = {}
    #: R-OH-1 (7): symbols the boot HOLDS and does not refuse over, by the id of their source.
    part_holds: dict[int, _PartHold] = {}
    symbol_holds: dict[int, HoldSymbol] = {}
    #: R-OH-2 (2): dust closes whose cost basis the boot cannot read. Held, never closed against a guess.
    dust_holds: set[int] = set()
    for source, decision in zip(sources, decisions, strict=True):
        if isinstance(decision, RefuseBoot):
            refusals.append(decision.reason)
        elif isinstance(decision, HoldSymbol):
            symbol_holds[id(source)] = decision
        elif isinstance(decision, CloseDust):
            if not portfolio.has_cost_basis(_restored_position(source, decision)):
                dust_holds.add(id(source))
        elif isinstance(decision, BookPart):
            part_outcome = await _settle_boot_part(
                client,
                source,
                decision,
                by_order_id[decision.order_id],
                quote_asset=portfolio.quote_asset,
                deadline_s=deadline_s,
            )
            if isinstance(part_outcome, _BootPart):
                boot_parts[id(source)] = part_outcome
            elif isinstance(part_outcome, _PartHold):
                part_holds[id(source)] = part_outcome
            else:
                refusals.append(part_outcome)
        elif isinstance(decision, BookExit):
            outcome = await _settle_boot_exit(
                client,
                source,
                decision,
                by_order_id[decision.order_id],
                quote_asset=portfolio.quote_asset,
                deadline_s=deadline_s,
                portfolio=portfolio,
                sell_id=(close_sell_id(closing[source.symbol]) if decision.leg is None else None),
            )
            if isinstance(outcome, _Booking):
                bookings.append(outcome)
            elif isinstance(outcome, _Hold):
                holds.append(outcome)
            else:
                refusals.append(outcome)

    if refusals:
        detail = "\n".join(f"  {reason}" for reason in refusals)
        raise ConfigError(
            f"{len(refusals)} restored record(s) cannot be resolved at boot, so this bot "
            f"refuses rather than guess what the venue holds:\n{detail}\n"
            "Nothing on disk was changed. Resolve each at the venue, then restart. "
            f"{_RELEASE_HINT}"
        )

    # APPLY. Nothing below can refuse the boot.
    settled: set[int] = set()
    closes: list[str] = []
    part_writes: list[tuple[_BootPart, BookPart, Position]] = []
    #: R-OH-2 (2): the part-sold remainders to close as dust, restored first so the close finds them.
    dust_writes: list[tuple[CloseDust, Position]] = []
    #: R-OH-1 (7): the records kept with no `Position` because their symbol is HELD.
    symbol_held_records: list[store.PositionRecord] = []
    restored_count = dropped_count = gone_count = 0
    for source, decision in zip(sources, decisions, strict=True):
        kind = "pending placement" if isinstance(source, PendingPlacement) else "position"
        match decision:
            case Restore():
                portfolio.restore_position(_restored_position(source, decision))
                settled.add(id(source))
                restored_count += 1
                _log.info(
                    "%s: restored the open %s from the store, UNKNOWN until reconciled",
                    source.symbol,
                    kind,
                    extra={
                        "event": _EVENT_POSITION_RESTORED,
                        "symbol": source.symbol,
                        "source": kind,
                        "list_client_order_id": decision.order_list.list_client_order_id,
                        "order_list_id": decision.order_list.order_list_id,
                        "entry_fill_price": decision.entry_fill_price,
                        "entry_quote_total": decision.entry_quote_total,
                    },
                )
            case DropExpired() | DropNotPlaced():
                settled.add(id(source))
                dropped_count += 1
                reason = (
                    "its entry expired with nothing executed"
                    if isinstance(decision, DropExpired)
                    else "no order list carries its id, so it never reached the venue"
                )
                _log.warning(
                    "%s: dropped the restored %s: %s",
                    source.symbol,
                    kind,
                    reason,
                    extra={
                        "event": _EVENT_POSITION_DROPPED,
                        "symbol": source.symbol,
                        "source": kind,
                        "reason": reason,
                    },
                )
            case Gone():
                settled.add(id(source))
                gone_count += 1
                _log.critical(
                    "%s: the restored %s is GONE -- both protective legs were cancelled "
                    "unexecuted and the base is no longer held. Dropped UNBOOKED; who sold "
                    "it is not searched for (R6). Enter the trade by hand.",
                    source.symbol,
                    kind,
                    extra={
                        "event": _EVENT_POSITION_GONE,
                        "symbol": source.symbol,
                        "source": kind,
                        "list_client_order_id": decision.order_list.list_client_order_id,
                    },
                )
            case RestoreAndClose():
                # R3, Q4(b): restored UNKNOWN with no debit, and SOLD on the
                # symbol's first candle through the executor's own CLOSE path.
                # Until that books, UNKNOWN keeps every entry refused.
                portfolio.restore_position(_restored_position(source, decision))
                settled.add(id(source))
                restored_count += 1
                closes.append(source.symbol)
                if (close := closing.get(source.symbol)) is not None:
                    # Beside a close whose sell never sold: the record goes, so
                    # `_BootCloser`'s sell is the only one (C32b-3).
                    settled.add(id(close))
                _log.critical(
                    "%s: restored a position whose protection is GONE -- both protective "
                    "legs were cancelled unexecuted and its base is still held. It is SOLD "
                    "on this symbol's first candle (R3). If you acted on this symbol by hand, "
                    "release its record before restarting: " + _RELEASE_COMMAND + ".",
                    source.symbol,
                    extra={
                        "event": _EVENT_POSITION_UNPROTECTED,
                        "symbol": source.symbol,
                        "list_client_order_id": decision.order_list.list_client_order_id,
                        "order_list_id": decision.order_list.order_list_id,
                        "quantity": source.quantity,
                        "base_free": decision.base_free,
                    },
                )
            case BookPart():
                # M5o H5 (R-OH): the position is restored with what the record holds and the
                # leg's executed part is booked LEDGER-ONLY -- `free_quote` was seeded after the
                # fill -- which reduces the quantity, accumulates the proceeds and records the
                # order id. The remainder is the executor's, on this symbol's own candles; no
                # `closes` entry, because `_BootCloser`'s CLOSE would be refused as
                # `close_exit_in_progress`.
                #
                # P167 (R-OH-1 (1)): THE PART NOW BOOKS A REALISED FIGURE, on its fill's UTC day
                # (R4), so it is booked in the ascending-fill-time pass below with the exits,
                # and not here. Restored now so the position exists for that pass.
                #
                # P167 (R-OH-1 (7)): a part whose fee the ledger cannot subtract is NOT booked and
                # NOT restored. Its record is kept unchanged, its symbol is blocked, and one
                # CRITICAL names it; the boot does not refuse.
                if (part_hold := part_holds.get(id(source))) is not None:
                    symbol_held_records.append(_as_held_record(source))
                    settled.add(id(source))
                    _block_symbol_at_boot(
                        source.symbol,
                        portfolio,
                        kind="part_fee_unsubtractable",
                        detail=(
                            f"the {decision.leg.value} leg (order {decision.order_id}) executed "
                            f"{decision.executed} and expired while the bot was down, and its fee "
                            f"cannot be subtracted by this ledger ({part_hold.error}), so the "
                            "part is not booked and nothing is guessed"
                        ),
                        list_client_order_id=decision.order_list.list_client_order_id,
                        order_id=decision.order_id,
                        executed_quantity=decision.executed,
                    )
                else:
                    part = boot_parts[id(source)]
                    part_position = _restored_position(source, decision)
                    portfolio.restore_position(part_position)
                    part_writes.append((part, decision, part_position))
                    settled.add(id(source))
                    restored_count += 1
            case CloseDust():
                # R-OH-2 (2): the remainder is below the lot step and cannot be sold. Its parts
                # are booked already; the close books the exact remainder of the entry cost and
                # the remainder is persisted as dust, both in the one save below. A cost the boot
                # cannot read HOLDS the symbol instead: the close needs it and guessing is worse.
                if id(source) in dust_holds:
                    symbol_held_records.append(_as_held_record(source))
                    settled.add(id(source))
                    _block_symbol_at_boot(
                        source.symbol,
                        portfolio,
                        kind="dust_close_cost_unreadable",
                        detail=(
                            f"the remainder is dust ({decision.reason}) but the entry's cost "
                            "could not be read, so it cannot be closed against a guess"
                        ),
                        list_client_order_id=decision.order_list.list_client_order_id,
                    )
                else:
                    dust_position = _restored_position(source, decision)
                    portfolio.restore_position(dust_position)
                    dust_writes.append((decision, dust_position))
                    settled.add(id(source))
            case HoldSymbol():
                # R-OH-1 (7): a part-sold record beside a pending close. Kept unchanged with the
                # close record beside it (not settled, so Site B still meets it), the symbol
                # blocked, one CRITICAL. No venue read was spent on it.
                #
                # M5o P170 (R-OH-3): the same case holds a part-sold record whose base is wholly
                # gone, so the kind and the list id are the decision's own.
                symbol_held_records.append(_as_held_record(source))
                settled.add(id(source))
                _block_symbol_at_boot(
                    source.symbol,
                    portfolio,
                    kind=decision.kind,
                    detail=decision.reason,
                    list_client_order_id=decision.list_client_order_id,
                )
            case RefuseBoot() | BookExit():
                # Refusals raised above; bookings and holds are applied below,
                # in their own order.
                pass
            case _:
                assert_never(decision)

    # R-OG: the sales owed to the books are restored, sold and unbooked, with no venue
    # call. ONE WARNING each: the line an operator reads to learn a sale is waiting.
    for record in owed:
        portfolio.restore_position(_owed_position(record))
        restored_count += 1
        _log.warning(
            "%s: restored a position whose SALE is owed to the books -- the base is already "
            "sold, entries stay refused, and the booking completes when the entry's fills read",
            record.symbol,
            extra={
                "event": _EVENT_BOOKING_RESTORED,
                "symbol": record.symbol,
                "quantity": record.quantity,
                "sale_order_id": (
                    "" if record.pending_booking is None else record.pending_booking.order_id
                ),
            },
        )

    # I9: ASCENDING FILL TIME, so a later day's booking rolls an earlier one
    # into the history rather than absorbing it.
    #
    # P167 (R-OH-1 (1)): the parts join the exits in ONE ascending pass, because each books a
    # realised figure on its fill's day and `record_realised_pnl` rolls the ledger forward only.
    # A tie keeps the exits first, which is the order the sort sees them in.
    boot_writes: list[tuple[datetime, _Booking | tuple[_BootPart, BookPart, Position]]] = [
        *((booking.settlement.filled_at, booking) for booking in bookings),
        *(
            (part.settlement.filled_at, (part, decision, pos))
            for part, decision, pos in part_writes
        ),
    ]
    boot_writes.sort(key=lambda item: item[0])
    for _filled_at, write in boot_writes:
        if isinstance(write, _Booking):
            _book_boot_exit(write, portfolio)
            settled.add(id(write.source))
        else:
            _book_boot_part(*write, portfolio=portfolio)
    # M5o P168 (R-OH-2 (1)): the pending parts of a position the boot restored complete NOW when
    # its cost is readable, AFTER the ascending pass above because they land on the boot's own
    # day, the latest in the run, and the ledger rolls forward only. A cost still unreadable
    # leaves them pending for the entry settlement's retry.
    for restored_position in tuple(portfolio.open_positions):
        if not restored_position.pending_parts:
            continue
        try:
            completed = portfolio.complete_pending_parts(restored_position.symbol, now=utc_now())
        except ValueError:
            continue
        for done in completed:
            _log.warning(
                "%s: a pending part was completed at boot, its entry cost now known",
                restored_position.symbol,
                extra={
                    "event": _EVENT_BOOT_PENDING_PART_COMPLETED,
                    "symbol": restored_position.symbol,
                    "net_proceeds": done.net,
                    "allocated_cost": done.cost,
                    "realised": done.realised,
                    **entry_fee_fields(restored_position, portfolio),
                },
            )
    # M5o P168 (R-OH-2 (2)): the dust closes, AFTER the parts so the entry cost's remainder is
    # exact, on the boot's own day (no fill happened, so there is no earlier day to book to).
    boot_dust: list[store.DustCloseRecord] = []
    for dust_decision, dust_position in dust_writes:
        dust_now = utc_now()
        dust_quantity = dust_position.quantity
        dust_realised = portfolio.close_dust(dust_position.symbol, now=dust_now)
        boot_dust.append(
            store.DustCloseRecord(
                symbol=dust_position.symbol,
                entry_bar_time=dust_position.entry_bar_time,
                quantity=dust_quantity,
                reason=dust_decision.reason,
                realised=dust_realised,
                closed_at=dust_now,
            )
        )
        _log.warning(
            "%s: the remainder of a part-sold position was closed as DUST at boot -- below the "
            "lot step, so it cannot be sold; the parts were booked as they were sold",
            dust_position.symbol,
            extra={
                "event": _EVENT_BOOT_DUST_CLOSED,
                "symbol": dust_position.symbol,
                "list_client_order_id": dust_decision.order_list.list_client_order_id,
                "dust_quantity": dust_quantity,
                "base_total": dust_decision.dust,
                "realised": dust_realised,
                "reason": dust_decision.reason,
                **entry_fee_fields(dust_position, portfolio),
            },
        )
    held_records: list[store.PositionRecord] = [*symbol_held_records]
    for hold in holds:
        held_records.append(_as_held_record(hold.source))
        settled.add(id(hold.source))
        _block_held_exit(hold, portfolio)
    # A close whose sell FILLED goes with its exit, booked or held (C32b-3):
    # the exit is resolved here, so Site B has nothing left to resolve.
    exits: list[_Booking | _Hold] = [*bookings, *holds]
    for exited in exits:
        if (close := closing.get(exited.source.symbol)) is not None:
            settled.add(id(close))

    remaining = tuple(record for record in pending if id(record) not in settled)
    kept = {id(record) for record in remaining}
    state = store.PersistedState(
        # The store's own records, matched to the domain ones by position:
        # `_restore_pending` maps `restored.pending` one for one, in order.
        pending=tuple(
            stored
            for stored, record in zip(restored.pending, pending, strict=True)
            if id(record) in kept
        ),
        positions=(
            *held_records,
            *_position_records(portfolio.open_positions, reported=unrecorded),
        ),
        # LIVE from the portfolio: the bookings above wrote the ledger.
        ledger=(
            None
            if portfolio.ledger is None
            else store.LedgerRecord(
                realised_pnl=portfolio.ledger.realised_pnl,
                pnl_date=portfolio.ledger.pnl_date,
                trades_count=portfolio.ledger.trades_count,
            )
        ),
        daily_history={
            day: _to_day_record(summary) for day, summary in portfolio.daily_history.items()
        },
        lifetime_realised=portfolio.lifetime_realised,
        # R-OG-1 (b): a held orphan sale rides every save, as the held records do.
        orphan_sales=() if restored is None else restored.orphan_sales,
        # R-OH-1 (5): the dust closes ride every save too, or a save would erase them.
        # R-OH-2 (2): and the boot's own, so the file that deletes the position holds its dust.
        dust_closes=(() if restored is None else restored.dust_closes)
        + tuple(boot_dust)
        + _closed_dust_records(portfolio),
        # M5o P172 (R-OI (6)): the third-asset fee blocks ride every save, live from the portfolio.
        fee_blocks=_fee_block_records(portfolio),
    )
    store.save(state)
    _log.info(
        "Boot resolved %d restored record(s): %d restored, %d booked, %d held, %d dropped, %d gone",
        len(records) + len(owed) + len(placements),
        restored_count,
        len(bookings),
        len(holds) + len(symbol_held_records),
        dropped_count,
        gone_count,
        extra={
            "event": _EVENT_POSITIONS_RESOLVED,
            "records": len(records) + len(owed),
            "pending_placements": len(placements),
            "restored": restored_count,
            "booked": len(bookings),
            "held": len(holds) + len(symbol_held_records),
            "dropped": dropped_count,
            "gone": gone_count,
            "dust_closed": len(boot_dust),
        },
    )
    return _BootResolution(
        pending=remaining, state=state, held=tuple(held_records), closes=tuple(closes)
    )


def _book_boot_exit(booking: _Booking, portfolio: Portfolio) -> None:
    """Book one exit that filled while down: ledger only, on its fill's UTC day.

    ``Portfolio.book_restored_exit`` credits nothing (I7): ``free_quote`` was
    seeded from the one balance read, taken after the sale.
    """
    settlement = booking.settlement
    # The bot's own close sell is no leg of the list (C32b-3): `leg` is absent
    # rather than null, and the sell is named by its client id instead.
    exit_field = (
        {"close_client_order_id": booking.sell_id}
        if booking.decision.leg is None
        else {"leg": booking.decision.leg.value}
    )
    basis = _restored_position(booking.source, booking.decision)
    realised = portfolio.book_restored_exit(
        basis,
        exit_quote_total=booking.total,
        fee=settlement.fee,
        filled_at=settlement.filled_at,
    )
    _log.warning(
        "%s: an exit that filled while the bot was down was BOOKED at boot, ledger only",
        booking.source.symbol,
        extra={
            "event": _EVENT_EXIT_BOOKED,
            "symbol": booking.source.symbol,
            "list_client_order_id": booking.decision.order_list.list_client_order_id,
            **exit_field,
            **quote_total_fields(booking.total, booking.total_source),
            **entry_total_fields(basis.entry_quote_total),
            **entry_fee_fields(basis, portfolio),
            **settlement_fields(settlement, order_created_at=booking.leg.created_at),
            "realised": realised,
            "booked_day": settlement.filled_at.astimezone(timezone.utc).date().isoformat(),
        },
    )


def _book_boot_part(
    part: _BootPart, decision: BookPart, position: Position, *, portfolio: Portfolio
) -> None:
    """Book one executed part that expired while down: ledger only, on its fill's UTC day. R-OH.

    ``credit=False``, as for an exit: ``free_quote`` was seeded after the fill. **P167
    (R-OH-1 (1)): THE PART REALISES ITS FIGURE** against its share of the entry cost, booked to
    the fill's own day (R4) by the caller's ascending pass. The cost basis was checked in the
    DECIDE phase (:func:`_settle_boot_part`), so this cannot be the call that refuses the boot.
    """
    source = part.source
    booking = portfolio.book_partial_exit(
        source.symbol,
        order_id=decision.order_id,
        quantity=decision.executed,
        quote_total=part.total,
        fee=part.settlement.fee,
        now=part.settlement.filled_at,
        credit=False,
    )
    _log.warning(
        "%s: restored a position whose %s leg executed only part of it and expired "
        "while the bot was down. The part is BOOKED ledger-only; the remainder is "
        "sold by the bot on this symbol's candles",
        source.symbol,
        decision.leg.value,
        extra={
            "event": _EVENT_BOOT_PART_BOOKED,
            "symbol": source.symbol,
            "list_client_order_id": decision.order_list.list_client_order_id,
            "leg": decision.leg.value,
            "executed_quantity": decision.executed,
            "remaining_quantity": position.quantity,
            "net_proceeds": booking.net,
            "allocated_cost": booking.cost,
            "realised": booking.realised,
            "pending_part": booking.pending,
            **entry_fee_fields(position, portfolio),
            "booked_day": part.settlement.filled_at.astimezone(timezone.utc).date().isoformat(),
            **quote_total_fields(part.total, part.total_source),
            **settlement_fields(part.settlement, order_created_at=part.leg.created_at),
            "base_free": decision.base_free,
        },
    )


def _block_symbol_at_boot(
    symbol: str,
    portfolio: Portfolio,
    *,
    kind: str,
    detail: str,
    list_client_order_id: str | None = None,
    order_id: str | None = None,
    executed_quantity: Decimal | None = None,
) -> None:
    """R-OH-1 (7): block ``symbol``, keep its record, say so ONCE at CRITICAL. The boot goes on.

    The owner's ruling names the event, ``boot_symbol_blocked``, which is also the event the
    order-list scan uses for a symbol it blocks; ``hold`` says which of the two cases this is.
    The record stays on disk with no ``Position`` and rides every save, so a restart meets the
    same state until an operator resolves the symbol at the venue and releases the record.
    """
    portfolio.blocked_symbols[symbol] = (
        f"the boot held this symbol: {detail}. Its record is kept on disk with no position; "
        "entries here are refused until an operator resolves it at the venue and releases the "
        "record: " + _RELEASE_COMMAND
    )
    extra: dict[str, object] = {
        "event": _EVENT_BOOT_BLOCKED,
        "symbol": symbol,
        "hold": kind,
        "detail": detail,
        "resolution": (
            "Resolve the symbol at the venue, then release its record with scripts/"
            "release_position.py. The other enabled pairs trade."
        ),
    }
    if list_client_order_id is not None:
        extra["list_client_order_id"] = list_client_order_id
    if order_id is not None:
        extra["order_id"] = order_id
    if executed_quantity is not None:
        extra["executed_quantity"] = executed_quantity
    _log.critical("%s is BLOCKED at boot: %s", symbol, detail, extra=extra)


def _block_held_exit(hold: _Hold, portfolio: Portfolio) -> None:
    """Q5(b): no ``Position``, the symbol blocked, one CRITICAL. The record is kept."""
    symbol = hold.source.symbol
    list_id = hold.decision.order_list.list_client_order_id
    portfolio.blocked_symbols[symbol] = (
        f"an exit of this bot's position (order list {list_id}) FILLED while the bot was "
        "down and cannot be booked. Its record is held on disk with no position; entries "
        "here are refused until an operator enters the trade by hand and releases it: "
        + _RELEASE_COMMAND
    )
    fields = hold_fields(
        hold.held,
        quote_asset=portfolio.quote_asset,
        quantity=hold.leg.filled_quantity,
        quote_total=hold.leg.filled_quote_quantity,
    )
    fields["resolution"] = _BOOT_HOLD_RESOLUTION
    _log.critical(
        HOLD_MESSAGE,
        symbol,
        extra={
            "event": EVENT_SETTLEMENT_HELD,
            "site": "boot",
            "symbol": symbol,
            "list_client_order_id": list_id,
            **fields,
        },
    )


@asynccontextmanager
async def live_system(
    settings: Settings,
    *,
    client: ExchangeClient | None = None,
    stream: MarketDataStream | None = None,
) -> AsyncIterator[LiveSystem]:
    """Assemble the live collaborators, yield them, and tear them down.

    ``client`` and ``stream`` inject pre-built **leaf adapters**, which is what
    makes this path testable without a network. They are deliberately the only
    two seams: injecting a whole *provider* would skip the step that wires the
    provider to the client, and that step is precisely what the ownership
    behaviour depends on. Replacing a leaf keeps the boot path under test
    identical to the one production takes.

    Whatever is injected is still closed here -- see the module docstring on
    ownership.
    """
    _require_live_connection_mode(settings)
    # M5o P171 (the second prompt of that number; H7 preparation): the Testnet-only commission
    # override is refused under any other mode, HERE, before the store is read and before any
    # lock, client or venue call.
    _require_testnet_for_rate_override(settings)

    # STEP 0a: THE DURABLE STATE, READ BEFORE ANYTHING ELSE EXISTS.
    #
    # `StoreCorruptError` is NOT caught, and that is the ruling rather than an
    # omission. A store we cannot parse cannot say whether an order list is
    # RESTING at the venue or was never placed -- and those want opposite
    # actions. Booting anyway would run with `has_position` false for a symbol
    # that may hold live protection, and the first `_persist_pending` write
    # would OVERWRITE the evidence with an empty set. Refusing is the only
    # answer that preserves the file for an operator to look at.
    #
    # AHEAD OF EVERY VENUE CALL, which is three: `BinanceClient.create`
    # authenticates, `_prime_pairs` reads symbol info, `get_balances` reads the
    # account. So a corrupt store refuses before a socket, a signature or a
    # credential is used -- the shape the other boot refusals already have.
    #
    # AHEAD OF THE INSTANCE LOCK TOO. Lines below up to the `try` are outside
    # every teardown scope, so a raise between `enter_context` and that `try`
    # would leave the ExitStack to garbage collection. Reading first adds no
    # raise site to that gap. Nothing is lost by reading unlocked: `store.save`
    # replaces atomically, so a concurrent writer cannot be read half-written,
    # and a process that loses the lock exits without ever writing.
    #
    # A MISSING STORE IS NOT CORRUPTION -- `load` returns None, which is the
    # ordinary first boot and proceeds normally.
    restored = store.load()
    # ONE EVALUATION, TWO CONSUMERS. The boot gate below needs the restored
    # symbols and the executor needs the records themselves, and calling
    # `_restore_pending` twice would let the gate and the executor disagree
    # about what came back -- a second source of truth for one file read. It is
    # pure and takes the already-loaded state, so hoisting it here crosses
    # nothing: no client exists yet, no lock is held, and a raise would happen
    # earlier than it does today rather than later.
    restored_pending = _restore_pending(restored)
    # STEP 0b: P-3k's R5, BEFORE THE LOCK AND BEFORE ANY VENUE CALL. A position
    # record on a pair that is not enabled refuses the boot here, where it is
    # pure and costs nothing. Every record, including one beside a pending
    # close: C32b-3 replaced C32a's interim exclusion with the owner's final
    # design, which the resolution below applies.
    records = () if restored is None else restored.positions
    _refuse_disabled_records(records, settings)

    # Imported lazily, mirroring BufferedMarketDataProvider.create: keeps
    # python-binance and aiohttp off the import path when a fake client is
    # injected, and off it entirely for anything that only imports this module's
    # types.
    from trading_bot.data.market_data import BufferedMarketDataProvider
    from trading_bot.data.watchdog import FeedWatchdog
    from trading_bot.exchange.binance_client import BinanceClient

    # THE OUTERMOST SCOPE, and BEFORE the client. A refused instance must never
    # authenticate, so the lock precedes every venue call -- the only thing
    # ahead of it is the pure mode check. It is released in the innermost
    # `finally` of the outermost one, AFTER the client closes, so it outlives
    # every other resource: no window exists in which this process has torn
    # down but still holds the account.
    #
    # A `contextlib.ExitStack` rather than a `with` block, and the reason is
    # reviewability rather than taste: a `with` here would re-indent this
    # function's entire body, mixing a mechanical change into a semantic commit.
    #
    # ONLY WHEN THE CLIENT IS OURS TO BUILD. An injected client authenticates
    # nothing, and acquiring unconditionally would make every test of this boot
    # path contend for one lock file -- serialising a suite over a resource
    # that exists to serialise PROCESSES.
    instance_lock = ExitStack()
    if client is None:
        instance_lock.enter_context(acquire_instance_lock())

    resolved_client = client if client is not None else await BinanceClient.create(settings)
    try:
        timeframes = _pair_timeframes(settings)
        pairs = await _prime_pairs(resolved_client, timeframes)
        # P-3g: RIGHT AFTER THE PAIRS ARE PRIMED, which is where the venue first
        # says what each is quoted in, and ahead of the account read, the store's
        # resolution and both snapshots -- the first places a quote asset is used.
        _require_one_quote_asset(pairs, settings.config.trading.base_currency)
        # M5o P170 (H4, R-OI (1)): THE COMMISSION RATE OF EVERY ENABLED SYMBOL, read here and
        # nowhere later at boot, so the EIGHTH boot refusal -- neither rate source answered for a
        # symbol -- changes nothing on disk (no restored state has been touched) and opens no
        # socket. (M5o P171, R-OI-1 (2): the hourly refresh is the timer task below's, not a candle handler's.)
        commission_rates = CommissionRateBook(
            client=resolved_client,
            symbols=tuple(pairs),
            bounds=CallBounds(timeout_s=settings.config.risk.reconcile_deadline_s, attempts=1),
            # Set only after `_require_testnet_for_rate_override` at the top of this function.
            override=settings.config.exchange.testnet_commission_rate_override,
        )
        await commission_rates.read_all()
        # ONE account read, shared by both consumers below. The saved round trip
        # is the smaller half: two reads could disagree if a balance moved
        # between them, and the seeded portfolio and the unmanaged-holdings
        # snapshot would then describe different accounts. The single read is
        # taken at the EARLIER of the two original moments, so `_seed_portfolio`
        # observes exactly what it did before and the holdings snapshot now
        # observes an account state one round trip older.
        balances = await resolved_client.get_balances()
        # THE LEDGER IS THE ONE FACT THE VENUE CANNOT RE-SUPPLY, so it comes
        # from the store read at step 0a rather than from `balances`. Until
        # this line it was written and never read back -- the same
        # write-path-with-no-reader shape closed for `pending`, still open for
        # the ledger, and the reason `data/state.json` has read `"ledger":
        # null` after every run to date.
        portfolio = _seed_portfolio(
            balances,
            quote_asset=settings.config.trading.base_currency,
            ledger=_restore_ledger(restored),
            daily_history=_restore_history(restored),
            lifetime_realised=_restore_lifetime(restored),
        )
        # M5o P171 (R-OI-1 (4)): each symbol's lot step for a SALE, set BEFORE any position is
        # restored, because a restored position's held quantity is rounded down to it.
        portfolio.lot_steps = {
            symbol: context.symbol_info.effective_step_size for symbol, context in pairs.items()
        }
        # M5o P172 (step 3(e), R-OI (6)): the third-asset fee blocks the file holds, restored
        # BEFORE any record so a restored position that reveals the same fee finds its symbol
        # already blocked and says nothing a second time. Only the operator releases one.
        if restored is not None:
            portfolio.fee_blocks = {
                block.symbol: FeeBlock(asset=block.asset, entry_bar_time=block.entry_bar_time)
                for block in restored.fee_blocks
            }
        # P-3k's BOOT RESOLUTION (C32a): RESOLVE THE RECORDS, before both
        # snapshots, so each can exclude what was restored. The order-list
        # read is the boot's only one; the live-list snapshot reuses it.
        # `unrecorded` is created here so the boot's save and every later
        # save share one "once per process" set.
        unrecorded: set[str] = set()
        order_lists = await _read_order_lists(resolved_client)
        # R-OG-1 (b): THE LISTING OF OUR OWN RECENT ORDERS, before the resolution so the records
        # the file holds are still there to account for a sale. A refusal here changes nothing
        # on disk. What it finds is written AT ONCE: the next save moves `saved_at` past the
        # window it read, and a sale found but not yet on disk would be lost with it.
        found_orphans = await _scan_orphan_sales(
            resolved_client,
            restored=restored,
            symbols=tuple(pairs),
            now=utc_now(),
            deadline_s=settings.config.risk.reconcile_deadline_s,
        )
        if found_orphans and restored is not None:
            restored = restored.model_copy(
                update={"orphan_sales": (*restored.orphan_sales, *found_orphans)}
            )
            store.save(restored)
        resolution = await _resolve_restored(
            resolved_client,
            restored=restored,
            records=records,
            pending=restored_pending,
            order_lists=order_lists,
            balances=balances,
            pairs=pairs,
            portfolio=portfolio,
            deadline_s=settings.config.risk.reconcile_deadline_s,
            unrecorded=unrecorded,
        )
        restored_pending = resolution.pending
        boot_state = resolution.state
        held_records = resolution.held
        # Still before any socket, with the other four boot refusals.
        await _snapshot_unmanaged_holdings(
            resolved_client, balances=balances, pairs=pairs, portfolio=portfolio
        )
        # Beside the holdings snapshot, and after it: the two blocking
        # mechanisms are established together, so an operator meets both
        # verdicts before anything opens a socket. Still ahead of step 5.
        _snapshot_live_order_lists(order_lists, pairs=pairs, portfolio=portfolio)
        # CLOSES ONLY, and a placement here would DEADLOCK THE BOT. A restored
        # placement is resolved against the venue by the executor on the first
        # candle and released; refusing to boot over one would prevent that very
        # tick, so the bot would refuse, restart and refuse again with the
        # causing state permanently out of reach. A restored close has no such
        # path -- see `_require_something_tradeable` for why -- and is the whole
        # reason that check learned about `_pending` at all.
        #
        # Filtered HERE rather than inside the check: which kind disqualifies a
        # symbol is this root's judgement, and the check's contract stays "these
        # symbols are not tradeable".
        #
        # ANNOTATED AT M5l P81 (C32a): "A restored placement is resolved against
        # the venue by the executor on the first candle" IS NO LONGER TRUE of a
        # boot that reaches here. The boot resolution above settles every
        # restored placement or refuses the boot, so `restored_pending` holds
        # closes alone by this line. What survives: excluding a placement would
        # still deadlock, if one ever arrived here.
        _require_something_tradeable(
            pairs,
            portfolio,
            pending={record.symbol for record in restored_pending if record.kind == "close"},
        )

        provider = await BufferedMarketDataProvider.create(
            settings, client=resolved_client, stream=stream
        )
        try:
            # P-3l: the feed watchdog reports a silent pair, a lagging loop and a
            # slow handler chain. It is fed by the provider's chain observer and
            # owned by the engine, which arms it after seeding and stops it with
            # itself; nothing here reads what it logs.
            watchdog = FeedWatchdog()
            provider.observe_chain(watchdog.on_chain)
            engine = await TradingEngine.create(settings, provider=provider, watchdog=watchdog)
            # Bound before the `try` whose `finally` cancels it, so a boot that fails before the
            # task exists cannot raise an unbound name over the real error (the nested-teardown
            # rule, stated in this module's docstring).
            watermark: asyncio.Task[None] | None = None
            commission_refresh: asyncio.Task[None] | None = None
            base_reconcile: asyncio.Task[None] | None = None
            try:
                risk = RiskManager(
                    config=settings.config.risk,
                    provider=provider,
                    pairs=pairs,
                    clock=utc_now,
                    # R-OI (7): affordability holds back rate x cost, from the book's rate, read
                    # synchronously from memory (the timer task is the only refresher).
                    commission_rate=commission_rates.rate_for,
                )
                intent_logger = IntentLogger(pairs=pairs)

                # THE ROOT OWNS THE WHOLE `PersistedState`, and that ownership
                # is the ruling rather than a convenience. `store.save` is
                # WHOLE-FILE, so two writers would clobber each other: the
                # executor owns `pending`, a later accrual will own the ledger,
                # and only an object holding BOTH can write either without
                # erasing the other.
                #
                # THE MAPPING LIVES HERE for the same reason the callable does.
                # `CLAUDE.md` has outer layers "depend inward only", and the
                # composition root is the one layer permitted to know both
                # `execution/` and `persistence/` -- so `execution/` never
                # imports the store and gains no outer-to-outer edge.
                #
                # SEEDED FROM THE STORE READ AT STEP 0a. Starting from a fresh
                # `PersistedState()` when a store existed would silently ERASE
                # the ledger on the first placement -- the whole-file clobber
                # this root owns the state to prevent, arriving from inside the
                # owner.
                #
                # WHAT THIS OBJECT CARRIES, EXACTLY -- and the list is shorter
                # than it looks. This comment used to say the closures "carry
                # `ledger` across verbatim, so whatever was restored is
                # preserved through every subsequent write". That was true of
                # `ledger` and FALSE of everything C1 and C2 added, because
                # both closures REBUILD a frozen `PersistedState` from named
                # keywords: any field they do not name reverts to its default,
                # whatever this object holds. A restored `daily_history` was
                # therefore erased by the first save of the run -- the same
                # clobber, arriving through the seeding that exists to stop it.
                #
                # After C3 the closures name every field they must preserve,
                # and they take FOUR of the five from `portfolio` LIVE rather
                # than from here. So `persisted` is now the carrier of exactly
                # ONE slice -- `pending` -- read by `_persist_ledger` alone.
                # That one read is the residual its own docstring names; it is
                # UNRULED and deliberately untouched by C3.
                #
                # ANNOTATED AT M5l P79 (C30): "FOUR of the five" counted the
                # five fields `PersistedState` had before C28 added a sixth,
                # `positions`. From C30 both closures name `positions` too, and
                # read it LIVE from `portfolio.open_positions`, never from
                # here. What survives: `persisted` still carries exactly one
                # slice, `pending`, read by `_persist_ledger` alone.
                #
                # FROM C32a IT IS SEEDED FROM THE BOOT'S OWN SAVE WHEN THERE WAS
                # ONE. That save settled the restored placements; seeding from
                # the store as read would let `_persist_ledger`'s
                # `pending=persisted.pending` write them back. `unrecorded`, the
                # "once per process" set, is created before the boot resolution
                # now, so that save shares it.
                if boot_state is not None:
                    persisted = boot_state
                elif restored is not None:
                    persisted = restored
                else:
                    persisted = store.PersistedState()
                # R-OG-1 (b): the orphan sales held by the file, then any this run records.
                # A list the closures READ at serialisation time, never `persisted`'s slice,
                # for the reason the ledger is read live: a cached copy can only be equal or
                # wrong.
                orphan_records: list[store.OrphanSaleRecord] = list(persisted.orphan_sales)
                # R-OH-1 (5): the dust closes held by the file, read live by every closure for
                # the same reason, so no save erases one.
                dust_records: list[store.DustCloseRecord] = list(persisted.dust_closes)

                def _to_record(
                    record: Pending,
                ) -> store.PendingRecord | store.PendingCloseRecord:
                    """One domain record into its store shape, dispatched on ``kind``.

                    **THE MAPPING STAYS HERE, and the union is why it had to
                    grow.** `CLAUDE.md` has outer layers depend inward only, so
                    ``execution/`` never imports ``persistence/`` and the root
                    is the one layer permitted to know both. When ``_pending``
                    became ``PendingPlacement | PendingClose`` the writer alias
                    widened with it, and contravariance made a closure written
                    for placements alone stop satisfying it -- so mypy named
                    THIS site rather than letting a close reach a mapper that
                    would have dropped it. That is the union doing the work it
                    was chosen for.

                    Lifted out of the closure because it now branches; a
                    conditional expression inside a generator inside a
                    constructor is where this would have become unreadable.
                    """
                    if record.kind == "close":
                        return store.PendingCloseRecord(
                            kind="close",
                            symbol=record.symbol,
                            entry_bar_time=record.entry_bar_time,
                            generation=record.generation,
                            quantity=record.quantity,
                        )
                    return store.PendingRecord(
                        symbol=record.symbol,
                        entry_bar_time=record.entry_bar_time,
                        generation=record.generation,
                        quantity=record.quantity,
                        entry_limit=record.entry_limit,
                        stop_loss=record.stop_loss,
                        take_profit=record.take_profit,
                        protective_quantity=record.protective_quantity,
                    )

                def _persist_pending(records: tuple[Pending, ...]) -> None:
                    """Write the executor's pending set, carrying the LIVE ledger.

                    **``portfolio.ledger`` IS READ HERE, AT SERIALISATION TIME.
                    IT USED TO PASS ``persisted.ledger`` AND THAT LOST REAL
                    MONEY.** ``persisted`` is seeded from the boot read and
                    rebound only by these two closures, so its ledger slice is a
                    SNAPSHOT -- and the executor's booking path accrues through
                    ``Portfolio.close_position``, which goes through no writer
                    at all. Every pending write therefore stamped the boot value
                    over whatever had been booked since.

                    MEASURED, and it is the reason this closure changed: on
                    2026-09-06 the bot closed four positions between 06:15 and
                    10:16 -- ``-6.9908540000``, ``+1.4531076000``,
                    ``+0.9816510000``, ``+1.1078115000``, the project's first
                    profits -- and each close's pending DELETION rewrote
                    ``data/state.json`` with the boot snapshot. The file's mtime
                    was ``10:16:03``, the instant of the last booking, and its
                    contents read ``-135.8406927000``: the value from two days
                    earlier. The live accrual, ``-3.4482839000`` on a rolled
                    ``pnl_date``, never reached disk.

                    **Reading the portfolio is what makes the slice unownable by
                    a stale local.** The ledger has exactly one writer --
                    ``record_realised_pnl``, reached only from
                    ``close_position`` -- so ``portfolio.ledger`` is current
                    truth at every instant, and a closure that reads it cannot
                    be behind. A cached copy can only ever be equal or wrong.

                    **ANNOTATED AT M5l P78b (C29): "reached only from
                    ``close_position``" IS NO LONGER TRUE.** The one writer is
                    still ``record_realised_pnl``, now reached from
                    ``close_position`` and from
                    ``Portfolio.book_restored_exit``, which books an exit that
                    filled while the bot was down to the ledger only. Both
                    write the in-memory portfolio, so the conclusion stands:
                    ``portfolio.ledger`` is current truth at every instant, and
                    a closure that reads it cannot be behind.

                    **THIS IS ALSO WHAT MAKES A CLOSE ONE ATOMIC SAVE.** The
                    close's completion drops the symbol from ``_pending`` and
                    calls this once; the deletion and the accrual are now in the
                    SAME ``PersistedState`` and reach disk in the same
                    ``os.replace``. No second callback is needed and none is
                    added -- a separate completion writer would be a second
                    owner of one slice, which is the clobber this root holds the
                    whole state to prevent.

                    **THE OPEN POSITIONS ARE READ LIVE TOO, from C30 (P-3k).**
                    One record per open position, held ones included, taken
                    from ``portfolio.open_positions`` at serialisation time for
                    the reason the ledger is. So a position's record appears in
                    the same save that removes its placement record, and leaves
                    in the same save that removes its close record: every write
                    site already writes after the portfolio changed, and none
                    needs a second call.
                    """
                    nonlocal persisted
                    # EVERY FIELD BELOW IS READ LIVE FROM `portfolio`, NEVER
                    # FROM `persisted`. `persisted` is a local refreshed only
                    # by whichever closure last ran, and the history and the
                    # lifetime total change through `record_realised_pnl`,
                    # which goes through NO writer -- exactly the shape that
                    # cost four bookings on 2026-09-06 when the ledger was
                    # cached here.
                    persisted = store.PersistedState(
                        pending=tuple(_to_record(record) for record in records),
                        # The records boot HELD (Q5(b)) have no Position, so
                        # nothing live can carry them: they ride every save.
                        positions=(
                            *held_records,
                            *_position_records(portfolio.open_positions, reported=unrecorded),
                        ),
                        ledger=(
                            None
                            if portfolio.ledger is None
                            else store.LedgerRecord(
                                realised_pnl=portfolio.ledger.realised_pnl,
                                pnl_date=portfolio.ledger.pnl_date,
                                trades_count=portfolio.ledger.trades_count,
                            )
                        ),
                        daily_history={
                            day: _to_day_record(summary)
                            for day, summary in portfolio.daily_history.items()
                        },
                        lifetime_realised=portfolio.lifetime_realised,
                        orphan_sales=tuple(orphan_records),
                        dust_closes=tuple(dust_records)
                        + _closed_dust_records(portfolio, held=dust_records),
                        fee_blocks=_fee_block_records(portfolio),
                    )
                    store.save(persisted)

                def _record_orphan(orphan: OrphanSale) -> None:
                    """Hold a filled sell that no record accounts for. R-OG-1 (b).

                    Appended to the list EVERY save carries (``orphan_sales``), once per venue
                    order id, and written by the save that follows it: the executor releases
                    the close record that found it, and that release persists the state.
                    The ledger is not touched.
                    """
                    if any(held.order_id == orphan.order_id for held in orphan_records):
                        return
                    orphan_records.append(
                        store.OrphanSaleRecord(
                            symbol=orphan.symbol,
                            order_id=orphan.order_id,
                            client_order_id=orphan.client_order_id,
                            quantity=orphan.quantity,
                            quote_total=orphan.quote_total,
                            order_time=orphan.order_time,
                            recorded_at=utc_now(),
                        )
                    )

                def _record_dust(dust: DustClose) -> None:
                    """Hold a remainder the bot closed as dust, for good. R-OH-1 (5).

                    Appended to the list EVERY save carries (``dust_closes``) and never pruned,
                    and written by the save that follows it: the executor persists right after
                    handing it over, in the same write that deletes the position. The ledger is
                    not touched here (the close already booked its figure).
                    """
                    dust_records.append(
                        store.DustCloseRecord(
                            symbol=dust.symbol,
                            entry_bar_time=dust.entry_bar_time,
                            quantity=dust.quantity,
                            reason=dust.reason,
                            realised=dust.realised,
                            closed_at=dust.closed_at,
                        )
                    )

                def _persist_ledger(ledger: Ledger) -> None:
                    """Write the accrued ledger, preserving the pending set.

                    **NO LONGER AN EXACT MIRROR, and the asymmetry is the
                    point.** ``store.save`` is WHOLE-FILE, so each writer must
                    carry the other's slice across. That one now reads
                    ``portfolio.ledger`` LIVE; this one still passes
                    ``pending=persisted.pending``, and the two are not the same
                    risk.

                    **Why this side may cache where that side could not.** The
                    ledger changes through ``close_position``, which goes
                    through NO writer -- so a cached ledger goes stale
                    invisibly, which is exactly what cost four bookings on
                    2026-09-06. The pending set changes only through the
                    executor, which persists on EVERY mutation, so
                    ``persisted.pending`` is refreshed by the same act that
                    changes it.

                    **THE RESIDUAL, NAMED RATHER THAN FIXED.**
                    ``_persist_quietly`` SWALLOWS a failed delete-write by
                    design -- a stale record on disk is self-correcting where a
                    refused write is not. On that path ``_pending`` has changed
                    and ``persisted.pending`` has not, so a later ledger write
                    would restore the stale set. Narrow, reachable only through
                    a swallowed write failure, and NOT closed here: the ruling
                    that produced this commit names ``_persist_pending`` only,
                    and widening it unasked would be a second change hiding
                    inside a fix.

                    **The mapping lives HERE for the same reason the callable
                    does.** ``CLAUDE.md`` has outer layers "depend inward
                    only", and the composition root is the one layer permitted
                    to know both ``core/`` and ``persistence/``. The argument
                    is a ``core.portfolio.Ledger`` -- an INWARD type the driver
                    may name -- and ``store.LedgerRecord`` never leaves this
                    file, exactly as ``store.PendingRecord`` never leaves it.

                    **THE RECONCILER CALLS THIS**, for a venue-triggered fill it
                    books itself. The executor's own close path does NOT -- it
                    holds no ledger writer, and after this commit it does not
                    need one: its pending write carries the live ledger, so a
                    close's deletion and its accrual reach disk together.

                    **THE OPEN POSITIONS ARE READ LIVE HERE TOO, from C30.**
                    A reconciler booking removes the position from the
                    portfolio before this runs, so its record leaves in the same
                    save as its accrual, and every other position keeps its own.
                    """
                    nonlocal persisted
                    # `trades_count` comes from the ARGUMENT, beside the two
                    # fields already taken from it: the caller passes the
                    # ledger it wants written, and reading two of its three
                    # fields from the argument and the third from `portfolio`
                    # could write a record that never existed on either.
                    #
                    # The history and the lifetime total have no argument, so
                    # they are read LIVE from `portfolio` -- never from
                    # `persisted`, which is a stale local. That is the same
                    # rule the pending closure states above.
                    persisted = store.PersistedState(
                        pending=persisted.pending,
                        positions=(
                            *held_records,
                            *_position_records(portfolio.open_positions, reported=unrecorded),
                        ),
                        ledger=store.LedgerRecord(
                            realised_pnl=ledger.realised_pnl,
                            pnl_date=ledger.pnl_date,
                            trades_count=ledger.trades_count,
                        ),
                        daily_history={
                            day: _to_day_record(summary)
                            for day, summary in portfolio.daily_history.items()
                        },
                        lifetime_realised=portfolio.lifetime_realised,
                        orphan_sales=tuple(orphan_records),
                        dust_closes=tuple(dust_records)
                        + _closed_dust_records(portfolio, held=dust_records),
                        fee_blocks=_fee_block_records(portfolio),
                    )
                    store.save(persisted)

                executor = OrderExecutor(
                    client=resolved_client,
                    portfolio=portfolio,
                    budget=DispatchBudget.from_config(settings.config),
                    settlement_bounds=CallBounds(
                        timeout_s=settings.config.risk.reconcile_deadline_s, attempts=1
                    ),
                    persist_pending=_persist_pending,
                    record_orphan=_record_orphan,
                    # R-OH-1 (5): a remainder closed as dust is kept for good, in the list every
                    # save carries.
                    record_dust=_record_dust,
                    # M5o H5 (R-OH (3)): each symbol's venue filters, which decide whether the
                    # unsold remainder of a partly executed exit is sold or is dust -- the
                    # same objects the risk manager's pair contexts hold.
                    symbol_infos={symbol: ctx.symbol_info for symbol, ctx in pairs.items()},
                    # M5o P168 (R-OH-2 (3)): a restored close record beside a symbol the boot
                    # HELD is kept while the symbol is held, not released on its first candle.
                    boot_held_symbols=tuple(record.symbol for record in held_records),
                    # M5o P170 (H4, R-OI (2)): the predicted taker rate that nets the protective
                    # quantity at placement. The same book the driver refreshes hourly.
                    commission_rates=commission_rates,
                    # RESTORED, NOT RESOLVED. These are questions the previous
                    # process could not answer, handed straight to the existing
                    # first-candle path: `__call__` runs `resolve_placement` on
                    # each one out of the next bar's fresh budget. NO BOOT-TIME
                    # RESOLUTION is added here -- doing it at boot would spend
                    # an unbudgeted round trip per record ahead of the socket,
                    # and would duplicate a path that is already written,
                    # already ordered before the engine's own hook, and already
                    # fail-closed on an UNRESOLVED verdict.
                    #
                    # CORRECTED AT M5l P81 (C32a, M5l-111): "NO BOOT-TIME
                    # RESOLUTION is added here" IS NO LONGER TRUE. The owner's
                    # Q3(a) resolves restored placements at boot, bounded per
                    # GET by `reconcile_deadline_s` at one attempt, and a boot
                    # that reaches this line has settled every one of them. So
                    # `restored_pending` now holds only restored CLOSES, which
                    # Site B resolves on the first candle (Q13). The
                    # first-candle placement path stays, defensively: it still
                    # serves a placement made ambiguous during this run.
                    restored_pending=restored_pending,
                )
                engine.on_signal(
                    _build_signal_handler(
                        risk=risk,
                        intent_logger=intent_logger,
                        portfolio=portfolio,
                        pairs=pairs,
                        executor=executor,
                    )
                )
                # RECONCILE, THEN DECIDE -- and the ordering is structural
                # rather than remembered. `_notify` runs candle subscribers in
                # registration order, and the engine registers its own hook
                # inside `start()`, which runs only after this context manager
                # has yielded. So the reconciler is always subscriber zero:
                # the same bar's `evaluate` reads a ledger this pass has just
                # refreshed, and the reserved reconciliation floor is spent
                # before any dispatch could compete for it.
                reconciler = ReconciliationDriver(
                    portfolio=portfolio,
                    client=resolved_client,
                    budget=ReconciliationBudget.from_config(settings.config, timeframes=timeframes),
                    persist_ledger=_persist_ledger,
                    # M5o H5 (R-OH (1)): a booked part reaches disk through the whole-state
                    # write every executor mutation uses. (ANNOTATED AT P167, R-OH-1 (1): this
                    # said "a booked part books no realised figure, so it can reach disk
                    # without a ledger". It books one now, and `_persist_pending` reads the
                    # ledger live, so the same write carries the part's figure.)
                    persist_positions=lambda: _persist_pending(executor.pending_records()),
                )
                provider.on_candle(reconciler)
                # Subscriber ONE: Option 4 resolution, after the reconciler and
                # still before the engine's own hook. So every bar runs
                # reconcile -> resolve -> decide, and an ambiguous write from
                # the previous bar is settled out of THIS bar's fresh budget
                # before anything new can be dispatched.
                provider.on_candle(executor)
                # Subscriber TWO, and only when the boot restored a position to
                # sell (R3): after the reconciler and the executor's own
                # resolution, and still before the engine's hook, so the sale is
                # dispatched before anything new could be decided on that bar.
                if resolution.closes:
                    provider.on_candle(
                        _BootCloser(
                            executor=executor,
                            portfolio=portfolio,
                            pairs=pairs,
                            symbols=resolution.closes,
                        )
                    )
                _log.info(
                    "Composition root ready: %d pair(s), %s %s free",
                    len(pairs),
                    portfolio.free_quote,
                    portfolio.quote_asset,
                )

                def _save_state() -> None:
                    """The watermark's write: the pending set the executor holds, and the rest live."""
                    _persist_pending(executor.pending_records())

                # R-OG-2 (b): the hourly watermark. It starts from the file's own `saved_at`, so a
                # file already an hour old is saved on the first turn of the loop.
                watermark = asyncio.create_task(
                    _watermark_loop(
                        _save_state,
                        clock=utc_now,
                        sleep=asyncio.sleep,
                        interval_s=_WATERMARK_INTERVAL_S,
                        last=None if restored is None else restored.saved_at,
                    ),
                    name="scan-watermark",
                )
                # R-OI-1 (2): the hourly commission-rate refresh, on a TIMER and not on any
                # candle handler, so no dispatch path awaits it.
                commission_refresh = asyncio.create_task(
                    _commission_refresh_loop(
                        commission_rates,
                        sleep=asyncio.sleep,
                        interval_s=COMMISSION_REFRESH_INTERVAL.total_seconds(),
                    ),
                    name="commission-refresh",
                )
                # R-OI (5): the read-only base comparison, hourly and after each exit. The portfolio
                # tells it when base leaves the account, by SETTING A FLAG: the booking that
                # triggers it never awaits a balance read.
                base_reconciler = BaseReconciler(
                    client=resolved_client,
                    portfolio=portfolio,
                    assets={context.symbol_info.base_asset for context in pairs.values()},
                    dust=lambda: (
                        *dust_records,
                        *_closed_dust_records(portfolio, held=dust_records),
                    ),
                    in_flight=lambda: {record.symbol for record in executor.pending_records()},
                    timeout_s=settings.config.risk.reconcile_deadline_s,
                )
                portfolio.exit_listeners.append(base_reconciler.request)
                base_reconcile = asyncio.create_task(
                    _base_reconcile_loop(base_reconciler, interval_s=BASE_RECONCILE_INTERVAL_S),
                    name="base-reconcile",
                )
                yield LiveSystem(
                    settings=settings,
                    client=resolved_client,
                    provider=provider,
                    engine=engine,
                    risk=risk,
                    portfolio=portfolio,
                    pairs=pairs,
                    intent_logger=intent_logger,
                    reconciler=reconciler,
                    executor=executor,
                    watermark=watermark,
                    save_state=_save_state,
                    commission_rates=commission_rates,
                    commission_refresh=commission_refresh,
                    base_reconciler=base_reconciler,
                    base_reconcile=base_reconcile,
                )
            finally:
                # BOTH are cancelled BEFORE either is awaited: awaiting a cancelled task yields
                # to the loop, and a watermark task that has not yet taken its first step would
                # take it there and WRITE the store (M5o P171 found this when the second task's
                # await moved ahead of the first's cancel).
                if commission_refresh is not None:
                    commission_refresh.cancel()
                if base_reconcile is not None:
                    base_reconcile.cancel()
                if watermark is not None:
                    watermark.cancel()
                if commission_refresh is not None:
                    with suppress(asyncio.CancelledError):
                        await commission_refresh
                if base_reconcile is not None:
                    with suppress(asyncio.CancelledError):
                        await base_reconcile
                if watermark is not None:
                    with suppress(asyncio.CancelledError):
                        await watermark
                await engine.stop()
        finally:
            # Covers the narrow window in which the provider exists but the
            # engine does not: TradingEngine.create can still raise on a bad
            # strategy name, and the provider's stream owns a second AsyncClient
            # that nothing else would close. Safe to reach twice -- every stop()
            # on this path is documented idempotent.
            await provider.stop()
    finally:
        # Nested so the lock is released even if closing the client raises,
        # and released AFTER it -- which is what makes it the outermost
        # teardown despite not being the outermost `with`.
        try:
            await resolved_client.close()
        finally:
            instance_lock.close()
