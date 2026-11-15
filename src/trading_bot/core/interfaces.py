"""Abstract interfaces (ports) that decouple the layers.

Concrete adapters (the Binance client, a Telegram notifier, a SQLite
repository, individual strategies) implement these Protocols/ABCs. Higher-level
code depends only on the abstractions here — the Dependency Inversion in SOLID —
so implementations can be swapped or mocked in tests without touching callers.

Heavy third-party types (pandas) are imported only under ``TYPE_CHECKING`` so
importing this module never pulls in the data stack.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from trading_bot.core.assessment import RiskAssessment
from trading_bot.core.models import (
    Balance,
    Candle,
    CommissionRate,
    OcoOrderListRequest,
    Order,
    OrderList,
    OrderRequest,
    OtocoOrderListRequest,
    OtoOrderListRequest,
    Signal,
    SizingDecision,
    SymbolInfo,
    Ticker,
    Trade,
)
from trading_bot.core.portfolio import Portfolio

if TYPE_CHECKING:  # pragma: no cover - typing only
    import pandas as pd


class ExchangeClient(ABC):
    """Read/write access to a spot exchange over REST."""

    @abstractmethod
    async def get_balances(
        self, *, timeout_s: float | None = None, attempts: int | None = None
    ) -> list[Balance]:
        """Every asset's balance, zeros included.

        ``timeout_s`` and ``attempts`` bound one call, as on :meth:`get_my_trades`. **ADDED AT M5o
        P171 (R-OI-1 (5))**: a forced close with its held quantity unknown reads the venue's free
        base inside the dispatch budget, so the read cannot be the one unbounded call in a
        bounded sequence. The boot's read passes neither and is as it was.
        """
        ...

    @abstractmethod
    async def get_symbol_info(self, symbol: str) -> SymbolInfo: ...

    @abstractmethod
    async def get_ticker(self, symbol: str) -> Ticker: ...

    @abstractmethod
    async def get_klines(
        self,
        symbol: str,
        timeframe: str,
        *,
        limit: int = 500,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> list[Candle]:
        """Closed-or-forming candles of ``symbol``/``timeframe``, oldest first.

        With neither time given this is the latest ``limit`` bars, which is what
        the boot seed and a reseed ask for. ``start_time`` and ``end_time`` are
        timezone-aware and bound the bars' OPEN times, both inclusive, which is how
        the venue reads them; the REST backfill (H6) asks for exactly the bars a
        feed hole omitted, so a range answers with the bars in it and no others.
        An implementation that cannot serve a range must refuse it, and must not
        answer it with the latest bars: a caller that asked for a range and was
        handed something else would insert the wrong bars.

        **``timeout_s`` and ``attempts`` bound one call, and ``None`` means the
        implementation's own policy**, on the same terms as
        :meth:`get_own_open_orders`: a caller on a deadline reaches them THROUGH
        this port. The backfill supplies both, because it runs on the candle
        pipeline before the handler chain and a read that stalls there delays
        every pair.
        """
        ...

    @abstractmethod
    async def create_order(self, request: OrderRequest) -> Order: ...

    @abstractmethod
    async def cancel_order(self, symbol: str, order_id: str) -> Order: ...

    @abstractmethod
    async def get_open_orders(self, symbol: str | None = None) -> list[Order]: ...

    @abstractmethod
    async def get_own_open_orders(
        self,
        symbol: str,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> list[Order]:
        """Our RESTING orders on ``symbol``, foreign ones filtered out.

        The reconciliation compare set. ``get_open_orders`` returns *every*
        order on the symbol, ours and everyone else's; an implementation must
        return only those it can recognise as its own, and must recognise them
        by a test at least as narrow as parsing a generated identifier -- a raw
        prefix test admits a human's order that merely starts the same way.

        **Returns orders, not parsed identities.** The parsed form belongs to
        the adapter layer that generates the identifiers, and this port lives in
        ``core``, which does not import outward. A caller needing the decomposed
        identity re-parses the ``client_order_id`` carried on each order.

        **``timeout_s`` and ``attempts`` bound one call, and ``None`` means the
        implementation's own policy.** They sit on the port rather than on the
        adapter alone because a caller on a deadline must be able to bound this
        THROUGH the abstraction; a port narrower than its implementation would
        force that caller to reach past it, which defeats the port.

        **Both are supplied today, by the reconciliation driver.**
        ``ReconciliationBudget.from_config`` derives ``timeout_s`` from
        ``risk.reconcile_deadline_s`` and forces ``attempts`` to 1;
        ``ReconciliationDriver`` hands the pair to ``reconcile_open_positions``,
        which passes them straight to this method. So a caller reading this
        signature is reading a channel that is in use rather than reserved.

        Declaring a transport bound on a domain port is a transport concern
        crossing inward, and is coherent here only because this project already
        treats budgets as domain policy: ``dispatch_deadline_s`` and
        ``reconcile_deadline_s`` live in the risk config, not the exchange one.
        """
        ...

    @abstractmethod
    async def get_order(
        self,
        symbol: str,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> Order:
        """One order by the venue's id or by ours. Exactly one identifier.

        **A POINT QUERY IS A DIFFERENT INSTRUMENT FROM ENUMERATION**, and a
        reconciler needs both. MEASURED: immediately after a cancel,
        ``get_own_open_orders`` returned nothing while this endpoint still
        reported the order as ``CANCELED``. Absence from an enumeration says
        only "it does not rest"; never-placed, cancelled and filled are
        indistinguishable from there, and only this separates them.

        ``timeout_s`` and ``attempts`` bound one call, as on
        :meth:`get_own_open_orders`.

        :raises ValueError: neither identifier given, or both.
        :raises OrderNotFoundError: the venue has no such order -- which is an
            ANSWER, not a failure, and callers are expected to act on it.
        """
        ...

    @abstractmethod
    async def get_my_trades(
        self,
        symbol: str,
        *,
        order_id: str | None = None,
        limit: int | None = None,
        from_id: str | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> list[Trade]:
        """Our executed fills on ``symbol``, oldest first, each with its fee.

        **THE ONLY PORT METHOD THAT CARRIES A FEE, and a wider existing method
        cannot serve.** ``close_position``'s third caller reads ``get_order``
        point queries, whose responses carry no fills array at any width, so
        the figure is unreachable from the order shape.

        **ONE :class:`Trade` PER FILL, NOT PER ORDER.** A caller resolving an
        order's economics aggregates by :attr:`Trade.order_id`; MEASURED, one
        order can carry 23 fills at 21 distinct prices. Aggregation is
        deliberately the caller's, because a weighted average price is a
        division over money whose exact operands live here -- and that division
        reaches the 28-digit context precision on 10 of the 11 multi-fill
        orders measured, so performing it early would round a figure the
        ledger needs whole.

        ``order_id`` restricts the answer to one order's fills, which is how an
        exit is settled; ``None`` means every fill on ``symbol``.

        ``timeout_s`` and ``attempts`` bound one call, as on
        :meth:`get_own_open_orders`. ``limit`` bounds how many records the
        venue returns and ``None`` means its own default. Idempotent.

        **``from_id`` PAGES, and it is the only way to** (M5o H1). It is the
        trade id to fetch from, INCLUSIVE, and the venue documents the
        combination ``symbol`` + ``orderId`` + ``fromId`` as supported. **When
        it is absent the venue returns the MOST RECENT trades, not the first**
        (the account-endpoints page: *"Default gets most recent trades."*), so a
        caller reading every fill of one order starts at ``from_id="0"`` and
        continues from the last id it received plus one. That ``0`` is accepted,
        and that the answer is then oldest first, are UNMEASURED until the H1
        Testnet read (``docs/RUN_LEDGER.md`` section 88).
        """
        ...

    @abstractmethod
    async def get_all_orders(
        self,
        symbol: str,
        *,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        from_order_id: str | None = None,
        limit: int | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> list[Order]:
        """Orders on ``symbol``, ours and foreign, in ascending order id. R-OG-1 (b), R-OG-2 (c), (e).

        ``GET /api/v3/allOrders``, **DOCUMENTED** at IP weight 20, with the window between
        ``startTime`` and ``endTime`` limited to 24 hours and ``limit`` at most 1000
        (default 500). It exists for one caller, the boot's scan for a filled SELL of ours
        that no persisted record accounts for, and that caller owns the window arithmetic.
        Foreign orders are returned too: recognising ours is the caller's, by PARSING an
        identifier and never by prefix, as :meth:`get_own_open_orders` does.

        **TWO FORMS, AND NEVER BOTH.** A WINDOW (``start_time`` and ``end_time``, orders
        created inside it) or a CONTINUATION (``from_order_id``, orders whose id is at least
        it, DOCUMENTED as *"If orderId is set, it will get orders >= that orderId"*). The
        combination of the two is not documented as supported and cannot be measured without
        a venue call, so an implementation raises ``ValueError`` on both, on neither, and on
        a window with one end missing. The scan pages by continuing from the last id plus
        one (R-OG-2 (c)).

        **ABSTRACT, BY R-OG-2 (e).** It was a method with a raising default until P165, so a
        client that could not serve it failed at the call. Now a client that does not define
        it cannot be built, and an adapter that cannot serve it implements an explicit
        refusal (``ReplayClient`` does). ``timeout_s`` and ``attempts`` bound one call, as on
        :meth:`get_own_open_orders`. Idempotent: a read.
        """
        ...

    @abstractmethod
    async def get_all_order_lists(
        self,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> list[OrderList]:
        """Every order list on the account, live and terminal, with its status.

        **ENUMERATION RATHER THAN A POINT QUERY, and the reason is an ambiguity
        rather than a preference.** A point query by our own client order id has
        an undefined answer once that id has been used twice, and generation-0
        ids repeat within a single dispatch by construction, because the id
        derives from ``(symbol, entry_bar_time)``. Enumerating returns every
        candidate and lets the caller reason about the SET.

        **The set can genuinely hold more than one, MEASURED.** A Testnet census
        found 14 lists carrying 12 distinct ``listClientOrderId`` values, with
        one id mapping to THREE lists. A caller that keys a mapping on that id
        silently discards the others.

        ``timeout_s`` and ``attempts`` bound one call, as on
        :meth:`get_own_open_orders`, and ``None`` means the implementation's own
        policy.

        This is a READ. It cannot create, amend or cancel anything.
        """
        ...

    @abstractmethod
    async def create_otoco_order_list(
        self,
        request: OtocoOrderListRequest,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        """Place a three-leg OTOCO list: working ``LIMIT``, below stop, above target.

        **THIS IS A WRITE, AND IT IS THE FIRST ONE ON THIS PORT THAT CAN OPEN A
        POSITION.** A connection timeout here MAY HAVE LANDED, so the result of
        a failure is genuinely unknown and must not be resolved by resending.
        The recovery is to QUERY the ids we would have sent, which Q-C section 6
        makes derivable by pure computation.

        **Its own method rather than a branch shared with the OTO shape.** Q-C
        section 2 calls the arity branch irreducible and the two dispatch to
        different endpoints, so the caller selects by selecting the request type
        it built and there is no ``else`` here that cannot occur.

        ``timeout_s`` bounds one HTTP round trip and ``attempts`` bounds how
        many are made; ``None`` for either means the implementation's own
        policy. A dispatch on a deadline supplies both.
        """
        ...

    @abstractmethod
    async def create_oto_order_list(
        self,
        request: OtoOrderListRequest,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        """Place a two-leg OTO list: working ``LIMIT`` and a below stop.

        The stop-only shape, for a configuration with no take-profit. Same
        write semantics, same recovery and the same per-call bounds as
        :meth:`create_otoco_order_list`.
        """
        ...

    @abstractmethod
    async def create_oco_order_list(
        self,
        request: OcoOrderListRequest,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        """Place a two-leg OCO list: a below stop and an above target, no entry leg. **A WRITE.**

        **Declared with its caller (finding GG): the executor's settlement correction (M5o P171,
        R-OI-1 (6)).** An entry whose base commission left the account holding less than its
        protective legs rest for is re-protected for what is HELD, after the original list is
        cancelled. Same write semantics, retry classification and per-call bounds as
        :meth:`create_otoco_order_list`. **THE WIRE IS UNMEASURED**: no capture holds an OCO
        placement, so a venue refusal is an expected, handled answer and not a defect.
        """
        ...

    @abstractmethod
    async def cancel_order_list(
        self,
        symbol: str,
        order_list_id: int,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        """Cancel a whole order list by the venue's numeric id. **A WRITE.**

        Declared with its first production caller -- Q-C section 4b's close
        path -- and not before, per finding GG: port surface with no caller is
        surface written against assumptions the milestone that supplies the
        caller has not yet made.

        **ONE CALL COLLAPSES THE LIST.** MEASURED at M5c: cancelling one leg
        auto-cancelled both others, and the subsequent per-leg cancels returned
        ``-2011``. So a close path drives this ONCE and must not treat its own
        normal teardown as two errors.

        **``order_list_id`` IS THE VENUE'S NUMERIC ID, NOT OUR
        ``listClientOrderId``**, and the ``int`` says so structurally. Binance
        documents ``listClientOrderId`` as an alternative and **this project has
        never sent one**, so the close path refuses rather than gambling an
        irreversible write on an unmeasured wire parameter. Conflating the two
        spaces already cost 28 consecutive false verdicts in run 1; see
        :attr:`~trading_bot.core.models.Position.order_list_id`.

        :raises OrderNotFoundError: ``-2011``, which is **NORMAL** on this path
            rather than a failure -- the list was already terminal. It cannot
            distinguish *already cancelled* from *already filled*, and those
            demand opposite actions, which is why section 4b confirms by query
            afterwards and never by this response.

            (ANNOTATED AT M5l P85, C35, ``M5l-161``: this was FALSE of the
            venue's real answer to cancelling a LIST until C35. MEASURED on
            Testnet, 2026-10-01T18:30Z: cancelling list 401075, an ``ALL_DONE``
            list, answered ``-2011 'Unknown order list sent.'``, not the
            ``'Unknown order sent.'`` of a leg, and it surfaced as a bare
            ``OrderError``. C35 maps it here too. What survives: everything
            above.)
        """
        ...

    @abstractmethod
    async def get_commission_rate(
        self,
        symbol: str,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> CommissionRate:
        """The taker commission rate the venue reports for ``symbol``. M5o P170 (H4, R-OI (1)).

        ``GET /api/v3/account/commission``, **DOCUMENTED** at IP weight 20 and MEASURED on Testnet
        to answer with every rate at ``0.00000000`` (``docs/RUN_LEDGER.md`` section 120). The
        returned :attr:`~trading_bot.core.models.CommissionRate.taker` is the SUM of the standard,
        tax and special taker rates, with ``source`` ``SYMBOL_ENDPOINT``. The BNB-discount object
        is not applied: the settled fill's own fee asset is the authority on fee mode (R-OI (6)).

        ``timeout_s`` and ``attempts`` bound one call, as on :meth:`get_own_open_orders`. A
        read, idempotent.

        :raises ExchangeAPIError: the venue's answer lacks a section the total needs, carries an
            unparseable figure, or a total outside ``[0, 1)``; refused, never defaulted.
        """
        ...

    @abstractmethod
    async def get_account_commission_rate(
        self,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> CommissionRate:
        """The account's taker commission rate: the FALLBACK source. M5o P170 (H4, R-OI (1)).

        ``GET /api/v3/account``, **DOCUMENTED** at IP weight 20, its ``commissionRates.taker``,
        with ``source`` ``ACCOUNT_ENDPOINT`` and ``symbol`` ``None`` (the account answers for the
        account and not for a pair). The reader falls back to it when the per-symbol endpoint is
        missing or failing. Nothing here applies a BNB discount, and nothing says the account
        rate equals a symbol's: it is the best figure available when the first source is not.

        :raises ExchangeAPIError: as :meth:`get_commission_rate`.
        """
        ...

    @abstractmethod
    async def close(self) -> None: ...


# A callback invoked whenever a (closed) candle arrives on the stream.
CandleHandler = Callable[[Candle], Awaitable[None]]

# A callback invoked whenever a strategy produces a signal. This is the seam
# where risk management and execution attach to the engine.
#
# **The candle is FORWARDED, not re-read, and that is a ruling rather than a
# convenience.** `Candle.close_time` seeds every client order id under Q-C
# section 6, so whatever reaches a handler here decides what the reconciler
# later compares against what rests at the venue. `live_engine._evaluate`
# already forwards this same candle to strategies for the same reason, in its
# own words: the two are identical "but only the former stays correct if this
# call ever moves off the current stack, at which point `last_candle()` could
# already have advanced a bar". A handler sits one seam further down than a
# strategy, so the argument is stronger here, not weaker.
#
# The alternative -- taking the seed from `Signal.timestamp` -- is what this
# parameter exists to make unnecessary. That field carries
# `Field(default_factory=_utcnow)`, so a strategy that simply omits it seeds
# every id from wall-clock, and every position then classifies DIVERGED with no
# error anywhere (M5f-003). Forwarding removes the dependency on an unenforced
# strategy convention entirely.
SignalHandler = Callable[[Signal, Candle], Awaitable[None]]


class MarketDataStream(ABC):
    """A live source of streaming candles via WebSocket."""

    @abstractmethod
    def subscribe(self, symbol: str, timeframe: str, handler: CandleHandler) -> None:
        """Register ``handler`` for closed candles of ``symbol``/``timeframe``."""

    @abstractmethod
    async def start(self) -> None: ...

    @abstractmethod
    async def stop(self) -> None: ...


class MarketDataProvider(ABC):
    """Time-ordered OHLCV history plus live updates, ready for strategies.

    Bridges the REST client (history) and the live stream (updates) into the
    ``DataFrame`` :meth:`Strategy.generate_signal` consumes. Money stays
    ``Decimal`` in :meth:`last_candle`; only the DataFrame is ``float`` — that
    conversion is the one deliberate Decimal->float boundary in the system, and
    it exists because indicator maths runs on NumPy.
    """

    @abstractmethod
    def track(self, symbol: str, timeframe: str) -> None:
        """Register ``symbol``/``timeframe`` for seeding and live updates."""

    @abstractmethod
    def on_candle(self, handler: CandleHandler) -> None:
        """Register ``handler``, invoked after each newly accepted closed candle."""

    @abstractmethod
    async def start(self) -> None:
        """Seed history for every tracked pair, then begin consuming live candles."""

    @abstractmethod
    async def stop(self) -> None:
        """Stop live consumption and release owned resources. Idempotent."""

    @abstractmethod
    def get_dataframe(self, symbol: str, timeframe: str) -> pd.DataFrame:
        """Return the rolling OHLCV window for ``symbol``/``timeframe``.

        Time-ordered ascending, indexed by a tz-aware UTC ``DatetimeIndex`` named
        ``open_time``, with ``float64`` ``open``/``high``/``low``/``close``/
        ``volume`` columns. Callers may mutate the result freely.
        """

    @abstractmethod
    def candle_count(self, symbol: str, timeframe: str) -> int:
        """Number of closed candles currently buffered for the pair."""

    @abstractmethod
    def last_candle(self, symbol: str, timeframe: str) -> Candle | None:
        """Most recent closed candle, with ``Decimal`` precision intact.

        Execution and risk read prices from here, never from the ``float``
        DataFrame, so no money value is ever derived from a binary float.
        """

    @abstractmethod
    def bars_since_gap(self, symbol: str, timeframe: str) -> int | None:
        """Consecutive bars buffered since the pair's latest gap, or ``None`` if no gap.

        ``None`` means no run of missing bars has been recorded on the pair, and
        any other value counts the first bar AFTER the gap as 1. A gap is a bar
        whose ``open_time`` is more than one timeframe after the one before it
        (M5l P-3l). **Abstract rather than defaulted to ``None``**, because a
        default would let a provider that never looks for gaps answer "no gap",
        which is the one answer that disables the guard reading this.
        """

    def is_ready(self, symbol: str, timeframe: str, warmup_period: int) -> bool:
        """Whether enough candles are buffered to satisfy ``warmup_period``.

        Concrete (not abstract) because it is pure derivation from
        :meth:`candle_count`; re-implementing it per adapter would invite two
        subtly different definitions of "ready" in software that trades money.
        """
        return self.candle_count(symbol, timeframe) >= max(warmup_period, 1)


class Strategy(ABC):
    """Turns a window of market data into an optional trading signal."""

    name: str

    @property
    @abstractmethod
    def warmup_period(self) -> int:
        """Minimum number of candles required before signals are valid."""

    @abstractmethod
    def generate_signal(
        self, symbol: str, candles: pd.DataFrame, *, last_candle: Candle
    ) -> Signal | None:
        """Return a :class:`Signal` for the latest candle, or ``None`` to skip.

        ``candles`` is time-ordered OHLCV with a ``DatetimeIndex``, in
        ``float64`` -- the right shape for indicator maths and the wrong shape
        for money.

        ``last_candle`` is that same final bar with ``Decimal`` precision
        intact, and is the **only** admissible source for ``Signal.price`` and
        ``Signal.timestamp``. Rebuilding a price from the frame would round-trip
        a money value through a binary float, undoing the precision the data
        layer deliberately preserves. The ``Money`` field type rejects that
        outright -- ``Signal(price=65050.1)`` raises rather than silently
        coercing -- so handing the strategy the authoritative candle is what
        makes the correct thing also the easy one.

        Taking the whole candle rather than just its close also lets the
        strategy stamp the signal with the bar's ``close_time``. Without it
        ``Signal.timestamp`` falls back to wall-clock now, which is roughly
        right when live and completely wrong in a backtest.
        """


class RiskManager(ABC):
    """Vets signals and sizes positions against configured limits."""

    @abstractmethod
    def size_position(
        self,
        signal: Signal,
        *,
        equity: Decimal,
        price: Decimal,
        stop_price: Decimal | None = None,
    ) -> SizingDecision:
        """Return how much of ``signal.symbol`` to trade, or why nothing will be.

        ``equity`` is **total portfolio value in the quote currency** -- free
        quote balance plus the mark-to-market value of open positions -- not
        free balance alone. The distinction is the difference between "2% of
        equity per position" meaning a stable size and meaning one that shrinks
        as capital deploys. A caller must therefore *separately* confirm that
        free balance covers the resulting order.

        ``price`` is the entry reference, normally ``signal.price``, which is an
        exact ``Decimal`` taken from the closed candle the signal was computed
        on. ``stop_price`` is required only by the ``risk_per_trade`` method,
        which sizes from the distance between entry and stop.

        Returning a :class:`~trading_bot.core.models.SizingDecision` rather than
        a bare quantity is deliberate: "the account is too small for this
        symbol" is a routine outcome that must carry its reason to the operator,
        not an exception and not a silent zero.
        """

    @abstractmethod
    def evaluate(self, signal: Signal, *, portfolio: Portfolio) -> RiskAssessment:
        """Turn ``signal`` into an intent to trade, or into the reason there is none.

        The composed path: preconditions, equity, the limits, the ATR bridge,
        protective levels, sizing and affordability. Every refusal is a returned
        value naming the
        :class:`~trading_bot.core.enums.RefusalStage` it stopped at; nothing on
        this path raises for a market condition.

        **This is the only entry point.** A ``approve``-shaped method that
        checked the limits alone used to sit beside it, and it could approve an
        entry whose committed risk was unknown -- forward risk that cannot be
        priced tells the daily-loss check that an unprotected position carries
        none, which is the inverse of the truth. It is gone rather than guarded,
        so the guarantee is a property of this port's shape: only one method
        here takes a ``Portfolio``, and it refuses.

        ``portfolio`` is **read, never mutated**: recording an entry or an exit
        belongs to whoever actually places the order.

        **Not a pure function of its arguments.** Marks come from an injected
        market-data collaborator, not from ``portfolio``, so equity and
        committed risk are computed against whatever bar has most recently
        closed. The same signal and the same portfolio can evaluate differently
        on two bars, and that is the intended behaviour rather than a caveat.

        The **limits** vet entries only. A ``CLOSE`` is routed to an exit before
        any limit is consulted: an exit must always be permitted, because a
        limit that could trap an open position would be a risk rule that creates
        risk.
        """


@runtime_checkable
class Dispatcher(Protocol):
    """What the signal chain and the candle feed need from whatever places orders.

    **Two members, one per seam, and nothing else.** ``dispatch`` is the signal side:
    the one signal handler calls it after ``RiskManager.evaluate`` has answered, with
    the signal, the assessment and the candle the signal was decided on. ``__call__``
    is the candle side: the executor registers on ``MarketDataProvider.on_candle``
    ahead of the engine's own hook, so it runs first on every bar. These are the two
    entry points the live :class:`~trading_bot.execution.executor.OrderExecutor` has,
    and a simulated executor needs the same two.

    **It is a Protocol, and satisfied structurally.** The live executor does not
    subclass it and nothing has to. That is what lets a simulated executor stand in
    for the live one on the same signal chain without importing the live class, which
    pulls in the whole venue layer.

    **It replaces an abstract ``OrderExecutor`` declaring ``execute(request: OrderRequest)
    -> Order``** (the project owner's R-U, resolving U6). That class had no implementer
    and no user in ``src/`` (``M5m-124``): the live executor never subclassed it, and
    its real entry points are the two above, which take a signal and a candle and not
    an order request. A port nothing implements and nothing calls describes a seam that
    does not exist.

    ``runtime_checkable`` makes ``isinstance`` check that both members are present. It
    does NOT check their signatures; ``mypy`` does, at the call sites that pass a
    ``Dispatcher``.
    """

    async def dispatch(self, signal: Signal, assessment: RiskAssessment, candle: Candle) -> None:
        """Act on ``assessment``, which ``signal`` produced on ``candle``'s bar."""
        ...

    async def __call__(self, candle: Candle) -> None:
        """Handle a newly closed bar, before the engine decides anything on it."""
        ...


class Notifier(ABC):
    """Delivers human-facing notifications (Telegram, etc.)."""

    @abstractmethod
    async def send(self, message: str) -> None: ...


class Repository(ABC):
    """Persists signals, trades and system events."""

    @abstractmethod
    async def save_signal(self, signal: Signal) -> None: ...

    @abstractmethod
    async def save_order(self, order: Order) -> None: ...

    @abstractmethod
    async def recent_signals(self, symbol: str, *, limit: int = 50) -> Sequence[Signal]: ...
