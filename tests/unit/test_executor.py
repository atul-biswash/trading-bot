"""The order executor -- dispatch, the two refusals, and Option 4 resolution.

Fixture expressiveness, stated because it decides what these can catch:

* A double whose placements always succeed **cannot express the ambiguous
  write**. ``FakeClient`` therefore takes an explicit ``place_error`` so a
  failing placement is a first-class fixture rather than an afterthought.
* A fixture that never emits ``CLOSE`` **cannot express its refusal**, so
  ``exit_assessment`` builds a real ``ExitIntent`` -- the shape
  ``RiskManager.evaluate`` produces today, not a stand-in.
* A budget whose deadline never expires cannot express exhaustion, so
  ``DispatchBudget(deadline_s=0.0)`` is used where that is the subject.
"""

from __future__ import annotations

import ast
import inspect
import logging
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from trading_bot.core.assessment import EntryIntent, ExitIntent, RiskAssessment
from trading_bot.core.enums import (
    EntrySettlementState,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    ProtectionState,
    RefusalStage,
    SignalAction,
)
from trading_bot.core.exceptions import (
    ClientFilterRejectedError,
    CommissionRateUnavailableError,
    ExchangeConnectionError,
    FilterRejectedError,
    OrderNotFoundError,
    SymbolInfoNotPrimedError,
)
from trading_bot.core.models import (
    Balance,
    Candle,
    ExitSettlement,
    Fee,
    OcoOrderListRequest,
    Order,
    OrderList,
    OrderRequest,
    OrphanSale,
    OtocoOrderListRequest,
    OtoOrderListRequest,
    PendingPart,
    Position,
    ProtectiveLevels,
    Signal,
    SymbolInfo,
    Trade,
)
from trading_bot.core.portfolio import Portfolio
from trading_bot.exchange.ids import list_client_order_id
from trading_bot.execution.bookability import SETTLEMENT_RETRY_LIMIT
from trading_bot.execution.correction import CORRECTION_ATTEMPT_LIMIT
from trading_bot.execution.dispatch_budget import CallBounds, DispatchBudget
from trading_bot.execution.executor import (
    OrderExecutor,
    Pending,
    PendingClose,
    PendingPlacement,
)
from trading_bot.execution.reconciliation_driver import ReconciliationBudget, ReconciliationDriver
from trading_bot.execution.resolution import PlacementOutcome, PlacementVerdict

D = Decimal

SYMBOL = "BTCUSDT"
BAR = datetime(2024, 5, 1, 12, 0, tzinfo=timezone.utc)
_EXEC_LOGGER = "trading_bot.execution.executor"
#: The settlement bound the composition root derives from
#: `reconcile_deadline_s` at one attempt, at the shipped value.
SETTLEMENT_BOUNDS = CallBounds(timeout_s=3.0, attempts=1)


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------
def candle(*, close_time: datetime = BAR) -> Candle:
    return Candle(
        symbol=SYMBOL,
        timeframe="1m",
        open_time=close_time - timedelta(minutes=1),
        close_time=close_time,
        open=D("100"),
        high=D("101"),
        low=D("99"),
        close=D("100"),
        volume=D("10"),
        is_closed=True,
    )


def buy() -> Signal:
    return Signal(
        symbol=SYMBOL, action=SignalAction.BUY, price=D("100"), timestamp=BAR, strategy="t"
    )


def close_signal() -> Signal:
    return Signal(
        symbol=SYMBOL, action=SignalAction.CLOSE, price=D("100"), timestamp=BAR, strategy="t"
    )


def levels(*, stop: str | None = "95", target: str | None = "110") -> ProtectiveLevels:
    return ProtectiveLevels(
        symbol=SYMBOL,
        side=PositionSide.LONG,
        entry_price=D("100"),
        stop_loss=D(stop) if stop is not None else None,
        take_profit=D(target) if target is not None else None,
        stop_distance=D("5") if stop is not None else None,
        basis="test",
    )


def entry_assessment(*, stop: str | None = "95", target: str | None = "110") -> RiskAssessment:
    intent = EntryIntent(
        symbol=SYMBOL,
        side=OrderSide.BUY,
        quantity=D("0.5"),
        reference_price=D("100"),
        entry_limit=D("100"),
        levels=levels(stop=stop, target=target),
    )
    return RiskAssessment(
        symbol=SYMBOL, approved=True, reason="ok", stage=None, intent=intent, levels=intent.levels
    )


def exit_assessment() -> RiskAssessment:
    intent = ExitIntent(
        symbol=SYMBOL, side=OrderSide.SELL, quantity=D("0.5"), reference_price=D("100")
    )
    return RiskAssessment(symbol=SYMBOL, approved=True, reason="ok", stage=None, intent=intent)


def refused_assessment() -> RiskAssessment:
    return RiskAssessment(
        symbol=SYMBOL, approved=False, reason="no", stage=RefusalStage.LIMIT_REFUSED
    )


#: THE VENUE's numeric list id -- the real one from the first live run.
#:
#: **It was ``"1"`` until M5h, and ``"1"`` cannot express the bug the two id
#: fields exist to prevent.** A one-character numeric string sits close enough
#: to any placeholder that a test asserting it could pass for the wrong reason;
#: this value is unmistakably the venue's and unmistakably not a ``tb1-`` id.
VENUE_LIST_ID = "255471"
#: OURS, derived. Deliberately a different SHAPE, not merely a different value.
CLIENT_LIST_ID = "tb1-BTCUSDT-1714564800000-0-L"


def placed_list(list_id: str = CLIENT_LIST_ID, *, venue_id: str = VENUE_LIST_ID) -> OrderList:
    return OrderList(
        order_list_id=venue_id,
        list_client_order_id=list_id,
        list_order_status="EXECUTING",
        list_status_type="EXEC_STARTED",
        symbol=SYMBOL,
        orders=(),
    )


def live_verdict(list_id: str = "tb1-BTCUSDT-1714564800000-0-L") -> PlacementVerdict:
    """A PLACED_LIVE verdict carrying the list it matched.

    A fake whose resolver always returns NOT_PLACED cannot express any of the
    R24 behaviour, which is why this exists: until it did, all three resolution
    tests returned NOT_PLACED and the live branch was driven by nothing.
    """
    return PlacementVerdict(
        outcome=PlacementOutcome.PLACED_LIVE,
        reason="one live match",
        matched=(placed_list(list_id),),
    )


def terminal_verdict() -> PlacementVerdict:
    return PlacementVerdict(
        outcome=PlacementOutcome.PLACED_TERMINAL,
        reason="one terminal match",
        matched=(
            OrderList(
                order_list_id="2",
                list_client_order_id="tb1-BTCUSDT-1714564800000-0-L",
                list_order_status="ALL_DONE",
                list_status_type="ALL_DONE",
                symbol=SYMBOL,
                orders=(),
            ),
        ),
    )


class FakeClient:
    """Records placements; can be made to fail, which is what expresses S-ambiguous.

    **It serves ``get_order`` because dispatch now calls it**, and a raise here
    would make the fixture rather than the code decide the result -- the same
    reasoning ``FakeRootClient.get_all_order_lists`` records for the boot scan.
    ``venue_calls`` counts EVERY method that stands for a venue round trip, so
    the call-count guard has one number to assert against.

    **The fill price is BELOW the intent's limit of 100 and COHERENT with it,
    which it was not until the debit used it.** It was a real measured figure,
    ``76649.80``, against an ``entry_limit`` of 100 -- fine while the fill only
    landed on a field, and a 38,324.90 debit against a 10,000 balance once it
    drove the money. Realism about the VALUE mattered less than realism about
    the RELATIONSHIP: request above fill, which is what all five measured
    instances show.
    """

    def __init__(
        self,
        *,
        place_error: Exception | None = None,
        fill_price: str | None = "98.00000000",
        filled_quantity: str = "0.5",
        entry_quote_total: str | None = None,
        order_error: Exception | None = None,
        leg_answers: dict[str, Order | Exception] | None = None,
        cancel_answer: Exception | None = None,
        sell_answer: Order | Exception | None = None,
        trades_answers: list[list[Trade] | Exception] | None = None,
        balances: list[Balance] | Exception | None = None,
        oco_answers: list[OrderList | Exception] | None = None,
    ) -> None:
        #: What `get_my_trades` answers, in order; the LAST answer repeats.
        #: ``None`` answers one fill mirroring the CLOSE ANSWER it is paired with
        #: (`_default_settlement`, P-3f): the whole executed quantity at that
        #: answer's own quote total when it is priced, else the default sell's,
        #: fee `0.00000000` USDT, the measured value -- so a close that only
        #: needs to book settles, and the venue's total and its fills agree.
        self._trades_answers = trades_answers
        #: ``(order_id, timeout_s, attempts)`` per settlement fetch.
        self.settlements: list[tuple[str | None, float | None, int | None]] = []
        #: What the list cancel does. ``None`` succeeds; an exception is raised.
        #: `OrderNotFoundError` is how a test says ``-2011``, which is NORMAL on
        #: this path rather than a failure.
        self._cancel_answer = cancel_answer
        #: What the MARKET sell returns, or raises. ``None`` fills completely at
        #: a quote total, which is the ordinary case.
        #:
        #: **THESE TWO ARE WRITES AND EVERY EXISTING TEST LEAVES THEM ALONE.**
        #: Defaults keep the fake's behaviour identical for anything that does
        #: not close a position; only the close tests configure them.
        self._sell_answer = sell_answer
        #: PER-LEG answers for the close path's confirming query, keyed by leg
        #: code (``"SL"`` / ``"TP"``).
        #:
        #: **THE FLAT FIELDS BELOW CANNOT EXPRESS THE CLOSE TABLE, and that is
        #: why this exists.** `fill_price` and `filled_quantity` are shared by
        #: every `get_order` answer, so a fake carrying only those returns the
        #: SAME order for both protective legs -- it cannot say "the stop filled
        #: and the target did not", which is the row that decides
        #: ALREADY_CLOSED, and it cannot make one leg unreadable while the other
        #: answers, which is the row that decides HALT.
        #:
        #: ``None`` keeps the flat behaviour exactly, so every test written
        #: before the close path is unchanged.
        self._leg_answers = leg_answers
        self.place_error = place_error
        #: ``None`` makes the entry leg report no fill -- an expired FOK.
        self.fill_price = fill_price
        self.filled_quantity = filled_quantity
        #: The entry leg's ``cummulativeQuoteQty`` (P-3h). ``None`` keeps the
        #: response exactly as it was -- a price and no total, which production
        #: cannot produce (``to_order``) and which every test written before
        #: P-3h relies on to exercise the quotient fallback.
        self.entry_quote_total = entry_quote_total
        #: Makes the fill query itself fail, which is a different `None` than
        #: the one above and must stay separately expressible.
        self.order_error = order_error
        self.otoco: list[OtocoOrderListRequest] = []
        self.oto: list[OtoOrderListRequest] = []
        #: The settlement correction's OCO placements (M5o P171, R-OI-1 (6)), and what each one
        #: answers: ``oco_answers[i]`` for the i-th call (an exception is raised), the LAST
        #: repeating. ``None`` answers every call with a placed list under venue id 8888.
        self.oco: list[OcoOrderListRequest] = []
        self.oco_bounds: list[tuple[float | None, int | None]] = []
        self.oco_answers: list[OrderList | Exception] | None = oco_answers
        self.bounds: list[tuple[float | None, int | None]] = []
        self.order_queries: list[str] = []
        #: Every venue round trip this fake served, in order.
        self.venue_calls: list[str] = []
        #: What `get_balances` answers (or raises), and the bounds each call carried.
        self.balances: list[Balance] | Exception = (
            balances
            if balances is not None
            else [Balance(asset="BTC", free=D("1000"), locked=D("0"))]
        )
        self.balance_bounds: list[tuple[float | None, int | None]] = []
        #: ``(symbol, order_list_id)`` per cancel, and the SELL requests.
        self.cancelled: list[tuple[str, int]] = []
        self.sold: list[OrderRequest] = []

    async def get_order(
        self,
        symbol: str,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> Order:
        self.venue_calls.append("get_order")
        self.order_queries.append(client_order_id or "")
        if self._leg_answers is not None:
            # Keyed off the id's own leg suffix, so a test states its answers in
            # the vocabulary the code derives rather than restating a full id.
            leg = (client_order_id or "").rsplit("-", 1)[-1]
            answer = self._leg_answers[leg]
            if isinstance(answer, Exception):
                raise answer
            return answer
        if self.order_error is not None:
            raise self.order_error
        filled = D(self.filled_quantity) if self.fill_price is not None else D("0")
        return Order(
            order_id="1",
            symbol=symbol,
            side=OrderSide.BUY,
            type=OrderType.LIMIT,
            status=OrderStatus.FILLED if self.fill_price is not None else OrderStatus.EXPIRED,
            quantity=D(self.filled_quantity),
            filled_quantity=filled,
            average_price=None if self.fill_price is None else D(self.fill_price),
            filled_quote_quantity=(
                None
                if self.fill_price is None or self.entry_quote_total is None
                else D(self.entry_quote_total)
            ),
            client_order_id=client_order_id,
        )

    async def create_otoco_order_list(
        self,
        request: OtocoOrderListRequest,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        self.venue_calls.append("place")
        self.bounds.append((timeout_s, attempts))
        if self.place_error is not None:
            raise self.place_error
        self.otoco.append(request)
        return placed_list()

    async def create_oco_order_list(
        self,
        request: OcoOrderListRequest,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        """The correction's OCO placement: recorded, counted, and answered from a script."""
        self.venue_calls.append("place_oco")
        self.oco.append(request)
        self.oco_bounds.append((timeout_s, attempts))
        if self.oco_answers is None:
            return placed_list("tb1-oco", venue_id="8888")
        index = min(len(self.oco) - 1, len(self.oco_answers) - 1)
        answer = self.oco_answers[index]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def cancel_order_list(
        self,
        symbol: str,
        order_list_id: int,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        """The list cancel. Records the numeric id it was actually given.

        Recording the id is what lets a test assert the close cancelled by the
        VENUE's number rather than by ours -- the substitution that cost 28
        false verdicts in run 1 and that `Position` now separates by type.
        """
        self.venue_calls.append("cancel_order_list")
        self.cancelled.append((symbol, order_list_id))
        if self._cancel_answer is not None:
            raise self._cancel_answer
        return placed_list()

    async def create_order(self, request: OrderRequest) -> Order:
        """The MARKET sell. Records the request so its shape can be asserted."""
        self.venue_calls.append("create_order")
        self.sold.append(request)
        if isinstance(self._sell_answer, Exception):
            raise self._sell_answer
        if self._sell_answer is not None:
            return self._sell_answer
        return sell_fill()

    def _default_settlement(self, order_id: str) -> Trade:
        """The settlement fill this fake answers when a test configured none. P-3f.

        **IT MIRRORS THE CLOSE ANSWER IT IS PAIRED WITH.** When the close's own
        point query (`leg_answers["CL"]`) is a PRICED, filled `Order`, the
        settlement is one fill of exactly that quantity and quote total, so the
        venue's total and the sum of its fills AGREE and `exit_quote_totals_disagree`
        does not fire. It used to answer `sell_trade()`'s `51.25` whatever the
        order said, so every test whose close was `_sold()` at `1810.57726950`
        logged a disagreement nobody asked for (`M5k-111`). A test that INTENDS
        one configures `trades_answers` itself and requests `expect_disagreement`.
        Anything else -- no `CL` answer, an unpriced one -- keeps the old default.
        """
        answer = (self._leg_answers or {}).get("CL")
        if (
            isinstance(answer, Order)
            and answer.filled_quantity > 0
            and answer.filled_quote_quantity is not None
        ):
            return sell_trade(
                order_id=order_id,
                quantity=answer.filled_quantity,
                quote=answer.filled_quote_quantity,
            )
        return sell_trade(order_id=order_id)

    def _entry_trades(self) -> list[Trade]:
        """The ENTRY's fills, M5o H1: one BUY fill mirroring the entry `get_order` answer.

        The whole executed quantity at the entry's price, at its quote total when the
        fake was given one and else the exact product, commission `0.00000000` BTC --
        the denomination and amount MEASURED on every BUY in the capture whose SHA-256
        is 111d1c15a3c5fff56148f172bfbcbec85baf5aabe2128f34fb622cafe5463970. So the
        order's venue total and its fills AGREE, as they did on all six entries of
        `docs/RUN_LEDGER.md` section 26. An expired entry has no fills.
        """
        if self.fill_price is None:
            return []
        quantity = D(self.filled_quantity)
        quote = (
            D(self.entry_quote_total)
            if self.entry_quote_total is not None
            else D(self.fill_price) * quantity
        )
        return [
            Trade(
                trade_id="5",
                order_id="1",
                symbol=SYMBOL,
                side=OrderSide.BUY,
                quantity=quantity,
                price=D(self.fill_price),
                quote_quantity=quote,
                fee=Fee(amount=D("0.00000000"), asset="BTC"),
                filled_at=BAR,
            )
        ]

    async def get_balances(
        self, *, timeout_s: float | None = None, attempts: int | None = None
    ) -> list[Balance]:
        """The held-unknown forced close's free-base read (M5o P171, R-OI-1 (5)).

        Counted in `venue_calls` like every round trip, and its bounds are recorded in
        `balance_bounds`. Answers ample BTC unless a test says otherwise (`balances`), so a close
        that reads it sells the whole bought quantity as it did before the read existed.
        """
        self.venue_calls.append("get_balances")
        self.balance_bounds.append((timeout_s, attempts))
        if isinstance(self.balances, Exception):
            raise self.balances
        return list(self.balances)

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
        """The settlement read. Counted in `venue_calls` like every round trip."""
        self.venue_calls.append("get_my_trades")
        self.settlements.append((order_id, timeout_s, attempts))
        if self._trades_answers is None and order_id == "1":
            floor = int(from_id) if from_id is not None else 0
            return [t for t in self._entry_trades() if int(t.trade_id) >= floor]
        if self._trades_answers is None:
            return [self._default_settlement(order_id or "777")]
        answer = (
            self._trades_answers.pop(0)
            if len(self._trades_answers) > 1
            else self._trades_answers[0]
        )
        if isinstance(answer, Exception):
            raise answer
        return list(answer)

    async def get_all_order_lists(
        self,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> list[OrderList]:
        """The enumeration ``resolve_placement`` asks.

        **IT EXISTS SO A ROUTING MISTAKE IS OBSERVABLE**, and it was added
        because a mutation proved invisible without it. Before it, this fake
        had no such method: a record wrongly routed to ``resolve_placement``
        made the call raise ``AttributeError``, which that function catches
        INTERNALLY and converts to an ``UNRESOLVED`` verdict -- so nothing
        escaped, nothing was logged, and ``venue_calls`` stayed empty. A close
        that was resolved-and-failed looked exactly like one that was skipped.

        Returning empty rather than raising, for ``FakeRootClient``'s stated
        reason: an unconfigured answer from a venue call is a real
        classification, and a raise would let the fixture decide the result.
        """
        self.venue_calls.append("get_all_order_lists")
        return []

    async def create_oto_order_list(
        self,
        request: OtoOrderListRequest,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        self.venue_calls.append("place")
        self.bounds.append((timeout_s, attempts))
        if self.place_error is not None:
            raise self.place_error
        self.oto.append(request)
        return placed_list()


class RecordingWriter:
    """Captures every durable write; can be made to fail.

    Stands in for the composition root's closure. It records the tuple it was
    handed on every call, so a test can assert what reached DISK independently
    of what remains in memory -- which is the whole of what U2's Reading A
    turns on.
    """

    def __init__(self, *, error: Exception | None = None, fail_from: int = 0) -> None:
        self.error = error
        #: Index of the first call that raises. ``0`` fails the durable write
        #: before the venue call; ``1`` lets that one through and fails the
        #: rewrite after removal -- which is the only way to reach FORK 3's
        #: path, since FORK 1 puts the write first.
        self.fail_from = fail_from
        self.calls: list[tuple[PendingPlacement, ...]] = []

    def __call__(self, records: tuple[PendingPlacement, ...]) -> None:
        index = len(self.calls)
        self.calls.append(records)
        if self.error is not None and index >= self.fail_from:
            raise self.error

    def symbols(self, index: int = -1) -> list[str]:
        return [record.symbol for record in self.calls[index]]


async def _no_sleep(seconds: float) -> None:
    """The entry settlement's wait, injected away: no test sleeps (M5o H1)."""


def build(
    *,
    client: Any = None,
    deadline_s: float = 9.0,
    portfolio: Portfolio | None = None,
    persist: Any = None,
    sleep: Any = _no_sleep,
    record_orphan: Any = None,
    commission_rates: Any = None,
    symbol_infos: Any = None,
) -> tuple[OrderExecutor, FakeClient, Portfolio]:
    resolved_client = client if client is not None else FakeClient()
    resolved_portfolio = portfolio if portfolio is not None else Portfolio(free_quote=D("10000"))
    executor = OrderExecutor(
        client=resolved_client,  # type: ignore[arg-type]
        portfolio=resolved_portfolio,
        budget=DispatchBudget(deadline_s=deadline_s),
        settlement_bounds=SETTLEMENT_BOUNDS,
        persist_pending=persist,
        sleep=sleep,
        record_orphan=record_orphan,
        commission_rates=commission_rates,
        symbol_infos=symbol_infos,
    )
    return executor, resolved_client, resolved_portfolio


@pytest.fixture
def expect_disagreement() -> None:
    """Opt a test IN to `exit_quote_totals_disagree` firing, exactly once. P-3f.

    Requested by name and used by nothing else: the guard below reads the
    request's fixture names, so a test that INTENDS the line says so in its
    signature and a test that does not is held to its absence.
    """


@pytest.fixture(autouse=True)
def _disagreement_fires_only_where_intended(request: pytest.FixtureRequest) -> Iterator[None]:
    """P-3f: `exit_quote_totals_disagree` fires in the tests that ask for it, once, and nowhere else.

    It counts with its own handler on the root logger, NOT `caplog`, because a
    test that raises `caplog.at_level(CRITICAL)` hides a WARNING from `caplog`
    -- the blindness that let eleven tests log a disagreement nobody read
    (`M5k-111`). A check in TEARDOWN, so it reports against the test that
    caused the line. MUTATIONS: revert the fake's mirrored default settlement
    (five tests fail), or log the line twice (the intended tests fail).
    """
    lines: list[logging.LogRecord] = []

    class _Catch(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if vars(record).get("event") == "exit_quote_totals_disagree":
                lines.append(record)

    handler = _Catch(level=logging.DEBUG)
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        yield
    finally:
        root.removeHandler(handler)
    if "expect_disagreement" in request.fixturenames:
        assert len(lines) == 1, f"an intended disagreement must fire exactly once, saw {len(lines)}"
    else:
        assert lines == [], f"{len(lines)} unintended exit_quote_totals_disagree line(s)"


def _records(caplog: pytest.LogCaptureFixture, event: str) -> list[logging.LogRecord]:
    """By logger NAME, never by position -- caplog captures collaborators too."""
    return [
        r for r in caplog.records if r.name == _EXEC_LOGGER and getattr(r, "event", None) == event
    ]


# --------------------------------------------------------------------------
# Dispatch, happy path
# --------------------------------------------------------------------------
class TestDispatch:
    async def test_an_approved_entry_places_an_otoco_list(self) -> None:
        executor, client, _ = build()

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert len(client.otoco) == 1
        assert client.otoco[0].symbol == SYMBOL

    async def test_a_stop_only_entry_places_an_oto_list(self) -> None:
        executor, client, _ = build()

        await executor.dispatch(buy(), entry_assessment(target=None), candle())

        assert len(client.oto) == 1
        assert client.otoco == []

    async def test_the_per_call_bounds_reach_the_client(self) -> None:
        """The dispatch budget is SPENT, not merely held."""
        executor, client, _ = build()

        await executor.dispatch(buy(), entry_assessment(), candle())

        timeout_s, attempts = client.bounds[0]
        assert timeout_s is not None and timeout_s > 0
        assert attempts == 1

    async def test_the_seed_is_the_candles_close_time_not_the_signals_timestamp(self) -> None:
        """R20. The signal carries a DIFFERENT time here, so the two are
        distinguishable -- a fixture where they agreed could not express this,
        and `Signal.timestamp` defaults to wall-clock when a strategy omits it.
        """
        executor, client, _ = build()
        other_bar = BAR + timedelta(minutes=7)

        await executor.dispatch(buy(), entry_assessment(), candle(close_time=other_bar))

        assert client.otoco[0].entry_bar_time == other_bar

    async def test_a_refused_assessment_dispatches_nothing(self) -> None:
        executor, client, _ = build()

        await executor.dispatch(buy(), refused_assessment(), candle())

        assert client.otoco == [] and client.oto == []


# --------------------------------------------------------------------------
# M5o P170 (H4, R-OI (2)) -- the netted protective quantity
# --------------------------------------------------------------------------
class _Rates:
    """A commission-rate book double: a rate per symbol, and a refusal for any other."""

    def __init__(self, rates: dict[str, Decimal]) -> None:
        self._rates = rates

    def rate_for(self, symbol: str) -> Decimal:
        if symbol not in self._rates:
            raise CommissionRateUnavailableError(f"no commission rate is held for {symbol!r}")
        return self._rates[symbol]


def _btc_info() -> dict[str, SymbolInfo]:
    """Step 0.001, so an entry of 0.5 at rate 0.001 nets 0.4995 down to 0.499."""
    return {
        SYMBOL: SymbolInfo(
            symbol=SYMBOL,
            base_asset="BTC",
            quote_asset="USDT",
            price_tick=D("0.01"),
            step_size=D("0.001"),
            min_qty=D("0.001"),
            min_notional=D("5"),
        )
    }


class TestTheNettedProtectiveQuantity:
    """G5, G6 and G1 of ``docs/RUN_LEDGER.md`` section 130, at the executor."""

    async def test_the_request_the_record_and_the_position_carry_the_netted_quantity(
        self,
    ) -> None:
        """The same figure on all three, so what was sent is what is classified against.

        MUTATION: send the whole quantity (survey `d1`); drop it from the pending record
        (`d10`); drop it from the opened position.
        """
        persisted: list[tuple[Pending, ...]] = []
        executor, client, portfolio = build(
            persist=lambda records: persisted.append(tuple(records)),
            commission_rates=_Rates({SYMBOL: D("0.001")}),
            symbol_infos=_btc_info(),
        )

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert client.otoco[0].quantity == D("0.5")
        assert client.otoco[0].protective_quantity == D("0.499")
        first = persisted[0][0]
        assert isinstance(first, PendingPlacement)
        assert first.protective_quantity == D("0.499")
        assert portfolio.positions[SYMBOL].protective_quantity == D("0.499")
        assert portfolio.positions[SYMBOL].quantity == D("0.5")

    async def test_a_stop_only_entry_nets_its_single_protective_leg(self) -> None:
        executor, client, portfolio = build(
            commission_rates=_Rates({SYMBOL: D("0.001")}), symbol_infos=_btc_info()
        )

        await executor.dispatch(buy(), entry_assessment(target=None), candle())

        assert client.oto[0].protective_quantity == D("0.499")
        assert portfolio.positions[SYMBOL].protective_quantity == D("0.499")

    async def test_a_zero_rate_changes_nothing(self) -> None:
        """G1: `None` on the request, the record and the position (survey `d13`)."""
        persisted: list[tuple[Pending, ...]] = []
        executor, client, portfolio = build(
            persist=lambda records: persisted.append(tuple(records)),
            commission_rates=_Rates({SYMBOL: D("0")}),
            symbol_infos=_btc_info(),
        )

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert client.otoco[0].protective_quantity is None
        first = persisted[0][0]
        assert isinstance(first, PendingPlacement)
        assert first.protective_quantity is None
        assert portfolio.positions[SYMBOL].protective_quantity is None

    async def test_n1_a_netted_otoco_placement_says_so_on_its_order_placed_line(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """N1 (``docs/RUN_LEDGER.md`` section 139): step 0.001, quantity 0.5, rate 0.001, so
        ``floor_to_step(0.5 x 0.999) = 0.499`` and the line CARRIES ``protective_quantity``.

        MUTATIONS: the key dropped (survey ``p1``); the whole entry written in its place (``p3``).
        """
        executor, _, _ = build(
            commission_rates=_Rates({SYMBOL: D("0.001")}), symbol_infos=_btc_info()
        )

        with caplog.at_level(logging.INFO, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), entry_assessment(), candle())

        placed = _records(caplog, "order_placed")
        assert len(placed) == 1
        assert vars(placed[0]).get("protective_quantity") == D("0.499")
        assert vars(placed[0]).get("quantity") == D("0.5")

    async def test_n2_a_netted_stop_only_placement_says_so_too(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """N2: the OTO shape, the same figures, the same key."""
        executor, _, _ = build(
            commission_rates=_Rates({SYMBOL: D("0.001")}), symbol_infos=_btc_info()
        )

        with caplog.at_level(logging.INFO, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), entry_assessment(target=None), candle())

        placed = _records(caplog, "order_placed")
        assert len(placed) == 1
        assert vars(placed[0]).get("protective_quantity") == D("0.499")

    @pytest.mark.parametrize("zero_rate", [True, False], ids=["zero-rate", "no-book"])
    async def test_n3_a_placement_that_is_not_netted_omits_the_key_and_does_not_null_it(
        self, caplog: pytest.LogCaptureFixture, zero_rate: bool
    ) -> None:
        """N3: a zero rate, and no rate book at all. ABSENT, never ``None`` (the log schema's rule), so
        a count by presence is exact.

        MUTATION: the key written even when it is ``None`` (survey ``p2``).
        """
        if zero_rate:
            executor, _, _ = build(
                commission_rates=_Rates({SYMBOL: D("0")}), symbol_infos=_btc_info()
            )
        else:
            executor, _, _ = build()

        with caplog.at_level(logging.INFO, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), entry_assessment(), candle())

        placed = _records(caplog, "order_placed")
        assert len(placed) == 1
        assert "protective_quantity" not in vars(placed[0])

    async def test_with_no_book_nothing_is_netted(self) -> None:
        executor, client, portfolio = build()

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert client.otoco[0].protective_quantity is None
        assert portfolio.positions[SYMBOL].protective_quantity is None

    async def test_a_book_with_no_rate_for_the_symbol_refuses_and_sends_nothing(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """G5. Legs cannot be sized on a rate nobody knows; a rate of zero assumed would size them
        at the whole entry. Nothing marked, nothing persisted, nothing sent.

        MUTATION: place with `None` when the rate is missing (survey `d12`).
        """
        persisted: list[tuple[Pending, ...]] = []
        executor, client, portfolio = build(
            persist=lambda records: persisted.append(tuple(records)),
            commission_rates=_Rates({}),
            symbol_infos=_btc_info(),
        )

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), entry_assessment(), candle())

        refusals = _records(caplog, "dispatch_refused")
        assert [r.reason for r in refusals] == ["no_commission_rate"]  # type: ignore[attr-defined]
        assert client.otoco == [] and client.oto == []
        assert persisted == []
        assert SYMBOL not in portfolio.positions
        assert executor.pending_records() == ()

    async def test_an_entry_that_nets_to_nothing_is_refused_under_its_own_reason(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One lot at a positive rate floors to zero: no leg could rest for it."""
        executor, client, _ = build(
            commission_rates=_Rates({SYMBOL: D("0.001")}), symbol_infos=_btc_info()
        )
        one_lot = entry_assessment()
        assert one_lot.intent is not None
        thin = one_lot.intent.model_copy(update={"quantity": D("0.001")})
        thin_assessment = one_lot.model_copy(update={"intent": thin})

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), thin_assessment, candle())

        refusals = _records(caplog, "dispatch_refused")
        assert [r.reason for r in refusals] == ["protective_quantity_zero"]  # type: ignore[attr-defined]
        assert client.otoco == []

    async def test_a_book_needs_the_symbols_lot_steps(self) -> None:
        with pytest.raises(ValueError, match="needs symbol_infos"):
            build(commission_rates=_Rates({SYMBOL: D("0.001")}))

    async def test_a_live_resolution_opens_the_position_with_the_netted_quantity(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """G6: a placement whose response was lost, recovered as live, carries the figure that was
        SENT, from its pending record. MUTATION: omit it at the recovery caller (survey `d14`).
        """
        client = FakeClient(place_error=TimeoutError("reset"))
        executor, _, portfolio = build(
            client=client, commission_rates=_Rates({SYMBOL: D("0.001")}), symbol_infos=_btc_info()
        )
        await executor.dispatch(buy(), entry_assessment(), candle())
        assert SYMBOL not in portfolio.positions

        async def _live(*_a: Any, **_k: Any) -> PlacementVerdict:
            return live_verdict()

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _live)
        await executor(candle(close_time=BAR + timedelta(minutes=1)))

        position = portfolio.positions.get(SYMBOL)
        assert position is not None, "the live resolution recorded no position"
        assert position.protective_quantity == D("0.499")


# --------------------------------------------------------------------------
# R19 -- position construction
# --------------------------------------------------------------------------
class TestPositionConstruction:
    async def test_the_position_is_constructed_unknown(self) -> None:
        """M5e-075. A placement response is not an observation of what rests."""
        executor, _, portfolio = build()

        await executor.dispatch(buy(), entry_assessment(), candle())

        position = portfolio.positions[SYMBOL]
        assert position.protection is ProtectionState.UNKNOWN

    async def test_the_position_carries_the_requested_levels_and_the_list_id(self) -> None:
        """Reconciliation is keyed off what was REQUESTED, so the position must
        carry them or the reconciler is structurally silent on it."""
        executor, _, portfolio = build()

        await executor.dispatch(buy(), entry_assessment(), candle())

        position = portfolio.positions[SYMBOL]
        assert position.stop_loss == D("95")
        assert position.take_profit == D("110")
        assert position.order_list_id == "tb1-BTCUSDT-1714564800000-0-L"
        assert position.entry_bar_time == BAR

    async def test_no_position_is_recorded_when_the_placement_fails(self) -> None:
        executor, _, portfolio = build(client=FakeClient(place_error=TimeoutError("reset")))

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert SYMBOL not in portfolio.positions


# --------------------------------------------------------------------------
# R21 -- the two dispatch-site refusals
# --------------------------------------------------------------------------
class TestRefusals:
    async def test_close_is_refused_loudly_and_by_name(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """`RiskManager.evaluate` produces an `ExitIntent` today, so this is
        reachable. A DROPPED signal is how an operator finds the gap by not
        seeing an exit; the refusal must name itself.

        **THE REASON MOVED FROM `close_not_implemented` TO A PER-VERDICT
        STRING**, because the close path now PLANS before it refuses. What this
        test pins is unchanged and is the part that must not regress: a CLOSE
        still places nothing, and it still refuses under a name. Which name
        depends on what the confirming query found, and the verdicts have their
        own tests in `TestTheClosePlan`.

        Driven against a portfolio holding the position, so the plan runs; the
        no-position path is pinned separately.

        **DRIVEN TO A HALT VERDICT SINCE M5h's C5.** A `SELL` plan no longer
        refuses -- it cancels, re-confirms and sells. The refusal-by-name
        contract still holds for every verdict that does NOT sell, which is what
        this asserts; the executing path has its own suite.
        """
        client = FakeClient(leg_answers={"SL": _leg("0.2"), "TP": _leg("0")})
        executor, _, _ = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        refusals = _records(caplog, "dispatch_refused")
        assert len(refusals) == 1
        assert refusals[0].reason.startswith("close_")  # type: ignore[attr-defined]
        assert refusals[0].action == "CLOSE"  # type: ignore[attr-defined]
        assert client.otoco == [] and client.oto == []

    async def test_the_unprotected_branch_is_refused(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Both-disabled stays LEGAL at config load; only dispatch is refused."""
        executor, client, _ = build()

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), entry_assessment(stop=None, target=None), candle())

        refusals = _records(caplog, "dispatch_refused")
        assert len(refusals) == 1
        assert refusals[0].reason == "unprotected_branch"  # type: ignore[attr-defined]
        assert client.otoco == [] and client.oto == []

    async def test_an_exhausted_budget_refuses_rather_than_dispatching(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A budget may refuse to BEGIN work; it must never abandon one in flight.

        THE REASON IS ASSERTED, not only the refusal. A swap mutation --
        exchanging this reason with the pending-placement one -- returned 1
        rather than 2, and the 1 was the finding: an assertion on the COUNT
        survives being handed the wrong reason, so the two refusals were pinned
        as distinguishable in one direction only. This is the other direction.
        """
        executor, client, _ = build(deadline_s=0.0)

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), entry_assessment(), candle())

        refusals = _records(caplog, "dispatch_refused")
        assert len(refusals) == 1
        assert refusals[0].reason == "budget_exhausted"  # type: ignore[attr-defined]
        assert client.otoco == []


# --------------------------------------------------------------------------
# R22 -- Option 4 resolution
# --------------------------------------------------------------------------
class TestOptionFourResolution:
    async def test_a_failed_placement_leaves_a_pending_record(self) -> None:
        executor, _, _ = build(client=FakeClient(place_error=TimeoutError("reset")))

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert executor._pending[SYMBOL] == PendingPlacement(
            symbol=SYMBOL,
            entry_bar_time=BAR,
            generation=0,
            quantity=D("0.5"),
            entry_limit=D("100"),
            stop_loss=D("95"),
            take_profit=D("110"),
        )

    async def test_a_successful_placement_leaves_no_pending_record(self) -> None:
        executor, _, _ = build()

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert executor._pending == {}

    async def test_a_raise_after_a_placed_list_keeps_the_pending_record_and_refuses_the_symbol(
        self, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M5l-120: what a raise from ``_open_position`` leaves behind.

        The list is placed and its fill read, then recording the position
        raises. Since C30 the placement record leaves ``_pending`` and the
        durable set only AFTER the position exists, so the raise leaves it in
        both: memory still holds it, no removal write ever happened (so disk
        still holds the placement record the pre-placement write put there),
        and the symbol stays refused by dispatch's pending guard. Before C30
        the record was already popped and persisted away, leaving a live list
        with no record at all. MUTATION: pop the record, and rewrite the durable
        set, before ``_open_position``.

        THE RAISE ESCAPES ``dispatch``: it sits outside the placement ``try``,
        and the composition root's handler isolation is what contains it.
        """
        writer = RecordingWriter()
        executor, client, portfolio = build(persist=writer)

        def _raise(self: OrderExecutor, **_kwargs: object) -> None:
            raise RuntimeError("the portfolio refused the position")

        monkeypatch.setattr(OrderExecutor, "_open_position", _raise)

        with pytest.raises(RuntimeError):
            await executor.dispatch(buy(), entry_assessment(), candle())

        assert len(client.otoco) == 1  # the list was placed
        assert SYMBOL not in portfolio.positions
        assert list(executor._pending) == [SYMBOL]
        assert len(writer.calls) == 1  # no removal write
        assert writer.symbols() == [SYMBOL]

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), entry_assessment(), candle())

        assert len(client.otoco) == 1  # and no second list followed it
        refusals = _records(caplog, "dispatch_refused")
        assert [vars(r).get("reason") for r in refusals] == ["placement_pending"]

    async def test_a_second_dispatch_is_refused_while_one_is_pending(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Narrows the orphan window to the process-death case."""
        client = FakeClient(place_error=TimeoutError("reset"))
        executor, _, _ = build(client=client)
        await executor.dispatch(buy(), entry_assessment(), candle())
        client.place_error = None

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), entry_assessment(), candle())

        assert client.otoco == []
        refusals = _records(caplog, "dispatch_refused")
        assert len(refusals) == 1
        # ITS OWN REASON, not the budget's. Reusing "budget_exhausted" here --
        # which this code did until the mutation survey prompted a re-read --
        # sends an operator to tune the deadline for a cause that is not it.
        assert refusals[0].reason == "placement_pending"  # type: ignore[attr-defined]

    async def test_the_next_bar_resolves_and_clears_the_record(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        executor, _, _ = build(client=FakeClient(place_error=TimeoutError("reset")))
        await executor.dispatch(buy(), entry_assessment(), candle())

        async def _resolved(*_a: Any, **_k: Any) -> PlacementVerdict:
            return PlacementVerdict(outcome=PlacementOutcome.NOT_PLACED, reason="nothing rests")

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _resolved)
        await executor(candle(close_time=BAR + timedelta(minutes=1)))

        assert executor._pending == {}

    async def test_an_unresolved_verdict_keeps_the_record_and_does_not_re_place(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """FAIL-CLOSED. `CLAUDE.md`'s locked rule says re-place; the owner
        ruled the opposite and this is where that becomes live code."""
        client = FakeClient(place_error=TimeoutError("reset"))
        executor, _, _ = build(client=client)
        await executor.dispatch(buy(), entry_assessment(), candle())
        client.place_error = None

        async def _unresolved(*_a: Any, **_k: Any) -> PlacementVerdict:
            return PlacementVerdict(outcome=PlacementOutcome.UNRESOLVED, reason="query failed")

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _unresolved)
        await executor(candle(close_time=BAR + timedelta(minutes=1)))

        assert SYMBOL in executor._pending
        assert client.otoco == []  # NOT re-placed

    async def test_a_raising_resolver_is_contained_and_the_record_survives(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        executor, _, _ = build(client=FakeClient(place_error=TimeoutError("reset")))
        await executor.dispatch(buy(), entry_assessment(), candle())

        async def _boom(*_a: Any, **_k: Any) -> PlacementVerdict:
            raise RuntimeError("resolver down")

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _boom)
        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor(candle())  # must not raise

        assert SYMBOL in executor._pending
        assert len(_records(caplog, "collaborator_failed")) == 1

    async def test_the_two_resolution_outcomes_carry_distinct_event_names(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A non-resolution is the branch that leaves an orphaned list.

        Both outcomes shared one event name until now, so a reader filtering on
        `placement_resolved` counted failures as successes -- and would have
        seen a 100% resolution rate while every attempt failed. Nothing pinned
        either name: neither literal appeared anywhere outside `executor.py`.
        """
        executor, _, _ = build(client=FakeClient(place_error=TimeoutError("reset")))
        await executor.dispatch(buy(), entry_assessment(), candle())

        async def _unresolved(*_a: Any, **_k: Any) -> PlacementVerdict:
            return PlacementVerdict(outcome=PlacementOutcome.UNRESOLVED, reason="query failed")

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _unresolved)
        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor(candle())

        assert len(_records(caplog, "placement_unresolved")) == 1
        assert _records(caplog, "placement_resolved") == []

        async def _resolved(*_a: Any, **_k: Any) -> PlacementVerdict:
            # PLACED_TERMINAL, not NOT_PLACED: the latter is a MISSED DISPATCH
            # and has its own event now, so it can no longer stand for "a
            # resolution that succeeded".
            return terminal_verdict()

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _resolved)
        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor(candle())

        assert len(_records(caplog, "placement_resolved")) == 1
        assert _records(caplog, "placement_unresolved") == []

    async def test_a_live_resolution_records_the_position_it_learned_exists(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R24. Until this, a placement that LANDED but whose response we never
        saw left a live list with no Position -- unbounded, because the record
        was deleted and nothing retried.
        """
        executor, _, portfolio = build(client=FakeClient(place_error=TimeoutError("reset")))
        await executor.dispatch(buy(), entry_assessment(), candle())
        assert SYMBOL not in portfolio.positions

        async def _live(*_a: Any, **_k: Any) -> PlacementVerdict:
            return live_verdict()

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _live)
        await executor(candle(close_time=BAR + timedelta(minutes=1)))

        position = portfolio.positions[SYMBOL]
        assert position.protection is ProtectionState.UNKNOWN
        assert position.quantity == D("0.5")
        assert position.entry_price == D("100")
        assert position.stop_loss == D("95")
        assert position.take_profit == D("110")
        assert position.entry_bar_time == BAR
        assert position.order_list_id == "tb1-BTCUSDT-1714564800000-0-L"
        assert executor._pending == {}
        # THE RECOVERY PATH QUERIES TOO, per the owner's ruling 2. Without it
        # every restored position would be permanently unbookable:
        # `PendingPlacement` carries only what was REQUESTED, so a fill price
        # can never come from the record.
        #
        # MUTATION: drop the query from the `PLACED_LIVE` branch. The position
        # is still recorded, so every assertion above still passes -- only
        # this one bites.
        assert position.entry_fill_price == D("98.00000000")

    async def test_a_live_resolution_debits_the_portfolio(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """THE DEBIT, asserted separately from the Position.

        A membership assertion cannot express it: `open_position` both inserts
        and debits, so a mutation deleting only the debit would leave every
        Position assertion passing. `free_quote` overstated by the committed
        cost is what makes every SUBSEQUENT size wrong, not just this one.
        """
        portfolio = Portfolio(free_quote=D("10000"))
        executor, _, _ = build(
            client=FakeClient(place_error=TimeoutError("reset")), portfolio=portfolio
        )
        await executor.dispatch(buy(), entry_assessment(), candle())
        assert portfolio.free_quote == D("10000")  # nothing charged yet

        async def _live(*_a: Any, **_k: Any) -> PlacementVerdict:
            return live_verdict()

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _live)
        await executor(candle(close_time=BAR + timedelta(minutes=1)))

        # THE FILL, not the request -- 98 against a limit of 100. This test
        # caught the debit change on the RECOVERY path, which is the half a
        # dispatch-only test cannot reach, so the value is asserted against the
        # fill explicitly rather than merely updated.
        assert portfolio.free_quote == D("10000") - D("0.5") * D("98")
        assert portfolio.free_quote != D("10000") - D("0.5") * D("100")

    async def test_a_terminal_resolution_records_no_position(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Live and terminal are NOT one branch.

        A terminal list is MEASURED to mean the FOK expired with `executedQty`
        0 -- nothing rests and no capital moved. Constructing a position here
        would invent one and debit for money never spent. The S5 reading
        (filled, then protection triggered) agrees on the treatment: that
        position has already closed.
        """
        portfolio = Portfolio(free_quote=D("10000"))
        executor, _, _ = build(
            client=FakeClient(place_error=TimeoutError("reset")), portfolio=portfolio
        )
        await executor.dispatch(buy(), entry_assessment(), candle())

        async def _terminal(*_a: Any, **_k: Any) -> PlacementVerdict:
            return terminal_verdict()

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _terminal)
        await executor(candle(close_time=BAR + timedelta(minutes=1)))

        assert SYMBOL not in portfolio.positions
        assert portfolio.free_quote == D("10000")
        assert executor._pending == {}

    async def test_a_missed_dispatch_has_its_own_event_and_is_not_a_resolution(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A trade the bot decided to take and did not.

        It shared `placement_resolved` at INFO with the outcomes that SUCCEEDED,
        so an operator counting resolutions counted losses among them.
        """
        executor, _, _ = build(client=FakeClient(place_error=TimeoutError("reset")))
        await executor.dispatch(buy(), entry_assessment(), candle())

        async def _missed(*_a: Any, **_k: Any) -> PlacementVerdict:
            return PlacementVerdict(outcome=PlacementOutcome.NOT_PLACED, reason="nothing rests")

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _missed)
        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor(candle(close_time=BAR + timedelta(minutes=1)))

        assert len(_records(caplog, "dispatch_missed")) == 1
        assert _records(caplog, "placement_resolved") == []
        assert executor._pending == {}  # the branch still deletes and re-places nothing

    async def test_a_missed_dispatch_carries_the_economics_it_attempted(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Countable against `order_placed`, or the miss rate cannot be computed."""
        executor, _, _ = build(client=FakeClient(place_error=TimeoutError("reset")))
        await executor.dispatch(buy(), entry_assessment(), candle())

        async def _missed(*_a: Any, **_k: Any) -> PlacementVerdict:
            return PlacementVerdict(outcome=PlacementOutcome.NOT_PLACED, reason="nothing rests")

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _missed)
        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor(candle(close_time=BAR + timedelta(minutes=1)))

        record = _records(caplog, "dispatch_missed")[0]
        assert record.quantity == D("0.5")  # type: ignore[attr-defined]
        assert record.entry == D("100")  # type: ignore[attr-defined]
        assert record.stop_loss == D("95")  # type: ignore[attr-defined]
        assert record.entry_bar_time == BAR.isoformat()  # type: ignore[attr-defined]

    async def test_a_missed_dispatch_outranks_a_self_clearing_one(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """THE LEVEL IS ASSERTED, and M5f-058 is why.

        That finding measured that no test in this file asserted a log level at
        all -- a mutation demoting the orphan-leaving branch to INFO passed the
        whole suite. Level is the other property an operator filters on, so a
        terminal outcome hiding at a self-clearing one's level is invisible in
        exactly the view that matters.
        """
        executor, _, _ = build(client=FakeClient(place_error=TimeoutError("reset")))
        await executor.dispatch(buy(), entry_assessment(), candle())

        async def _missed(*_a: Any, **_k: Any) -> PlacementVerdict:
            return PlacementVerdict(outcome=PlacementOutcome.NOT_PLACED, reason="nothing rests")

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _missed)
        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor(candle(close_time=BAR + timedelta(minutes=1)))

        assert _records(caplog, "dispatch_missed")[0].levelno == logging.ERROR
        assert logging.ERROR > logging.WARNING  # the self-clearing branch's level

    async def test_a_client_refusal_leaves_no_pending_record(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """No request left the process, so there is nothing to resolve.

        The motivating case: `SymbolInfoNotPrimedError` was added to keep an
        unbounded call out of a bounded sequence, and then caused a resolver
        call next bar about an id that was never sent.
        """
        executor, _client, _ = build(
            client=FakeClient(place_error=SymbolInfoNotPrimedError("cold cache"))
        )

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), entry_assessment(), candle())

        assert executor._pending == {}
        refusals = _records(caplog, "dispatch_refused")
        assert len(refusals) == 1
        assert refusals[0].reason == "client_refusal"  # type: ignore[attr-defined]
        assert refusals[0].error_type == "SymbolInfoNotPrimedError"  # type: ignore[attr-defined]
        assert _records(caplog, "placement_ambiguous") == []

    async def test_a_venue_refusal_still_keeps_its_pending_record(self) -> None:
        """THE DIRECTION THAT MATTERS, and the one the ruling deliberately
        left alone.

        A venue refusal is UNMARKED, so it keeps its record and resolves next
        bar. Treating it as client-side would skip recovery on a placement that
        may have landed -- and this family is the sharp case, because
        `FilterRejectedError` is raised BOTH locally and by the venue on -1013.
        Only the venue-side one reaches here unmarked.
        """
        venue = FilterRejectedError(
            "Filter failure: PRICE_FILTER", filter_name="PRICE_FILTER", code=-1013
        )
        executor, _, _ = build(client=FakeClient(place_error=venue))

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert SYMBOL in executor._pending

    async def test_a_transport_failure_still_keeps_its_pending_record(self) -> None:
        """The genuinely unknown case, untouched by this split."""
        executor, _, _ = build(client=FakeClient(place_error=ExchangeConnectionError("reset")))

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert SYMBOL in executor._pending

    async def test_a_client_refusal_does_not_block_the_next_bar(self) -> None:
        """No record means no pending guard, so the symbol is dispatchable again
        immediately rather than after a bar."""
        client = FakeClient(place_error=SymbolInfoNotPrimedError("cold cache"))
        executor, _, _ = build(client=client)
        await executor.dispatch(buy(), entry_assessment(), candle())

        client.place_error = None
        await executor.dispatch(buy(), entry_assessment(), candle())

        assert len(client.otoco) == 1

    async def test_a_bar_with_nothing_pending_queries_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Predicted to be the cheap path: no pending record, no I/O at all."""
        executor, _, _ = build()
        calls: list[int] = []

        async def _spy(*_a: Any, **_k: Any) -> PlacementVerdict:
            calls.append(1)
            return PlacementVerdict(outcome=PlacementOutcome.NOT_PLACED, reason="x")

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _spy)
        await executor(candle())

        assert calls == []


# --------------------------------------------------------------------------
# The durable pending record
# --------------------------------------------------------------------------
class TestDurablePendingRecord:
    """What reaches DISK, asserted separately from what stays in memory.

    The two are the same at every site but one, and that one is U2's ruling.
    """

    async def test_the_durable_write_precedes_the_in_process_mark(self) -> None:
        """FORK 1. The durable write is the FALLIBLE step, so it runs first and
        a failure leaves ``_pending`` exactly as it was -- no rollback."""
        executor, client, _ = build(persist=RecordingWriter(error=OSError("disk full")))

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert executor._pending == {}
        assert client.otoco == []
        assert client.oto == []

    async def test_a_save_failure_refuses_with_its_own_reason(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Its own reason string: an operator must be sent to the disk, not to
        ``dispatch_deadline_s``."""
        executor, _, _ = build(persist=RecordingWriter(error=OSError("disk full")))

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), entry_assessment(), candle())

        assert [r.reason for r in _records(caplog, "dispatch_refused")] == ["store_unwritable"]
        assert len(_records(caplog, "collaborator_failed")) == 1

    async def test_the_record_written_matches_the_in_process_record(self) -> None:
        writer = RecordingWriter()
        executor, _, _ = build(client=FakeClient(place_error=TimeoutError("reset")), persist=writer)

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert writer.calls[0] == (executor._pending[SYMBOL],)

    async def test_a_successful_placement_leaves_nothing_durable(self) -> None:
        writer = RecordingWriter()
        executor, _, _ = build(persist=writer)

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert writer.symbols(0) == [SYMBOL]
        assert writer.calls[-1] == ()
        assert executor._pending == {}

    async def test_a_client_refusal_leaves_nothing_durable(self) -> None:
        """59cf256's ruling, now enforced on disk as well as in memory."""
        writer = RecordingWriter()
        executor, _, _ = build(
            client=FakeClient(place_error=SymbolInfoNotPrimedError("not primed")), persist=writer
        )

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert writer.calls[-1] == ()
        assert executor._pending == {}

    async def test_a_venue_exception_drops_the_durable_record_and_keeps_the_in_process_one(
        self,
    ) -> None:
        """U2, READING A -- BOTH halves asserted, because the ruling IS that
        the two stores disagree here.

        ``TimeoutError`` is the case that makes it matter: the branch catches
        outcomes where a list MAY be resting, and the in-process record is the
        only thing that would ever find it.
        """
        writer = RecordingWriter()
        executor, _, _ = build(client=FakeClient(place_error=TimeoutError("reset")), persist=writer)

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert writer.calls[-1] == ()  # disk forgets
        assert SYMBOL in executor._pending  # memory remembers

    async def test_placed_live_removes_the_durable_record(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        writer = RecordingWriter()
        executor, _, _ = build(client=FakeClient(place_error=TimeoutError("reset")), persist=writer)
        await executor.dispatch(buy(), entry_assessment(), candle())

        async def _live(*_a: Any, **_k: Any) -> PlacementVerdict:
            return live_verdict()

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _live)
        await executor(candle(close_time=BAR + timedelta(minutes=1)))

        assert writer.calls[-1] == ()

    async def test_not_placed_removes_the_durable_record(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        writer = RecordingWriter()
        executor, _, _ = build(client=FakeClient(place_error=TimeoutError("reset")), persist=writer)
        await executor.dispatch(buy(), entry_assessment(), candle())

        async def _gone(*_a: Any, **_k: Any) -> PlacementVerdict:
            return PlacementVerdict(outcome=PlacementOutcome.NOT_PLACED, reason="nothing rests")

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _gone)
        await executor(candle(close_time=BAR + timedelta(minutes=1)))

        assert writer.calls[-1] == ()

    async def test_unresolved_writes_nothing_further_and_keeps_the_record(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fail-closed: the record stays, so there is nothing to rewrite."""
        writer = RecordingWriter()
        executor, _, _ = build(client=FakeClient(place_error=TimeoutError("reset")), persist=writer)
        await executor.dispatch(buy(), entry_assessment(), candle())
        writes_after_dispatch = len(writer.calls)

        async def _unresolved(*_a: Any, **_k: Any) -> PlacementVerdict:
            return PlacementVerdict(outcome=PlacementOutcome.UNRESOLVED, reason="query failed")

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _unresolved)
        await executor(candle(close_time=BAR + timedelta(minutes=1)))

        assert len(writer.calls) == writes_after_dispatch
        assert SYMBOL in executor._pending

    async def test_a_delete_failure_logs_and_continues_without_raising(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """FORK 3, the opposite of FORK 2: the failure falls on the far side of
        the venue call, the order exists, and a stale record self-corrects."""
        writer = RecordingWriter(error=OSError("disk full"), fail_from=1)
        executor, _, portfolio = build(persist=writer)

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), entry_assessment(), candle())  # must not raise

        assert [r.phase for r in _records(caplog, "collaborator_failed")] == ["persist-delete"]
        assert portfolio.has_position(SYMBOL)  # the placement still landed

    async def test_no_writer_means_no_durable_write_at_all(self) -> None:
        """The ``None`` default is byte-for-byte the behaviour before this
        commit, which is what lets every other test in this file stand."""
        executor, client, _ = build()

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert executor._persist_pending is None
        assert len(client.otoco) == 1


class TestTheEntryFillPrice:
    """The entry's true cost, queried at open because ``FOK`` is terminal there.

    Q-C section 3 fixes the working leg as ``LIMIT``+``FOK``: fill-or-kill
    cannot rest, so by the time the placement returns it has filled completely
    or expired. That is REASONED from the leg type -- no entry leg has ever
    been point-queried in this project -- and it is what makes a dispatch-time
    query answerable at all. A resting ``LIMIT`` would make it useless.
    """

    async def test_the_entry_dispatch_makes_exactly_two_venue_calls(self) -> None:
        """THE CALL-COUNT GUARD, per the owner's ruling.

        MUTATION: add any venue call to the entry path -- a retry, a read-back,
        a second query. All of them break this and nothing else would catch
        them: the coherence validator contains NO call count and cannot guard
        one, and `dispatch_budget.py`'s own docstring records this count as
        having been MEASURED WRONG TWICE.

        It counts calls on the FAKE, not timing, so it is deterministic and
        says which calls in which order rather than only how many.
        """
        executor, client, _ = build()

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert client.venue_calls == ["place", "get_order", "get_my_trades"]
        assert len(client.venue_calls) == 3

    # ANNOTATED AT M5o P161 (H1), under the ruled-overturn authority: the test above
    # read `["place", "get_order"]` and `len == 2`, and its name says "two". The
    # owner's P161 instruction -- "Executor: use settlement in place of the single
    # get_order read" -- overturns that count: a filled entry now costs one order
    # read and one fills read after the placement, so three. Ledger section 87
    # predicted exactly this (+1 call, +5 weight). The name is unchanged because the
    # test's subject, the call-count guard, is; its mutation line still holds for
    # any call BEYOND these three on the clean path. The retry paths are pinned
    # below by `TestTheEntrySettlement`.

    async def test_a_filled_entry_records_what_it_actually_cost(self) -> None:
        """MUTATION: pass `entry_limit` as the fill price, or drop the argument.

        The fill and the request DIFFER here, so a fallback to the request
        fails rather than passing on a fixture where they agree. `entry_price`
        must still hold the request -- the protective geometry was derived
        from it.
        """
        executor, client, portfolio = build()

        await executor.dispatch(buy(), entry_assessment(), candle())

        position = portfolio.positions[SYMBOL]
        assert position.entry_fill_price == D("98.00000000")
        assert position.entry_price != position.entry_fill_price  # request vs fill
        # Queried by OUR id for the WORKING leg, not the list's and not a stop's.
        assert client.order_queries[0].endswith("-0-W")

    async def test_a_failed_query_leaves_the_price_absent_and_still_opens(self) -> None:
        """MUTATION: raise out of the query, or fall back to `entry_limit`.

        A dispatch that PLACED must not be turned into a failure by a
        follow-up read -- the order list is at the venue either way, and the
        position has to be recorded. `None` is the honest answer and booking
        refuses on it later.
        """
        executor, _, portfolio = build()
        executor._client.order_error = ExchangeConnectionError("boom")  # type: ignore[attr-defined]

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert portfolio.has_position(SYMBOL)
        assert portfolio.positions[SYMBOL].entry_fill_price is None

    async def test_the_debit_uses_the_fill_and_not_the_requested_limit(self) -> None:
        """MUTATION: revert to `cost=quantity * entry_limit`.

        The request (100) and the fill (98) are set APART, so the two debits
        differ: 50 against 49. A fixture where they agreed could not express
        this at all -- which is the state `long_position(entry_fill=None)`
        leaves `test_risk_manager.py`'s helper in, deliberately, and the reason
        this test lives here instead.

        `free_quote` after the open must equal the VENUE-CHARGED amount.
        """
        executor, _, portfolio = build()

        await executor.dispatch(buy(), entry_assessment(), candle())

        # 10000 - (0.5 * 98) = 9951, not 10000 - (0.5 * 100) = 9950.
        assert portfolio.free_quote == D("9951.00")
        assert portfolio.positions[SYMBOL].entry_fill_price == D("98.00000000")
        assert portfolio.positions[SYMBOL].entry_price == D("100")  # request, unchanged

    async def test_an_absent_fill_debits_the_request_and_says_so(self, caplog) -> None:  # type: ignore[no-untyped-def]
        """R1(c) option 1, and the alternative was rejected on error direction.

        MUTATION: refuse to open the position when the fill is unknown, or
        fall back silently.

        Refusing would leave a filled entry and two resting protective legs at
        the venue with nothing tracking them -- an orphan of our own making.
        Falling back is wrong by a measured amount in the CONSERVATIVE
        direction (request above fill on all five measured instances, so the
        over-debit under-states `free_quote`), and the position is unbookable
        anyway because `unrealized_pnl` raises -- so the error cannot reach the
        ledger.

        Its own event, because `entry_fill_absent` reports what the VENUE said
        and this reports the MONEY CONSEQUENCE. It also fires on the
        query-FAILURE path, which the other does not -- asserted here by
        failing the query rather than expiring the leg.
        """
        executor, _, portfolio = build()
        executor._client.order_error = ExchangeConnectionError("boom")  # type: ignore[attr-defined]

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), entry_assessment(), candle())

        assert portfolio.has_position(SYMBOL)  # NEVER an orphan of our own making
        assert portfolio.free_quote == D("9950.00")  # the request: 0.5 * 100
        records = _records(caplog, "debit_from_requested_limit")
        assert [r.entry_limit for r in records] == [D("100")]
        # And the ledger is protected regardless: this position cannot book.
        with pytest.raises(ValueError, match="cost basis is unknown"):
            portfolio.positions[SYMBOL].unrealized_pnl(D("110"))

    async def test_an_expired_fok_constructs_no_position_and_debits_nothing(
        self,
        caplog,  # type: ignore[no-untyped-def]
    ) -> None:
        """P6, CLOSED. This test asserted the DEFECT until this commit.

        MUTATION: remove the `if fill.expired` guard from `dispatch`.

        The query SUCCEEDED and the venue said nothing filled -- an FOK that
        found no counterparty, so no trade happened. Until the guard a
        `Position` was constructed anyway: a holding the account does not
        have, and since `31fc12d` a DEBIT of real capital against it.

        **`free_quote` is asserted, not merely `positions`.** A guard that
        skipped the construction but still debited would leave `positions`
        empty and the balance wrong, and only the money assertion sees that.

        Nothing rests to unwind: MEASURED, six probe lists with a FOK working
        leg read ALL_DONE/ALL_DONE, every leg EXPIRED, `executedQty` 0.
        """
        executor, _, portfolio = build()
        executor._client.fill_price = None  # type: ignore[attr-defined]

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), entry_assessment(), candle())

        assert SYMBOL not in portfolio.positions  # no phantom
        assert portfolio.free_quote == D("10000")  # and no money moved
        assert [r.status for r in _records(caplog, "entry_fill_absent")] == ["EXPIRED"]
        assert [r.reason for r in _records(caplog, "dispatch_refused")] == ["entry_leg_expired"]
        # The pending record is gone: the expired branch pops it and rewrites
        # the durable set before refusing (C30) -- there is no list to resolve
        # later. Until C30 it was popped before the query, for every outcome.
        assert executor._pending == {}

    async def test_no_save_between_placement_and_position_lacks_both_records(self) -> None:
        """M5l-102, closed at C30: the placement record leaves in the position's save.

        MUTATION: restore the removal before ``_open_position``.

        The spy reads the portfolio AT EACH WRITE, which is what the root's
        writer does: it serialises ``open_positions`` live. So each call's pair
        says whether that save would hold the placement record, the position's
        record, or neither. Under the old order the removal write held neither,
        while the fill query was still in flight.
        """
        portfolio = Portfolio(free_quote=D("10000"))
        seen: list[tuple[bool, bool]] = []

        def spy(records: tuple[PendingPlacement, ...]) -> None:
            seen.append(
                (SYMBOL in {record.symbol for record in records}, SYMBOL in portfolio.positions)
            )

        executor, _, _ = build(portfolio=portfolio, persist=spy)

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert SYMBOL in portfolio.positions
        # Before the venue call: the placement record. After it: the position.
        assert seen == [(True, False), (False, True)]

    async def test_an_expired_fok_leaves_no_placement_record_on_disk(self) -> None:
        """The expired refusal persists its removal. MUTATION: skip that persist.

        Without it the last durable write is the one made before the venue call,
        which still holds the placement record for a list that never rested.
        No position exists, so the root's writer would carry no position record
        either.
        """
        writer = RecordingWriter()
        executor, _, portfolio = build(persist=writer)
        executor._client.fill_price = None  # type: ignore[attr-defined]

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert SYMBOL not in portfolio.positions
        assert len(writer.calls) == 2
        assert writer.symbols(0) == [SYMBOL]
        assert writer.calls[-1] == ()

    async def test_a_failed_query_is_not_an_expiry(self, caplog) -> None:  # type: ignore[no-untyped-def]
        """THE AMBIGUOUS CASE, and the two errors are opposite.

        MUTATION: guard on `fill.price is None` instead of `fill.expired`.

        That mutation reads as a simplification and inverts the decision:
        silence from the venue would refuse a position that may be filled and
        protected, stranding an order list nothing tracks -- an orphan of our
        own making, which `M5h-097` names as the worst state this milestone
        recorded. Only a POSITIVE "did not fill" may refuse.

        The opposite error is bounded: a phantom is unbookable, because
        `unrealized_pnl` raises, and the next boot re-seeds `free_quote`.
        """
        executor, _, portfolio = build()
        executor._client.order_error = ExchangeConnectionError("boom")  # type: ignore[attr-defined]

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), entry_assessment(), candle())

        assert portfolio.has_position(SYMBOL)  # RECORDED, never an orphan
        assert _records(caplog, "dispatch_refused") == []  # and not refused
        assert portfolio.positions[SYMBOL].entry_fill_price is None
        # Fail-closed regardless: this position cannot reach the ledger.
        with pytest.raises(ValueError, match="cost basis is unknown"):
            portfolio.positions[SYMBOL].unrealized_pnl(D("110"))


# --------------------------------------------------------------------------
# The pending UNION -- one keyspace, two kinds
# --------------------------------------------------------------------------
def _close(symbol: str = SYMBOL) -> PendingClose:
    """A pending close against the same position the entry fixtures open."""
    return PendingClose(symbol=symbol, entry_bar_time=BAR, generation=0, quantity=D("0.5"))


class TestThePendingUnion:
    """Both kinds share ``_pending``, and the existing guards still bind.

    **THERE ARE TWO DOORS INTO ``_pending`` FOR A CLOSE, AND THIS DOCSTRING
    USED TO CLAIM THERE WERE NONE.** It read *"NOTHING IN ``src/`` CONSTRUCTS
    A ``PendingClose``"*, and that the tests reach the shape through
    ``restored_pending``, *"the only door into ``_pending`` that does not go
    through dispatch"*. Both were true when written and both went stale when
    the close path landed: ``_execute_close`` constructs a ``PendingClose``
    and writes it into ``_pending``, so it is a second door and a production
    one.

    What the tests below do is unchanged -- they still reach the shape through
    ``restored_pending``, which is still the cheapest door for a unit test.
    Only the claim that it is the ONLY one is struck.
    """

    def test_both_kinds_carry_a_tag_and_the_tags_differ(self) -> None:
        """The discriminator, asserted on the values a narrowing branches on.

        MUTATION: give ``PendingClose.kind`` the default ``"placement"``.

        Under it every narrowing in the tree silently takes the entry branch --
        including the resolver's -- and a close would be handed to
        ``resolve_placement``. Asserting the pair is what makes the tag a fact
        rather than a convention.
        """
        assert _close().kind == "close"
        assert (
            PendingPlacement(
                symbol=SYMBOL,
                entry_bar_time=BAR,
                generation=0,
                quantity=D("0.5"),
                entry_limit=D("100"),
                stop_loss=D("95"),
                take_profit=D("110"),
            ).kind
            == "placement"
        )

    def test_a_close_carries_no_entry_economics(self) -> None:
        """Four fields, and the three an exit has no business holding are absent.

        MUTATION: add ``entry_limit`` to ``PendingClose``.

        ``PendingPlacement``'s line is *"every field is something WE
        REQUESTED"*. A MARKET sell requests no limit price, so a limit here
        would be a fabricated value in the one type whose justification is that
        it holds none. Asserted over ``__slots__`` rather than by a raise: the
        dataclass is ``slots=True``, so the field's absence is structural.
        """
        assert set(PendingClose.__slots__) == {
            "symbol",
            "entry_bar_time",
            "generation",
            "quantity",
            "kind",
        }

    async def test_an_entry_is_refused_while_a_close_is_pending(self) -> None:
        """**THE REASON FOR ONE KEYSPACE, and the whole of it.**

        MUTATION: key closes in a separate dict from ``_pending``.

        The guard is ``if signal.symbol in self._pending`` and it was written
        for placements. Putting closes in the same keyspace means it refuses an
        entry during an unresolved exit with NO rewrite of entry gating -- a
        separate dict would leave it blind, and an entry could dispatch on a
        symbol the bot is midway through exiting.

        DECLARED: this passes today only because the union shares the dict.
        Nothing else in the tree would report the separation.
        """
        executor, client, _ = build()
        executor._pending[SYMBOL] = _close()

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert client.otoco == []
        assert client.oto == []
        assert client.venue_calls == []

    async def test_a_pending_close_is_skipped_by_placement_resolution(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The resolver does not answer for a close, and says nothing rather
        than answering wrongly.

        MUTATION: delete the ``kind != "placement"`` guard in ``__call__``.

        Under it a close reaches ``resolve_placement``, which asks
        ``get_all_order_lists`` whether a LIST bearing our
        ``listClientOrderId`` rests. A discretionary close is a standalone
        MARKET sell and is not a list, so that query answers ``NOT_PLACED``
        whatever actually happened -- and on the fail-closed path a wrong
        answer confidently given is worse than none.

        **WHAT ACTUALLY CATCHES THE MUTATION IS PYTHON, NOT THESE
        ASSERTIONS -- stated plainly, because two wrong predictions were spent
        establishing it and the honest answer is not the flattering one.**
        Remove the guard and the close reaches the placement branch, which
        reads ``record.entry_limit``; ``PendingClose`` has no such attribute,
        so it raises ``AttributeError`` DURING ``await executor(candle())``,
        before any assertion below is reached. That is this project's third
        kind of coverage -- enforcement by the interpreter -- and it is the
        strongest of the three, because no future edit to a test can delete
        it. It is not, however, an assertion, and the difference is recorded
        rather than glossed.

        **Two earlier attempts failed for two DIFFERENT reasons, both worth
        keeping.** The first asserted only ``venue_calls == []`` and did not
        bite: ``FakeClient`` had no ``get_all_order_lists``, so the call raised
        inside ``resolve_placement``, which catches internally and returns
        ``UNRESOLVED`` -- nothing escaped, nothing was logged, and no venue
        call was recorded because the fake was never entered. A
        resolved-and-failed close looked exactly like a skipped one. The fake
        gained the method for that reason; see it. The second added the
        ``collaborator_failed`` assertion on the theory that the exception
        escapes to ``__call__``, which it does not -- ``resolve_placement``
        swallows it one layer down.

        The three assertions below pin the INTENDED behaviour, which is worth
        pinning on its own terms: no venue call, no failure logged, record
        preserved.

        **SUPERSEDED BY `TestTheCloseResolution` BELOW.** All three assertions
        inverted when the branch stopped doing nothing: the query IS made, a
        CRITICAL IS logged, and the record is deliberately NOT preserved. What
        survives from this test is its subject -- `resolve_placement` must not
        be the instrument -- and the replacement pins that by asserting the
        derived id the query actually carries.
        """
        executor, client, _ = build(client=_resolving_client())
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.CRITICAL):
            await executor(candle())

        # `resolve_placement`'s instrument is `get_all_order_lists`; the close
        # resolution's is `get_order`. Asserting which call was made is what
        # keeps this test on its original subject.
        assert "get_all_order_lists" not in client.venue_calls
        assert client.venue_calls == ["get_order"]

    async def test_a_restored_close_reaches_the_pending_set(self) -> None:
        """The restore door, which is how a close survives a process death.

        MUTATION: narrow ``restored_pending`` back to ``PendingPlacement``.

        mypy is the instrument for the annotation; this pins the runtime half
        -- that the record arrives keyed by its symbol and is the same object,
        so the guard above has something to find.
        """
        executor = OrderExecutor(
            client=FakeClient(),  # type: ignore[arg-type]
            portfolio=Portfolio(free_quote=D("10000")),
            budget=DispatchBudget(deadline_s=9.0),
            settlement_bounds=SETTLEMENT_BOUNDS,
            restored_pending=(_close(),),
        )

        assert executor._pending == {SYMBOL: _close()}


# --------------------------------------------------------------------------
# Q-C section 4b's READ half -- plan, report, refuse
# --------------------------------------------------------------------------
CLOSE_QTY = D("0.5")
#: The venue's own quote total for a complete sell.
#:
#: **DELIBERATELY NOT `CLOSE_QTY * entry_fill`.** Entry is 98.00000000 x 0.5 =
#: 49.0; this is 51.25, so the realised figure is a non-zero +2.25 and a booking
#: that credited the wrong number, or booked nothing, changes it. A total equal
#: to the cost basis would make every P&L assertion pass at zero.
SELL_TOTAL = D("51.25000000")


def sell_fill(*, executed: Decimal = CLOSE_QTY, total: Decimal | None = SELL_TOTAL) -> Order:
    """The MARKET sell's response.

    ``total=None`` is the shape that forces the point-query fallback: the tree
    sets ``newOrderRespType`` NOWHERE, so a response carrying no
    ``cummulativeQuoteQty`` is a state the design must handle rather than
    assume away.
    """
    return Order(
        order_id="777",
        symbol=SYMBOL,
        side=OrderSide.SELL,
        type=OrderType.MARKET,
        status=OrderStatus.FILLED,
        quantity=CLOSE_QTY,
        filled_quantity=executed,
        filled_quote_quantity=total,
    )


#: THE MEASURED FEE, not a stub -- see `sell_trade`.
USDT_ZERO_FEE = Fee(amount=D("0.00000000"), asset="USDT")


def sell_trade(
    *,
    order_id: str = "777",
    quantity: Decimal = CLOSE_QTY,
    quote: Decimal = SELL_TOTAL,
    fee: Fee = USDT_ZERO_FEE,
    trade_id: str = "1",
) -> Trade:
    """One fill of the MARKET sell, as `get_my_trades` returns it.

    The default fee is `0.00000000` USDT, the value MEASURED on every SELL fill
    in the capture whose SHA-256 is
    111d1c15a3c5fff56148f172bfbcbec85baf5aabe2128f34fb622cafe5463970. Tests whose
    subject is the fee pass a FABRICATED non-zero one, said so where they do.
    """
    return Trade(
        trade_id=trade_id,
        order_id=order_id,
        symbol=SYMBOL,
        side=OrderSide.SELL,
        quantity=quantity,
        price=D("102.50000000"),
        quote_quantity=quote,
        fee=fee,
        filled_at=BAR,
    )


def _leg(executed: str, status: OrderStatus = OrderStatus.NEW) -> Order:
    """One protective leg's point-query answer."""
    return Order(
        order_id="9",
        symbol=SYMBOL,
        side=OrderSide.SELL,
        type=OrderType.STOP_LOSS,
        status=status,
        quantity=CLOSE_QTY,
        filled_quantity=D(executed),
    )


def _held(
    *,
    stop: str | None = "95",
    target: str | None = "110",
    venue_id: int | None = int(VENUE_LIST_ID),
    entry_fill: str | None = "98.00000000",
    protection: ProtectionState = ProtectionState.UNKNOWN,
    quantity: Decimal = CLOSE_QTY,
) -> Portfolio:
    """A portfolio holding the position `close_signal` would close.

    `build()`'s default portfolio holds NOTHING, so a close against it refuses
    at `close_no_position` and makes zero reads -- which cannot express any row
    of the decision table.

    **`venue_id` DEFAULTS TO PRESENT, and it did not used to exist.** Without it
    every close refuses at `close_no_venue_list_id` before the cancel, so no
    test could reach the executing path at all -- the fixture, not the
    assertions, would have been the limit. It is parameterised so ruling 1's
    refusal is reachable too.

    **`entry_fill` likewise**: booking reads `entry_fill_price` and
    `close_position` refuses without one, so a fixture that omitted it could
    express a sell but never a BOOKED close.

    **`protection` DEFAULTS TO `UNKNOWN` AND IS PARAMETERISED, and the reason
    is a mutation that could not otherwise be killed.** Every close path here
    marks or expects `UNKNOWN`, so a fixture fixed at that value cannot express
    "the mark was never written" -- the mutation removing it changes nothing
    observable. `ACTIVE` is in `_TRUSTED_PROTECTION`, so a position starting
    there has computable committed risk, and losing the mark is then the
    difference between entries refused portfolio-wide and entries permitted.
    """
    return Portfolio(
        free_quote=D("10000"),
        positions={
            SYMBOL: Position(
                symbol=SYMBOL,
                side=PositionSide.LONG,
                quantity=quantity,
                entry_price=D("100"),
                entry_fill_price=D(entry_fill) if entry_fill is not None else None,
                entry_bar_time=BAR,
                protection=protection,
                order_list_id=CLIENT_LIST_ID,
                venue_order_list_id=venue_id,
                stop_loss=D(stop) if stop is not None else None,
                take_profit=D(target) if target is not None else None,
            )
        },
    )


def _plan_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return _records(caplog, "close_planned")


class TestTheClosePlan:
    """The read half runs, reports and refuses. NOTHING IRREVERSIBLE HAPPENS."""

    async def test_no_leg_executed_plans_a_sell_and_proceeds(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Section 4b row one. **The plan says SELL and the sell now HAPPENS.**

        MUTATION: keep C4b's refusal on the SELL branch.

        This test read `..._and_refuses_it` until C5 and asserted
        `close_sell_reserved`. That reason no longer exists on this path: a
        `SELL` verdict proceeds to cancel, re-confirm and sell. What survives is
        the plan record itself, which is still emitted before anything
        irreversible.
        """
        client = FakeClient(leg_answers={"SL": _leg("0"), "TP": _leg("0")})
        executor, _, _ = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        plans = _plan_records(caplog)
        assert len(plans) == 1
        assert plans[0].decision == "sell"  # type: ignore[attr-defined]
        assert _records(caplog, "dispatch_refused") == []
        assert client.sold  # it really sold

    async def test_a_filled_leg_plans_already_closed_and_books_nothing(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Section 4b row two -- and the half that matters is what does NOT happen.

        MUTATION: call `close_position` on the ALREADY_CLOSED branch.

        Booking a bot-sent close is the NEXT commit's. The position stays in
        `portfolio.positions` deliberately: the reconciliation driver's booking
        path is already live for a venue-triggered fill and will see this leg on
        its next pass. Booking here would be a second path racing that one, and
        the two would double-book. Asserted on the ledger AND on `positions`,
        because a booking that credited without deleting would pass the second
        alone.
        """
        portfolio = _held()
        client = FakeClient(
            leg_answers={
                "SL": _leg("0.5", status=OrderStatus.FILLED),
                "TP": _leg("0", status=OrderStatus.EXPIRED),
            }
        )
        executor, _, _ = build(client=client, portfolio=portfolio)

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert _plan_records(caplog)[0].decision == "already_closed"  # type: ignore[attr-defined]
        refusals = _records(caplog, "dispatch_refused")
        assert refusals[0].reason == "close_already_closed"  # type: ignore[attr-defined]
        # NOTHING WAS BOOKED.
        assert portfolio.ledger is None
        assert SYMBOL in portfolio.positions
        assert portfolio.free_quote == D("10000")

    async def test_a_partial_fill_plans_a_halt(self, caplog: pytest.LogCaptureFixture) -> None:
        """Section 4b's UNMEASURED row, reached through the real decision table.

        MUTATION: pass `order.quantity` as `requested` instead of the position's.

        A leg's `origQty` and the position's quantity agree today, so that
        mutation is invisible to a fixture where they match -- this one sets the
        executed quantity BETWEEN zero and the position size, which is what
        makes the partial row reachable at all.
        """
        client = FakeClient(
            leg_answers={"SL": _leg("0.2", status=OrderStatus.FILLED), "TP": _leg("0")}
        )
        executor, _, _ = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert _plan_records(caplog)[0].decision == "halt"  # type: ignore[attr-defined]
        refusals = _records(caplog, "dispatch_refused")
        assert refusals[0].reason == "close_halted"  # type: ignore[attr-defined]

    async def test_an_unreadable_leg_is_distinguishable_from_one_that_answered(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**A query failure is not a separate verdict -- it is a NULL that the
        table reads as unreadable, and the LOG is what tells the two apart.**

        MUTATION: report a failed read as `executed=Decimal(0)`.

        Under it the verdict flips from HALT to SELL -- a failed query becomes a
        licence to sell, the one direction this may not err in -- and the log
        would show `sl_executed=0` beside `tp_executed=0`, indistinguishable
        from two legs that both answered "nothing executed". Asserting the null
        AND the error field is what makes the distinction visible; asserting the
        verdict alone would pass for a fake whose other leg happened to halt.
        """
        client = FakeClient(leg_answers={"SL": ExchangeConnectionError("reset"), "TP": _leg("0")})
        executor, _, _ = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        plan = _plan_records(caplog)[0]
        assert plan.decision == "halt"  # type: ignore[attr-defined]
        # The unreadable leg: null status, null quantity, and a named cause.
        assert plan.sl_status is None  # type: ignore[attr-defined]
        assert plan.sl_executed is None  # type: ignore[attr-defined]
        assert plan.sl_error == "ExchangeConnectionError"  # type: ignore[attr-defined]
        # The leg that ANSWERED, on the same record, saying something different.
        assert plan.tp_status == "NEW"  # type: ignore[attr-defined]
        assert plan.tp_executed == D("0")  # type: ignore[attr-defined]
        assert not hasattr(plan, "tp_error")

    async def test_exactly_two_venue_reads_are_made(self) -> None:
        """THE READ COUNT, ruled at two and asserted on the fake.

        MUTATION: query the working leg as well.

        A third read would cost a round trip on the candle pipeline and yield no
        protection state -- the entry leg is `LIMIT`+`FOK` and terminal at
        placement. Asserted as an exact list, not a count, so a read of the
        WRONG leg fails here too.

        Driven to a HALT verdict, so the PLAN's read count is what is measured
        rather than the whole sequence -- a SELL now continues into a cancel and
        two more reads, and the full sequence is asserted in its own test.
        """
        client = FakeClient(leg_answers={"SL": _leg("0.2"), "TP": _leg("0")})
        executor, _, _ = build(client=client, portfolio=_held())

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.venue_calls == ["get_order", "get_order"]
        assert [q.rsplit("-", 1)[-1] for q in client.order_queries] == ["SL", "TP"]

    async def test_a_leg_that_was_never_requested_is_never_queried(self) -> None:
        """An OTO position has one protective leg, so it reads once.

        MUTATION: query both legs unconditionally.

        A leg that was never requested has no id at the venue, so querying it
        spends a call to be told `-2011`. The read count follows what was
        REQUESTED, which is the same key Q-C reconciles on.
        """
        client = FakeClient(leg_answers={"SL": _leg("0.2")})
        executor, _, _ = build(client=client, portfolio=_held(target=None))

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.venue_calls == ["get_order"]

    async def test_no_position_refuses_without_reading_anything(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The position left between evaluate and dispatch.

        MUTATION: drop the `position is None` guard.

        Without it the derivation raises `AttributeError` inside a method the
        module docstring says must never raise. Asserting zero reads is what
        pins that the refusal happens BEFORE any venue contact.
        """
        executor, client, _ = build()  # default portfolio holds nothing

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        refusals = _records(caplog, "dispatch_refused")
        assert refusals[0].reason == "close_no_position"  # type: ignore[attr-defined]
        assert client.venue_calls == []
        assert _plan_records(caplog) == []

    async def test_the_elapsed_time_of_the_reads_is_logged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**THE FIELD THE WHOLE READ HALF EXISTS TO PRODUCE.**

        MUTATION: drop `elapsed_s` from the record.

        `dispatch` samples its budget once, with `now == started_at`, THIRTY
        LINES BELOW the branch that reaches the close path -- so these reads are
        charged against nothing and the budget will never report their cost.
        This field is the only instrument that will. Asserted as a real
        non-negative float, because a string would cross `extra=` unnoticed
        (`default=str` is a catch-all) and both sinks would render it plausibly.
        """
        client = FakeClient(leg_answers={"SL": _leg("0"), "TP": _leg("0")})
        executor, _, _ = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        elapsed = _plan_records(caplog)[0].elapsed_s  # type: ignore[attr-defined]
        assert isinstance(elapsed, float)
        assert elapsed >= 0.0

    async def test_the_close_path_writes_nothing_at_the_venue(self) -> None:
        """No cancel, no sell -- asserted behaviourally AND by reading the source.

        MUTATION: call `create_order` or a cancel from the close path.

        **THE BEHAVIOURAL HALF ALONE IS NOT ENOUGH, which is why the source is
        read too.** A write on a branch this fixture does not reach would
        satisfy every assertion above it: `venue_calls` records only what ran.

        **AND THE SOURCE CHECK IS AN AST WALK, NOT A TEXT GREP -- the grep was
        written first and it FAILED, on this method's own prose.** `_plan_close`
        documents that it sends no cancel and that `cancel_order_list` is
        undeclared, so the substring `cancel` appears in it several times while
        no such call exists. A text search over source counts DOCUMENTATION as
        code, and it would have failed for as long as the docstring said the
        right thing. Collecting the called attribute names is the direct
        observation the proxy stood for.

        Scoped to the two close methods rather than the file, so the ENTRY
        path's own placements cannot mask a write here.
        """
        client = FakeClient(leg_answers={"SL": _leg("0.2"), "TP": _leg("0")})
        executor, _, _ = build(client=client, portfolio=_held())

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.venue_calls == ["get_order", "get_order"]
        assert client.otoco == [] and client.oto == []
        assert client.cancelled == [] and client.sold == []

        tree = ast.parse(Path(inspect.getfile(OrderExecutor)).read_text(encoding="utf-8"))
        closers = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef)
            and node.name in {"_plan_close", "_confirm_protective_legs"}
        ]
        assert len(closers) == 2, "both close methods must be found, or this pins nothing"

        called = {
            node.func.attr
            for fn in closers
            for node in ast.walk(fn)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        assert called & {"get_order"}, "the confirm step must actually query"
        assert not called & {
            "create_order",
            "create_otoco_order_list",
            "create_oto_order_list",
            "cancel_order",
            "cancel_order_list",
            "close_position",
            "open_position",
            "record_realised_pnl",
        }, sorted(called)

    def test_the_whole_close_path_touches_exactly_three_venue_methods(self) -> None:
        """**THE CENSUS OF EVERY IRREVERSIBLE THING THIS COMMIT CAN DO.**

        MUTATION: call any other client method from the close path.

        The test above scopes to the PLAN, which still writes nothing. This one
        covers the executing half too, and it is the assertion that says what
        the bot can now do at a venue of its own volition: cancel a list, query
        an order, place an order. Nothing else.

        An AST walk over the named methods, **never a text grep**: a grep for
        forbidden call names matched this file's own docstrings twice this
        milestone, because a docstring saying "no cancel is sent" contains the
        word. Collecting CALLED attribute names is the direct observation the
        grep was standing in for.

        `create_otoco_order_list` and `create_oto_order_list` stay forbidden
        here: an exit may never open a position.
        """
        tree = ast.parse(Path(inspect.getfile(OrderExecutor)).read_text(encoding="utf-8"))
        close_methods = {
            "_plan_close",
            "_execute_close",
            "_confirm_protective_legs",
            "_cancel_protection",
            "_sell_and_book",
            "_requery_sell_total",
            "_book_close",
            "_go_naked",
        }
        found = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef)
            and node.name in close_methods
        ]
        assert {fn.name for fn in found} == close_methods, "a close method was renamed or lost"

        called = {
            node.func.attr
            for fn in found
            for node in ast.walk(fn)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        assert called & {"cancel_order_list", "get_order", "create_order"} == {
            "cancel_order_list",
            "get_order",
            "create_order",
        }
        assert not called & {
            "create_otoco_order_list",
            "create_oto_order_list",
            "cancel_order",
            "cancel_all_open_orders",
            "get_all_order_lists",
        }, sorted(called)


# --------------------------------------------------------------------------
# The two identifier spaces -- ours and the venue's
# --------------------------------------------------------------------------
class TestTheTwoListIdentifiers:
    """A ``Position`` carries BOTH ids, under names and types that separate them.

    **THE FIXTURE IS WHAT MAKES THESE EXPRESSIVE**, and it did not used to be.
    ``placed_list`` returned ``order_list_id="1"`` -- a value close enough to a
    placeholder that a test asserting it could pass for the wrong reason. It now
    returns the venue's real ``255471`` beside our ``tb1-...-0-L``: different
    values, different SHAPES, and different types on the model. A fixture whose
    two ids were interchangeable could not express the substitution these tests
    exist to catch.
    """

    async def test_a_placed_position_carries_both_ids_and_they_differ(self) -> None:
        """THE CENTRAL ASSERTION. Both populated, and NOT equal.

        MUTATION: populate `venue_order_list_id` from `list_client_order_id`.

        That is the exact confusion `classify_protection` made in run 1 -- 28
        consecutive false `DIVERGED` verdicts, because both fields were `str`
        and no type could see it. Asserting each value AND their inequality is
        what makes a substitution fail here rather than at the venue.
        """
        executor, _, portfolio = build()

        await executor.dispatch(buy(), entry_assessment(), candle())

        position = portfolio.positions[SYMBOL]
        assert position.order_list_id == CLIENT_LIST_ID
        assert position.venue_order_list_id == int(VENUE_LIST_ID)
        assert str(position.venue_order_list_id) != position.order_list_id

    async def test_the_venue_id_is_an_int_not_a_string(self) -> None:
        """The type is load-bearing, so it is asserted rather than assumed.

        MUTATION: declare `venue_order_list_id: str | None`.

        Two `str` fields side by side is precisely the shape that let run 1's
        substitution happen unseen. `int` makes the swap a TYPE error, which is
        an instrument the earlier defect had none of. `is True` on the isinstance
        rather than a truthy check, because `bool` is an `int` subclass and a
        stray `True` would satisfy a looser assertion.
        """
        executor, _, portfolio = build()

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert isinstance(portfolio.positions[SYMBOL].venue_order_list_id, int) is True
        assert not isinstance(portfolio.positions[SYMBOL].venue_order_list_id, bool)

    async def test_a_restored_position_also_carries_the_venue_id(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """**THE RECOVERY PATH IS NOT WORSE OFF, and that was not obvious.**

        MUTATION: pass `venue_order_list_id=None` on the `PLACED_LIVE` branch.

        `PendingPlacement` carries only what we REQUESTED, so the venue's number
        cannot come from the record -- which is what made this look like a hole.
        It is not: `resolve_placement` enumerates real `OrderList` objects from
        the venue, and the one it matched carries the id. Without this test the
        design would have to assume a restored position cannot be cancelled by
        number, which is the assumption the close path would then be built on.
        """
        executor, _, portfolio = build(client=FakeClient(place_error=TimeoutError("reset")))
        await executor.dispatch(buy(), entry_assessment(), candle())
        assert SYMBOL in executor._pending

        async def _live(*_a: Any, **_k: Any) -> PlacementVerdict:
            return live_verdict()

        executor._client = FakeClient()  # type: ignore[assignment]
        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _live)
        await executor(candle(close_time=BAR + timedelta(minutes=1)))

        position = portfolio.positions[SYMBOL]
        assert position.order_list_id == CLIENT_LIST_ID
        assert position.venue_order_list_id == int(VENUE_LIST_ID)

    def test_both_ids_are_none_together_when_no_single_live_list_matched(self) -> None:
        """They answer `None` on the SAME condition, never one without the other.

        MUTATION: give `_matched_venue_list_id` its own filter.

        A position half-identified -- our id present, the venue's absent, or the
        reverse -- would be worse than one with neither, because a caller would
        reasonably read the presence of one as evidence about the other. The
        shared `_single_live` is what makes that unrepresentable; this pins it
        over the two shapes that produce it.
        """
        from trading_bot.execution.executor import _matched_list_id, _matched_venue_list_id

        none_live = PlacementVerdict(
            outcome=PlacementOutcome.PLACED_TERMINAL, reason="terminal", matched=()
        )
        two_live = PlacementVerdict(
            outcome=PlacementOutcome.UNRESOLVED,
            reason="several live",
            matched=(placed_list(), placed_list(venue_id="255472")),
        )

        for verdict in (none_live, two_live):
            assert _matched_list_id(verdict) is None
            assert _matched_venue_list_id(verdict) is None

    def test_a_non_numeric_list_id_is_none_and_logged_not_raised(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The error direction, on a state no measured payload produces.

        MUTATION: let the `int()` raise instead of returning `None`.

        Reaching here means a placement has ALREADY LANDED. Raising would
        abandon the `Position` for a list that exists -- an orphan, the
        direction `_matched_list_id` already refuses in its own words. A missing
        number costs the close path one enumeration; a missing position costs
        the list. Asserted with the log, because a silent `None` here would be a
        fake default.
        """
        from trading_bot.execution.executor import _venue_list_id

        with caplog.at_level(logging.ERROR, logger=_EXEC_LOGGER):
            result = _venue_list_id(placed_list(venue_id="not-a-number"))

        assert result is None
        assert _records(caplog, "order_list_id_not_numeric")

    def test_a_position_defaults_the_venue_id_to_none(self) -> None:
        """Every existing construction still works, unchanged.

        MUTATION: make `venue_order_list_id` required.

        `Position` is constructed in fixtures across this suite and in `src/`
        only by `_open_position`. A required field would break every one of
        them -- which is the LOUD direction, but it would also force a value at
        sites that genuinely have none. `None` is a real state here; see the
        field's docstring for the two facts it covers.
        """
        position = Position(
            symbol=SYMBOL,
            side=PositionSide.LONG,
            quantity=D("0.5"),
            entry_price=D("100"),
            entry_bar_time=BAR,
            protection=ProtectionState.UNKNOWN,
        )

        assert position.venue_order_list_id is None
        assert position.order_list_id is None


# --------------------------------------------------------------------------
# Q-C section 4b's IRREVERSIBLE half -- cancel, re-confirm, sell, book
# --------------------------------------------------------------------------
#: The whole sequence, in order. Two plan reads, one cancel, two CONFIRM reads,
#: one sell. **The two read pairs are not the same reads** -- ruling 4 requires
#: the second pair be taken AFTER the cancel, because a read taken before it
#: cannot see a leg that filled during it.
FULL_CLOSE = [
    "get_order",
    "get_order",
    "cancel_order_list",
    "get_order",
    "get_order",
    "create_order",
]


def _selling_client(**kwargs: Any) -> FakeClient:
    """A fake whose legs are quiet, so the plan says SELL and the path runs."""
    kwargs.setdefault("leg_answers", {"SL": _leg("0"), "TP": _leg("0")})
    return FakeClient(**kwargs)


class TestTheCloseExecutes:
    """The cancel, the re-confirm, the sell and the booking.

    **THIS IS THE ONLY SUITE COVERING IRREVERSIBLE VENUE WRITES THE BOT SENDS
    OF ITS OWN VOLITION**, and none of it has run against a venue.
    """

    async def test_the_full_sequence_is_six_calls_then_one_settlement_read(self) -> None:
        """**THE ORDERING, asserted as a list rather than a count.**

        MUTATION: sell before cancelling; or skip the re-confirm.

        Section 4b forces cancel-then-sell: the reverse leaves the position flat
        with a live protective leg, which can sell base no longer held. A count
        would pass under a reordering; the list will not. And the two `get_order`
        pairs straddling the cancel are what ruling 4 requires -- collapsing them
        into one pair passes a count of six and fails this.

        This read `..._is_exactly_six_calls_in_order` until the fee commit, which
        adds the SEVENTH call: the settlement read, after the sell and before the
        booking. The name is corrected because it describes the tree.
        """
        client = _selling_client()
        executor, _, _ = build(client=client, portfolio=_held())

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.venue_calls == [*FULL_CLOSE, "get_my_trades"]

    async def test_a_close_is_refused_while_a_close_record_is_pending(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """THE CLOSE GUARD. A second CLOSE is refused BEFORE any venue read.

        MUTATION: drop the guard, or move it below `_plan_close`. Either way the
        cancelled legs below report nothing executed, the plan is SELL, and the
        path reads, cancels and sells -- a second MARKET sell.

        **THE LEGS MUST BE CANCELED WITH NOTHING EXECUTED**, because that is
        exactly what a symbol whose close is pending reports, and it is the
        only fixture under which the unguarded path SELLS. The next test is
        its control: the same fixture with no record does sell.
        """
        client = _selling_client(
            leg_answers={
                "SL": _leg("0", OrderStatus.CANCELED),
                "TP": _leg("0", OrderStatus.CANCELED),
            }
        )
        executor, _, portfolio = build(client=client, portfolio=_held())
        record = _close()
        executor._pending[SYMBOL] = record

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.venue_calls == []
        assert client.sold == []
        assert client.cancelled == []
        assert [r.reason for r in _records(caplog, "dispatch_refused")] == ["close_pending"]
        assert executor._pending[SYMBOL] is record
        assert SYMBOL in portfolio.positions

    async def test_a_close_with_no_pending_record_still_proceeds(self) -> None:
        """The guard's CONTROL: the same fixture, no record, and the sell goes out.

        This is what proves the fixture above plans SELL -- without it, a
        refusal there could come from the plan rather than the guard.
        MUTATION: refuse every CLOSE, or refuse on any pending record.
        """
        client = _selling_client(
            leg_answers={
                "SL": _leg("0", OrderStatus.CANCELED),
                "TP": _leg("0", OrderStatus.CANCELED),
            }
        )
        executor, _, _ = build(client=client, portfolio=_held())

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.venue_calls == [*FULL_CLOSE, "get_my_trades"]
        assert len(client.sold) == 1

    async def test_the_cancel_uses_the_venue_numeric_id(self) -> None:
        """MUTATION: cancel with `position.order_list_id`.

        That is the run-1 substitution, now on an irreversible write. The fake
        records what it was actually handed, so a cancel addressed by our
        `tb1-...` id fails here rather than at the venue -- where it would
        either error or, worse, address someone else's list.
        """
        client = _selling_client()
        executor, _, _ = build(client=client, portfolio=_held())

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.cancelled == [(SYMBOL, int(VENUE_LIST_ID))]

    async def test_a_missing_venue_id_refuses_before_any_call(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """RULING 1. **No fallback to the documented client id.**

        MUTATION: fall back to `listClientOrderId` when the number is absent.

        Binance documents that alternative and this project has NEVER SENT ONE.
        Staking an irreversible write on an unmeasured wire parameter, when the
        verified path is simply absent, is the gamble the refusal exists to
        refuse. Asserting ZERO calls is the point: the refusal precedes the
        cancel, so nothing is at the venue to undo.
        """
        client = _selling_client()
        executor, _, _ = build(client=client, portfolio=_held(venue_id=None))

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        refusals = _records(caplog, "dispatch_refused")
        assert refusals[-1].reason == "close_no_venue_list_id"  # type: ignore[attr-defined]
        assert client.cancelled == [] and client.sold == []

    async def test_a_persist_failure_refuses_before_the_cancel(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**RULING 3, and the assertion that matters is `cancelled == []`.**

        MUTATION: move the persist to after the cancel.

        `dispatch`'s entry path persists before ONE venue write. Here the record
        covers a SEQUENCE whose first irreversible step is the cancel -- so a
        persist that failed after it would leave a position with its protection
        gone and no durable trace anything was attempted. Refusing here costs
        nothing because nothing has been sent, which is exactly what the empty
        `cancelled` list says.
        """

        def _boom(_records: object) -> None:
            raise OSError("no space left on device")

        client = _selling_client()
        executor, _, _ = build(client=client, portfolio=_held(), persist=_boom)

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        refusals = _records(caplog, "dispatch_refused")
        assert refusals[-1].reason == "store_unwritable"  # type: ignore[attr-defined]
        assert client.cancelled == []
        assert client.sold == []

    async def test_a_pending_close_is_written_before_the_cancel(self) -> None:
        """The record exists by the time the first venue write goes out.

        MUTATION: write the record after the sell.

        Asserted on what the WRITER received rather than on `_pending`, because
        the in-memory dict is cleared on success and would show nothing
        afterwards -- so a test reading it would pass for a record that was
        never persisted at all.

        **IT RECORDS THE VENUE CALLS AS THEY STOOD WHEN THE WRITE HAPPENED, and
        the first draft did not.** That draft asserted the record's CONTENT
        only, so it could not fail the very mutation it is named for -- moving
        the persist after the cancel leaves the content identical. The gap was
        found by predicting the mutation's failure set and noticing this test
        was not in it. Capturing the call log inside the writer turns the name
        into an assertion.
        """
        written: list[tuple[Pending, ...]] = []
        seen_at_write: list[list[str]] = []
        client = _selling_client()

        def _persist(records: tuple[Pending, ...]) -> None:
            written.append(records)
            seen_at_write.append(list(client.venue_calls))

        executor, _, _ = build(client=client, portfolio=_held(), persist=_persist)

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert written, "nothing was ever persisted"
        first = written[0]
        assert [r.kind for r in first] == ["close"]
        assert first[0].symbol == SYMBOL
        assert first[0].quantity == CLOSE_QTY
        # THE ORDERING: only the plan's two reads had happened. No cancel.
        assert seen_at_write[0] == ["get_order", "get_order"]

    async def test_minus_2011_is_normal_and_proceeds_to_the_requery(self) -> None:
        """`-2011` means already terminal, NOT an error.

        MUTATION: treat `OrderNotFoundError` like any other cancel failure.

        Section 4b: *"A close path written to drive three cancels to success
        would treat its own normal teardown as two errors."* And `-2011` cannot
        distinguish already-cancelled from already-FILLED, which demand opposite
        actions -- so it must proceed to the re-query, which is the only thing
        that separates them.
        """
        client = _selling_client(cancel_answer=OrderNotFoundError("Unknown order sent."))
        executor, _, _ = build(client=client, portfolio=_held())

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.venue_calls == [*FULL_CLOSE, "get_my_trades"]

    async def test_any_other_cancel_failure_does_not_sell(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The venue state is unknown, so selling could sell against a live stop.

        MUTATION: proceed to the sell on any cancel failure.

        `CRITICAL` rather than a warning because nothing else marks this: the
        position keeps whatever protection it has and entries are not blocked,
        so the log line is all an operator gets.
        """
        client = _selling_client(cancel_answer=ExchangeConnectionError("reset"))
        executor, _, _ = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.sold == []
        assert [r.levelno for r in _records(caplog, "close_cancel_failed")] == [logging.CRITICAL]

    async def test_a_leg_that_filled_during_the_cancel_abandons_the_sell(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**RULING 4's WHOLE POINT, and only the second read can see it.**

        MUTATION: reuse the plan's reads instead of re-querying.

        The fake answers quietly on the first pair and FILLED on the second, so
        the plan says SELL and the confirm says ALREADY_CLOSED. Under the
        mutation the sell goes out against a position the venue has already
        closed -- a double sell, which is the failure section 4b's ordering
        exists to prevent. A fixture that answered the same both times could not
        express it.
        """

        class _ChangingClient(FakeClient):
            def __init__(self) -> None:
                super().__init__(leg_answers={"SL": _leg("0"), "TP": _leg("0")})
                self._pairs = 0

            async def get_order(self, symbol: str, **kwargs: Any) -> Order:
                order = await super().get_order(symbol, **kwargs)
                self._pairs += 1
                if self._pairs > 2:  # the SECOND pair, taken after the cancel
                    return _leg("0.5", status=OrderStatus.FILLED)
                return order

        client = _ChangingClient()
        executor, _, portfolio = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.sold == []
        assert _records(caplog, "close_abandoned_after_cancel")
        assert portfolio.ledger is None  # and nothing was booked here

    async def test_a_full_fill_books_the_venues_exact_quote_total(self) -> None:
        """**THE BOT'S OWN EXIT REACHING THE LEDGER.**

        MUTATION: book `quantity * a derived price` instead of the total.

        The total is the venue's own figure and booking takes it verbatim --
        recovering a price by dividing is MEASURED lossy to 28 digits, and
        `_dump_money` writes such a residual into `data/state.json`. The fixture
        sets the total APART from the cost basis (51.25 against 49.0), so the
        realised figure is a non-zero +2.25 and a wrong or absent booking moves
        it.
        """
        client = _selling_client()
        executor, _, portfolio = build(client=client, portfolio=_held())

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("2.25000000")
        assert portfolio.free_quote == D("10000") + SELL_TOTAL
        assert SYMBOL not in portfolio.positions

    async def test_a_response_without_the_total_is_point_queried(self) -> None:
        """P-c's fallback. **The total is never invented.**

        MUTATION: book `Decimal(0)` when the response carries no total.

        `newOrderRespType` is set NOWHERE in this tree, so the response shape is
        DOCUMENTED and never measured here -- the only MARKET payload the
        repository holds is a hand-written fixture. So a missing total is a real
        possibility, and the answer is to re-read the sell by the id it was sent
        under, which is what C1's `close_client_order_id` was built for.
        """
        client = _selling_client(sell_answer=sell_fill(total=None))
        # The re-read answers with the total; keyed by the close leg suffix.
        client._leg_answers = {  # type: ignore[assignment]
            "SL": _leg("0"),
            "TP": _leg("0"),
            "CL": sell_fill(),
        }
        executor, _, portfolio = build(client=client, portfolio=_held())

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.venue_calls == [*FULL_CLOSE, "get_order", "get_my_trades"]
        assert client.order_queries[-1].endswith("-CL")
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("2.25000000")

    async def test_a_complete_fill_the_venue_never_priced_books_from_its_fills_after_the_requery(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**Q AT SITE A, CURED (3b-2b): requery, ONE settlement, book from the fills.**

        MUTATION: ignore `fills_total`; label the source `"venue"`; skip the
        requery.

        REWRITTEN from `..._never_priced_reaches_the_naked_guard`, and that
        rewrite is what RESOLVES `M5i-109`: the old docstring's two stale
        sentences -- a sibling named `..._is_reported_as_partial_today`, and
        *"the three tail exits"* -- go with it, and the `_sold_unpriced` branch it
        pinned was removed by the project owner's Decision 2.

        **THE `"CL"` KEY IS PRESENT AND EXPLICIT, AND THAT IS LOAD-BEARING.**
        `FakeClient.get_order` subscripts the leg answers, so omitting `CL`
        would reach `None` by `KeyError` through `_requery_sell_total`'s bare
        ``except`` -- the fake deciding the result. Here the re-read answers,
        and STILL carries no total. FABRICATED: no capture holds one
        (`M5k-093`). The default settlement is one fill of the whole quantity at
        `SELL_TOTAL`, so the booked figure is the fills' sum.
        """
        client = _selling_client(sell_answer=sell_fill(total=None))
        client._leg_answers = {  # type: ignore[assignment]
            "SL": _leg("0"),
            "TP": _leg("0"),
            "CL": sell_fill(total=None),
        }
        executor, _, portfolio = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        # The sell, the re-read, and exactly ONE settlement read.
        assert client.venue_calls == [*FULL_CLOSE, "get_order", "get_my_trades"]
        assert client.order_queries[-1].endswith("-CL")
        booked = _records(caplog, "close_booked")
        assert len(booked) == 1
        assert vars(booked[0]).get("quote_total") == SELL_TOTAL
        assert vars(booked[0]).get("quote_total_source") == "fills"
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("2.25000000")
        assert SYMBOL not in portfolio.positions
        assert executor._pending == {}

    async def test_a_complete_fill_the_venue_never_priced_whose_fills_cannot_be_read_defers(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**DECISION 2 AT SITE A: a failed supply DEFERS to Site B -- nothing kept, nothing dropped.**

        MUTATION: drop instead of deferring; release the record; restore a
        `_sold_unpriced`-shaped line.

        REWRITTEN from `..._never_priced_says_so_and_nothing_else`, which pinned
        `close_sold_unpriced` and its text. The project owner's Decision 2
        removed that branch: *"Route any trade query failure or incomplete fill
        resolution at Site A directly through the standard deferral pathway to
        Site B under the in-memory N = 5 bar retention ceiling."*

        FABRICATED: no total, and a transport failure on the one settlement
        read. What `_sold_unpriced`'s test guarded still holds and is asserted:
        no line claims the position is still open, none instructs a sale, and
        no refusal is logged against a `CLOSE` that did its job. The deferral
        line OMITS `quote_total` -- there is none -- where it used to carry it.
        """
        client = _selling_client(
            sell_answer=sell_fill(total=None),
            trades_answers=[ExchangeConnectionError("timed out")],
        )
        client._leg_answers = {  # type: ignore[assignment]
            "SL": _leg("0"),
            "TP": _leg("0"),
            "CL": sell_fill(total=None),
        }
        executor, _, portfolio = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.venue_calls == [*FULL_CLOSE, "get_order", "get_my_trades"]
        deferred = _records(caplog, "close_settlement_deferred")
        assert len(deferred) == 1
        fields = vars(deferred[0])
        assert fields.get("site") == "sell"
        assert fields.get("executed_qty") == CLOSE_QTY
        assert "quote_total" not in fields
        # KEPT for Site B: the record, and the position it will settle.
        assert getattr(executor._pending.get(SYMBOL), "kind", None) == "close"
        assert SYMBOL in portfolio.positions
        assert portfolio.positions[SYMBOL].protection is ProtectionState.UNKNOWN
        assert portfolio.ledger is None
        # Nothing claims more than is known.
        assert _records(caplog, "close_position_naked") == []
        assert _records(caplog, "close_sold_unbooked") == []
        assert _records(caplog, "dispatch_refused") == []

    async def test_an_unpriced_partial_sell_books_its_part_from_its_fills_with_one_settlement_and_no_requery(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**DECISION 1 AT SITE A, KEPT: P is decided before any requery. What P DOES changed.**

        **OVERTURNED BY R-OA AND R-OH (M5o P166), quoted.** This was
        `test_an_unpriced_partial_sell_goes_naked_with_zero_calls_after_the_sell`, and asserted
        `client.venue_calls == FULL_CLOSE` (zero calls after the sell) and one
        `close_position_naked` record with `reason == "close_partial_fill"`. A partial is now
        SETTLED once, and the one fetch is also what supplies a missing total (the 3b ruling),
        so the sequence is `FULL_CLOSE` plus ONE `get_my_trades` -- and still no requery by close
        id, which is what Decision 1's order preserves.

        FABRICATED: the sell's response carries no total (`M5k-093`), and the `"CL"` answer is
        configured, priced, so a requery made here would succeed and show as an extra
        `get_order`. MUTATION: restore `A > Q > P > C`, or move the requery back ahead of the
        classification (the extra `get_order`); go naked; book a total other than the fills'.
        """
        client = _selling_client(
            sell_answer=sell_fill(executed=D("0.2"), total=None),
            trades_answers=[[sell_trade(quantity=D("0.2"), quote=D("20.50000000"))]],
        )
        client._leg_answers = {  # type: ignore[assignment]
            "SL": _leg("0"),
            "TP": _leg("0"),
            "CL": sell_fill(executed=D("0.2")),
        }
        executor, _, portfolio = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.venue_calls == [*FULL_CLOSE, "get_my_trades"]
        assert _records(caplog, "close_position_naked") == []
        booked = _records(caplog, "exit_part_booked")
        assert len(booked) == 1
        assert vars(booked[0]).get("quote_total") == D("20.50000000")
        assert vars(booked[0]).get("quote_total_source") == "fills"
        assert portfolio.positions[SYMBOL].quantity == D("0.3")
        assert portfolio.free_quote == D("10000") + D("20.50000000")
        # **OVERTURNED BY R-OH-1 (1), quoted.** Old: `assert portfolio.ledger is None`. The part
        # realises 20.5 - (49 x 0.2 / 0.5 = 19.6) = 0.9 when it is booked.
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("0.90000000")

    async def test_an_unpriced_cost_basis_less_sell_is_recorded_after_one_settlement_and_no_requery(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**R-OG SUPERSEDES THE PROJECT OWNER'S PIN-1 FOR THIS BRANCH: record, not drop.**

        MUTATION: keep the unpriced position instead of recording it; restore
        `A > Q > P > C`; or move the requery back ahead of the classification.

        **OVERTURNED BY R-OG (M5o P163, the prompt's ruling that a sale is never
        dropped from the books).** The old assertions, quoted: `client.venue_calls
        == FULL_CLOSE` (zero calls after the sell), a `close_sold_unbooked` record
        with `outcome == "filled_and_released"`, `"quote_total" not in fields`,
        `SYMBOL not in portfolio.positions`. Now the sell is settled ONCE
        (`get_my_trades`) to supply its own figures, the pending booking is recorded
        on the position, and the position STAYS. What survives is the subject: no
        requery is spent (the `"CL"` answer is priced, so one would still succeed and
        fail the call list), because `P` and `C` are decided before `Q`.

        FABRICATED: no capture holds an absent total (`M5k-093`). The booking's total
        is the SUM OF THE SALE'S OWN FILLS (`total_source == "fills"`), since the
        venue gave none.
        """
        portfolio = _held(entry_fill=None)
        client = _selling_client(sell_answer=sell_fill(total=None))
        client._leg_answers = {  # type: ignore[assignment]
            "SL": _leg("0"),
            "TP": _leg("0"),
            "CL": sell_fill(),
        }
        executor, _, _ = build(client=client, portfolio=portfolio)

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        # One settlement after the sell, and NO requery by the close id.
        assert client.venue_calls == [*FULL_CLOSE, "get_my_trades"]
        recorded = _records(caplog, "close_booking_pending")
        assert len(recorded) == 1, "the cost-basis-less sell was not recorded"
        fields = vars(recorded[0])
        assert fields.get("quantity") == CLOSE_QTY
        assert fields.get("owed_quote_total") == SELL_TOTAL
        assert fields.get("owed_quote_total_source") == "fills"
        assert _records(caplog, "close_sold_unbooked") == []
        # RECORDED, not booked and not dropped, and the close record released.
        position = portfolio.positions[SYMBOL]
        assert position.pending_booking is not None
        assert position.pending_booking.quote_total == SELL_TOTAL
        assert position.pending_booking.total_source == "fills"
        # `_held` builds a SETTLED position with no basis; recording the sale marks it
        # PENDING_SETTLEMENT, the state the driver's retry keys on. MUTATION: drop that write.
        assert position.entry_settlement is EntrySettlementState.PENDING_SETTLEMENT
        assert position.protection is ProtectionState.UNKNOWN
        assert portfolio.ledger is None
        assert portfolio.free_quote == D("10000")
        assert executor._pending == {}

    async def test_an_unpriced_whole_sell_with_its_cost_basis_still_requeries_and_books_the_venue_total(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**THE CONTROL for the two zero-call tests above: Q still requeries (G).**

        MUTATION: skip the requery on Q.

        REWRITTEN at 3b-2b from `..._still_requeries_then_is_kept`: the sell no
        longer reaches `_sold_unpriced`, which Decision 2 removed. The same fake
        shape with both other facts false, so what reached the requery there
        would reach it here -- and here it MUST. The response carries no total
        (FABRICATED, `M5k-093`); the re-read by the close id DOES, so the verdict
        is re-taken on the VENUE'S figure and the one settlement books it,
        labelled `"venue"` -- the fills agree, so no disagreement line. DECLARED:
        it abstains from every reorder mutation, because Q wins on this input
        under either order.
        """
        client = _selling_client(sell_answer=sell_fill(total=None))
        client._leg_answers = {  # type: ignore[assignment]
            "SL": _leg("0"),
            "TP": _leg("0"),
            "CL": sell_fill(),
        }
        executor, _, portfolio = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.venue_calls == [*FULL_CLOSE, "get_order", "get_my_trades"]
        assert client.order_queries[-1].endswith("-CL")
        booked = _records(caplog, "close_booked")
        assert len(booked) == 1
        assert vars(booked[0]).get("quote_total") == SELL_TOTAL
        assert vars(booked[0]).get("quote_total_source") == "venue"
        assert _records(caplog, "exit_quote_totals_disagree") == []
        assert portfolio.ledger is not None

    async def test_an_unpriced_sell_with_a_foreign_fee_holds_after_one_fetch(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R2 on the Q path: the one read that would supply the total finds a BTC fee -- HELD.

        FABRICATED: no total on the response or the re-read, and a BTC fee. The
        hold line OMITS `quote_total`, since the venue gave none and nothing was
        supplied. MUTATION: treat the hold as a deferral.
        """
        client = _selling_client(
            sell_answer=sell_fill(total=None),
            trades_answers=[[sell_trade(fee=_BTC_FEE)]],
        )
        client._leg_answers = {  # type: ignore[assignment]
            "SL": _leg("0"),
            "TP": _leg("0"),
            "CL": sell_fill(total=None),
        }
        executor, _, portfolio = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.venue_calls == [*FULL_CLOSE, "get_order", "get_my_trades"]
        held = _records(caplog, "exit_settlement_held")
        assert len(held) == 1
        assert vars(held[0]).get("site") == "sell"
        assert "quote_total" not in vars(held[0])
        assert portfolio.positions[SYMBOL].settlement_hold is True
        assert getattr(executor._pending.get(SYMBOL), "kind", None) == "close"
        assert _records(caplog, "close_settlement_deferred") == []
        assert portfolio.ledger is None

    async def test_a_priced_sell_that_disagrees_with_its_fills_books_the_venue_total_and_warns(
        self, caplog: pytest.LogCaptureFixture, expect_disagreement: None
    ) -> None:
        """H at Site A: the VENUE'S total is booked, and ONE WARNING names both, with the asset.

        FABRICATED: one fill of the whole quantity summing to `51.20000000`
        against the response's `SELL_TOTAL` of `51.25000000` -- a DIFFERING
        sum. MUTATION: omit the warning, or book the fills' sum.
        """
        fills_sum = D("51.20000000")
        client = _selling_client(trades_answers=[[sell_trade(quote=fills_sum)]])
        executor, _, portfolio = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        warned = _records(caplog, "exit_quote_totals_disagree")
        assert len(warned) == 1
        assert warned[0].levelno == logging.WARNING
        fields = vars(warned[0])
        assert fields.get("venue_quote_total") == SELL_TOTAL
        assert fields.get("fills_quote_total") == fills_sum
        assert fields.get("quote_asset") == "USDT"
        assert fields.get("site") == "sell"
        booked = _records(caplog, "close_booked")
        assert len(booked) == 1
        assert vars(booked[0]).get("quote_total") == SELL_TOTAL
        assert vars(booked[0]).get("quote_total_source") == "venue"
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("2.25000000")

    async def test_a_sale_that_executed_nothing_still_goes_naked_as_it_always_did(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A first sale with NOTHING executed is not a partial execution: R-OH does not reach it.

        It answered `PARTIAL_FILL` before M5o P166 only because `0 != position.quantity`, and went
        naked with `close_partial_fill`; the guard above `_handle_sale` keeps exactly that. No
        part is booked, no settlement is read, and the position keeps its whole quantity.
        MUTATION: remove the guard (the zero sale reaches `_handle_sale`, tries to settle and
        books or defers something that never happened).
        """
        client = _selling_client(sell_answer=sell_fill(executed=D("0"), total=None))
        executor, _, portfolio = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.venue_calls == FULL_CLOSE
        naked = _records(caplog, "close_position_naked")
        assert len(naked) == 1
        assert vars(naked[0]).get("reason") == "close_partial_fill"
        assert _records(caplog, "exit_part_booked") == []
        assert portfolio.positions[SYMBOL].quantity == CLOSE_QTY
        assert portfolio.positions[SYMBOL].exited_quantity == D("0")
        assert portfolio.ledger is None

    async def test_a_partial_fill_books_its_part_and_keeps_the_rest(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**R-OH (1) AT SITE A: a partial sale's executed part is BOOKED, and the position is kept.**

        **OVERTURNED BY R-OA AND R-OH (M5o P166), quoted.** This was
        `test_a_partial_fill_books_nothing_and_goes_naked`, whose docstring said *"RULING 5, and
        it must fail closed because a partial CANNOT BE REPRESENTED"* and *"DECLARED RESIDUAL:
        `Position.quantity` is now OVERSTATED"*, and whose assertions were `portfolio.ledger is
        None`, `free_quote == D("10000")` and `quantity == CLOSE_QTY`. `Portfolio.book_partial_exit`
        represents it now: the part's cash is credited, the quantity falls by exactly the part,
        no realised figure is booked (the cost basis is accumulated), the close record is
        released and nothing goes naked.

        FABRICATED: no capture holds a bot-own partial sale. MUTATION: book nothing and go
        naked (the old behaviour); credit the sale's whole total; leave the quantity whole;
        keep the record.
        """
        client = _selling_client(
            sell_answer=sell_fill(executed=D("0.2"), total=D("20.50000000")),
            trades_answers=[[sell_trade(quantity=D("0.2"), quote=D("20.50000000"))]],
        )
        executor, _, portfolio = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        position = portfolio.positions[SYMBOL]
        assert client.venue_calls == [*FULL_CLOSE, "get_my_trades"]
        assert position.quantity == D("0.3")
        assert position.exited_quantity == D("0.2")
        assert position.exited_net_quote == D("20.50000000")
        assert position.booked_exit_order_ids == ("777",)
        assert position.protection is ProtectionState.UNKNOWN
        assert portfolio.free_quote == D("10000") + D("20.50000000")
        # **OVERTURNED BY R-OH-1 (1), quoted.** Old: `assert portfolio.ledger is None  # realised
        # waits for the last exit`. The part realises 20.5 - 19.6 = 0.9 when it is booked.
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("0.90000000")
        assert vars(_records(caplog, "exit_part_booked")[0]).get("allocated_cost") == D("19.6")
        assert _records(caplog, "close_position_naked") == []
        booked = _records(caplog, "exit_part_booked")
        assert len(booked) == 1
        assert vars(booked[0]).get("site") == "sell"
        assert vars(booked[0]).get("remaining_quantity") == D("0.3")
        assert executor._pending == {}

    async def test_a_client_refused_sell_leaves_the_position_naked_and_says_so(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**RULING 6, NOW SCOPED TO A SELL THAT PROVABLY DID NOT HAPPEN.**

        MUTATION: retry the sell, or leave `protection` untouched, or send a
        `ClientRefusalError` down the retaining branch.

        **THIS TEST'S INPUT CHANGED AT B1 AND ITS SUBJECT DID NOT.** It drove
        `ExchangeConnectionError` when every exception out of the sell came
        here; that input now takes the RETAINING branch, because the socket
        expiring does not mean the venue refused. `ClientFilterRejectedError`
        carries the `ClientRefusalError` marker -- *no request left this
        process* -- so the sell provably did not happen, nothing rests, and the
        self-refreshing operator-only state below is the true one.

        No retry: a second sell could double-sell if the first landed and
        nothing here can tell those apart. `UNKNOWN` is what blocks entries
        portfolio-wide, which is the only automatic consequence this state has.

        The `resolution` field is asserted because ruling 6 requires the log to
        SAY the state is self-refreshing -- a `CRITICAL` that did not would
        leave an operator waiting for a reconciler that never resolves it. On
        THIS branch that instruction is correct, and the sibling test in
        `TestAnUnconfirmedSellIsRetained` asserts it is absent on the other.
        """
        client = _selling_client(
            sell_answer=ClientFilterRejectedError("off tick", filter_name="PRICE_FILTER")
        )
        executor, _, portfolio = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        naked = _records(caplog, "close_position_naked")
        assert [r.levelno for r in naked] == [logging.CRITICAL]
        assert naked[0].reason == "close_sell_failed"  # type: ignore[attr-defined]
        assert "SELF-REFRESHING" in naked[0].resolution  # type: ignore[attr-defined]
        assert "restarting" in naked[0].resolution  # type: ignore[attr-defined]
        assert portfolio.positions[SYMBOL].protection is ProtectionState.UNKNOWN
        assert portfolio.ledger is None
        # RELEASED, as before: there is nothing at the venue to ask about.
        assert executor._pending == {}

    async def test_the_unprotected_window_is_logged_on_entry(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Section 4b requires the window logged. **Entry only; see the site.**

        MUTATION: drop the window log.

        There is no exit event because the naked state does not resolve
        in-process -- half-satisfiable as designed, and recorded rather than
        quietly dropped. The entry log is emitted BEFORE the cancel, so it
        exists even when the process dies during the sequence.
        """
        client = _selling_client()
        executor, _, _ = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        opened = _records(caplog, "close_window_open")
        assert len(opened) == 1
        assert opened[0].venue_order_list_id == int(VENUE_LIST_ID)  # type: ignore[attr-defined]

    async def test_a_booked_close_releases_the_pending_record(self) -> None:
        """The symbol is not blocked forever once the outcome is known.

        MUTATION: leave the record in `_pending`.

        The pending guard refuses every later dispatch on a symbol that has one,
        so a record never released would block the symbol permanently.

        **THE SECOND HALF OF THIS ARGUMENT EXPIRED and is corrected in place
        rather than annotated, because it is a claim about the tree.** It read
        *"`__call__` deliberately skips a `PendingClose`, so nothing else would
        clear it either"*, which was true when written and false since
        C5c-EXEC: `__call__` hands a close to `_resolve_close`, whose `finally`
        releases it. So a record left here is cleared one candle later rather
        than never -- which is exactly what B1's retention relies on, and
        leaving the opposite claim standing beside it would mislead the next
        reader of either. What survives is the first half: releasing HERE, on a
        booked close, is what stops a symbol whose outcome is already known
        from costing a resolution query at all.
        """
        client = _selling_client()
        executor, _, _ = build(client=client, portfolio=_held())

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert executor._pending == {}


class TestASellWithNoCostBasisIsRecorded:
    """B-i. The bot's OWN sell completed against a position with no cost basis.

    **RENAMED AT M5o P163 FROM `TestAnUnbookableSellIsDropped`, BY R-OG.** The class
    pinned that this sell was DROPPED UNBOOKED through `_sold_unbooked`; the prompt's
    ruling is that an exit is never blocked by missing bookkeeping and a sale is never
    dropped from the books, so it is RECORDED as a pending booking and the position
    stays. The suite keeps its subject -- what a complete sell against a position with
    no `entry_fill_price` does, and the three falsehoods its line must not make -- and
    its first two tests are rewritten to say it. The history below is the suite's own.

    **THIS SUITE REMOVES A LIVE PERMANENT HALT, NOT A LOG-LINE
    INCONSISTENCY** -- `M5i-045`. MEASURED at `24d0a7c`, before B-i: this exact
    input emitted `close_book_failed` and LEFT THE POSITION IN MEMORY for base
    already sold at the venue. Its legs were cancelled, so `classify_protection`
    answers `DIVERGED` and re-stamps it on every pass -- `POSITION_STALE` never
    fires, nothing books it, and `UNKNOWN` outside `_TRUSTED_PROTECTION` refuses
    entries PORTFOLIO-WIDE until a restart. Commit 3a's body called that
    behaviour *"SAFER than the naive fix"*, which is true and narrower than it
    reads: safer than routing to `_go_naked`, and not safe.

    **NO EXISTING FIXTURE COULD EXPRESS THIS.** `_held(entry_fill=None)` was
    read by exactly ONE test in the tree before this class, and it is path A's.
    So adding the branch alone was invisible to every test that existed, and a
    green run would have been no evidence whatever -- `M5i-037`/`M5i-038`'s
    shape a second time, on the second path.
    """

    async def test_a_sold_position_with_no_cost_basis_is_recorded_as_a_pending_booking(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The branch binds, and the two OLD disjuncts are pinned ABSENT.

        MUTATION: delete the branch; invert its condition.

        **OVERTURNED BY R-OG (M5o P163), quoted.** Old: `client.venue_calls ==
        FULL_CLOSE`; a single `close_sold_unbooked` CRITICAL with `outcome ==
        "filled_and_released"` and `"NOTHING WAS BOOKED by this bot"` in its
        resolution; `SYMBOL not in portfolio.positions`; `_records(caplog,
        "close_book_failed") == []` unchanged. New: one `get_my_trades` after the sell,
        a single `close_booking_pending` WARNING, the position KEPT carrying the sale.
        Every exclusion below is kept, and is what makes a pass mean the cost-basis
        rung bound and not another.

        `_sell_and_book`'s guard at `:1789` has two disjuncts and BOTH return
        the same way, into `_go_naked`. So a pass here could mean either fired
        unless each is excluded, and the exclusions are asserted rather than
        argued:

        * the sell reached the venue at all -- the full six-call sequence, so no
          pre-sell refusal fired;
        * nothing went naked -- which excludes BOTH disjuncts at once, since
          both route there;
        * the fill is whole -- `executed_qty` against the fixture's own
          quantity, not a literal, excluding the partial disjunct positively;
        * the venue priced it -- `quote_total`, excluding `total is None`.

        Only then does the outcome mean the cost-basis check bound.

        **`close_book_failed` ABSENT IS A REAL DISCRIMINATOR HERE, NOT A VACUOUS
        ONE.** The pre-B-i tree emitted it on this exact input, MEASURED -- so
        this assertion distinguishes "the raise is not reached" from "the raise
        is handled", which is the whole difference between deciding before the
        call and catching after it.
        """
        portfolio = _held(entry_fill=None)
        held_quantity = portfolio.positions[SYMBOL].quantity
        client = _selling_client()
        executor, _, _ = build(client=client, portfolio=portfolio)

        with caplog.at_level(logging.WARNING):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        # THE TWO OLD DISJUNCTS, PINNED ABSENT.
        # The sell really happened, and ONE settlement read followed it.
        assert client.venue_calls == [*FULL_CLOSE, "get_my_trades"]
        assert _records(caplog, "close_position_naked") == []  # neither disjunct

        records = _records(caplog, "close_booking_pending")
        assert len(records) == 1, "the sell was not recorded as a pending booking"
        record = records[0]
        assert record.levelno == logging.WARNING
        assert vars(record).get("quantity") == held_quantity  # whole, not partial
        assert vars(record).get("owed_quote_total") == SELL_TOTAL  # the venue priced it
        assert vars(record).get("owed_quote_total_source") == "venue"

        # ...so only the absent cost basis can explain the refusal to book.
        resolution = vars(record).get("resolution")
        assert isinstance(resolution, str)
        assert "THE SELL FILLED AND IS RECORDED" in resolution
        assert "DO NOT SELL THIS BASE BY HAND" in resolution

        # RECORDED, not booked and not half-booked: the position stays, sold.
        booking = _kept(portfolio).pending_booking
        assert booking is not None
        assert booking.quote_total == SELL_TOTAL
        assert booking.quantity == held_quantity
        assert portfolio.ledger is None
        assert portfolio.free_quote == D("10000")
        assert executor._pending == {}

        # THE RAISE IS NO LONGER REACHED, where the pre-B-i tree reported it
        # from `_book_close`'s except arm on this same input.
        assert _records(caplog, "close_book_failed") == []
        # The close SUCCEEDED. `_record_pending_booking` must not call `_refuse`.
        assert _records(caplog, "dispatch_refused") == []

    async def test_the_pending_booking_line_makes_none_of_the_three_forbidden_claims(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """`M5i-035`'s three falsehoods, each asserted absent. **BOTH POLARITIES.**

        MUTATION: route this state to `_go_naked` instead.

        **THE PRESENT-TENSE HALF IS OVERTURNED BY R-OG (M5o P163), quoted.** Old: the
        record is `close_sold_unbooked`, its message carries `"FILLED"` and `"DROPPED
        UNBOOKED"`, its resolution carries `"That trade is NOT in the ledger"`,
        `"enter it by hand: the executed quantity below"` and `"free quote balance is
        NOT credited"`. All of those described a drop. The line is now
        `close_booking_pending` and says the sale is recorded and will be booked. The
        ABSENCES, which are the load-bearing half and were written for `M5i-035`, are
        unchanged and still pinned: not "still open", not UNPROTECTED, not a partial
        reason, no instruction to sell the base.

        `_go_naked`'s line says the position is *"UNPROTECTED and still open"*,
        carries `reason=close_partial_fill`, and instructs *"selling the base
        manually"*. All three are false once a complete sell has filled, and the
        third is the money bug: the base is already gone, so an operator
        following it sells twice.

        **A TEST ASSERTING ONLY WHAT IS PRESENT WOULD PASS WITH THE FALSE
        PHRASE BESIDE THE TRUE ONE**, which is precisely the state `M5i-007`
        found one commit ago. So the absences are the load-bearing half.

        The `selling the base` anchor is chosen over `manually` deliberately:
        path A's own message ends *"for manual accounting"*, so the shorter
        anchor would forbid a phrase that is correct elsewhere in the family and
        make this test fail for the wrong reason.
        """
        portfolio = _held(entry_fill=None)
        executor, _, _ = build(client=_selling_client(), portfolio=portfolio)

        with caplog.at_level(logging.WARNING):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        records = _records(caplog, "close_booking_pending")
        assert len(records) == 1, "the sale was not recorded as a pending booking"
        record = records[0]
        message = record.getMessage()
        resolution = vars(record).get("resolution")
        assert isinstance(resolution, str)

        # MUST NOT say the position is still open.
        assert "still open" not in message
        assert "still open" not in resolution
        assert "UNPROTECTED" not in message
        # MUST NOT carry a partial-fill reason.
        assert getattr(record, "reason", None) != "close_partial_fill"
        assert "partial" not in message
        # MUST NOT instruct a second sale of base that is already gone.
        assert "selling the base" not in resolution
        assert "SELF-REFRESHING" not in resolution

        # ...and MUST say the things the operator acts on.
        assert "FILLED" in message
        assert "RECORDED" in message
        assert "DO NOT SELL THIS BASE BY HAND" in resolution
        assert "ENTRIES ARE REFUSED PORTFOLIO-WIDE" in resolution
        # The old drop's wording is GONE: nothing is dropped and nothing is "by hand".
        assert "DROPPED" not in message
        assert "enter it by hand" not in resolution

    async def test_a_partial_fill_with_no_cost_basis_books_a_pending_part_and_no_pending_booking(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**THE ORDERING TEST, KEPT (`M5i-043`): a partial is a partial before it is a missing basis.**

        **OVERTURNED BY R-OA AND R-OH (M5o P166), quoted.** This was
        `test_a_partial_fill_with_no_cost_basis_still_goes_naked`; it asserted one
        `close_position_naked` record with `reason == "close_partial_fill"`, *"still open"* in its
        message and *"selling the base manually"* in its resolution. P166 booked the part as CASH
        (it needed no cost basis) and kept the position.

        **OVERTURNED AGAIN BY R-OH-1 (1) AT P167, quoted.** Old name: `..._books_its_part_and_
        records_no_pending_booking`; it asserted one `exit_part_booked` record, `free_quote` ==
        10000 + 20.5 and `portfolio.ledger is None`. A part now realises its figure against its
        share of the entry cost, so a part with NO cost basis was REFUSED before anything was
        written: one `exit_part_book_failed` at CRITICAL, the ledger and the position as they
        were, and the close record KEPT so the resolution is retried when the basis is known.

        **OVERTURNED A THIRD TIME BY R-OH-2 (1) AT P168, quoted.** Old name: `..._is_refused_its_
        part_and_records_no_pending_booking`; it asserted no `exit_part_booked`, one
        `exit_part_book_failed`, `quantity == 0.5`, `exited_quantity == 0`, `free_quote == 10000`
        and one pending record kept. The owner's ruling: *"A part whose entry cost is unknown
        becomes a pending part-booking carrying the leg's fills."* Now the part is BOOKED as a
        pending part (cash in, quantity 0.3, one pending part), the record is RELEASED because the
        sale is accounted, and no pending BOOKING of the whole position exists.
        What `M5i-043` pinned is unchanged: B-i's branch did NOT fire, so the PARTIAL sale is not
        recorded as a pending booking of the whole position (`close_booking_pending` is absent and
        `pending_booking` is `None`), which would claim base already sold that is still held.

        MUTATION: move B-i's branch ABOVE the partial branch (the partial is recorded as a
        pending booking); go naked; book the part as cash; release the record.
        """
        portfolio = _held(entry_fill=None)
        client = _selling_client(
            sell_answer=sell_fill(executed=D("0.2"), total=D("20.50000000")),
            trades_answers=[[sell_trade(quantity=D("0.2"), quote=D("20.50000000"))]],
        )
        executor, _, _ = build(client=client, portfolio=portfolio)

        with caplog.at_level(logging.WARNING):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert _records(caplog, "close_position_naked") == []
        assert _records(caplog, "exit_part_book_failed") == []
        booked = _records(caplog, "exit_part_booked")
        assert len(booked) == 1
        assert vars(booked[0]).get("pending_part") is True
        assert _records(caplog, "close_booking_pending") == []
        position = portfolio.positions[SYMBOL]
        assert position.pending_booking is None
        assert position.quantity == D("0.3")
        assert position.exited_quantity == D("0.2")
        assert [p.order_id for p in position.pending_parts] == ["777"]
        assert position.exited_cost == D("0")
        assert portfolio.free_quote == D("10000") + D("20.50000000")
        assert portfolio.ledger is None
        assert executor.pending_records() == ()  # the sale is accounted: the record is released


class TestBothPathsPresentTheIdenticalSurface:
    """Ruling 1's requirement, made falsifiable instead of documented.

    **THE RULING IS A CONSTRAINT BETWEEN TWO FILES' WORTH OF BEHAVIOUR AND
    NOTHING ENFORCED IT.** Path A reaches its released branch through
    `_log_close_resolved`; path B reaches the same physical reality through
    `_sold_unbooked`, which deliberately does NOT call that method -- widening
    it would give `M5h-371`'s target a second caller option 3 was not scoped
    for. Two renderings of one state, in two methods, is exactly where a
    wording drifts.

    **SO THE TWO READ ONE VALUE.** `_RESOLVED_RELEASED` is the shared
    `_CloseResolutionText`, and this asserts BYTE-EQUALITY of `outcome` and
    `resolution` across the two emitted records rather than similarity. A test
    comparing each against a literal would pass while the two drifted apart
    from each other, which is the one thing the ruling forbids.
    """

    async def test_the_pending_booking_line_is_byte_equal_across_both_paths(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """MUTATION: restate either string at one site instead of sharing it.

        **NOT `==` AGAINST A LITERAL.** The subject is the AGREEMENT, so the two
        records are compared against EACH OTHER. A literal on both sides would
        turn one test into two independent ones and stop reporting drift the
        moment either literal was updated alongside its site.

        The headline is deliberately NOT compared: path A says *"a pending close
        record was resolved"*, which is false of a live sell, and forcing those
        to match would be the identical-surface requirement misread as identical
        text.
        """
        # PATH A -- a restored record resolved a bar later.
        portfolio_a = _held(entry_fill=None)
        executor_a, _, _ = build(client=_resolving_client(), portfolio=portfolio_a)
        executor_a._pending[SYMBOL] = _close()
        with caplog.at_level(logging.WARNING):
            await executor_a(candle())
        records_a = _records(caplog, "close_booking_pending")
        assert len(records_a) == 1, "path A did not record the sale"
        record_a = records_a[0]

        caplog.clear()

        # PATH B -- the bot's own sell, this bar.
        portfolio_b = _held(entry_fill=None)
        executor_b, _, _ = build(client=_selling_client(), portfolio=portfolio_b)
        with caplog.at_level(logging.WARNING):
            await executor_b.dispatch(close_signal(), exit_assessment(), candle())
        records_b = _records(caplog, "close_booking_pending")
        assert len(records_b) == 1, "path B did not record the sale"
        record_b = records_b[0]

        # **OVERTURNED BY R-OG (M5o P163), quoted.** Old: `record_a.outcome ==
        # record_b.outcome` and `record_a.resolution == record_b.resolution` across a
        # `close_record_resolved` and a `close_sold_unbooked`, and `SYMBOL not in` either
        # portfolio's positions. Both paths now go through ONE method,
        # `_record_pending_booking`, so the agreement is the same value; the sites differ
        # by design and by nothing else.
        assert vars(record_a).get("resolution") == vars(record_b).get("resolution")
        assert vars(record_a).get("site") == "resolution"
        assert vars(record_b).get("site") == "sell"

        # The physical reality is identical, so the ledger answer must be too.
        assert portfolio_a.ledger is None and portfolio_b.ledger is None
        for portfolio in (portfolio_a, portfolio_b):
            booking = _kept(portfolio).pending_booking
            assert booking is not None
            assert booking.fee.asset == "USDT"
            assert booking.fill_count == 1


def _sold(executed: str = "0.5", quote: str = "1810.57726950") -> Order:
    """The venue's answer for a close sell that FILLED."""
    return Order(
        order_id="77",
        symbol=SYMBOL,
        side=OrderSide.SELL,
        type=OrderType.MARKET,
        status=OrderStatus.FILLED,
        quantity=D("0.5"),
        filled_quantity=D(executed),
        filled_quote_quantity=D(quote),
    )


def _resolving_client(answer: Order | Exception | None = None) -> FakeClient:
    """A fake that answers the CLOSE id's point query and nothing else.

    Keyed on the `CL` leg suffix, so a test states its answer in the vocabulary
    the code DERIVES rather than restating a 36-character id -- and a resolution
    that queried some other id would raise `KeyError` here rather than quietly
    getting an answer meant for a different order.
    """
    return FakeClient(leg_answers={"CL": answer if answer is not None else _sold()})


class TestTheCloseResolution:
    """A restored close is resolved: asked about, reported, and let go.

    **THE ACTION IS INVARIANT AND THE QUERY DECIDES NOTHING**, which is the
    ruling and is what these tests are shaped around. Whatever the venue says --
    filled, absent, or nothing at all because the call raised -- the lock is
    cleared from memory AND disk, any local position is dropped UNBOOKED, and
    one CRITICAL carries what was learned. So the tests differ in what they
    assert about the LOG and agree on everything they assert about the ACTION.

    **EVERY TEST DRIVES `await executor(candle())` END TO END.** Not `dispatch`,
    and not a direct `_pending` assignment as the assertion path. The pending
    union's older tests reach `_pending` by assignment and assert `dispatch`,
    which insulates them from how the record is consumed -- exactly the
    blindness that let `test_a_pending_close_is_skipped_by_placement_resolution`
    pin an absence nothing could disturb.

    **WHAT IS ASSERTED BY ABSENCE, and why that needs saying.** Three of the
    rulings are prohibitions -- no sell, no booking, no runtime
    `blocked_symbols` write -- so the tests for them count calls that must be
    zero and inspect a dict that must be empty. An absence is invisible to every
    instrument that searches for a presence, so the mutation survey is the only
    thing that confirms these bite; its verdict is in the commit message.
    """

    async def test_a_filled_close_in_process_is_reported_and_booked(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**6a, REVERSED BY RULING 5.** The venue says FILLED and we BOOK it.

        MUTATION: drop unbooked here; or book from a derived figure.

        **THIS TEST'S ASSERTION FLIPPED AND ITS SUBJECT DID NOT.** It read
        *"log it, drop it, book NOTHING"*, with `realised_pnl` asserted UNMOVED
        as what separated "reported" from "booked", and its stated mutation was
        *"route the position drop through `close_position`"* -- which is now the
        REQUIRED behaviour. It was correct under R2, whose grounds were that the
        figure is unreconstructable after a restart. In process it is not: the
        `Position` and its `entry_fill_price` are both here. So the test is
        rewritten rather than deleted, and the ledger assertion flips from
        unmoved to moved-by-the-venue's-own-number.

        The fill details still reach the log, and they are still the record an
        operator reads -- but now to CHECK the booking rather than to perform it.
        The restart case keeps the old behaviour and is pinned by
        `test_no_position_present_is_ordinary_and_logs_no_failure` beside it.
        """
        writer = RecordingWriter()
        portfolio = _held()
        executor, client, _ = build(client=_resolving_client(), portfolio=portfolio, persist=writer)
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.CRITICAL):
            await executor(candle())

        (record,) = _records(caplog, "close_record_resolved")
        assert record.levelno == logging.CRITICAL
        assert record.status == "FILLED"
        assert record.executed_qty == D("0.5")
        assert record.quote_total == D("1810.57726950")
        assert record.close_client_order_id.endswith("-CL")
        # The id is DERIVED, and the query carried it.
        assert client.order_queries == [record.close_client_order_id]

        # Nothing was SOLD -- the resolution never dispatches, R1 is untouched.
        assert "create_order" not in client.venue_calls
        # But the trade is now IN THE LEDGER, priced by the venue's own total.
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == _EXPECTED_RESOLVED_PNL
        assert portfolio.ledger.trades_count == 1
        # MEASURED: `lifetime_realised` stays `None` after a same-day accrual --
        # it accumulates on the DAY ROLL, and the day has not rolled. Asserted
        # rather than omitted so the absence is deliberate; ABSENT IS NOT ZERO.
        assert portfolio.lifetime_realised is None
        assert portfolio.daily_history == {}
        assert SYMBOL not in portfolio.positions
        # The operator is told NOT to enter it by hand.
        assert record.outcome == "filled_and_booked"
        assert "DO NOT enter this trade by hand" in record.resolution

        # 6e: the lock is gone from memory AND from what reached disk.
        assert executor._pending == {}
        assert writer.calls, "the durable set was never rewritten"
        assert all(r.symbol != SYMBOL for r in writer.calls[-1])

    async def test_a_position_still_open_clears_without_blocking_the_symbol(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**6b.** P2/P4: the sell never happened, and NOTHING is blocked here.

        MUTATION: write `blocked_symbols[symbol]` on this branch.

        The ruling routes a still-open position to the BOOT SNAPSHOTS -- a live
        order list blocks the symbol, free base above `min_notional` records an
        unmanaged holding -- rather than to a runtime write, which
        `blocked_symbols`' own docstring forbids for the process lifetime.
        `blocked_symbols == {}` is therefore the assertion that pins the ruling,
        and it pins an ABSENCE: only a mutation adding the write can confirm it.
        """
        writer = RecordingWriter()
        portfolio = _held()
        executor, client, _ = build(
            client=_resolving_client(OrderNotFoundError("Order does not exist.")),
            portfolio=portfolio,
            persist=writer,
        )
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.CRITICAL):
            await executor(candle())

        (record,) = _records(caplog, "close_record_resolved")
        assert record.error_type == "OrderNotFoundError"
        assert not hasattr(record, "status")

        # **RETAINED, NOT DROPPED** -- M5h-321a. The sell is unconfirmed, so
        # base inventory may still be at the venue, and the position is the
        # only in-process record of that.
        assert SYMBOL in portfolio.positions
        assert portfolio.positions[SYMBOL].protection is ProtectionState.UNKNOWN

        # THE RULING: no runtime block, no sell, no booking.
        assert portfolio.blocked_symbols == {}
        assert "create_order" not in client.venue_calls
        assert portfolio.ledger is None

        assert executor._pending == {}
        assert writer.calls
        assert all(r.symbol != SYMBOL for r in writer.calls[-1])

    async def test_a_failed_query_still_clears_and_still_escalates(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**6c.** THE `finally` IS THE SUBJECT, and this is the test for it.

        MUTATION: move the clear out of `finally` into the `try` body.

        Under it a raising query skips the clear, the record survives, and the
        symbol stays locked for ever -- the wedge this whole sequence exists to
        end, reintroduced through the one path nobody drives by hand. The query
        failing is not an exceptional case here: it is the case in which the
        action must be provably unconditional.
        """
        writer = RecordingWriter()
        portfolio = _held()
        executor, client, _ = build(
            client=_resolving_client(TimeoutError("connection reset")),
            portfolio=portfolio,
            persist=writer,
        )
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.CRITICAL):
            await executor(candle())

        (record,) = _records(caplog, "close_record_resolved")
        assert record.error_type == "TimeoutError"
        assert record.error == "connection reset"
        assert executor._pending == {}
        assert writer.calls
        # **RETAINED, NOT DROPPED.** A failed query is not a fill, and this
        # assertion inverted at M5h-321a: it read `SYMBOL not in positions`
        # while the drop was unconditional. An unanswered query is the state
        # where dropping is least defensible -- nothing is known, so the base
        # may still be at the venue.
        assert SYMBOL in portfolio.positions
        assert portfolio.positions[SYMBOL].protection is ProtectionState.UNKNOWN
        # THE PROHIBITIONS HOLD HERE TOO, and they are asserted here rather
        # than only on the not-found branch because an unanswered query is the
        # state in which acting would be least defensible: nothing is known.
        assert "create_order" not in client.venue_calls
        assert portfolio.blocked_symbols == {}
        assert portfolio.ledger is None

    async def test_no_position_present_is_ordinary_and_logs_no_failure(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**6d.** THE RESTART CASE, which is the one this path exists for.

        MUTATION: treat a missing position as an error.

        `Position` is in-process only and boot reconstructs none, so a record
        restored from the store ALWAYS resolves against an empty
        `portfolio.positions`. That is the ordinary case, not a degraded one,
        and logging it as a failure would put a `collaborator_failed` line on
        every clean recovery -- training an operator to ignore the level that
        carries the real ones.
        """
        writer = RecordingWriter()
        # `build()`'s default portfolio holds NOTHING -- the restart shape.
        executor, _, portfolio = build(client=_resolving_client(), persist=writer)
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.DEBUG):
            await executor(candle())

        assert _records(caplog, "collaborator_failed") == []
        assert len(_records(caplog, "close_record_resolved")) == 1
        assert executor._pending == {}
        assert portfolio.positions == {}

    async def test_a_pending_placement_still_resolves_as_a_placement(self) -> None:
        """**6f.** The close branch must not have captured the other kind.

        MUTATION: make the kind guard admit both -- `if True:`.

        Under it a placement reaches `_resolve_close`, which queries a CLOSE id
        for an order that was never a close, and the placement's own resolution
        never runs. The two instruments are asserted apart: a placement's is
        `get_all_order_lists`, a close's is `get_order`.
        """
        executor, client, _ = build()
        executor._pending[SYMBOL] = PendingPlacement(
            symbol=SYMBOL,
            entry_bar_time=BAR,
            generation=0,
            quantity=D("0.5"),
            entry_limit=D("100"),
            stop_loss=D("95"),
            take_profit=D("110"),
        )

        await executor(candle())

        assert "get_all_order_lists" in client.venue_calls
        assert "get_order" not in client.venue_calls

    async def test_a_trusted_position_is_marked_unknown_when_retained(self) -> None:
        """**THE MARK ITSELF, separated from the retention.**

        MUTATION: retain the position but leave `protection` as it was.

        **THIS TEST EXISTS BECAUSE THE OTHERS CANNOT KILL THAT MUTATION**, and
        that was established before it was written rather than discovered
        afterwards. `_held()` builds its position at `UNKNOWN` already, so every
        other test here asserts a value the fixture supplied -- dropping the
        mark changes nothing they can see, and the entry refusal they imply
        would still fire on `ALREADY_IN_POSITION` alone.

        Starting at `ACTIVE` is what separates them. `ACTIVE` is in
        `_TRUSTED_PROTECTION`, so a position left there has COMPUTABLE
        committed risk and entries are permitted portfolio-wide; marked
        `UNKNOWN` it is untrusted, committed risk cannot be summed, and
        `COMMITTED_RISK_UNKNOWN` refuses every symbol. The mark is the whole
        difference between a one-symbol guard and a portfolio-wide one.
        """
        portfolio = _held(protection=ProtectionState.ACTIVE)
        executor, _, _ = build(
            client=_resolving_client(OrderNotFoundError("Order does not exist.")),
            portfolio=portfolio,
        )
        executor._pending[SYMBOL] = _close()

        await executor(candle())

        assert SYMBOL in portfolio.positions
        assert portfolio.positions[SYMBOL].protection is ProtectionState.UNKNOWN


class _RefusingPortfolio(Portfolio):
    """A real `Portfolio` whose booking write RAISES. **The V5 seam.**

    **IT EXISTS BECAUSE V5 HAD NO FIXTURE AT ALL** -- `M5i-057`. Nothing in the
    tree forced `close_position` to raise, so the state `M5h-371` names had
    never been reachable by any test; it was measured once, by hand, at phase
    1b. A mutation returning a booked verdict from a path that wrote nothing
    killed ZERO tests before this class existed.

    **A SUBCLASS RATHER THAN A FAKE, and that is the fence.** `portfolio.py` is
    fenced for this commit, so nothing there is edited and nothing is
    reimplemented here: this constructs the REAL type, inherits every field,
    validator and invariant, and overrides ONE method to raise. A hand-built
    stand-in would be a second implementation of the ledger inside `tests/`,
    which is the shape that made a mapper test defend a mapper defect at M5d.

    **THE RAISE IS `ValueError`, matching the real failure.** `close_position`'s
    reachable raise comes from `_realised_from_total` and from `free_quote`'s
    `ge=0` under `validate_assignment` -- both `ValueError`. Choosing an exotic
    type would test the `except Exception` breadth rather than the verdict.
    """

    def close_position(self, *args: Any, **kwargs: Any) -> Decimal:
        raise ValueError("the ledger write failed")


def _refusing(**kwargs: Any) -> _RefusingPortfolio:
    """`_held()`'s shape, with a booking write that raises."""
    base = _held(**kwargs)
    return _RefusingPortfolio(
        free_quote=base.free_quote,
        positions=dict(base.positions),
    )


def _no_portfolio() -> None:
    """The RESTART shape: `build()` is handed no portfolio at all.

    A named function rather than a ``lambda`` so the parametrised case reads as
    a state with a name, and so a failure names it too.
    """
    return None


def _resolution_text_selectors() -> set[str]:
    """Every function in `executor.py` that names a `_RESOLVED_*` constant."""
    tree = ast.parse(Path(inspect.getfile(OrderExecutor)).read_text(encoding="utf-8"))
    return {
        fn.name
        for fn in ast.walk(tree)
        if isinstance(fn, ast.AsyncFunctionDef | ast.FunctionDef)
        for node in ast.walk(fn)
        if isinstance(node, ast.Name) and node.id.startswith("_RESOLVED_")
    }


class TestTheLabelHasExactlyOneSelectionSite:
    """`M5i-014`'s constraint, held by a number instead of by a docstring.

    **THE HAZARD IS A SECOND CONVERSION POINT, NOT A BIGGER ONE.** Commit 1
    collapsed `_log_close_resolved`'s two evaluations of the booked/filled chain
    into one, because two copies of one discriminator are what let the headline
    describe a design two commits old. Option 3 MOVES that one expression to
    `_resolve_close`, beside the write whose answer it now reads. It must not
    leave a copy behind, and it must not grow one.

    **THE INSTRUMENT PHASE 1 PROPOSED DOES NOT WORK, and it is corrected here
    rather than quietly dropped** -- `M5i-060`. That was *"module-wide
    `ast.IfExp` count unchanged"*. MEASURED: it went 2 to 1, because a
    three-way NESTED ternary is two `IfExp` nodes and the two-way verdict
    ternary replacing it is one. Only a four-way ternary would have held the
    count -- which would mean a selection structure parallel to the `if/elif/
    else` that performs the actions, and two structures that must agree is the
    exact shape commit 1 removed. **The count was the wrong proxy for the
    thing being protected.**
    """

    def test_exactly_two_functions_name_a_resolution_text(self) -> None:
        """MUTATION: leave the ternary in `_log_close_resolved` as well.

        Both failure directions land on one assertion. A DUPLICATED selection
        makes the set three; a selection LEFT BEHIND puts `_log_close_resolved`
        back in it. `_sold_unbooked` was the second member and was not a second
        discriminator -- it read ONE constant unconditionally, which is what
        ruling 1's identical-surface requirement asked for at commit 3b.

        **OVERTURNED BY R-OG (M5o P163, the prompt's ruling that a sale is never
        dropped from the books):** the old assertion was
        `_resolution_text_selectors() == {"_resolve_close", "_sold_unbooked"}`.
        `_sold_unbooked` is deleted, so the set is `{"_resolve_close"}`. The
        subject is unchanged: no second selection site may appear.
        """
        assert _resolution_text_selectors() == {"_resolve_close"}

    def test_the_renderer_no_longer_discriminates(self) -> None:
        """MUTATION: put any conditional expression back in the renderer.

        `_log_close_resolved` now takes a `_CloseResolutionText` and renders it.
        Zero `IfExp` is the checkable form of *"it no longer chooses"*, and it
        is asserted separately from the set above because the two catch
        different things: the set catches a copy anywhere, this catches a
        conditional HERE even if it selected nothing.
        """
        tree = ast.parse(Path(inspect.getfile(OrderExecutor)).read_text(encoding="utf-8"))
        renderer = next(
            fn
            for fn in ast.walk(tree)
            if isinstance(fn, ast.AsyncFunctionDef | ast.FunctionDef)
            and fn.name == "_log_close_resolved"
        )
        assert [n for n in ast.walk(renderer) if isinstance(n, ast.IfExp)] == []


class TestTheBookingVerdictDecidesTheLabel:
    """Option 3, half (i). **`M5h-371` and `M5h-370`/W1.**

    **THE LABEL WAS A PREDICTION AND IS NOW A CONSEQUENCE.** It was computed in
    `_resolve_close`'s `try` from `total is not None` -- the INTENTION to book --
    and emitted before the write ran. A booking that then failed left a CRITICAL
    reading `filled_and_booked` with *"DO NOT enter this trade by hand"*, and a
    separate `close_book_failed` contradicting it two records later.

    **AND NOTHING COULD SEE IT.** `M5h-370`/W1: V2, booking never ran, and V5,
    booking ran and wrote nothing, leave IDENTICAL portfolio state, so no
    assertion over the portfolio separates them. The fourth outcome is what
    does, and `_RefusingPortfolio` is what makes V5 reachable at all.
    """

    async def test_a_booking_that_failed_is_not_labelled_booked(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**V5. THE MANDATE'S OWN MUTATION MADE KILLABLE.**

        MUTATION: return a booked verdict from `_book_resolved_close`'s
        `except`; or select the text from `total is not None` again.

        Both are the `M5h-371` regression, and before this test neither killed
        anything. The assertions are ordered so a pass can only mean the write
        was ATTEMPTED and FAILED:

        * the booking was reached -- `close_book_failed` is PRESENT, which no
          other resolution branch emits;
        * and the label agrees with it -- `filled_and_book_failed`, not
          `filled_and_booked`.

        Either alone is weak. `close_book_failed` alone was already emitted
        before this commit, beside a label claiming success; the label alone
        could be reached by a branch that never called the writer.
        """
        portfolio = _refusing()
        executor, _, _ = build(client=_resolving_client(), portfolio=portfolio)
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.CRITICAL):
            await executor(candle())

        # THE WRITE WAS ATTEMPTED, and only this branch reports that.
        (failure,) = _records(caplog, "close_book_failed")
        assert failure.error_type == "ValueError"  # type: ignore[attr-defined]

        (record,) = _records(caplog, "close_record_resolved")
        assert record.outcome == "filled_and_book_failed"  # type: ignore[attr-defined]
        # ...and it claims NONE of the three things it must not.
        resolution = record.resolution  # type: ignore[attr-defined]
        assert "DO NOT enter this trade by hand" not in resolution
        assert "the ledger already carries it" not in resolution
        assert "The position is released" not in resolution
        # What it DOES say, per the architect's ruling on the wording.
        assert "BOOKING IT FAILED" in resolution
        assert "HALF-APPLIED" in resolution
        assert "STILL IN MEMORY" in resolution
        # Forbidden across the whole close family: no second sale, no partial.
        assert "selling the base" not in resolution
        assert "partial" not in resolution

        # THE POSITION SURVIVES -- which is why the released text cannot be
        # reused, and is the fact the label now carries.
        assert SYMBOL in portfolio.positions
        assert executor._pending == {}

    async def test_the_label_distinguishes_a_booking_that_never_ran_from_one_that_failed(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**`M5h-370`/W1 CLOSED, and it is closed by comparison, not assertion.**

        MUTATION: map the failed write to `_RESOLVED_RELEASED`.

        V2 and V5 are driven on one page with the SAME client and the SAME
        answer; the only difference is whether the write raises. Their portfolio
        states are then asserted to differ in the one way they can -- the
        position survives V5 and not V2 -- and their labels to differ at all.

        **THE LABELS ARE COMPARED TO EACH OTHER, NOT TO LITERALS.** A test
        asserting each against its own string would keep passing if both were
        mapped to the same text, which is precisely the mutation. Inequality is
        the subject; the literals are checked in the sibling test above.
        """
        # V2: booking never runs, because NO POSITION is held for the symbol (fact A).
        # **OVERTURNED BY R-OG (M5o P163):** this fixture was `_held(entry_fill=None)`,
        # a position with no cost basis, and `SYMBOL not in never_ran.positions` was
        # the drop. A position with no cost basis is no longer dropped -- it is
        # RECORDED as a pending booking and stays -- so the "booking never ran and the
        # record was released" branch is now reached by an absent position, which is
        # fact A and still drops nothing because there is nothing to drop. The subject
        # (V2 and V5 are told apart by their labels) is unchanged.
        never_ran = Portfolio(free_quote=D("10000"))
        executor_a, _, _ = build(client=_resolving_client(), portfolio=never_ran)
        executor_a._pending[SYMBOL] = _close()
        with caplog.at_level(logging.CRITICAL):
            await executor_a(candle())
        (v2,) = _records(caplog, "close_record_resolved")
        v2_outcome = v2.outcome  # type: ignore[attr-defined]
        assert _records(caplog, "close_book_failed") == []  # it never ran

        caplog.clear()

        # V5: booking runs and writes nothing.
        ran_and_failed = _refusing()
        executor_b, _, _ = build(client=_resolving_client(), portfolio=ran_and_failed)
        executor_b._pending[SYMBOL] = _close()
        with caplog.at_level(logging.CRITICAL):
            await executor_b(candle())
        (v5,) = _records(caplog, "close_record_resolved")
        v5_outcome = v5.outcome  # type: ignore[attr-defined]
        assert len(_records(caplog, "close_book_failed")) == 1  # it ran

        # THE LEDGER CANNOT TELL THEM APART -- both left it untouched.
        assert never_ran.ledger is None and ran_and_failed.ledger is None
        # THE LABEL CAN.
        assert v2_outcome != v5_outcome
        # **OVERTURNED BY R-OG-1 (b) (M5o P164):** the old assertion was
        # `v2_outcome == "filled_and_released"`. A filled sell with no position is now
        # RECORDED as an orphan sale, so the label is `filled_and_orphaned`. The subject
        # is unchanged: V2 and V5 are told apart by their labels.
        assert v2_outcome == "filled_and_orphaned"
        assert v5_outcome == "filled_and_book_failed"
        # And the one portfolio fact that does differ agrees with the labels.
        assert SYMBOL not in never_ran.positions
        assert SYMBOL in ran_and_failed.positions


class TestAnUnconfirmedSellIsRetained:
    """The sell was SENT and its outcome is unknown. **Rulings 1-3.**

    **THE SUITE EXISTS BECAUSE ONE STATE BECAME TWO.** Until B1 every exception
    out of the MARKET sell reached `_go_naked`, which tells an operator to sell
    the base by hand. That instruction is safe only when the sell provably did
    not happen. When the socket expires -- or a 2xx will not parse -- the sell
    may already have filled, and following it sells twice. So the branch splits
    on `ClientRefusalError`, and these tests hold the split still.

    `TestTheCloseExecutes::test_a_client_refused_sell_leaves_the_position_naked_and_says_so`
    is this class's negative control and lives there rather than here, beside
    the other close-dispatch tests.
    """

    async def test_a_timeout_class_failure_retains_the_record_in_memory_and_on_disk(
        self,
    ) -> None:
        """**RULING 1. Both halves, because memory alone is not retention.**

        MUTATION: release on every branch; or drop the durable rewrite.

        A record held only in memory is lost to a restart, and the restart is
        exactly the case C5c's boot gate and `_resolve_close` were built for --
        the deterministic close id is what makes the sell resolvable after the
        process dies. So the durable write is asserted through
        `RecordingWriter`, which stands in for the composition root's closure,
        independently of what `_pending` holds.
        """
        client = _selling_client(sell_answer=ExchangeConnectionError("reset"))
        writer = RecordingWriter()
        executor, _, _ = build(client=client, portfolio=_held(), persist=writer)

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        # MEMORY: the lock is held, and it is the close record rather than a
        # placement -- the two share `_pending` and only one is resolvable here.
        assert SYMBOL in executor._pending
        assert executor._pending[SYMBOL].kind == "close"
        # DISK: the last thing written still carries the symbol. Asserted on the
        # writer rather than on `_pending` so a change that kept memory and
        # dropped the rewrite cannot pass.
        assert SYMBOL in writer.symbols(-1)

    async def test_a_client_refusal_releases_where_a_sent_sell_retains(self) -> None:
        """**RULING 1's predicate, both directions in one test.**

        MUTATION: invert the predicate; or drop it so everything retains.

        The two arms differ ONLY in the exception class, so nothing but the
        predicate can explain a difference in outcome. `ClientFilterRejectedError`
        is a real subclass carrying the marker -- measured in this commit's Step
        1, along with `ClientOrderError`, as the two classes `_enforce` raises --
        rather than a hand-rolled stand-in that could drift from the hierarchy
        the predicate actually reads.
        """
        refused = _selling_client(
            sell_answer=ClientFilterRejectedError("off tick", filter_name="PRICE_FILTER")
        )
        executor_a, _, _ = build(client=refused, portfolio=_held())
        await executor_a.dispatch(close_signal(), exit_assessment(), candle())
        assert executor_a._pending == {}

        sent = _selling_client(sell_answer=ExchangeConnectionError("reset"))
        executor_b, _, _ = build(client=sent, portfolio=_held())
        await executor_b.dispatch(close_signal(), exit_assessment(), candle())
        assert SYMBOL in executor_b._pending

    async def test_protection_is_marked_unknown_on_the_retained_branch(self) -> None:
        """**RULING 3**, and the fixture starts at ACTIVE deliberately.

        MUTATION: stop marking protection on the retained branch.

        `_held()` defaults to `UNKNOWN`, so a test taking the default CANNOT
        express this mutation -- the assertion would hold whether or not the
        code wrote anything. That is the masking `M5h-321a` hit one commit ago,
        and the fixture is parameterised precisely so it can be avoided here.

        Ruling 3's grounds, pinned by the assertion rather than only described:
        the order list was cancelled BEFORE the sell, so the asset is physically
        unprotected whatever the sell did. The mark is independent of the sell's
        outcome.
        """
        client = _selling_client(sell_answer=ExchangeConnectionError("reset"))
        executor, _, portfolio = build(
            client=client, portfolio=_held(protection=ProtectionState.ACTIVE)
        )

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert portfolio.positions[SYMBOL].protection is ProtectionState.UNKNOWN

    async def test_the_critical_forbids_intervening_and_never_says_sell_by_hand(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**THE LOG SAFETY TEST. This is what ruling 1 exists for.**

        MUTATION: restore `_go_naked`'s wording on the retained branch; or emit
        under `close_position_naked`.

        **BOTH POLARITIES ARE ASSERTED, and the absent half is the load-bearing
        one.** A test that only checked the new guidance was present would pass
        with the manual-sell instruction sitting beside it, which is the exact
        failure: an operator reading "sell the base manually" after a sell that
        already filled sells twice. So the three claims `_go_naked` makes and
        this branch must not are each asserted ABSENT by name.

        The event name is asserted too, because an operator filtering on
        `close_position_naked` must not find this record at all.
        """
        client = _selling_client(sell_answer=ExchangeConnectionError("reset"))
        executor, _, _ = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        # It is NOT filed under the naked event.
        assert _records(caplog, "close_position_naked") == []

        unconfirmed = _records(caplog, "close_sell_unconfirmed")
        assert [r.levelno for r in unconfirmed] == [logging.CRITICAL]
        resolution = unconfirmed[0].resolution  # type: ignore[attr-defined]

        # PRESENT: the guidance ruling 2 requires.
        assert "DO NOT INTERVENE" in resolution
        assert "DO NOT SELL THIS BASE BY HAND" in resolution
        assert "next candle" in resolution
        assert "close_record_resolved" in resolution

        # ABSENT: every claim measured false on this branch.
        assert "manually" not in resolution
        assert "SELF-REFRESHING" not in resolution
        assert "restarting" not in resolution
        assert unconfirmed[0].reason == "close_sell_unconfirmed"  # type: ignore[attr-defined]
        # "failed" asserts a venue state this client does not possess.
        assert "failed" not in unconfirmed[0].reason  # type: ignore[attr-defined]

    async def test_the_retained_record_is_resolved_on_the_next_candle(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**RULING 1's point: retention is for ASKING.**

        MUTATION: release on the retained branch, so nothing survives to resolve.

        `__call__`'s loop iterates every record in `_pending` regardless of how
        it got there, so an in-process retention reaches `_resolve_close` on the
        next candle exactly as a restored one does. Driven END TO END -- dispatch
        then `await executor(candle())` -- rather than by asserting the record
        exists and trusting the loop, because the loop is the claim.

        The `CL` answer is supplied so the point query has something to return;
        `_resolving_client`'s keying means a resolution that asked for any other
        id would `KeyError` here rather than quietly getting an answer meant for
        a different order.
        """
        client = _selling_client(
            sell_answer=ExchangeConnectionError("reset"),
            leg_answers={"SL": _leg("0"), "TP": _leg("0"), "CL": _sold()},
        )
        executor, _, _ = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())
            assert SYMBOL in executor._pending  # survived the bar that created it
            await executor(candle())

        resolved = _records(caplog, "close_record_resolved")
        assert [r.levelno for r in resolved] == [logging.CRITICAL]
        # `filled_and_BOOKED` since ruling 5: this fixture holds the position in
        # memory, so the confirmed fill is priced and accrued rather than
        # dropped. It read `filled_and_released` at B1, when the resolution
        # booked nothing; the restart case still carries that label.
        assert resolved[0].outcome == "filled_and_booked"  # type: ignore[attr-defined]

    async def test_retention_is_single_shot_on_every_resolution_branch(self) -> None:
        """**Retention must not be able to wedge a symbol.**

        MUTATION: make the release conditional on the venue's answer.

        `_resolve_close` clears the lock in a `finally`, so one bar is the whole
        of what a retained record costs -- on a confirmed fill, on a venue that
        says nothing, and on a query that raises. All three are driven here
        because a release placed on the success path only would pass a test of
        the first alone, and the third is the one that would otherwise hold the
        symbol for ever.

        Disk is asserted as well as memory: a record cleared from `_pending` but
        left in the store would be restored by the next boot and block the
        symbol there instead, which is the same wedge one restart away.
        """
        for answer in (_sold(), _leg("0"), ExchangeConnectionError("query down")):
            client = _selling_client(
                sell_answer=ExchangeConnectionError("reset"),
                leg_answers={"SL": _leg("0"), "TP": _leg("0"), "CL": answer},
            )
            writer = RecordingWriter()
            executor, _, _ = build(client=client, portfolio=_held(), persist=writer)

            await executor.dispatch(close_signal(), exit_assessment(), candle())
            await executor(candle())

            assert executor._pending == {}, f"memory still locked after {answer!r}"
            assert SYMBOL not in writer.symbols(-1), f"disk still locked after {answer!r}"


#: Realised P&L for the DEFAULT resolution fixture, computed the way
#: `close_position` computes it: the venue's own quote total minus the cost
#: basis. `1810.57726950 - (98.00000000 x 0.5)`. Written out rather than
#: derived in the test, so a test that agreed with a broken derivation by
#: sharing it cannot pass.
_EXPECTED_RESOLVED_PNL = D("1761.577269500")

#: A fixture whose quotient does NOT round-trip, for the money rule.
#: `100.00000000 / 0.3` is `333.3333333333333333333333333` and multiplying back
#: gives `99.99999999999999999999999999` -- MEASURED, different from the total.
#: The DEFAULT fixture round-trips exactly (`1810.57726950 / 0.5 x 0.5` is
#: itself), so a division-derived figure is INVISIBLE there: a test using it
#: could not express the mutation at all. This is the fixture-expressiveness
#: rule applied before predicting rather than after.
_LOSSY_QTY = D("0.3")
_LOSSY_TOTAL = "100.00000000"
#: `100.00000000 - (98.00000000 x 0.3)`.
_EXPECTED_LOSSY_PNL = D("70.600000000")


class TestAResolvedFillIsBooked:
    """Ruling 5: a confirmed fill against an in-memory position reaches the ledger.

    **THIS REVERSES A STANDING PROPERTY AND THE SUITE SAYS SO.** Every C5c
    ruling rested on the resolution path moving no figure -- R1 no sell, R2 no
    booking, the query decides nothing. R2's grounds were that after a restart
    there is no `Position` and `PendingCloseRecord` carries no `entry_price`, so
    the figure was UNRECONSTRUCTABLE. That is an engineering constraint, not a
    policy of forfeiting valid accounting, and it does not hold in process.

    So the split is by what is KNOWABLE, not by what happened: position in
    memory and a whole fill priced by the venue means book; anything else means
    drop unbooked, exactly as before. The restart case is unchanged, and the
    tests below pin both sides.
    """

    async def test_an_unconfirmed_sell_confirmed_next_bar_moves_the_ledger(self) -> None:
        """**5a, END TO END from B1's retention.** The whole point of retaining.

        MUTATION: drop unbooked on the confirmed-fill branch.

        Driven through the real sequence -- the sell times out, the record is
        retained, the next candle asks the venue and gets a fill -- rather than
        by seeding `_pending`, because the claim is that B1's retention and B2's
        booking compose. A test that seeded the record would pass with the two
        halves wired to nothing.

        The FIGURE is asserted, not merely that something was written: a booking
        that credited zero would satisfy "the ledger moved".
        """
        client = _selling_client(
            sell_answer=ExchangeConnectionError("reset"),
            leg_answers={"SL": _leg("0"), "TP": _leg("0"), "CL": _sold()},
        )
        executor, _, portfolio = build(client=client, portfolio=_held())

        await executor.dispatch(close_signal(), exit_assessment(), candle())
        assert portfolio.ledger is None, "nothing may be booked before the venue answers"
        await executor(candle())

        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == _EXPECTED_RESOLVED_PNL
        assert portfolio.ledger.trades_count == 1
        assert SYMBOL not in portfolio.positions
        # The proceeds reached the balance too -- 10000 + 1810.57726950.
        assert portfolio.free_quote == D("11810.57726950")

    async def test_the_booked_figure_is_the_venues_total_and_never_a_quotient(self) -> None:
        """**5d. THE MONEY RULE, on a fixture that can express its violation.**

        MUTATION: derive the total as `quote_total / filled_qty x quantity`.

        `CLAUDE.md` records an exit booked from a derived price under-reporting
        137.36 of 241.15 USDT across three exits, and `filled_quote_quantity` is
        `cummulativeQuoteQty` carried verbatim precisely so nothing re-derives
        it. The default fixture CANNOT catch a re-derivation -- `1810.57726950 /
        0.5 x 0.5` is exactly itself -- so this one uses `100.00000000 / 0.3`,
        whose quotient is non-terminating and whose round trip is
        `99.99999999999999999999999999`.

        Asserted with `==` on `Decimal`, never a tolerance: a figure that is
        merely close is the bug, and a tolerant assertion could not see it.
        """
        portfolio = _held(quantity=_LOSSY_QTY)
        client = _resolving_client(_sold(executed=str(_LOSSY_QTY), quote=_LOSSY_TOTAL))
        # The settlement must account for the whole lossy quantity, or it is
        # refused as incomplete and the close defers instead of booking.
        client._trades_answers = [
            [sell_trade(order_id="77", quantity=_LOSSY_QTY, quote=D(_LOSSY_TOTAL))]
        ]
        executor, _, _ = build(client=client, portfolio=portfolio)
        executor._pending[SYMBOL] = _close()

        await executor(candle())

        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == _EXPECTED_LOSSY_PNL
        # The credit is the venue's total EXACTLY, to the last place.
        assert portfolio.free_quote == D("10000") + D(_LOSSY_TOTAL)

    async def test_no_position_in_memory_drops_unbooked_and_leaves_the_ledger_absent(
        self,
    ) -> None:
        """**5b. THE RESTART CASE, whose behaviour is deliberately UNCHANGED.**

        MUTATION: book when the position is absent.

        `Position` is in-process only and boot reconstructs none, so a record
        restored from the store always resolves against an empty
        `portfolio.positions`. There is no cost basis and `PendingCloseRecord`
        carries no `entry_price`, so the figure is unreconstructable -- R2's
        original grounds, still holding here and only here.

        **ABSENT IS NOT ZERO**, which is why `ledger is None` is asserted rather
        than `realised_pnl == 0`. A ledger that exists carrying zero would say
        the bot booked a flat trade; `None` says it booked nothing at all, and
        the two are different facts about the day.
        """
        # `build()`'s default portfolio holds NOTHING -- the restart shape.
        executor, client, portfolio = build(client=_resolving_client())
        executor._pending[SYMBOL] = _close()

        await executor(candle())

        assert portfolio.ledger is None
        assert portfolio.free_quote == D("10000")
        assert portfolio.positions == {}
        # A RESTART STARTS WITH NO RETENTION COUNT AND FETCHES NO SETTLEMENT:
        # with no position the fill classifies POSITION_ABSENT, the record is
        # released on this first candle, and the in-memory bound is not needed.
        assert "get_my_trades" not in client.venue_calls
        assert executor._pending == {}
        assert executor._settlement_deferrals == {}

    async def test_a_partial_fill_books_its_part_here_as_on_the_live_path(self) -> None:
        """**5c. R-OH (1) AT SITE B: the same part is booked, and the position is no longer dropped.**

        **OVERTURNED BY R-OA AND R-OH (M5o P166), quoted.** This was
        `test_a_partial_fill_books_nothing_here_as_it_does_on_the_live_path` (*"5c. FAIL CLOSED,
        and for the reason ruling 5 fails closed"*, *"The DROP is unchanged and pre-existing"*),
        asserting `portfolio.ledger is None` and `free_quote == D("10000")`. The live path now
        books a partial's part, and the resolution path agrees with it.

        MUTATION: book nothing; credit the sale's whole total; drop the position.
        """
        portfolio = _held()
        client = FakeClient(
            leg_answers={"CL": _sold(executed="0.2", quote="20.50000000")},
            trades_answers=[[sell_trade(order_id="77", quantity=D("0.2"), quote=D("20.50000000"))]],
        )
        executor, _, _ = build(client=client, portfolio=portfolio)
        executor._pending[SYMBOL] = _close()

        await executor(candle())

        # **OVERTURNED BY R-OH-1 (1), quoted.** Old: `assert portfolio.ledger is None`.
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("0.90000000")
        assert portfolio.free_quote == D("10000") + D("20.50000000")
        assert portfolio.positions[SYMBOL].quantity == D("0.3")

    async def test_a_resolved_fill_with_no_quote_total_books_from_its_fills(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**Q AT SITE B, CURED (3b-2b):** one settlement, and its fills' sum is booked.

        MUTATION: ignore `fills_total`; label the source `"venue"`; drop the
        fill as before.

        REWRITTEN from `test_a_fill_with_no_quote_total_reported_books_nothing`,
        which pinned *"No total, no booking"* -- the rule the 3b ruling replaced:
        *"sum an order's fills' quote_quantity to supply a missing total, and
        re-classify."* The total is still never DERIVED from a price; it is the
        sum of the venue's own fills. FABRICATED: no capture holds an absent
        total (`M5k-093`); the default settlement is one fill of the whole
        quantity at `SELL_TOTAL`.
        """
        portfolio = _held()
        executor, client, _ = build(
            client=_resolving_client(self._unpriced_sold()), portfolio=portfolio
        )
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.CRITICAL):
            await executor(candle())

        assert client.venue_calls == ["get_order", "get_my_trades"]
        booked = _records(caplog, "close_booked")
        assert len(booked) == 1
        assert vars(booked[0]).get("quote_total") == SELL_TOTAL
        assert vars(booked[0]).get("quote_total_source") == "fills"
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("2.25000000")
        assert SYMBOL not in portfolio.positions
        assert executor._pending == {}

    async def test_a_resolved_unpriced_partial_books_its_part_from_one_fetch_and_releases(
        self,
    ) -> None:
        """P at Site B: ONE settlement fetch books the part; the record is released and the position kept.

        **PIN 2 OF `M5o-116`, OVERTURNED BY R-OA AND R-OH (M5o P166), quoted.** This was
        `test_a_resolved_unpriced_partial_makes_no_fetch_and_releases` (*"P at Site B is decided
        with ZERO fetches, priced or not (Decision 1)"*), asserting `client.venue_calls ==
        ["get_order"]`, `portfolio.ledger is None` and `SYMBOL not in portfolio.positions`. The
        part must be settled to be booked, so there is one `get_my_trades` (still no requery by
        close id: P is still decided before Q), the total is the fills' sum, the position stays
        and the record is released.

        FABRICATED: an unpriced partial. MUTATION: put Q ahead of P (a requery appears); skip
        the fetch; drop the position (the old behaviour).
        """
        partial = self._unpriced_sold().model_copy(update={"filled_quantity": D("0.2")})
        portfolio = _held()
        client = FakeClient(
            leg_answers={"CL": partial},
            trades_answers=[[sell_trade(order_id="78", quantity=D("0.2"), quote=D("20.50000000"))]],
        )
        executor, _, _ = build(client=client, portfolio=portfolio)
        executor._pending[SYMBOL] = _close()

        await executor(candle())

        # The resolution's own calls come first; the remainder's attempt (R-OH (2)) follows on
        # the same bar and begins by re-reading the legs, which this fake does not serve.
        assert client.venue_calls[:2] == ["get_order", "get_my_trades"]
        # **OVERTURNED BY R-OH-1 (1), quoted.** Old: `assert portfolio.ledger is None`.
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("0.90000000")
        position = portfolio.positions[SYMBOL]
        assert position.quantity == D("0.3")
        assert position.exited_net_quote == D("20.50000000")
        assert executor._pending == {}

    async def test_a_resolved_unpriced_fill_whose_fills_cannot_be_read_is_retained(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Decision 2's other half: a failed supply is RETAINED under N = 5, never dropped.

        MUTATION: key the retention branch on the total rather than on the
        fetch -- a fill with no total then falls to the drop.

        FABRICATED: no total, and a transport failure on the one settlement
        read. The position and the record both stay for the next bar.
        """
        client = _resolving_client(self._unpriced_sold())
        client._trades_answers = [ExchangeConnectionError("timed out")]
        portfolio = _held()
        executor, _, _ = build(client=client, portfolio=portfolio)
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor(candle())

        assert SYMBOL in executor._pending
        assert SYMBOL in portfolio.positions
        assert portfolio.ledger is None
        deferred = _records(caplog, "close_settlement_deferred")
        assert len(deferred) == 1
        assert vars(deferred[0]).get("site") == "resolution"
        assert _records(caplog, "close_record_resolved") == []

    async def test_a_resolved_priced_fill_that_disagrees_with_its_fills_warns(
        self, caplog: pytest.LogCaptureFixture, expect_disagreement: None
    ) -> None:
        """H at Site B: the VENUE'S total is booked, and ONE WARNING names both, with the asset.

        FABRICATED: the venue's `1810.57726950` against fills summing to
        `1810.50000000` -- a DIFFERING sum. MUTATION: omit the warning.
        """
        fills_sum = D("1810.50000000")
        client = _resolving_client()
        client._trades_answers = [[sell_trade(order_id="77", quantity=D("0.5"), quote=fills_sum)]]
        portfolio = _held()
        executor, _, _ = build(client=client, portfolio=portfolio)
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor(candle())

        warned = _records(caplog, "exit_quote_totals_disagree")
        assert len(warned) == 1
        fields = vars(warned[0])
        assert fields.get("venue_quote_total") == D("1810.57726950")
        assert fields.get("fills_quote_total") == fills_sum
        assert fields.get("quote_asset") == "USDT"
        assert fields.get("site") == "resolution"
        booked = _records(caplog, "close_booked")
        assert len(booked) == 1
        assert vars(booked[0]).get("quote_total_source") == "venue"
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == _EXPECTED_RESOLVED_PNL

    @staticmethod
    def _unpriced_sold() -> Order:
        """A whole close fill the venue reported with NO quote total.

        FABRICATED: no capture holds an absent total (`M5k-093`), and `_sold()`
        always carries one, so the `Order` is built here directly.
        """
        return Order(
            order_id="78",
            symbol=SYMBOL,
            side=OrderSide.SELL,
            type=OrderType.MARKET,
            status=OrderStatus.FILLED,
            quantity=CLOSE_QTY,
            filled_quantity=CLOSE_QTY,
            filled_quote_quantity=None,
        )

    async def test_the_resolution_line_omits_an_absent_quote_total(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**J: `quote_total` is OMITTED when the venue reported none, never null.**

        MUTATION: write `quote_total` unconditionally, as `_log_close_resolved`
        did until 3b-2a.

        EXPRESSIVE: the order IS on the line -- `status` and `executed_qty` are
        asserted -- so the branch that writes `quote_total` is reached, and only
        the figure's absence keeps the key off it. Read through `vars(record)`,
        because `getattr` on a key written as `None` and on one never written
        answers the same.

        **RE-DERIVED AT 3b-2b TO THE RESTART SHAPE.** Its input held the
        position in memory; from 3b-2b that fill BOOKS from its own fills. With
        no position (A) it is still released, with ZERO fetches, and the line
        still omits the total the venue never reported.
        """
        executor, client, _ = build(client=_resolving_client(self._unpriced_sold()))
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.CRITICAL):
            await executor(candle())

        assert "get_my_trades" not in client.venue_calls
        resolved = _records(caplog, "close_record_resolved")
        assert len(resolved) == 1, "the close record was not resolved"
        fields = vars(resolved[0])
        assert fields.get("status") == "FILLED"
        assert fields.get("executed_qty") == CLOSE_QTY
        assert "quote_total" not in fields
        # **OVERTURNED BY R-OG-1 (b) (M5o P164):** the old assertion was
        # `fields.get("outcome") == "filled_and_released"`. With no position the sale is
        # RECORDED as an orphan sale; the subject (the line omits an absent total) is
        # unchanged.
        assert fields.get("outcome") == "filled_and_orphaned"

    async def test_the_released_text_sends_the_operator_to_the_venue_for_an_absent_total(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**PIN-10: the released text no longer promises a figure "below".**

        MUTATION: restore `_RESOLVED_RELEASED`'s old wording.

        It read *"enter the executed quantity and quote total below by hand"*,
        and on this line -- after J -- there is no quote total below. The text
        now points at the line's `quote_total` when present and at the order's
        own trades at the venue when not; both halves are asserted, and the old
        promise ABSENT, since a test asserting only presence would pass with the
        stale clause left beside the new one.

        **RE-DERIVED AT 3b-2b TO THE RESTART SHAPE**, for the J test's reason:
        with the position in memory this fill now books.
        """
        executor, _, _ = build(client=_resolving_client(self._unpriced_sold()))
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.CRITICAL):
            await executor(candle())

        resolved = _records(caplog, "close_record_resolved")
        assert len(resolved) == 1, "the close record was not resolved"
        resolution = vars(resolved[0]).get("resolution")
        assert isinstance(resolution, str)
        assert "from this line's quote_total when it is present" in resolution
        assert "from the order's own trades at the venue" in resolution
        assert "quote total below" not in resolution

    async def test_booking_deletes_through_close_position_not_a_third_path(self) -> None:
        """**There are TWO deletion paths and this commit adds none.**

        MUTATION: replace `close_position` with a bare `positions.pop`.

        A bare delete would remove the position and leave the ledger untouched,
        which is `_drop_position_unbooked`'s behaviour reached by a third route
        -- the "second source of truth" shape `CLAUDE.md` warns about. The
        assertion that separates them is the LEDGER, not the position: both
        routes end with the symbol gone.
        """
        portfolio = _held()
        executor, _, _ = build(client=_resolving_client(), portfolio=portfolio)
        executor._pending[SYMBOL] = _close()

        await executor(candle())

        assert SYMBOL not in portfolio.positions
        assert portfolio.ledger is not None, "a bare delete would leave this None"
        assert portfolio.ledger.realised_pnl == _EXPECTED_RESOLVED_PNL

    async def test_b1s_retention_and_wording_still_hold(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**5e. Booking must not have unpicked B1.**

        MUTATION: release on the unconfirmed branch; or restore the manual-sell
        wording.

        Narrow on purpose -- B1's own suite pins these in detail. What this adds
        is that they survive ALONGSIDE booking, since B2 rewrote the resolution
        branch they depend on and the log they share.
        """
        client = _selling_client(
            sell_answer=ExchangeConnectionError("reset"),
            leg_answers={"SL": _leg("0"), "TP": _leg("0"), "CL": _sold()},
        )
        executor, _, _ = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

            # RETAINED, and the wording does not tell anyone to sell anything.
            assert SYMBOL in executor._pending
            (unconfirmed,) = _records(caplog, "close_sell_unconfirmed")
            assert "DO NOT SELL THIS BASE BY HAND" in unconfirmed.resolution
            assert "manually" not in unconfirmed.resolution

            await executor(candle())

        # SINGLE-SHOT: one bar, then gone, even though this one booked.
        assert executor._pending == {}

    async def test_a_position_with_no_cost_basis_is_recorded_not_booked_and_not_dropped(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**THE FOURTH EXCLUSION. `M5i-001`, and it is the first test in the
        tree to reach ANY booking path with an absent cost basis.**

        MUTATION: delete the `entry_fill_price is None` check that
        `_bookability` asks; or invert it.

        **OVERTURNED BY R-OG (M5o P163), quoted.** Old assertions: a single
        `close_record_resolved` with `outcome == "filled_and_released"` and
        `"NOTHING WAS BOOKED by this bot"` and `"by hand"` in its resolution;
        `SYMBOL not in portfolio.positions`. The prompt's ruling is that a sale is never
        dropped from the books, so this input is now FETCHED (one settlement) and
        RECORDED as a pending booking on the position, which STAYS, and the close
        record is released with no `close_record_resolved` line (it would claim a
        resolution that dropped something). The three old exclusions are still pinned
        absent and are what make a pass mean the cost-basis rung bound; `close_position`
        is still never reached, so the ledger and `free_quote` are untouched.

        **THE THREE OLD EXCLUSIONS ARE ASSERTED ABSENT, and that is what makes
        a pass mean anything.** `_bookability`'s total is `None` on four
        conditions and this fixture must fail exactly one of them. A test
        asserting only "nothing was booked" would pass whether the NEW check
        fired or one of the three old ones did -- and `M5i-038` measured that
        the existing suite cannot tell the difference at all, because no
        fixture in it reaches this path with `entry_fill_price is None`. So
        each old exclusion is pinned NOT to have fired:

        * the order is present and FILLED -- `record.status`;
        * the venue reported a total -- `record.quote_total`, to the last place;
        * the position is present AND the fill is whole -- `executed_qty`
          equals the quantity `_held` built, asserted against the fixture's own
          value rather than a literal.

        Only with all three provably absent does `filled_and_released` mean the
        cost-basis check bound.

        **WHAT WAS MEASURED BEFORE THE CHECK EXISTED.** This same input emitted
        `filled_and_booked` and *"DO NOT enter this trade by hand"*, then
        `close_position` raised and `close_book_failed` followed -- the ledger
        short a real trade, the operator told not to fix it. Both halves are
        asserted here: the label is right, and `close_book_failed` is now
        ABSENT because the raise is no longer reached.

        **STILL SCOPED TO PATH A, AND THE REASON CHANGED AT COMMIT 3b.** It read
        *"`_sell_and_book`'s own guard is untouched and is pinned to the project
        owner"*, which was true at 3a and is false now: B-i landed, and path B
        drops such a sell through `_sold_unbooked`. Corrected in place because
        it is a claim about the tree. What SURVIVES is the scoping itself and
        `M5i-035`'s reason for it -- the guard at `:1789` is STILL untouched and
        B-i sits AFTER it (`M5i-043`), because folding the condition into that
        guard routes a completed sell to `_go_naked`, whose CRITICAL instructs a
        second sale. Path B's own coverage is `TestASellWithNoCostBasisIsRecorded` (renamed at M5o P163 from `TestAnUnbookableSellIsDropped`).
        """
        portfolio = _held(entry_fill=None)
        held_quantity = portfolio.positions[SYMBOL].quantity
        executor, _, _ = build(client=_resolving_client(), portfolio=portfolio)
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.WARNING):
            await executor(candle())

        records = _records(caplog, "close_booking_pending")
        assert len(records) == 1, "the confirmed fill was not recorded as a pending booking"
        record = records[0]

        # THE THREE OLD EXCLUSIONS, EACH PINNED ABSENT.
        assert vars(record).get("quantity") == held_quantity  # present, and whole
        assert vars(record).get("owed_quote_total") == D("1810.57726950")  # the venue priced it
        assert vars(record).get("owed_quote_total_source") == "venue"
        assert vars(record).get("site") == "resolution"  # path A, an order came back

        # ...so only the cost basis can explain the refusal to book.
        # NOT booked, and NOT half-booked: `close_position` is never reached,
        # so `free_quote` cannot carry the C12 residual either.
        assert portfolio.ledger is None
        assert portfolio.free_quote == D("10000")
        # Recorded, not dropped -- the fill is confirmed, so the base is gone and the
        # booking is owed; the position stays for the booking to complete against.
        assert _kept(portfolio).pending_booking is not None
        assert executor._pending == {}
        assert _records(caplog, "close_record_resolved") == []

        # THE RAISE IS NO LONGER REACHED. Before the check this input emitted
        # `close_book_failed` from `_book_resolved_close`'s except arm; a
        # refusal decided BEFORE the call emits nothing at all.
        assert _records(caplog, "close_book_failed") == []


class TestTheResolutionLineAgreesWithItself:
    """`outcome`, `resolution` and `message` say ONE thing. **`M5i-007`.**

    **THE MESSAGE WAS UNCONDITIONAL AND THE OTHER TWO WERE NOT**, so the
    headline described a design two commits old while the fields beside it
    described the current one. MEASURED in one record: `outcome` read
    `filled_and_booked` and `resolution` said *"DO NOT enter this trade by
    hand"* while the message said *"DROPPED UNBOOKED"* -- the two instructions
    an operator can act on, pointing opposite ways, in the same CRITICAL.

    **NOTHING IN `tests/` READ A LOG MESSAGE FROM THIS MODULE BEFORE THIS
    CLASS** (`M5i-015`): no `getMessage()`, no `.message`, no `caplog.text` in
    this file at all. So every format string in `executor.py` was unpinned by
    construction, and the mutation that swaps a message between branches killed
    ZERO tests -- it was not even expressible, since there was one string and no
    branch to swap it across.

    **`getMessage()` RATHER THAN `.message`**, per `test_live_engine.py`:
    `logging.Formatter.format` assigns `.message` while rendering, and a
    captured record has not been rendered. It is populated here only because
    `caplog`'s handler happens to format, which is the fragile path.

    **WHAT THIS CLASS DOES NOT PIN, said plainly because the line now looks
    trustworthy.** That the booked branch's claim is TRUE. It asserts the three
    fields AGREE; whether what they agree on happened is `M5h-371`, and Phase 1b
    MEASURED the booked `resolution` false when the position carries no
    `entry_fill_price`. Agreement is not correctness, and no test here reaches
    the ledger.
    """

    @pytest.mark.parametrize(
        (
            "answer",
            "make_portfolio",
            "outcome",
            "resolution_says",
            "resolution_lacks",
            "message_says",
            "message_lacks",
        ),
        [
            pytest.param(
                _sold(),
                _held,
                "filled_and_booked",
                "DO NOT enter this trade by hand",
                # `_RESOLVED_RELEASED`'s instruction and `_RESOLVED_BOOK_FAILED`'s
                # warning, both FALSE here: the ledger carries this trade and the
                # write completed. Each is verbatim from the sibling that states
                # it, so a constant swap makes it appear.
                ("That trade is NOT in the ledger", "HALF-APPLIED"),
                "the trade is BOOKED",
                # `M5i-007`: the headline said this on the branch that booked.
                # `M5i-011`: provenance nothing here can know.
                ("DROPPED", "restored"),
                id="booked",
            ),
            pytest.param(
                _sold(),
                # No position in memory -- the RESTART shape, where the cost
                # basis is unreconstructable and the fill is released unbooked.
                _no_portfolio,
                # **OVERTURNED BY R-OG-1 (b) (M5o P164):** this row read
                # `"filled_and_released"` and `message_says` `"DROPPED UNBOOKED"`. The fill
                # with no position is RECORDED as an orphan sale and nothing is dropped.
                "filled_and_orphaned",
                "enter it by hand: the executed quantity below",
                # `_RESOLVED_BOOKED`'s instruction inverts this branch's own --
                # an operator who reads it leaves a real trade out of the ledger
                # for ever. `STILL IN MEMORY` is `_RESOLVED_BOOK_FAILED`'s and is
                # false here: this branch DROPS the position.
                ("DO NOT enter this trade by hand", "STILL IN MEMORY"),
                "ORPHAN SALE",
                ("restored", "DROPPED"),
                id="released",
            ),
            pytest.param(
                OrderNotFoundError("Order does not exist."),
                _held,
                "unconfirmed_position_retained",
                # **`M5i-020`'s FIX, PINNED.** The string used to say "Nothing
                # was sold" one sentence after "BASE INVENTORY MAY STILL BE AT
                # THE VENUE" -- a certainty this branch does not hold, since it
                # is reached BOTH when the venue reported nothing filled AND
                # when the query raised and there is no answer at all. Without
                # this line the correction would ship unpinned: nothing in the
                # tree read that sentence.
                "whether anything was SOLD is exactly what is unknown",
                # **TWO PHRASES, TWO MUTATION CLASSES, and only the second
                # catches a constant swap.** "Nothing was sold" is carried by no
                # branch once the fix lands, so no swap can make it appear -- it
                # is the REVERT pin, and the only thing that fires if the fix is
                # backed out. "THE SELL FILLED" opens the other three constants
                # and is exactly the claim this branch may not make, so it
                # catches the swap. Keeping one would leave a class uncovered --
                # `M5i-101`.
                ("Nothing was sold", "THE SELL FILLED"),
                "the sell is UNCONFIRMED and the POSITION IS RETAINED",
                # `M5i-013`: nothing was DROPPED -- the position is retained.
                # `M5i-012`: the query RAISED, so there is no venue answer to
                # record, and the headline may not claim one.
                ("DROPPED", "restored", "the venue's"),
                id="retained",
            ),
            pytest.param(
                _sold(),
                _refusing,
                "filled_and_book_failed",
                "the write was ATTEMPTED, so the ledger may be HALF-APPLIED",
                # **DELIBERATELY THE SAME TWO `test_a_booking_that_failed_is_-
                # not_labelled_booked` ASSERTS, and that duplication is the
                # file's own convention**: the parametrised test pins the whole
                # mapping, the narrow test pins one branch. `The position is
                # released` is the clause `_RESOLVED_BOOK_FAILED`'s own comment
                # names as the reason it cannot reuse `_RESOLVED_RELEASED`.
                ("The position is released", "the ledger already carries it"),
                "BOOKING IT FAILED",
                # THE FOURTH CASE, and every phrase here is a claim it must not
                # make. `BOOKED`: the write failed, and "BOOKING" does not
                # contain it, so this bites. `DROPPED`/`released`: the position
                # SURVIVES -- `M5i-055`, which is why it cannot reuse
                # `_RESOLVED_RELEASED`. `restored`: `M5i-011`, as on every
                # branch.
                ("BOOKED", "DROPPED", "released", "restored"),
                id="book_failed",
            ),
        ],
    )
    async def test_the_message_agrees_with_the_outcome_on_every_branch(
        self,
        caplog: pytest.LogCaptureFixture,
        answer: Order | Exception,
        make_portfolio: Callable[[], Portfolio | None],
        outcome: str,
        resolution_says: str,
        resolution_lacks: tuple[str, ...],
        message_says: str,
        message_lacks: tuple[str, ...],
    ) -> None:
        """All FOUR branches, all three fields. **The agreement is the subject.**

        MUTATION: swap two of the four `_CloseResolutionText` constants at their
        selection sites; or restore the single unconditional message.

        **THE FOURTH CASE ARRIVED WITH OPTION 3, AND IT IS NOT A RELABELLING.**
        `book_failed` is the state `M5h-370`/W1 said nothing could distinguish:
        booking RAN and wrote nothing, where `released` means it never ran. Its
        portfolio is a `_RefusingPortfolio`, because no other fixture in the
        tree can reach a failed write -- `M5i-057`.

        **AND THE PORTFOLIO PARAMETER IS NOW A FACTORY, not a `held` flag.** A
        bool could express two portfolios and this needs three; a prebuilt
        `Portfolio` in the param list would be MUTABLE STATE SHARED BETWEEN
        PARAMETRISED ITEMS, constructed once at collection and written by
        whichever case ran first.

        Driven end to end through `await executor(candle())` rather than by
        calling the logger, because the claim is that the branch SELECTED is the
        one REPORTED -- a test calling `_log_close_resolved` directly would pass
        with the selection wired to anything.

        **THE TWO `_lacks` COLUMNS ARE THE LOAD-BEARING HALF**, and there are
        two of them since `M5i-020`: `message_lacks` carries three separate
        findings, and `resolution_lacks` was added when the retained branch's
        `resolution` was found asserting "Nothing was sold" on a path that
        cannot know it. A test asserting only what is present would pass with
        the false phrase sitting beside the true one, which is exactly the state
        this class was opened on.

        Every `resolution_lacks` phrase is VERBATIM from a sibling constant, so
        a swap at the selection site makes it appear. The one exception is
        declared where it sits: "Nothing was sold" is carried by no branch and
        pins the REVERT rather than a swap.
        """
        executor, _, _ = build(client=_resolving_client(answer), portfolio=make_portfolio())
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.CRITICAL):
            await executor(candle())

        (record,) = _records(caplog, "close_record_resolved")
        message = record.getMessage()

        assert record.outcome == outcome  # type: ignore[attr-defined]
        resolution = record.resolution  # type: ignore[attr-defined]
        assert resolution_says in resolution
        for phrase in resolution_lacks:
            assert phrase not in resolution, f"{phrase!r} survived in: {resolution!r}"
        assert message_says in message
        for phrase in message_lacks:
            assert phrase not in message, f"{phrase!r} survived in: {message!r}"

        # The symbol reached the headline: the message carries its own `%s` so
        # every branch takes the identical argument list, and a constant that
        # dropped the placeholder would leave it out silently.
        assert message.startswith(f"{SYMBOL}: ")

    async def test_a_booked_resolution_never_says_dropped_unbooked(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**BOTH POLARITIES, and the absent half is the one that cost money.**

        MUTATION: restore the unconditional message.

        Narrower than the parametrised test above and kept separate on purpose.
        That one pins the whole mapping; this one pins the single sentence whose
        presence contradicts the instruction two fields away. An operator reading
        `DROPPED UNBOOKED` enters the trade by hand, and `resolution` on this
        branch says the ledger already carries it -- the double-entry counterpart
        of B1's double-sell, which is the failure `_log_close_resolved`'s own
        docstring says the booked branch was added to prevent.

        The three fields are asserted TOGETHER rather than the message alone,
        because the defect was never a wrong string in isolation: it was two
        fields agreeing and a third dissenting.
        """
        executor, _, _ = build(client=_resolving_client(), portfolio=_held())
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.CRITICAL):
            await executor(candle())

        (record,) = _records(caplog, "close_record_resolved")
        message = record.getMessage()

        # ABSENT: the sentence that sends an operator to do the bookkeeping.
        assert "DROPPED UNBOOKED" not in message
        assert "DROPPED" not in message
        # PRESENT: what the other two fields already say.
        assert "the trade is BOOKED" in message
        assert record.outcome == "filled_and_booked"  # type: ignore[attr-defined]
        assert "DO NOT enter this trade by hand" in record.resolution  # type: ignore[attr-defined]


# --------------------------------------------------------------------------
# The fee commit: settlement at Site A and Site B, and the retention tracker
# --------------------------------------------------------------------------
_BTC_FEE = Fee(amount=D("0.00000100"), asset="BTC")

#: The booking line's settlement fields: one set, shared with the driver's
#: `exit_booked` through `execution/booking_line.py`.
_SEVEN = ("order_id", "quantity", "fee", "fee_asset", "fills", "filled_at", "order_created_at")


def _two_fills() -> tuple[Trade, Trade]:
    """The sell's two fills: fees and times DIFFERENT, the later time apart from the candle's.

    FABRICATED fees `0.15000000` and `0.10000000` USDT -- every captured SELL fee
    is zero -- so a line logging one fill's fee, the earliest time or a fixed
    count fails. The quantities sum to `CLOSE_QTY`, so the settlement is complete.
    """
    first = sell_trade(
        quantity=D("0.3"),
        quote=D("30.75000000"),
        fee=Fee(amount=D("0.15000000"), asset="USDT"),
    ).model_copy(update={"filled_at": BAR + timedelta(seconds=3)})
    second = sell_trade(
        quantity=D("0.2"),
        quote=D("20.50000000"),
        fee=Fee(amount=D("0.10000000"), asset="USDT"),
        trade_id="2",
    ).model_copy(update={"filled_at": BAR + timedelta(seconds=9)})
    return first, second


def _settling_client(*answers: list[Trade] | Exception) -> FakeClient:
    """A close whose sell FILLS, whose settlement reads answer IN ORDER (the last
    repeats), and whose close id re-reads that same sell -- so Site B can pick a
    deferred close up on a later candle."""
    return _selling_client(
        trades_answers=list(answers),
        leg_answers={"SL": _leg("0"), "TP": _leg("0"), "CL": sell_fill()},
    )


def _bar(minute: int) -> Candle:
    return candle(close_time=BAR + timedelta(minutes=minute))


class TestSettlement:
    async def test_the_close_reads_its_fills_once_after_the_sell_and_books_net_of_the_fee(
        self,
    ) -> None:
        """Site A: one read, after the sell, at the settlement bound, and the fee subtracted.

        FABRICATED fee `0.25000000` USDT: every captured fee is zero. MUTATION:
        skip the read, bound it by the dispatch budget, or ignore the fee.
        """
        client = _settling_client([sell_trade(fee=Fee(amount=D("0.25000000"), asset="USDT"))])
        executor, _, portfolio = build(client=client, portfolio=_held())

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.venue_calls == [*FULL_CLOSE, "get_my_trades"]
        assert client.settlements == [("777", 3.0, 1)]
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("2.00000000")  # 2.25 gross, less 0.25
        assert SYMBOL not in executor._pending

    @pytest.mark.parametrize(
        "answer",
        [
            [],
            [sell_trade(quantity=D("0.25"))],
            ExchangeConnectionError("timed out"),
        ],
        ids=["empty", "incomplete", "transport"],
    )
    async def test_every_settlement_failure_after_the_sell_defers(
        self, answer: list[Trade] | Exception, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Ruling 3: the sell SUCCEEDED, so nothing is dropped and nothing booked -- the record waits.

        FABRICATED answers. These replace P22's two drop-at-Site-A tests, which
        ruling 3 withdrew. MUTATION: drop unbooked, release the record, or book.

        **The `foreign_asset` row LEFT at R2**: a fee this ledger cannot
        subtract is terminal and is HELD, not deferred -- see
        `test_a_foreign_fee_at_the_sell_holds_and_does_not_defer`.
        """
        writer = RecordingWriter()
        executor, _, portfolio = build(
            client=_settling_client(answer), portfolio=_held(), persist=writer
        )

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert executor._pending[SYMBOL].kind == "close"
        assert SYMBOL in writer.symbols()  # still on disk: no removal write
        assert portfolio.positions[SYMBOL].protection is ProtectionState.UNKNOWN
        assert portfolio.ledger is None
        assert len(_records(caplog, "close_settlement_deferred")) == 1
        assert _records(caplog, "close_sold_unbooked") == []

    async def test_a_deferred_close_is_booked_by_the_next_bar(self) -> None:
        """Site A defers; Site B re-reads the sell by its derived id, settles and books it.

        MUTATION: release the record at the deferral -- nothing is left to resolve.
        """
        client = _settling_client([], [sell_trade()])
        executor, _, portfolio = build(client=client, portfolio=_held())

        await executor.dispatch(close_signal(), exit_assessment(), candle())
        await executor(_bar(1))

        assert client.venue_calls[-3:] == ["get_my_trades", "get_order", "get_my_trades"]
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("2.25000000")
        assert SYMBOL not in executor._pending

    async def test_a_resolved_close_books_net_of_its_fee(self) -> None:
        """Site B, FABRICATED fee `0.25000000` USDT. MUTATION: book it gross."""
        client = _settling_client([sell_trade(fee=Fee(amount=D("0.25000000"), asset="USDT"))])
        executor, _, portfolio = build(client=client, portfolio=_held())
        executor._pending[SYMBOL] = _close()

        await executor(candle())

        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("2.00000000")

    async def test_the_close_booked_line_carries_all_seven_settlement_fields(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Site A's `close_booked`: the seven fields every booking line now shares.

        Answers `M5k-052` at Site A. TWO fills whose fees and times differ, the
        later time apart from the candle's, so a line logging one fill's fee,
        the earliest time, the candle time or a fixed count fails. FABRICATED
        fees. MUTATION: drop any of the seven fields, or take `min` of the times.

        **`order_created_at` FLIPPED FROM ABSENT TO PRESENT, BY RULING R1.** It
        was pinned absent as found (`M5k-066`); this line now carries the
        MARKET sell's own record time. The sell is given one, FABRICATED at
        `BAR+1s`, because the default response carries none -- the MARKET
        payload's shape is documented here, never measured. Read through
        `vars()`, so an absent field fails the assertion rather than raising
        `AttributeError` (R3).
        """
        first, second = _two_fills()
        sold = sell_fill().model_copy(update={"created_at": BAR + timedelta(seconds=1)})
        client = _selling_client(trades_answers=[[first, second]], sell_answer=sold)
        executor, _, portfolio = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("2.00000000")  # 2.25 gross, less 0.25
        booked = _records(caplog, "close_booked")
        assert len(booked) == 1
        line = vars(booked[0])
        assert {key: line.get(key) for key in _SEVEN} == {
            "order_id": "777",
            "quantity": D("0.5"),
            "fee": D("0.25000000"),
            "fee_asset": "USDT",
            "fills": 2,
            "filled_at": (BAR + timedelta(seconds=9)).isoformat(),
            "order_created_at": (BAR + timedelta(seconds=1)).isoformat(),
        }
        assert str(line.get("fee")) == "0.25000000"  # the exponent, which `==` cannot see

    async def test_the_resolved_close_booked_line_carries_all_seven_settlement_fields(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Site B's `close_booked` (CRITICAL): the SAME seven fields as Site A's.

        Answers `M5k-052` at Site B. FABRICATED fees, the same two fills as
        Site A's test. MUTATION: drop any of the seven fields, or hand
        `_book_resolved_close` the fee alone again.

        **FOUR FIELDS FLIPPED FROM ABSENT TO PRESENT, BY RULING R1.** This line
        carried fee and fee_asset only (`M5k-066`), because `_resolve_close`
        handed `_book_resolved_close` the settlement's fee and nothing else. It
        now takes the settlement and the re-read sell's record time, whose
        value is FABRICATED at `BAR+1s` on the re-read. Read through `vars()`
        (R3).
        """
        first, second = _two_fills()
        resold = sell_fill().model_copy(update={"created_at": BAR + timedelta(seconds=1)})
        client = _selling_client(
            trades_answers=[[first, second]],
            leg_answers={"SL": _leg("0"), "TP": _leg("0"), "CL": resold},
        )
        executor, _, _ = build(client=client, portfolio=_held())
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor(candle())

        booked = _records(caplog, "close_booked")
        assert len(booked) == 1
        assert booked[0].levelno == logging.CRITICAL
        line = vars(booked[0])
        assert {key: line.get(key) for key in _SEVEN} == {
            "order_id": "777",
            "quantity": D("0.5"),
            "fee": D("0.25000000"),
            "fee_asset": "USDT",
            "fills": 2,
            "filled_at": (BAR + timedelta(seconds=9)).isoformat(),
            "order_created_at": (BAR + timedelta(seconds=1)).isoformat(),
        }
        assert str(line.get("fee")) == "0.25000000"

    @pytest.mark.parametrize(
        "answer",
        [ExchangeConnectionError("timed out"), [], [sell_trade(quantity=D("0.25"))]],
        ids=["transport", "empty", "incomplete"],
    )
    async def test_a_resolved_close_keeps_its_record_on_a_settlement_it_cannot_read(
        self, answer: list[Trade] | Exception, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Rulings 1 and 2 (Variant L): kept under the tracker at WARNING, not dropped.

        MUTATION: drop at CRITICAL as R-j literally read, or release the record.
        """
        executor, _, portfolio = build(client=_settling_client(answer), portfolio=_held())
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor(candle())

        assert SYMBOL in executor._pending
        assert SYMBOL in portfolio.positions
        assert len(_records(caplog, "close_settlement_deferred")) == 1
        assert _records(caplog, "close_record_resolved") == []

    async def test_a_resolved_close_with_a_foreign_fee_holds(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Site B, R2: waiting cannot change a fee's asset, so it is HELD -- not retried, not dropped.

        FABRICATED BTC fee. This read `..._drops_as_fee_unresolvable` until R2,
        which removed that outcome. Starts ACTIVE -- P34's probe measured this
        fixture reaching the hold as `'active'` -- so PIN-5's `UNKNOWN` write is
        observable. MUTATION: restore the drop, retain it under the tracker, or
        delete the hold's protection write.
        """
        executor, _, portfolio = build(
            client=_settling_client([sell_trade(fee=_BTC_FEE)]),
            portfolio=_held(protection=ProtectionState.ACTIVE),
        )
        record = _close()
        executor._pending[SYMBOL] = record
        position = portfolio.positions[SYMBOL]
        assert position.protection is ProtectionState.ACTIVE

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor(candle())

        assert _records(caplog, "close_record_resolved") == []
        assert executor._pending.get(SYMBOL) is record
        assert portfolio.positions.get(SYMBOL) is position
        assert position.protection is ProtectionState.UNKNOWN
        assert position.settlement_hold is True
        held = _records(caplog, "exit_settlement_held")
        assert [(r.levelno, vars(r).get("site")) for r in held] == [
            (logging.CRITICAL, "resolution")
        ]
        assert vars(held[0]).get("cause") == "foreign_fee_asset"
        assert SYMBOL not in executor._settlement_deferrals
        assert portfolio.ledger is None

    async def test_a_foreign_fee_at_the_sell_holds_and_does_not_defer(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Site A, R2: the sell FILLED and its fee is BTC -- HELD, not deferred, and said once.

        FABRICATED BTC fee. Starts ACTIVE -- P34's probe measured this fixture
        reaching the hold as `'active'` -- so PIN-5's `UNKNOWN` write is
        observable. The record stays in memory AND on disk: it is what refuses a
        second sell. MUTATION: defer instead of holding, or delete the hold's
        protection write.
        """
        writer = RecordingWriter()
        executor, _, portfolio = build(
            client=_settling_client([sell_trade(fee=_BTC_FEE)]),
            portfolio=_held(protection=ProtectionState.ACTIVE),
            persist=writer,
        )
        position = portfolio.positions[SYMBOL]
        assert position.protection is ProtectionState.ACTIVE

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert getattr(executor._pending.get(SYMBOL), "kind", None) == "close"
        assert SYMBOL in writer.symbols()
        assert portfolio.positions.get(SYMBOL) is position
        assert position.protection is ProtectionState.UNKNOWN
        assert position.settlement_hold is True
        assert _records(caplog, "close_settlement_deferred") == []
        assert _records(caplog, "dispatch_refused") == []
        held = _records(caplog, "exit_settlement_held")
        assert [(r.levelno, vars(r).get("site")) for r in held] == [(logging.CRITICAL, "sell")]
        assert vars(held[0]).get("cause") == "foreign_fee_asset"
        assert vars(held[0]).get("fees") == "0.00000100 BTC"
        assert SYMBOL not in executor._settlement_deferrals
        assert portfolio.ledger is None

    async def test_a_held_close_makes_no_venue_call_on_any_later_bar(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R2: a held close is skipped BEFORE `get_order`, on every bar, and says nothing more.

        Nine bars, past `_SETTLEMENT_RETRY_BARS` -- a held close must never
        time out into the unbooked drop. MUTATION: delete `__call__`'s skip.
        """
        client = _settling_client([sell_trade(fee=_BTC_FEE)])
        executor, _, portfolio = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())
            calls = list(client.venue_calls)
            for minute in range(1, 10):
                await executor(_bar(minute))

        assert client.venue_calls == calls
        assert SYMBOL in executor._pending
        assert SYMBOL in portfolio.positions
        assert len(_records(caplog, "exit_settlement_held")) == 1
        assert _records(caplog, "close_record_resolved") == []

    async def test_a_hold_after_deferrals_is_never_dropped_and_leaves_the_tracker(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Deferred twice, then HELD at Site B on bar 2: out of the count, never dropped.

        The settlement answers transport at the sell and on bar 1, BTC on bar
        2, and transport for ever after -- so a held record that were still
        resolved would keep deferring, and one still counted would time out.
        Bars 3 to 10 run past `_SETTLEMENT_RETRY_BARS`. FABRICATED answers.
        MUTATION: delete the tracker pop, delete `__call__`'s skip, or restore
        the drop.
        """
        timeout = ExchangeConnectionError("timed out")
        client = _settling_client(timeout, timeout, [sell_trade(fee=_BTC_FEE)], timeout)
        executor, _, portfolio = build(client=client, portfolio=_held())
        position = portfolio.positions[SYMBOL]

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())
            await executor(_bar(1))
            await executor(_bar(2))
            # Read off the object, never re-looked-up: a KeyError is a crash.
            assert position.settlement_hold is True
            calls = list(client.venue_calls)
            for minute in range(3, 11):
                await executor(_bar(minute))

        assert client.venue_calls == calls
        assert SYMBOL in executor._pending
        assert SYMBOL in portfolio.positions
        assert SYMBOL not in executor._settlement_deferrals
        assert _records(caplog, "close_record_resolved") == []
        assert len(_records(caplog, "exit_settlement_held")) == 1

    @pytest.mark.parametrize(
        "failure", [ExchangeConnectionError("timed out"), []], ids=["transport", "empty"]
    )
    async def test_a_deferred_close_is_kept_through_bar_five_and_recorded_at_bar_six(
        self, failure: list[Trade] | Exception, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Ruling 1: five bars of the symbol's OWN candles, then the sale is RECORDED unmeasured.

        Bar 1 is Site A's deferral; bars 2 to 6 are resolution attempts. The
        `empty` row is Variant L's retention, bounded by the same count.
        MUTATION: N of 4 or 6, `>` for `>=`, or no bound at all.

        **OVERTURNED BY R-OG-1 (a) (M5o P164)**, which ends the drop at the bound. The
        old test was `test_a_deferred_close_is_kept_through_bar_five_and_dropped_at_bar_six`
        and asserted, after the sixth bar, a `close_record_resolved` CRITICAL with
        `outcome == "settlement_timeout"` and "COULD NOT BE SETTLED" in its resolution, and
        `SYMBOL not in portfolio.positions`. The new assertions: no such CRITICAL; the
        position STAYS, carrying a pending booking for the sell's own order id with its
        fills unmeasured; one `close_booking_pending` WARNING; the close record released
        (it did its job); nothing booked. The subject (the five-bar bound, found by the
        same mutations) is unchanged.
        """
        client = _settling_client([], failure)
        executor, _, portfolio = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())
            for bar in range(2, 6):
                await executor(_bar(bar - 1))
                assert SYMBOL in executor._pending, f"dropped early, at bar {bar}"
            assert _records(caplog, "close_record_resolved") == []
            await executor(_bar(5))

        assert _records(caplog, "close_record_resolved") == []
        recorded = _records(caplog, "close_booking_pending")
        assert len(recorded) == 1  # asserted, never unpacked: a ValueError is a crash (M5i-115)
        assert recorded[0].levelno == logging.WARNING
        assert SYMBOL not in executor._pending
        position = portfolio.positions.get(SYMBOL)
        assert position is not None, "the sale was dropped with its position"
        booking = position.pending_booking
        assert booking is not None
        assert not booking.measured
        assert booking.quantity == CLOSE_QTY
        assert position.sale_settlement_attempts == 0
        assert portfolio.ledger is None

    async def test_a_booking_on_bar_three_clears_the_count(self) -> None:
        """The count leaves with the record, so a LATER close on the symbol starts from zero.

        MUTATION: keep the count after booking -- the second close then drops two
        bars early, at minute 12 instead of minute 14.
        """
        timeout = ExchangeConnectionError("timed out")
        client = _settling_client([], timeout, [sell_trade()], [], timeout)
        executor, _, portfolio = build(client=client, portfolio=_held())

        await executor.dispatch(close_signal(), exit_assessment(), candle())
        await executor(_bar(1))
        await executor(_bar(2))
        assert SYMBOL not in portfolio.positions  # booked on bar 3

        portfolio.positions[SYMBOL] = _held().positions[SYMBOL]
        await executor.dispatch(close_signal(), exit_assessment(), _bar(9))
        for minute in range(10, 14):
            await executor(_bar(minute))
            assert SYMBOL in executor._pending, f"dropped early, at minute {minute}"
        await executor(_bar(14))
        assert SYMBOL not in executor._pending

    async def test_another_symbols_candles_do_not_advance_the_count(self) -> None:
        """Counted on the symbol's OWN candles. MUTATION: count every call -- the
        record then drops on the fifth ETHUSDT candle."""
        executor, _, _ = build(
            client=_settling_client([], ExchangeConnectionError("timed out")), portfolio=_held()
        )

        await executor.dispatch(close_signal(), exit_assessment(), candle())
        eth = _bar(1).model_copy(update={"symbol": "ETHUSDT"})
        for _ in range(10):
            await executor(eth)
        assert SYMBOL in executor._pending

        for minute in range(2, 6):
            await executor(_bar(minute))
        assert SYMBOL in executor._pending
        await executor(_bar(6))
        assert SYMBOL not in executor._pending

    async def test_the_timeout_line_tells_the_operator_not_to_sell_and_names_the_leg(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """**PIN-10's successor, the timeout line.** MUTATION: restore the old drop wording.

        **OVERTURNED BY R-OG-1 (a) (M5o P164).** This test was
        `test_the_settlement_timeout_text_no_longer_promises_a_total_below`: it drove the
        close to the bound and asserted a `close_record_resolved` CRITICAL with
        `outcome == "settlement_timeout"` whose resolution pointed at the line's
        `quote_total` and the order's own trades "at the venue" and named "commission the
        venue reports", and did not say "the quote total below". That text is gone with the
        drop. Its subject, that the line an operator reads at the bound is honest about
        what to do with the figures, is kept: the line is now `close_booking_pending`, and
        it must say the base is NOT to be sold by hand, name the leg that is owed (the
        sale's own fills), carry no `quote_total` (nothing was booked), and not promise a
        figure "below".
        """
        client = _settling_client([], ExchangeConnectionError("timed out"))
        executor, _, _ = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())
            for minute in range(1, 6):
                await executor(_bar(minute))

        recorded = _records(caplog, "close_booking_pending")
        assert len(recorded) == 1, "the deferred close did not reach the bound"
        fields = vars(recorded[0])
        assert "quote_total" not in fields
        resolution = fields.get("resolution")
        assert isinstance(resolution, str)
        assert "DO NOT SELL THIS BASE BY HAND" in resolution
        assert "the sale's own fills" in resolution
        assert "the quote total below" not in resolution

    @pytest.mark.parametrize(
        "failure", [ExchangeConnectionError("timed out"), []], ids=["transport", "empty"]
    )
    async def test_a_deferred_close_is_read_six_times_before_it_is_dropped(
        self, failure: list[Trade] | Exception
    ) -> None:
        """**M5l-216, pinned: ONE read at Site A, then FIVE on the symbol's own bars.**

        The drop happens on the read that finds the count at the limit, so the
        record is read SIX times in all -- `1 + SETTLEMENT_RETRY_LIMIT` -- and
        not five. REPORTED, NOT FIXED (the owner's P93): the ruling's text, *"five
        bars of the symbol's timeframe, counted from the first deferral"*, is
        met -- the drop is on the fifth bar after the first deferral -- and
        *"retained for five of its own symbol's bars"* is met too, bars 1 to 5
        retaining it; what the text does not state is that the dropping bar
        reads as well. MUTATION: `>` for `>=` (seven reads), or N of 4 (five).
        """
        client = _settling_client([], failure)
        executor, _, _ = build(client=client, portfolio=_held())

        await executor.dispatch(close_signal(), exit_assessment(), candle())
        assert len(client.settlements) == 1  # Site A's read, at the sell
        for bar in range(1, 5):
            await executor(_bar(bar))
            assert len(client.settlements) == 1 + bar
            assert SYMBOL in executor._pending
        await executor(_bar(5))

        assert SYMBOL not in executor._pending
        assert len(client.settlements) == 6
        assert len(client.settlements) == 1 + SETTLEMENT_RETRY_LIMIT

    def test_the_retry_number_is_the_one_the_driver_reads(self) -> None:
        """The executor's bound IS `bookability.SETTLEMENT_RETRY_LIMIT`, by name.

        A value comparison cannot tell a shared constant from a second literal
        5, so the assignment's right-hand side is read from the source. MUTATION:
        write the literal `5` back.
        """
        from trading_bot.execution import executor as executor_module
        from trading_bot.execution import reconciliation_driver as driver_module

        assert SETTLEMENT_RETRY_LIMIT == 5
        assert driver_module.SETTLEMENT_RETRY_LIMIT == SETTLEMENT_RETRY_LIMIT
        tree = ast.parse(inspect.getsource(executor_module))
        values = [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "_SETTLEMENT_RETRY_BARS"
            and node.value is not None
        ]
        assert len(values) == 1
        assert isinstance(values[0], ast.Name)
        assert values[0].id == "SETTLEMENT_RETRY_LIMIT"


class TestTheEntryQuoteTotal:
    """P-3h, the owner's P92-6 and P92-8: the entry's own quote total, from the entry GET.

    Memory only, on `Position`; set at dispatch and on the recovery path from
    the SAME response as the fill price; the open DEBIT and every booking line
    use it. The fake's total is `48.99999999`, one satoshi-of-quote away from
    `0.5 x 98 = 49`, so a debit or a booking computed from the price cannot
    pass for one computed from the total.
    """

    TOTAL = D("48.99999999")

    async def test_the_dispatch_entry_total_lands_on_the_position_and_is_the_debit(self) -> None:
        """MUTATIONS: dispatch passes `None` for the total (the position test fails),
        or the debit stays `quantity x price` (the balance test fails)."""
        portfolio = Portfolio(free_quote=D("10000"))
        executor, _, _ = build(
            client=FakeClient(entry_quote_total="48.99999999"), portfolio=portfolio
        )

        await executor.dispatch(buy(), entry_assessment(), candle())

        position = portfolio.positions[SYMBOL]
        assert position.entry_quote_total == self.TOTAL
        # Ruled-overturn, M5o P161 (H1). OLD: `== D("98.00000000")  # the price still
        # lands`, the order's own `average_price`. NEW: the price is the fills' VWAP,
        # `48.99999999 / 0.5`, which is what `to_order` derives the order's price from
        # as well. The assertion's SUBJECT, that the total and not the price drives the
        # debit, is unchanged and still pinned by the next two lines.
        assert position.entry_fill_price == self.TOTAL / D("0.5")
        assert position.entry_fill_price != D("98.00000000")
        assert portfolio.free_quote == D("10000") - self.TOTAL
        assert portfolio.free_quote != D("10000") - D("0.5") * D("98")

    async def test_a_response_with_no_total_takes_the_total_from_the_fills(self) -> None:
        """Ruled-overturn, M5o P161 (H1). Was `..._leaves_it_absent_and_debits_the_price`.

        OLD: no total on the order response, no total on the position, the debit
        `quantity x price`. A response carrying a price and no total is a shape
        production cannot produce (`to_order` derives the price FROM the total), and
        the entry settlement now takes the total from the order's own fills whatever
        the order response says. NEW: the position carries the exact fills total
        (`0.5 x 98` at the fills' exponent) and the debit is that total.

        MUTATION: drop the quote total from the settlement's result.
        """
        portfolio = Portfolio(free_quote=D("10000"))
        executor, _, _ = build(client=FakeClient(), portfolio=portfolio)

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert portfolio.positions[SYMBOL].entry_quote_total == D("49")
        assert portfolio.free_quote == D("10000") - D("0.5") * D("98")

    async def test_a_live_resolution_carries_the_entry_total_and_debits_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The recovery path is the second `_open_position` caller and the half a
        dispatch-only test cannot reach. MUTATION: that call passes `None`."""
        portfolio = Portfolio(free_quote=D("10000"))
        executor, _, _ = build(
            client=FakeClient(place_error=TimeoutError("reset"), entry_quote_total="48.99999999"),
            portfolio=portfolio,
        )
        await executor.dispatch(buy(), entry_assessment(), candle())

        async def _live(*_a: Any, **_k: Any) -> PlacementVerdict:
            return live_verdict()

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _live)
        await executor(candle(close_time=BAR + timedelta(minutes=1)))

        assert portfolio.positions[SYMBOL].entry_quote_total == self.TOTAL
        assert portfolio.free_quote == D("10000") - self.TOTAL

    @pytest.mark.parametrize("held_total", [None, "40.00000000"], ids=["absent", "present"])
    async def test_the_own_close_booking_line_carries_the_entry_total_or_omits_it(
        self, held_total: str | None, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Site A's `close_booked`: the field is the position's, and ABSENT -- never
        `null` -- when it had none. Realised is computed from it when present.

        MUTATION: drop the field from the line, write `null` for an absent
        one, or book against the quotient while the line says otherwise.
        """
        portfolio = _held()
        if held_total is not None:
            portfolio.positions[SYMBOL].entry_quote_total = D(held_total)
        client = _settling_client([sell_trade()])
        executor, _, _ = build(client=client, portfolio=portfolio)

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        lines = _records(caplog, "close_booked")
        assert len(lines) == 1  # asserted, never unpacked: a ValueError is a crash (M5i-115)
        fields = vars(lines[0])
        if held_total is None:
            assert "entry_quote_total" not in fields
        else:
            assert fields.get("entry_quote_total") == D(held_total)
            assert fields.get("realised") == fields["quote_total"] - D(held_total) - D("0")

    async def test_the_resolved_close_booking_line_carries_the_entry_total(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Site B's `close_booked`: the position is READ BEFORE `close_position` deletes it.

        Deferred at the sell, booked on the next candle. MUTATION: read the
        position after the booking (the field is then absent), or omit it.
        """
        portfolio = _held()
        portfolio.positions[SYMBOL].entry_quote_total = D("40.00000000")
        client = _settling_client([], [sell_trade()])
        executor, _, _ = build(client=client, portfolio=portfolio)

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())
            assert _records(caplog, "close_booked") == []
            await executor(_bar(1))

        lines = _records(caplog, "close_booked")
        assert len(lines) == 1
        assert vars(lines[0]).get("entry_quote_total") == D("40.00000000")


class TestAnAbsentPositionIsNeverReportedBooked:
    """P-3e (`M5k-073`), M5l P94: a booking path that finds no position reports a FAILURE.

    `close_position` used to return `Decimal(0)` for a symbol it did not hold, and
    both booking methods then logged `close_booked` and returned `True` with
    nothing written. It raises now, and each method's existing `except` turns
    that into ONE CRITICAL, no booked line, and `False`. **Unreachable in
    production** -- a bookable verdict requires the position -- so each test
    drives the method directly with a portfolio that holds nothing.
    """

    SETTLEMENT = ExitSettlement(
        order_id="777",
        fee=Fee(amount=D("0.00000000"), asset="USDT"),
        quote_quantity=D("2.25"),
        quantity=CLOSE_QTY,
        filled_at=BAR,
        fill_count=1,
    )

    async def test_the_resolved_close_reports_a_failure_not_a_booking(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Site B. MUTATION: restore the zero return -- `close_booked` is then logged and
        the method returns `True`, so all three assertions fail."""
        executor, _, portfolio = build()
        assert SYMBOL not in portfolio.positions

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            booked = executor._book_resolved_close(
                SYMBOL,
                candle(),
                total=D("2.25"),
                source="venue",
                settlement=self.SETTLEMENT,
                order_created_at=None,
            )

        assert booked is False
        assert _records(caplog, "close_booked") == []
        failures = _records(caplog, "close_book_failed")
        assert len(failures) == 1  # asserted, never unpacked: a ValueError is a crash (M5i-115)
        assert failures[0].levelno == logging.CRITICAL
        assert vars(failures[0]).get("error_type") == "PositionNotHeldError"
        assert portfolio.ledger is None

    async def test_the_own_close_reports_a_failure_not_a_booking(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Site A: the position object is in hand but the portfolio no longer holds it.

        MUTATION: restore the zero return.
        """
        executor, _, portfolio = build()
        orphan = _held().positions[SYMBOL]
        assert SYMBOL not in portfolio.positions

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            # OVERTURNED BY THE FACTORING OF `_handle_sale`, M5o P166, quoted. Old: the first
            # argument was `close_signal()`; the method only ever read `signal.symbol`, and now
            # takes the symbol, so the remainder's sale (which has no signal) can use it.
            booked = executor._book_close(
                SYMBOL,
                orphan,
                candle(),
                total=D("2.25"),
                source="venue",
                order=sell_fill(),
                settlement=self.SETTLEMENT,
            )

        assert booked is False
        assert _records(caplog, "close_booked") == []
        failures = _records(caplog, "close_book_failed")
        assert len(failures) == 1
        assert failures[0].levelno == logging.CRITICAL
        assert vars(failures[0]).get("error_type") == "PositionNotHeldError"
        assert portfolio.ledger is None


class TestAnUnbookableVerdictAfterTheSellIsHeld:
    """P-3c (`M5k-110`), M5l P94: a raise from `require_bookable` after the MARKET sell is HELD.

    It used to escape `dispatch` to the engine's handler, logged as
    `collaborator_failed` far from the close, with the close record kept and the
    position neither held nor booked. It is **unreachable under the ruled ladder**
    -- `classify_bookability` decides every fact before the guard is called -- so
    each test PATCHES the guard to raise, as the orderings survey measured it
    doing when the ladder is reordered.
    """

    _GUARD = (
        "a partial_fill verdict reached booking, which books only a bookable one: "
        "the fill is partial"
    )

    @staticmethod
    async def _dispatch_close(executor: OrderExecutor, bar: Candle) -> None:
        """Dispatch the CLOSE, and turn an ESCAPING raise into an assertion failure.

        A test whose contract is "this must not raise" can only fail by the
        exception leaving it, which the survey classifies as a crash
        (`M5i-115`); `pytest.fail` makes the same regression a kill.
        """
        try:
            await executor.dispatch(close_signal(), exit_assessment(), bar)
        except ValueError as exc:
            pytest.fail(f"the booking guard's raise escaped dispatch: {exc}")

    @staticmethod
    def _raising(monkeypatch: pytest.MonkeyPatch, message: str) -> None:
        def _refuse(_verdict: object) -> None:
            raise ValueError(message)

        monkeypatch.setattr("trading_bot.execution.executor.require_bookable", _refuse)

    async def test_a_raise_after_the_sell_is_held_with_one_critical_and_nothing_escapes(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """No exception escapes; ONE CRITICAL; the position held; the record KEPT; nothing booked.

        MUTATIONS: remove the `except` (the raise escapes `dispatch`), hold without
        the CRITICAL, emit the CRITICAL without `hold_settlement`, or release the
        close record after holding.
        """
        self._raising(monkeypatch, self._GUARD)
        client = _settling_client([sell_trade()])
        executor, _, portfolio = build(client=client, portfolio=_held())
        position = portfolio.positions[SYMBOL]

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await self._dispatch_close(executor, candle())

        assert client.sold, "the MARKET sell was sent before the guard ran"
        lines = _records(caplog, "close_unbookable_held")
        assert len(lines) == 1  # asserted, never unpacked: a ValueError is a crash (M5i-115)
        assert lines[0].levelno == logging.CRITICAL
        fields = vars(lines[0])
        assert fields.get("site") == "sell"
        assert fields.get("error_type") == "ValueError"
        assert self._GUARD in str(fields.get("error"))
        assert fields.get("executed_qty") == CLOSE_QTY
        assert fields.get("quote_total") == SELL_TOTAL
        resolution = fields.get("resolution")
        assert isinstance(resolution, str)
        assert "DO NOT SELL IT BY HAND" in resolution
        assert resolution.endswith(
            "A restart re-settles from the record: the boot books it if the fills now read, "
            "and otherwise refuses the boot (then use the release tool)."
        )
        assert position.settlement_hold is True
        assert position.protection is ProtectionState.UNKNOWN
        assert portfolio.positions.get(SYMBOL) is position
        assert portfolio.ledger is None
        assert getattr(executor._pending.get(SYMBOL), "kind", None) == "close"
        assert SYMBOL not in executor._settlement_deferrals
        assert _records(caplog, "close_booked") == []
        assert _records(caplog, "collaborator_failed") == []

    async def test_a_held_unbookable_close_is_never_resolved_again_and_a_second_close_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The record that was kept does its job: a held close is skipped on every bar and a
        second sell is refused BEFORE any read. MUTATION: release the record on the hold.
        """
        self._raising(monkeypatch, self._GUARD)
        client = _settling_client([sell_trade()])
        executor, _, _ = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await self._dispatch_close(executor, candle())
            calls = list(client.venue_calls)
            for minute in range(1, 8):
                await executor(_bar(minute))
            await self._dispatch_close(executor, _bar(8))

        assert client.venue_calls == calls
        assert len(_records(caplog, "close_unbookable_held")) == 1
        assert _records(caplog, "close_record_resolved") == []
        refusals = _records(caplog, "dispatch_refused")
        assert [vars(r).get("reason") for r in refusals] == ["close_pending"]

    async def test_a_verdict_that_books_still_books_and_holds_nothing(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The control: the guard unpatched, the same close books and the new path is silent.

        MUTATION: hold on every close.
        """
        client = _settling_client([sell_trade()])
        executor, _, portfolio = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert _records(caplog, "close_unbookable_held") == []
        assert len(_records(caplog, "close_booked")) == 1
        assert SYMBOL not in portfolio.positions
        assert SYMBOL not in executor._pending


class TestAnUnbookableVerdictAtSiteBIsHeld:
    """P-3c at Site B (`M5l-240`), M5l P95: a raise from `require_bookable` in `_resolve_close`
    is HELD like Site A's, and is never counted as a failed settlement read.

    It used to run the `finally` as "settlement unreadable": the record was retained
    and, five bars later, released as `settlement_timeout` -- "could not be settled"
    for a sell that HAD settled -- with `collaborator_failed` repeating each bar. The
    guard is unreachable under the ruled ladder, so each test PATCHES it to raise.
    The close is first deferred at Site A (an empty read) so a record exists for
    Site B to pick up on the next bar, whose read then answers with the real fill.
    """

    _GUARD = TestAnUnbookableVerdictAfterTheSellIsHeld._GUARD

    async def test_a_guard_raise_at_site_b_is_held_with_one_critical_and_no_collaborator_failure(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Held, the record KEPT, ONE CRITICAL with `site=resolution`, nothing booked.

        MUTATIONS: remove the catch (the raise falls into the deferral path and is
        reported by `collaborator_failed`), or hold without the CRITICAL.
        """
        TestAnUnbookableVerdictAfterTheSellIsHeld._raising(monkeypatch, self._GUARD)
        client = _settling_client([], [sell_trade()])
        executor, _, portfolio = build(client=client, portfolio=_held())
        position = portfolio.positions[SYMBOL]

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())
            assert position.settlement_hold is False, "Site A deferred on the empty read"
            await executor(_bar(1))

        lines = _records(caplog, "close_unbookable_held")
        assert len(lines) == 1  # asserted, never unpacked: a ValueError is a crash (M5i-115)
        assert lines[0].levelno == logging.CRITICAL
        fields = vars(lines[0])
        assert fields.get("site") == "resolution"
        assert fields.get("error_type") == "ValueError"
        assert self._GUARD in str(fields.get("error"))
        resolution = fields.get("resolution")
        assert isinstance(resolution, str)
        assert resolution.endswith(
            "A restart re-settles from the record: the boot books it if the fills now read, "
            "and otherwise refuses the boot (then use the release tool)."
        )
        assert position.settlement_hold is True
        assert position.protection is ProtectionState.UNKNOWN
        assert portfolio.positions.get(SYMBOL) is position
        assert portfolio.ledger is None
        assert getattr(executor._pending.get(SYMBOL), "kind", None) == "close"
        assert _records(caplog, "close_booked") == []
        assert _records(caplog, "collaborator_failed") == []

    async def test_the_site_b_hold_never_times_out_and_is_never_resolved_again(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Six more bars: no `settlement_timeout`, no further read, the count gone.

        MUTATIONS: remove the catch, or let the guard raise advance the deferral
        count (the held record would then be dropped at the bound).
        """
        TestAnUnbookableVerdictAfterTheSellIsHeld._raising(monkeypatch, self._GUARD)
        client = _settling_client([], [sell_trade()])
        executor, _, portfolio = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())
            await executor(_bar(1))
            calls = list(client.venue_calls)
            for minute in range(2, 8):
                await executor(_bar(minute))

        assert client.venue_calls == calls
        assert _records(caplog, "close_record_resolved") == []
        # Site A's one deferral (the empty read) is the only one: Site B never defers.
        assert len(_records(caplog, "close_settlement_deferred")) == 1
        assert len(_records(caplog, "close_unbookable_held")) == 1
        assert SYMBOL not in executor._settlement_deferrals
        assert SYMBOL in executor._pending
        assert SYMBOL in portfolio.positions

    async def test_a_genuine_read_failure_at_site_b_still_defers_and_times_out(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The control: a failed READ never reaches the guard and is never held.

        The guard is patched to raise, yet no read ever answers, so it is not
        called. MUTATION: route a read failure to the hold.
        """
        TestAnUnbookableVerdictAfterTheSellIsHeld._raising(monkeypatch, self._GUARD)
        client = _settling_client([], ExchangeConnectionError("timed out"))
        executor, _, portfolio = build(client=client, portfolio=_held())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())
            for minute in range(1, 5):
                await executor(_bar(minute))
                assert SYMBOL in executor._pending, f"dropped early, at bar {minute}"
            await executor(_bar(5))

        # **OVERTURNED BY R-OG-1 (a) (M5o P164):** the old assertions were one
        # `close_record_resolved` whose `outcome == "settlement_timeout"` and a position
        # either gone or not held. The bound now RECORDS the sale on the position, so
        # there is no such CRITICAL, and the position stays and is not held.
        assert _records(caplog, "close_record_resolved") == []
        assert len(_records(caplog, "close_booking_pending")) == 1
        assert _records(caplog, "close_unbookable_held") == []
        position = portfolio.positions.get(SYMBOL)
        assert position is not None and not position.settlement_hold
        assert position.pending_booking is not None
        assert SYMBOL not in executor._pending


def _correctable(
    *,
    held: str = "0.01227",
    protective: str = "0.01228",
    take_profit: str | None = "84000",
    generation: int = 0,
) -> Portfolio:
    """A position bought at 0.0123 (984.00 USDT at 80000) whose legs rest for `protective`.

    Section 132's H-fixtures: step 0.00001, so held 0.01227 against legs resting for 0.01228 is
    H2/H3's state, held 0.01229 is H4's (a residue) and held 0.01228 is H1/H5's (covered). The
    list id is generation 0 unless asked, so the legs' client ids are the ones `_leg` answers for.
    """
    position = Position(
        symbol=SYMBOL,
        side=PositionSide.LONG,
        quantity=D("0.0123"),
        entry_price=D("80000"),
        entry_fill_price=D("80000"),
        entry_quote_total=D("984.00"),
        entry_bar_time=BAR,
        protection=ProtectionState.ACTIVE,
        order_list_id=list_client_order_id(SYMBOL, BAR, generation=generation),
        venue_order_list_id=int(VENUE_LIST_ID),
        stop_loss=D("78000"),
        take_profit=D(take_profit) if take_profit is not None else None,
        protective_quantity=D(protective),
    )
    position.record_held(D(held), D("0"))
    return Portfolio(free_quote=D("10000"), positions={SYMBOL: position})


def _correcting_client(**kwargs: Any) -> FakeClient:
    """Legs that read CANCELED and unexecuted after the cancel, so the re-read plans SELL."""
    kwargs.setdefault(
        "leg_answers",
        {"SL": _leg("0", OrderStatus.CANCELED), "TP": _leg("0", OrderStatus.CANCELED)},
    )
    return FakeClient(**kwargs)


def _held_close_client(*, executed: str, total: str, fee: str, **kwargs: Any) -> FakeClient:
    """A close whose legs are quiet and whose MARKET sell fills `executed` for `total` USDT.

    FABRICATED fee (every captured fee is zero): 0.1 percent of `total`. The settlement read
    answers the same fill, so the booking is the venue's own total less the fee, to the digit.
    """
    sale = sell_fill(executed=D(executed), total=D(total))
    trade = sell_trade(quantity=D(executed), quote=D(total), fee=Fee(amount=D(fee), asset="USDT"))
    leg_answers = kwargs.pop("leg_answers", {"SL": _leg("0"), "TP": _leg("0"), "CL": sale})
    return _selling_client(
        sell_answer=sale, trades_answers=[[trade]], leg_answers=leg_answers, **kwargs
    )


class TestTheHeldSumsEndToEnd:
    """M5o P172 step 3(a): the realised sums of ``docs/RUN_LEDGER.md`` section 134, through the real
    executor and the real ledger, worked by hand before the test. BTCUSDT bought 0.0123 for 984.00.
    """

    async def test_a1_an_exact_fee_closes_for_the_hand_worked_sum(self) -> None:
        """H1: held 0.01228 = the protective quantity, a CLOSE at 82000.

        Gross 0.01228 x 82000 = 1006.96, fee 1.00696, net 1005.95304, realised
        1005.95304 - 984.00 = **+21.95304**. MUTATION: sell the bought quantity (survey `i1`);
        book the gross (`i2`).
        """
        client = _held_close_client(executed="0.01228", total="1006.96", fee="1.00696")
        executor, _, portfolio = build(
            client=client, portfolio=_correctable(held="0.01228", protective="0.01228")
        )

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert [request.quantity for request in client.sold] == [D("0.01228")]
        assert SYMBOL not in portfolio.positions
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("21.95304")

    async def test_a2_a_smaller_fee_sells_the_residue_with_the_position(self) -> None:
        """H4(a): held 0.01229 over legs of 0.01228, a CLOSE at 81000 sells the whole 0.01229.

        Gross 995.49, fee 0.99549, net 994.49451, realised 994.49451 - 984.00 =
        **+10.49451**. MUTATION: sell only the protective quantity (survey `i3`).
        """
        client = _held_close_client(executed="0.01229", total="995.49", fee="0.99549")
        executor, _, portfolio = build(
            client=client, portfolio=_correctable(held="0.01229", protective="0.01228")
        )

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert [request.quantity for request in client.sold] == [D("0.01229")]
        assert SYMBOL not in portfolio.positions
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("10.49451")

    async def test_a4_a_forced_close_with_held_unknown_sells_the_bounded_balance_and_books_nothing(
        self,
    ) -> None:
        """R-OI-1 (5): the entry is pending settlement, free base 0.0122877, so the sale is
        min(0.0123, floor(0.0122877)) = 0.01228, and **booking waits under R-OG**.

        The sale (gross 970.12, fee 0.97012) is RECORDED on the position as a pending booking; the
        ledger is untouched and no proceeds are credited, because the entry's cost is unknown.
        MUTATION: book the sale against the requested limit (survey `i4`); credit the proceeds
        (`i5`).
        """
        portfolio = _correctable(held="0.01227", protective="0.01228")
        position = portfolio.positions[SYMBOL]
        position.entry_settlement = EntrySettlementState.PENDING_SETTLEMENT
        position.entry_fill_price = None
        position.entry_quote_total = None
        position.entry_held = None
        client = _held_close_client(
            executed="0.01228",
            total="970.12",
            fee="0.97012",
            balances=[Balance(asset="BTC", free=D("0.0122877"), locked=D("0"))],
            leg_answers={
                "SL": _leg("0"),
                "TP": _leg("0"),
                "W": ExchangeConnectionError("reset"),
                "CL": sell_fill(executed=D("0.01228"), total=D("970.12")),
            },
        )
        infos = _btc_info()
        infos[SYMBOL] = infos[SYMBOL].model_copy(
            update={"step_size": D("0.00001"), "min_qty": D("0.00001")}
        )
        executor, _, _ = build(client=client, portfolio=portfolio, symbol_infos=infos)

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert [request.quantity for request in client.sold] == [D("0.01228")]
        kept = portfolio.positions.get(SYMBOL)
        assert kept is not None
        booking = kept.pending_booking
        assert booking is not None
        assert (booking.quantity, booking.quote_total) == (D("0.01228"), D("970.12"))
        assert portfolio.ledger is None
        assert portfolio.free_quote == D("10000")


class TestTheSettlementCorrection:
    """M5o P171 commit D (R-OI-1 (6)); fixtures H1 to H5 of ``docs/RUN_LEDGER.md`` section 132.

    **THE OCO WIRE IS UNMEASURED**, so every placement here is against a scripted client: what is
    pinned is what this code asks of the port and what it does with each answer.
    """

    @staticmethod
    def _refused() -> ExchangeConnectionError:
        return ExchangeConnectionError("the venue did not answer")

    async def test_h2_a_larger_fee_cancels_then_replaces_at_held_and_the_second_attempt_lands(
        self,
    ) -> None:
        """H2: cancel the list, attempt 1 fails, attempt 2 lands at generation 1 for 0.01227.

        MUTATION: place without cancelling (survey `d1`); make one attempt (`d2`); reuse generation
        0's ids (`d4`); size the OCO at the old protective quantity (`d7`).
        """
        landed = placed_list(list_client_order_id(SYMBOL, BAR, generation=1), venue_id="9999")
        client = _correcting_client(oco_answers=[self._refused(), landed])
        executor, _, portfolio = build(client=client, portfolio=_correctable())

        await executor(candle())

        assert client.venue_calls == [
            "cancel_order_list",
            "get_order",
            "get_order",
            "place_oco",
            "place_oco",
        ]
        assert client.cancelled == [(SYMBOL, int(VENUE_LIST_ID))]
        assert [(r.generation, r.quantity) for r in client.oco] == [(1, D("0.01227"))] * 2
        position = portfolio.positions[SYMBOL]
        assert position.order_list_id == list_client_order_id(SYMBOL, BAR, generation=1)
        assert position.venue_order_list_id == 9999
        assert position.protective_quantity == D("0.01227")
        assert position.entry_dust == 0
        assert position.entry_held == D("0.01227")
        assert position.protection is ProtectionState.UNKNOWN
        assert client.sold == []

    async def test_a_corrected_position_is_persisted(self) -> None:
        """The new list id, quantity and residue reach disk: a restart restores the NEW legs.

        MUTATION: skip the persist after recording (survey `d10`).
        """
        writer = RecordingWriter()
        client = _correcting_client()
        executor, _, _ = build(client=client, portfolio=_correctable(), persist=writer)

        await executor(candle())

        assert len(writer.calls) == 1

    async def test_every_placement_is_bounded_by_the_dispatch_budget(self) -> None:
        """MUTATION: place with no bounds (survey `d11`)."""
        client = _correcting_client()
        executor, _, _ = build(client=client, portfolio=_correctable())

        await executor(candle())

        assert len(client.oco_bounds) == 1
        timeout_s, attempts = client.oco_bounds[0]
        assert timeout_s is not None and 0 < timeout_s <= 9.0
        assert attempts is not None and attempts >= 1

    async def test_h3_when_every_attempt_fails_what_is_held_is_sold_at_market_and_booked(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """H3: three failed placements, then a MARKET sell of 0.01227 at 79000, booked.

        Gross 969.33, fee 0.96933 USDT, net 968.36067 against the entry's 984.00: realised
        **-15.63933**. FABRICATED fee (every captured fee is zero). MUTATION: leave the oversized
        legs when the placements fail (survey `d3`); sell the bought quantity (`d12`).
        """
        sale = sell_fill(executed=D("0.01227"), total=D("969.33"))
        trade = sell_trade(
            quantity=D("0.01227"),
            quote=D("969.33"),
            fee=Fee(amount=D("0.96933"), asset="USDT"),
        )
        client = _correcting_client(
            oco_answers=[self._refused()],
            sell_answer=sale,
            trades_answers=[[trade]],
            leg_answers={
                "SL": _leg("0", OrderStatus.CANCELED),
                "TP": _leg("0", OrderStatus.CANCELED),
                "CL": sale,
            },
        )
        executor, _, portfolio = build(client=client, portfolio=_correctable())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor(candle())

        assert len(client.oco) == CORRECTION_ATTEMPT_LIMIT
        assert [r.generation for r in client.oco] == [1, 1, 1]
        assert [request.quantity for request in client.sold] == [D("0.01227")]
        assert SYMBOL not in portfolio.positions
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("-15.63933")
        assert len(_records(caplog, "protection_correction_fallback_sale")) == 1

    async def test_h4_a_smaller_fee_leaves_a_residue_and_places_nothing(self) -> None:
        """Held 0.01229 over legs of 0.01228: *"nothing is placed for it"*, not even a read.

        MUTATION: correct on any difference (survey `d5`).
        """
        client = _correcting_client()
        executor, _, portfolio = build(client=client, portfolio=_correctable(held="0.01229"))

        await executor(candle())

        assert client.venue_calls == []
        assert portfolio.positions[SYMBOL].order_list_id == CLIENT_LIST_ID

    async def test_h1_an_exact_fee_leaves_the_legs_as_placed(self) -> None:
        """Held equal to the protective quantity: no correction."""
        client = _correcting_client()
        executor, _, _ = build(client=client, portfolio=_correctable(held="0.01228"))

        await executor(candle())

        assert client.venue_calls == []

    async def test_a_zero_rate_position_is_never_corrected(self) -> None:
        """No netting (`protective_quantity None`) means the legs rest for the whole entry."""
        client = _correcting_client()
        portfolio = _correctable()
        portfolio.positions[SYMBOL].protective_quantity = None
        executor, _, _ = build(client=client, portfolio=portfolio)

        await executor(candle())

        assert client.venue_calls == []

    async def test_a_cancel_that_fails_leaves_the_legs_and_says_so_once(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The cancel fails: nothing is placed or sold, the legs stay, and it is retried each bar
        under ONE `CRITICAL`. MUTATION: place after a failed cancel (survey `d13`); repeat the
        alarm every bar (`d14`)."""
        client = _correcting_client(cancel_answer=self._refused())
        executor, _, portfolio = build(client=client, portfolio=_correctable())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor(candle())
            await executor(candle(close_time=BAR + timedelta(minutes=1)))

        assert len(client.cancelled) == 2
        assert client.oco == [] and client.sold == []
        assert portfolio.positions[SYMBOL].order_list_id == CLIENT_LIST_ID
        assert len(_records(caplog, "protection_correction_cancel_failed")) == 1

    async def test_a_leg_that_filled_during_the_cancel_is_never_sold_against(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """`-2011` (already terminal) and a stop that FILLED: plan ALREADY_CLOSED, so nothing is
        placed or sold; the reconciler books the fill. MUTATION: skip the re-read (survey `d15`)."""
        client = _correcting_client(
            cancel_answer=OrderNotFoundError("Unknown order sent."),
            leg_answers={"SL": _leg("0.01228", OrderStatus.FILLED), "TP": _leg("0")},
        )
        executor, _, portfolio = build(client=client, portfolio=_correctable())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor(candle())

        assert client.oco == [] and client.sold == []
        assert portfolio.positions[SYMBOL].protection is ProtectionState.UNKNOWN
        assert len(_records(caplog, "protection_correction_abandoned")) == 1

    async def test_a_stop_only_position_has_no_oco_and_sells_what_is_held(self) -> None:
        """No take-profit: the entry was an OTO, there is no OCO to place, and the ruling's
        fallback is the sale. MUTATION: place an OCO with no target (survey `d16`)."""
        sale = sell_fill(executed=D("0.01227"), total=D("969.33"))
        client = _correcting_client(
            sell_answer=sale,
            trades_answers=[
                [
                    sell_trade(
                        quantity=D("0.01227"),
                        quote=D("969.33"),
                        fee=Fee(amount=D("0.96933"), asset="USDT"),
                    )
                ]
            ],
            leg_answers={"SL": _leg("0", OrderStatus.CANCELED), "CL": sale},
        )
        executor, _, portfolio = build(client=client, portfolio=_correctable(take_profit=None))

        await executor(candle())

        assert client.oco == []
        assert [request.quantity for request in client.sold] == [D("0.01227")]
        assert SYMBOL not in portfolio.positions

    async def test_a_close_reads_a_corrected_positions_legs_under_its_own_generation(self) -> None:
        """After a correction the legs are named at generation 1, so the close's point queries ask
        for THOSE ids: a read of generation 0's cancelled legs would plan against the wrong orders.

        MUTATION: read the legs at generation 0 as `_CLOSE_GENERATION` did (survey `d6b`).
        """
        client = _selling_client()
        executor, _, _ = build(client=client, portfolio=_correctable(generation=1, held="0.01228"))

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert len(client.order_queries) == 4
        assert [query.rsplit("-", 2)[-2:] for query in client.order_queries] == [
            ["1", "SL"],
            ["1", "TP"],
            ["1", "SL"],
            ["1", "TP"],
        ]

    async def test_a_position_still_pending_settlement_is_not_corrected(self) -> None:
        """Held is unknown there, so the forced-close rule owns it (R-OI-1 (5)), not this."""
        client = _correcting_client()
        portfolio = _correctable()
        portfolio.positions[SYMBOL].entry_settlement = EntrySettlementState.PENDING_SETTLEMENT
        executor, _, _ = build(client=client, portfolio=portfolio)

        await executor(candle())

        assert client.venue_calls == []


class TestTheSaleIsWhatTheAccountHolds:
    """M5o P171 commit C (R-OI-1 (4), (5)): every SELL asks for held, never for more.

    Bought 0.5 with a base fee of 0.0005 leaves 0.4995, floored to the 0.001 step at 0.499. The
    sale, its pending record and the position's own sellable figure must agree on that number.
    """

    async def test_a_held_position_is_sold_at_its_held_quantity_and_makes_no_balance_read(
        self,
    ) -> None:
        """MUTATION: sell `position.quantity` (survey `c1`); read the balance when held is known.

        The record and the request carry 0.499, the position still says it bought 0.5 (the
        ledger's cost basis is the whole entry), and `get_balances` is not called because held
        is KNOWN.
        """
        portfolio = _held()
        portfolio.positions[SYMBOL].record_held(D("0.499"), D("0"))
        client = _selling_client(sell_answer=sell_fill(executed=D("0.499")))
        executor, _, _ = build(client=client, portfolio=portfolio, symbol_infos=_btc_info())

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert [request.quantity for request in client.sold] == [D("0.499")]
        assert "get_balances" not in client.venue_calls
        assert portfolio.positions[SYMBOL].quantity == D("0.5")

    async def test_a_zero_rate_position_is_sold_at_exactly_what_it_bought(self) -> None:
        """The zero-rate identity: `entry_held` unset, so the sale is `quantity`, as before P171.

        MUTATION: sell a derived figure when none was derived (survey `c2`).
        """
        client = _selling_client()
        executor, _, _ = build(client=client, portfolio=_held(), symbol_infos=_btc_info())

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert [request.quantity for request in client.sold] == [CLOSE_QTY]
        assert "get_balances" not in client.venue_calls

    async def test_an_unknown_held_sells_the_free_base_floored_to_the_step_before_the_cancel(
        self,
    ) -> None:
        """R-OI-1 (5): `min(bought, floor_to_step(free base))`, read BEFORE any write.

        Free 0.4995 against bought 0.5 at step 0.001 sells 0.499. The balance read is bounded by
        a share of the dispatch deadline and precedes the cancel. MUTATION: sell the bought
        quantity (survey `c3`); skip the floor (`c4`); read after the cancel (`c5`); read
        unbounded (`c6`).
        """
        client = _selling_client(
            balances=[Balance(asset="BTC", free=D("0.4995"), locked=D("0"))],
            sell_answer=sell_fill(executed=D("0.499"), total=None),
        )
        executor, _, _ = build(
            client=client, portfolio=_pending_entry_held(), symbol_infos=_btc_info()
        )

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert [request.quantity for request in client.sold] == [D("0.499")]
        assert client.venue_calls.index("get_balances") < client.venue_calls.index(
            "cancel_order_list"
        )
        assert len(client.balance_bounds) == 1
        timeout_s, attempts = client.balance_bounds[0]
        assert timeout_s is not None and 0 < timeout_s <= 9.0
        assert attempts is not None and attempts >= 1

    async def test_an_unknown_held_never_sells_more_than_was_bought(self) -> None:
        """The `min`: a free balance larger than the entry (a manual holding) is capped at bought.

        MUTATION: sell the free base (survey `c7`).
        """
        client = _selling_client(
            balances=[Balance(asset="BTC", free=D("12.345"), locked=D("0"))],
            sell_answer=sell_fill(total=None),
        )
        executor, _, _ = build(
            client=client, portfolio=_pending_entry_held(), symbol_infos=_btc_info()
        )

        await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert [request.quantity for request in client.sold] == [CLOSE_QTY]

    async def test_a_netted_leg_that_filled_in_full_plans_already_closed_not_halt(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """`_confirm_protective_legs` reads `protective_quantity` (the owner's *"4829 reads
        protective_quantity"*): a leg that rested for 0.499 and executed 0.499 is a FULL fill.

        Bought 0.5, legs netted to 0.499. Against `quantity + exited_quantity` (0.5) the same
        answer reads as a partial and plans HALT. MUTATION: read `position.quantity` (survey `c17`).
        """
        portfolio = _held()
        portfolio.positions[SYMBOL].protective_quantity = D("0.499")
        client = FakeClient(
            leg_answers={"SL": _leg("0.499", status=OrderStatus.FILLED), "TP": _leg("0")}
        )
        executor, _, _ = build(client=client, portfolio=portfolio)

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert _plan_records(caplog)[0].decision == "already_closed"  # type: ignore[attr-defined]

    @pytest.mark.parametrize(
        "balances",
        [
            OSError("the venue did not answer"),
            [Balance(asset="BTC", free=D("0"), locked=D("0"))],
            [Balance(asset="BTC", free=D("0.0004"), locked=D("0"))],
            [Balance(asset="ETH", free=D("5"), locked=D("0"))],
        ],
        ids=["unreadable", "zero-free", "below-one-step", "base-absent"],
    )
    async def test_an_unreadable_or_empty_free_base_refuses_before_anything_is_sent(
        self, balances: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A close that cannot size itself refuses: nothing cancelled, nothing sold, nothing held.

        This is "a failed confirming query means do NOT sell" applied to the balance read. MUTATION:
        sell the bought quantity when the read fails (survey `c8`); proceed on a zero (`c9`).
        """
        client = _selling_client(balances=balances)
        portfolio = _pending_entry_held()
        executor, _, _ = build(client=client, portfolio=portfolio, symbol_infos=_btc_info())

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        refusals = _records(caplog, "dispatch_refused")
        assert [vars(r).get("reason") for r in refusals] == ["close_held_unknown"]
        assert client.cancelled == [] and client.sold == []
        assert SYMBOL not in executor._pending
        assert SYMBOL in portfolio.positions


class TestTheCloseGuard:
    """Ruling B: a CLOSE for a HELD position is refused, before any read."""

    async def test_a_close_on_a_reconciler_held_position_is_refused_before_any_read(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The reconciler-held case: a held position and NO close record.

        `close_pending` cannot see it -- there is no record -- so only ruling
        B's guard stands between this CLOSE and `_plan_close`, whose quiet legs
        here plan SELL. MUTATION: delete the held guard.
        """
        client = _selling_client()
        executor, _, portfolio = build(client=client, portfolio=_held())
        portfolio.positions[SYMBOL].hold_settlement()

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.venue_calls == []
        assert client.sold == []
        assert [r.reason for r in _records(caplog, "dispatch_refused")] == ["close_settlement_held"]
        assert SYMBOL in portfolio.positions

    async def test_a_close_on_an_executor_held_position_is_refused_once_as_close_pending(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The executor-held case holds a close record TOO: ONE refusal, `close_pending`.

        The guard ORDER is the architect's: `close_pending` first leaves the
        older guard unchanged and names the record. MUTATION: put the held
        guard first -- the reason then reads `close_settlement_held`.
        """
        client = _settling_client([sell_trade(fee=_BTC_FEE)])
        executor, _, _ = build(client=client, portfolio=_held())
        await executor.dispatch(close_signal(), exit_assessment(), candle())
        assert len(client.sold) == 1

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), _bar(1))

        assert [r.reason for r in _records(caplog, "dispatch_refused")] == ["close_pending"]
        assert len(client.sold) == 1


# --------------------------------------------------------------------------
# M5o H2 (R-OG): a sale is never dropped from the books
# --------------------------------------------------------------------------
class _RecordRefusingPortfolio(Portfolio):
    """A real `Portfolio` whose `record_pending_booking` RAISES, to reach the HOLD arm.

    The `_RefusingPortfolio` pattern, for the one write R-OG adds: a subclass of the real
    type with ONE method overridden, `ValueError` as the real refusals raise.
    """

    def record_pending_booking(self, *args: Any, **kwargs: Any) -> None:
        raise ValueError("the record was refused")


def _entry_leg_order() -> Order:
    """The entry's working leg as the venue reports it: whole, at the fake's entry price."""
    return Order(
        order_id="1",
        symbol=SYMBOL,
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        status=OrderStatus.FILLED,
        quantity=CLOSE_QTY,
        filled_quantity=CLOSE_QTY,
        average_price=D("98.00000000"),
        filled_quote_quantity=D("49.00000000"),
    )


def _kept(portfolio: Portfolio) -> Position:
    """The position the portfolio still holds, ASSERTED present before it is read.

    A direct ``portfolio.positions[SYMBOL]`` raises ``KeyError`` when a mutation drops the
    position, and that is a crash under ``M5i-115`` and not a kill; the survey of the H2 work
    found it on the resolution-site test (x08). R-OG's whole point is that the position stays.
    """
    position = portfolio.positions.get(SYMBOL)
    assert position is not None, "the position was dropped from the portfolio"
    return position


def _pending_entry_held(**kwargs: Any) -> Portfolio:
    """`_held(entry_fill=None)` whose entry settlement is `PENDING_SETTLEMENT` (H1's state)."""
    portfolio = _held(entry_fill=None, **kwargs)
    position = portfolio.positions[SYMBOL]
    position.entry_settlement = EntrySettlementState.PENDING_SETTLEMENT
    position.entry_settlement_attempts = 3
    return portfolio


class TestARecordedSale:
    async def test_the_pre_sale_settlement_completes_the_pending_parts_first(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """PIN (P169, H4's first code commit): `_settle_entry_before_sale` completes pending parts.

        A part sold while the entry's cost was unknown (R-OH-2 (1)) waits for the entry's fills.
        The pre-sale read that settles the entry must complete it in the same step: bought 0.5 for
        49.00, part 0.1 sold for a net 6.00, share `49 x 0.1 / 0.5 = 9.80`, realised **-3.80**,
        one `exit_pending_part_completed` line. MUTATION: drop the completion (survey `s17`: no
        test read it), or complete after the sale.
        """
        portfolio = _pending_entry_held()
        position = _kept(portfolio)
        position.quantity = D("0.4")
        position.exited_quantity = D("0.1")
        position.exited_net_quote = D("6.00")
        position.booked_exit_order_ids = ("P1",)
        position.pending_parts = (
            PendingPart(order_id="P1", quantity=D("0.1"), net_quote=D("6.00")),
        )
        client = _selling_client(leg_answers={"W": _entry_leg_order()})
        executor, _, _ = build(client=client, portfolio=portfolio)

        with caplog.at_level(logging.INFO, logger=_EXEC_LOGGER):
            await executor._settle_entry_before_sale(position)

        assert position.pending_parts == ()
        assert position.exited_cost == D("9.80000000")
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("-3.80000000")
        completed = _records(caplog, "exit_pending_part_completed")
        assert len(completed) == 1
        assert vars(completed[0]).get("realised") == D("-3.80000000")

    async def test_f1_a_pending_entry_is_settled_before_the_sale_and_the_sale_books_normally(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """F1: the pre-sale read cures the basis, so the close books exactly as any other.

        49.000000000 (the entry's own quote total) against the sale's 51.25000000: the
        realised figure is 2.250000000, the proceeds are credited once, and NO pending
        booking is recorded. The read is ONE `get_order` and ONE `get_my_trades`, before the
        cancel. MUTATION: skip the pre-sale read (the sale is recorded instead of booked);
        read it after the cancel; book without the entry's total.
        """
        portfolio = _pending_entry_held()
        client = _selling_client(
            leg_answers={"SL": _leg("0"), "TP": _leg("0"), "W": _entry_leg_order()}
        )
        executor, _, _ = build(client=client, portfolio=portfolio)

        with caplog.at_level(logging.INFO, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        # The plan's two reads, THEN the pre-sale entry read (one `get_order`, one
        # `get_my_trades`) and only then the cancel -- the position is still protected.
        assert client.venue_calls == [
            *FULL_CLOSE[:2],
            "get_order",
            "get_my_trades",
            *FULL_CLOSE[2:],
            "get_my_trades",
        ]
        assert SYMBOL not in portfolio.positions
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("2.250000000")
        assert portfolio.free_quote == D("10051.25000000")
        assert len(_records(caplog, "entry_settled_at_close")) == 1
        booked_lines = _records(caplog, "close_booked")
        assert len(booked_lines) == 1, "the sale was not booked exactly once"
        assert vars(booked_lines[0]).get("entry_quote_total") == D("49.000000000")
        assert _records(caplog, "close_booking_pending") == []

    async def test_a_pre_sale_read_that_fails_never_blocks_the_exit_and_the_sale_is_recorded(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The exit goes: the read fails, the sale fills, and it is RECORDED with its own figures.

        The attempt count restarts at the sale (it read 3 before), the settlement state stays
        PENDING, nothing is credited, and the close record is released. MUTATION: refuse the
        close when the read fails; leave the pre-sale attempt count standing; credit the proceeds.
        """
        portfolio = _pending_entry_held()
        client = _selling_client(
            leg_answers={
                "SL": _leg("0"),
                "TP": _leg("0"),
                "W": ExchangeConnectionError("reset"),
            }
        )
        executor, _, _ = build(client=client, portfolio=portfolio)

        with caplog.at_level(logging.INFO, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert (
            client.venue_calls
            == [
                *FULL_CLOSE[:2],
                "get_order",  # the pre-sale entry read, which failed
                # **OVERTURNED BY M5o P171 (R-OI-1 (5)), quoted.** Old: the sequence had no balance
                # read. With the entry still pending settlement, held is UNKNOWN, and the sale
                # reads the venue's free base (bounded, before the cancel) to size itself.
                "get_balances",
                *FULL_CLOSE[2:],
                "get_my_trades",
            ]
        )
        assert len(client.sold) == 1  # the exit was NEVER blocked
        position = _kept(portfolio)
        booking = position.pending_booking
        assert booking is not None
        assert booking.quote_total == SELL_TOTAL
        assert booking.total_source == "venue"
        assert booking.fee == USDT_ZERO_FEE
        assert booking.order_id == "777"
        assert booking.fill_count == 1
        assert position.entry_settlement is EntrySettlementState.PENDING_SETTLEMENT
        assert position.entry_settlement_attempts == 0  # restarted at the sale
        assert position.protection is ProtectionState.UNKNOWN
        assert portfolio.ledger is None and portfolio.free_quote == D("10000")
        assert executor._pending == {}
        assert _records(caplog, "entry_settled_at_close") == []

    async def test_a_close_for_a_position_that_owes_a_booking_is_refused_before_any_read(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The sale already happened: a second CLOSE would sell base that is gone.

        Refused as `close_booking_owed`, with ZERO venue calls. MUTATION: delete the guard
        (the legs are cancelled, so `_plan_close` plans SELL and a second sell is sent).
        """
        client = _selling_client(
            leg_answers={
                "SL": _leg("0"),
                "TP": _leg("0"),
                "W": ExchangeConnectionError("reset"),
            }
        )
        executor, _, portfolio = build(client=client, portfolio=_pending_entry_held())
        await executor.dispatch(close_signal(), exit_assessment(), candle())
        assert len(client.sold) == 1
        calls_before = list(client.venue_calls)

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), _bar(1))

        assert client.venue_calls == calls_before
        assert len(client.sold) == 1
        assert [r.reason for r in _records(caplog, "dispatch_refused")] == ["close_booking_owed"]
        assert _kept(portfolio).pending_booking is not None

    async def test_a_close_for_a_position_that_has_sold_a_part_is_refused_before_any_read(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R-OH: a part-sold position is already being exited, so a strategy `CLOSE` is refused.

        Its remainder is sold by `_complete_exit`, one attempt per bar; a second sell beside it
        would race for the same base. Refused as `close_exit_in_progress` with ZERO venue calls.
        MUTATION: delete the guard (the CLOSE plans and sells a second time).
        """
        client = _selling_client()
        portfolio = _held()
        portfolio.book_partial_exit(
            SYMBOL,
            order_id="55",
            quantity=D("0.2"),
            quote_total=D("20.5"),
            fee=USDT_ZERO_FEE,
            now=datetime.now(timezone.utc),
        )
        executor, _, _ = build(client=client, portfolio=portfolio)

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert client.venue_calls == []
        assert [r.reason for r in _records(caplog, "dispatch_refused")] == [
            "close_exit_in_progress"
        ]

    async def test_a_stale_close_record_beside_a_recorded_sale_is_released_unread(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A close record whose release did not persist must not make a waiting position HELD.

        Resolving it would read the same sell and try to record it twice. It is released with
        no venue call and the booking is untouched. MUTATION: delete the early release (the
        resolution reads the sell and `record_pending_booking` refuses a second booking).
        """
        portfolio = _pending_entry_held()
        sell_client = _selling_client(
            leg_answers={
                "SL": _leg("0"),
                "TP": _leg("0"),
                "W": ExchangeConnectionError("reset"),
            }
        )
        sold_executor, _, _ = build(client=sell_client, portfolio=portfolio)
        await sold_executor.dispatch(close_signal(), exit_assessment(), candle())
        booking = _kept(portfolio).pending_booking
        assert booking is not None

        resolving = _resolving_client()
        executor, _, _ = build(client=resolving, portfolio=portfolio)
        executor._pending[SYMBOL] = _close()
        with caplog.at_level(logging.INFO, logger=_EXEC_LOGGER):
            await executor(candle())

        assert resolving.venue_calls == []
        assert executor._pending == {}
        assert len(_records(caplog, "close_record_booking_owed")) == 1
        assert _kept(portfolio).pending_booking == booking
        assert _records(caplog, "close_unbookable_held") == []

    async def test_a_sale_whose_own_fills_are_short_is_deferred_and_nothing_is_recorded(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A sale whose fills do not sum to its executed quantity cannot be recorded.

        0.2 of the 0.5 sold reads back: the settlement is incomplete, so the existing
        deferral keeps the close record for the next bar and NO pending booking is written
        from figures that do not account for the sale. MUTATION: record from the short fills.
        """
        client = _settling_client([sell_trade(quantity=D("0.2"), quote=D("20.50000000"))])
        executor, _, portfolio = build(client=client, portfolio=_held(entry_fill=None))

        with caplog.at_level(logging.INFO, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        assert len(_records(caplog, "close_settlement_deferred")) == 1
        assert _records(caplog, "close_booking_pending") == []
        assert _kept(portfolio).pending_booking is None
        assert SYMBOL in executor._pending  # the handle on a sell that filled is KEPT

    async def test_a_sale_whose_fee_is_in_another_asset_is_held_and_not_recorded(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R2 still wins: a fee the ledger cannot subtract is HELD, never a pending booking.

        The booking carries a `Fee` and `close_position` refuses a foreign asset, so
        recording it would only move the refusal to the day the entry settles. MUTATION:
        record the booking with the BNB fee.
        """
        bnb = Fee(amount=D("0.00100000"), asset="BNB")
        client = _settling_client([sell_trade(fee=bnb)])
        executor, _, portfolio = build(client=client, portfolio=_held(entry_fill=None))

        with caplog.at_level(logging.INFO, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        position = _kept(portfolio)
        assert position.settlement_hold is True
        assert position.pending_booking is None
        assert _records(caplog, "close_booking_pending") == []
        assert len(_records(caplog, "exit_settlement_held")) == 1

    async def test_a_record_the_portfolio_refuses_is_held_and_says_so(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A sale that can be neither recorded nor held would be the drop this ends.

        `record_pending_booking` raising holds the position through the booking guard's own
        hold: the close record is KEPT, the hold is CRITICAL, nothing is silent. MUTATION:
        release the record on a refused record.
        """
        base = _held(entry_fill=None)
        portfolio = _RecordRefusingPortfolio(
            free_quote=base.free_quote, positions=dict(base.positions)
        )
        executor, _, _ = build(client=_settling_client([sell_trade()]), portfolio=portfolio)

        with caplog.at_level(logging.INFO, logger=_EXEC_LOGGER):
            await executor.dispatch(close_signal(), exit_assessment(), candle())

        position = _kept(portfolio)
        assert position.settlement_hold is True
        assert position.pending_booking is None
        assert SYMBOL in executor._pending  # KEPT: a second sell is still refused
        held_lines = _records(caplog, "close_unbookable_held")
        assert len(held_lines) == 1, "the refused record was not held exactly once"
        assert held_lines[0].levelno == logging.CRITICAL

    async def test_site_b_records_a_confirmed_fill_with_no_cost_basis_after_a_deferral(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The resolution path: the settlement fails on one bar and the SALE is recorded on the next.

        The position had no basis and the first read failed (deferred, record kept); the
        next bar settles, records the pending booking, and releases the record. MUTATION:
        drop the fetch for a cost-basis-less fill (the pre-R-OG drop); record before the
        settlement succeeds.
        """
        client = _settling_client(ExchangeConnectionError("reset"), [sell_trade()])
        executor, _, portfolio = build(client=client, portfolio=_held(entry_fill=None))
        await executor.dispatch(close_signal(), exit_assessment(), candle())
        assert SYMBOL in executor._pending  # deferred
        assert _kept(portfolio).pending_booking is None

        with caplog.at_level(logging.INFO, logger=_EXEC_LOGGER):
            await executor(_bar(1))

        position = _kept(portfolio)
        assert position.pending_booking is not None
        assert position.pending_booking.quote_total == SELL_TOTAL
        assert executor._pending == {}
        assert len(_records(caplog, "close_booking_pending")) == 1
        assert _records(caplog, "close_record_resolved") == []


# --------------------------------------------------------------------------
# M5o H1: the entry is SETTLED from its own fills, with a bounded retry
# --------------------------------------------------------------------------
class _Sleeps:
    """An injected sleep that records the waits."""

    def __init__(self) -> None:
        self.waits: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)


def _bnb_entry_trade() -> Trade:
    """The entry's one fill with a commission in a THIRD asset (R-OC), 0.00150000 BNB."""
    return Trade(
        trade_id="5",
        order_id="1",
        symbol=SYMBOL,
        side=OrderSide.BUY,
        quantity=D("0.5"),
        price=D("98.00000000"),
        quote_quantity=D("49.00000000"),
        fee=Fee(amount=D("0.00150000"), asset="BNB"),
        filled_at=BAR,
    )


def _quote_fee_entry_trade() -> Trade:
    """The entry's one fill with a commission in the QUOTE asset (R-OE), 0.04900000 USDT."""
    return Trade(
        trade_id="6",
        order_id="1",
        symbol=SYMBOL,
        side=OrderSide.BUY,
        quantity=D("0.5"),
        price=D("98.00000000"),
        quote_quantity=D("49.00000000"),
        fee=Fee(amount=D("0.04900000"), asset="USDT"),
        filled_at=BAR,
    )


class TestAnEntryFeeIsRecordedOnThePositionAndDebited:
    """M5o P168 (H3, R-OE): `Position.entry_fees` is set from the entry's settlement at open."""

    async def test_a_quote_asset_fee_is_recorded_and_added_to_the_debit(self) -> None:
        """The debit is the fill's total PLUS the quote fee: 49.00 + 0.049 = 49.049.

        MUTATION: debit the total alone (the balance drifts by the fee for the life of the
        process); drop `entry_fees=fill.fees` at either `_open_position` caller.
        """
        client = FakeClient(trades_answers=[[_quote_fee_entry_trade()]])
        executor, _, portfolio = build(client=client)

        await executor.dispatch(buy(), entry_assessment(), candle())

        position = portfolio.positions[SYMBOL]
        assert position.entry_fees == (Fee(amount=D("0.04900000"), asset="USDT"),)
        assert portfolio.free_quote == D("10000") - D("49.04900000")

    async def test_a_third_asset_fee_is_recorded_and_debits_nothing_extra(self) -> None:
        """BNB is recorded beside its asset and the debit is the total alone (R-OC).

        MUTATION: add the BNB amount to the quote debit (a number in the wrong denomination).
        """
        client = FakeClient(trades_answers=[[_bnb_entry_trade()]])
        executor, _, portfolio = build(client=client)

        await executor.dispatch(buy(), entry_assessment(), candle())

        position = portfolio.positions[SYMBOL]
        assert position.entry_fees == (Fee(amount=D("0.00150000"), asset="BNB"),)
        assert portfolio.unmeasured_entry_fee_assets(position) == ("BNB",)
        assert portfolio.free_quote == D("10000") - D("49.00000000")

    async def test_a_live_resolution_records_the_entry_fees_and_debits_the_quote_fee(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """PIN (P169, H4's first code commit): the `PLACED_LIVE` recovery caller carries the fees.

        A placement whose response was lost is recovered by the resolution, which reads the entry's
        fills itself. Its fees must reach the position and its quote fee must reach the debit,
        exactly as on the dispatch path (49.00 + 0.049). MUTATION: pass `entry_fees=None` at the
        recovery caller (survey `s06b`: no test read it).
        """
        client = FakeClient(
            place_error=TimeoutError("reset"), trades_answers=[[_quote_fee_entry_trade()]]
        )
        executor, _, portfolio = build(client=client)
        await executor.dispatch(buy(), entry_assessment(), candle())
        assert SYMBOL not in portfolio.positions

        async def _live(*_a: Any, **_k: Any) -> PlacementVerdict:
            return live_verdict()

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _live)
        await executor(candle(close_time=BAR + timedelta(minutes=1)))

        position = portfolio.positions.get(SYMBOL)
        assert position is not None, "the live resolution recorded no position"
        assert position.entry_fees == (Fee(amount=D("0.04900000"), asset="USDT"),)
        assert portfolio.free_quote == D("10000") - D("49.04900000")

    async def test_an_unread_settlement_leaves_the_fees_unrecorded(self) -> None:
        """No fills read, so nothing is known of the fees: `None`, not an empty tuple.

        MUTATION: default to `()` (the position would claim the entry paid no commission).
        """
        client = FakeClient(order_error=ExchangeConnectionError("reset"))
        executor, _, portfolio = build(client=client, sleep=_Sleeps())

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert portfolio.positions[SYMBOL].entry_fees is None


class TestTheEntrySettlement:
    """What `execution/settlement.py` changed in the executor: the retry, the state, the record.

    Predicted in `docs/RUN_LEDGER.md` section 87 and written after it: the call
    sequences, the waits, and that a failure is `PENDING_SETTLEMENT` with its
    attempts counted and never an expiry.
    """

    async def test_a_clean_entry_is_settled_and_records_every_commission(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R-OE: every entry fee is recorded, each amount beside its asset, one line.

        MUTATION: drop the `fees` field from `entry_settled`; write the asset
        without the amount; or omit the line.
        """
        executor, _, portfolio = build()

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), entry_assessment(), candle())

        position = portfolio.positions[SYMBOL]
        assert position.entry_settlement is EntrySettlementState.SETTLED
        assert position.entry_settlement_attempts == 0
        assert position.entry_debit_estimate is None
        (line,) = _records(caplog, "entry_settled")
        assert vars(line).get("fees") == "BTC=0E-8"  # as `fee=0E-8` renders on a booking line
        assert vars(line).get("quote_total") == D("49.000000000")
        assert "unmeasured_fee_assets" not in vars(line)  # absent, never null

    async def test_a_third_asset_commission_is_recorded_and_marked_and_the_entry_still_opens(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R-OC: BNB is recorded exactly, the trade is marked UNMEASURED, nothing is subtracted.

        The debit is the quote total, untouched by a commission in another asset.
        MUTATION: refuse the entry on a foreign fee, or net the BNB from the debit.
        """
        client = FakeClient(trades_answers=[[_bnb_entry_trade()]])
        executor, _, portfolio = build(client=client)

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), entry_assessment(), candle())

        (line,) = _records(caplog, "entry_settled")
        assert vars(line).get("fees") == "BNB=0.00150000"
        assert vars(line).get("unmeasured_fee_assets") == "BNB"
        assert portfolio.positions[SYMBOL].entry_settlement is EntrySettlementState.SETTLED
        assert portfolio.free_quote == D("10000") - D("49.00000000")

    async def test_an_order_read_that_fails_once_is_retried_after_one_wait(self) -> None:
        """F6 at the executor: `["place", "get_order", "get_order", "get_my_trades"]`, one 0.25 s wait.

        MUTATION: no retry (a position opens with no cost basis on a transient
        error, which is U13); or wait before the first attempt.
        """
        sleeps = _Sleeps()
        client = FakeClient()
        errors: list[Exception | None] = [ExchangeConnectionError("reset"), None]
        original = client.get_order

        async def flaky(symbol: str, **kwargs: Any) -> Order:
            error = errors.pop(0) if errors else None
            if error is not None:
                client.venue_calls.append("get_order")
                raise error
            return await original(symbol, **kwargs)

        client.get_order = flaky  # type: ignore[method-assign]
        executor, _, portfolio = build(client=client, sleep=sleeps)

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert client.venue_calls == ["place", "get_order", "get_order", "get_my_trades"]
        assert sleeps.waits == [0.25]
        position = portfolio.positions[SYMBOL]
        assert position.entry_settlement is EntrySettlementState.SETTLED
        assert position.entry_quote_total == D("49.000000000")

    async def test_a_persistent_failure_opens_the_position_pending_and_counts_the_attempts(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """F7 at the executor, and the central change of H1.

        Three attempts, waits of 0.25 s then 0.5 s; the position is opened (the list is
        at the venue and must be tracked) as `PENDING_SETTLEMENT` with three failed
        attempts and no cost basis; the debit is the REQUESTED limit, remembered as an
        estimate; one `collaborator_failed` of phase `entry-fill-query` (the operator
        signal, once and not three times) and one `entry_settlement_pending`.

        NEVER an expiry: the entry is not refused. MUTATION: refuse on an unanswered
        read (orphans a filled, protected entry); forget to remember the estimate (the
        late settlement then cannot true up the balance); log the failure per attempt.
        """
        sleeps = _Sleeps()
        client = FakeClient(order_error=ExchangeConnectionError("reset"))
        executor, _, portfolio = build(client=client, sleep=sleeps)

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await executor.dispatch(buy(), entry_assessment(), candle())

        assert client.venue_calls == ["place", "get_order", "get_order", "get_order"]
        assert sleeps.waits == [0.25, 0.5]
        position = portfolio.positions[SYMBOL]
        assert position.entry_settlement is EntrySettlementState.PENDING_SETTLEMENT
        assert position.entry_settlement_attempts == 3
        assert position.entry_fill_price is None and position.entry_quote_total is None
        assert position.entry_debit_estimate == D("0.5") * D("100")
        assert portfolio.free_quote == D("10000") - D("0.5") * D("100")
        failed = [
            r
            for r in _records(caplog, "collaborator_failed")
            if vars(r).get("phase") == "entry-fill-query"
        ]
        assert len(failed) == 1
        (pending,) = _records(caplog, "entry_settlement_pending")
        assert vars(pending).get("attempts") == 3
        assert len(_records(caplog, "debit_from_requested_limit")) == 1

    async def test_fills_short_of_the_executed_quantity_leave_the_entry_pending(self) -> None:
        """F9 at the executor: the order says 0.5 executed, the fills sum to 0.3. It never settles."""
        short = _bnb_entry_trade().model_copy(update={"quantity": D("0.3")})
        client = FakeClient(trades_answers=[[short]])
        executor, _, portfolio = build(client=client)

        await executor.dispatch(buy(), entry_assessment(), candle())

        position = portfolio.positions[SYMBOL]
        assert position.entry_settlement is EntrySettlementState.PENDING_SETTLEMENT
        assert position.entry_quote_total is None
        assert client.venue_calls == ["place", "get_order", "get_my_trades"] * 1 + [
            "get_order",
            "get_my_trades",
            "get_order",
            "get_my_trades",
        ]

    async def test_a_spent_budget_begins_no_settlement_and_the_position_still_opens(self) -> None:
        """A budget may refuse to BEGIN work: zero reads, zero attempts, `PENDING_SETTLEMENT`.

        The budget allows exactly one consultation, which is dispatch's own sample
        before the placement; the settlement then asks and finds nothing. (A stub
        and not a tiny deadline: `datetime` has microsecond resolution, so an
        instant fake client would not spend even a nanosecond.) The list is at the
        venue, so the position is recorded all the same. MUTATION: ignore the
        budget in the settlement bounds (the reads then run on a stale full bound).
        """

        class _SpentAfterTheFirstSample:
            def __init__(self) -> None:
                self.samples = 0

            def bounds_for_next_call(self, *, started_at: Any, now: Any) -> CallBounds | None:
                self.samples += 1
                return CallBounds(timeout_s=9.0, attempts=1) if self.samples == 1 else None

        client = FakeClient()
        portfolio = Portfolio(free_quote=D("10000"))
        executor = OrderExecutor(
            client=client,  # type: ignore[arg-type]
            portfolio=portfolio,
            budget=_SpentAfterTheFirstSample(),  # type: ignore[arg-type]
            settlement_bounds=SETTLEMENT_BOUNDS,
            sleep=_no_sleep,
        )

        await executor.dispatch(buy(), entry_assessment(), candle())

        assert client.venue_calls == ["place"]
        position = portfolio.positions[SYMBOL]
        assert position.entry_settlement is EntrySettlementState.PENDING_SETTLEMENT
        assert position.entry_settlement_attempts == 0

    async def test_a_live_resolution_that_cannot_read_the_fills_opens_pending(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The recovery path is the second `_open_position` caller and takes the same state."""
        client = FakeClient(
            place_error=TimeoutError("reset"), order_error=ExchangeConnectionError("x")
        )
        executor, _, portfolio = build(client=client)
        await executor.dispatch(buy(), entry_assessment(), candle())

        async def _live(*_a: Any, **_k: Any) -> PlacementVerdict:
            return live_verdict()

        monkeypatch.setattr("trading_bot.execution.executor.resolve_placement", _live)
        await executor(candle(close_time=BAR + timedelta(minutes=1)))

        position = portfolio.positions[SYMBOL]
        assert position.entry_settlement is EntrySettlementState.PENDING_SETTLEMENT
        assert position.entry_settlement_attempts == 3


def test_pending_records_is_a_read_only_tuple_copy_of_what_the_executor_holds() -> None:
    """R-OG-2 (b): the watermark writes the executor's pending set through this accessor.

    A tuple, in insertion order, and a COPY: a record added afterwards is not in what was
    returned. MUTATION: return the live dict's view or the dict (a later mutation changes what
    was handed out); return an empty tuple (the watermark would erase the pending set from
    the file); return only placements.
    """
    executor, _, _ = build()
    assert executor.pending_records() == ()

    executor._pending[SYMBOL] = _close()
    held = executor.pending_records()
    executor._pending["ETHUSDT"] = _close("ETHUSDT")

    assert isinstance(held, tuple)
    assert [record.symbol for record in held] == [SYMBOL]
    assert [record.symbol for record in executor.pending_records()] == [SYMBOL, "ETHUSDT"]


class TestNoSaleEndsUnbooked:
    """M5o H2b (R-OG-1): every sale that filled ends as a booking, a pending booking or an orphan.

    The remaining branches that ended in a drop are driven here to their NEW end, with the
    ones that deliberately keep the old one pinned beside them.
    """

    @staticmethod
    def _timeout() -> ExchangeConnectionError:
        return ExchangeConnectionError("timed out")

    async def _run_to_the_bound(
        self, client: FakeClient, portfolio: Portfolio
    ) -> tuple[OrderExecutor, list[OrphanSale]]:
        """Site A's deferral and five bars of the symbol's own candles: the sixth read records."""
        orphans: list[OrphanSale] = []
        executor, _, _ = build(client=client, portfolio=portfolio, record_orphan=orphans.append)
        await executor.dispatch(close_signal(), exit_assessment(), candle())
        for minute in range(1, 6):
            await executor(_bar(minute))
        return executor, orphans

    async def test_the_bound_records_a_sale_whose_cost_basis_is_known_and_leaves_the_entry_alone(
        self,
    ) -> None:
        """A priced sale, unreadable fills, a basis: the booking is unmeasured and the entry is untouched.

        The entry leg is not owed here, so it must not be flipped to pending. MUTATION: set the
        entry pending whatever the verdict; reset its attempt counter; record the venue's total
        as a fills total; drop the position.
        """
        portfolio = _held()
        position = portfolio.positions.get(SYMBOL)
        assert position is not None
        state, attempts = position.entry_settlement, position.entry_settlement_attempts

        executor, orphans = await self._run_to_the_bound(
            _settling_client([], self._timeout()), portfolio
        )

        assert SYMBOL not in executor._pending
        booking = position.pending_booking
        assert booking is not None and not booking.measured
        assert booking.order_id == "777"
        assert booking.quote_total == SELL_TOTAL
        assert booking.total_source == "venue"
        assert position.entry_settlement is state
        assert position.entry_settlement_attempts == attempts
        assert orphans == []
        assert portfolio.positions.get(SYMBOL) is position

    async def test_g1_end_to_end_the_bound_records_the_sale_and_the_driver_books_it_later(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """G1 whole: the sale's fills are unreadable for five bars, then read, and the trade books.

        The executor test and the driver test each cover one half and neither covers the SEAM:
        the position the executor leaves is the one the driver's fixture assumes. This drives
        the executor to the bound on one portfolio and hands that very portfolio to a real
        driver on the next bar. Six reads fail (Site A's and five bars'), the seventh answers
        with the sell's fills. 51.25 - (98 x 0.5) = 2.25, credited once: the balance rises by
        the sale's 51.25 and the ledger by 2.25. MUTATION: any of the C4/C5 mutations that
        sever the recorded booking from the driver's reader (the sale's order id, its
        quantity, or the unmeasured shape) leaves the position unbooked.
        """
        down = self._timeout()
        client = _settling_client([], down, down, down, down, down, [sell_trade()])
        portfolio = _held()
        executor, _, _ = build(client=client, portfolio=portfolio)
        await executor.dispatch(close_signal(), exit_assessment(), candle())
        for minute in range(1, 6):
            await executor(_bar(minute))

        left = portfolio.positions.get(SYMBOL)
        assert left is not None
        assert left.pending_booking is not None and not left.pending_booking.measured
        assert portfolio.ledger is None
        free_before = portfolio.free_quote

        driver = ReconciliationDriver(
            portfolio=portfolio,
            client=client,  # type: ignore[arg-type]
            budget=ReconciliationBudget(
                dedup_interval=timedelta(minutes=1), max_calls=3, timeout_s=3.0, attempts=1
            ),
            clock=lambda: BAR + timedelta(minutes=6),
        )
        with caplog.at_level(logging.INFO):
            await driver(_bar(6))

        assert SYMBOL not in portfolio.positions
        assert portfolio.free_quote == free_before + SELL_TOTAL
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("2.25")
        assert portfolio.ledger.trades_count == 1
        # By event across every logger: `_records` selects the executor's logger, and this line
        # is the DRIVER's (logger name is the selector, not position -- CLAUDE.md).
        lines = [r for r in caplog.records if vars(r).get("event") == "close_booked"]
        assert len(lines) == 1
        assert vars(lines[0]).get("booked_after_pending") is True

    async def test_the_bound_records_a_sale_with_no_cost_basis_as_owing_both_legs(self) -> None:
        """No basis: the entry leg is owed too, and starts from zero attempts.

        MUTATION: leave the entry settled; keep the attempts it had before the sale.
        """
        portfolio = _held(entry_fill=None)
        position = portfolio.positions.get(SYMBOL)
        assert position is not None
        position.entry_settlement_attempts = 6

        await self._run_to_the_bound(_settling_client([], self._timeout()), portfolio)

        booking = position.pending_booking
        assert booking is not None and not booking.measured
        assert position.entry_settlement is EntrySettlementState.PENDING_SETTLEMENT
        assert position.entry_settlement_attempts == 0
        assert position.sale_settlement_attempts == 0

    async def test_the_bound_records_an_unpriced_sale_with_neither_total_nor_source(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The venue gave no quote total: both are absent, never a zero, and the line says nothing of one.

        FABRICATED: no capture holds an absent total (`M5k-093`). MUTATION: record a zero; keep
        a source with no total; put `owed_quote_total` on the line.
        """
        client = _selling_client(
            trades_answers=[[], self._timeout()],
            leg_answers={"SL": _leg("0"), "TP": _leg("0"), "CL": sell_fill(total=None)},
        )
        portfolio = _held()

        with caplog.at_level(logging.DEBUG, logger=_EXEC_LOGGER):
            await self._run_to_the_bound(client, portfolio)

        position = portfolio.positions.get(SYMBOL)
        assert position is not None
        booking = position.pending_booking
        assert booking is not None and not booking.measured
        assert booking.quote_total is None
        assert booking.total_source is None
        lines = _records(caplog, "close_booking_pending")
        assert len(lines) == 1
        assert "owed_quote_total" not in vars(lines[0])
        assert "owed_quote_total_source" not in vars(lines[0])

    async def test_a_filled_sell_with_no_position_is_an_orphan_sale_and_costs_no_fetch(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """G3's executor half: a close record with no position beside it finds a filled sell.

        It is handed to the root as an orphan with the venue's own figures, the record is
        released, nothing is booked and no `get_my_trades` is made (fact A decides with zero
        fetches). MUTATION: drop it as before; book it against a position that does not exist;
        fetch the settlement.
        """
        orphans: list[OrphanSale] = []
        client = _resolving_client()
        executor, _, portfolio = build(client=client, record_orphan=orphans.append)
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.CRITICAL):
            await executor(candle())

        assert len(orphans) == 1
        orphan = orphans[0]
        assert orphan.symbol == SYMBOL
        assert orphan.order_id == "77"
        assert orphan.quantity == D("0.5")
        assert orphan.quote_total == D("1810.57726950")
        assert "get_my_trades" not in client.venue_calls
        assert executor._pending == {}
        assert portfolio.ledger is None
        assert portfolio.positions == {}
        resolved = _records(caplog, "close_record_resolved")
        assert len(resolved) == 1
        assert vars(resolved[0]).get("outcome") == "filled_and_orphaned"

    async def test_a_failing_orphan_writer_is_reported_and_the_record_is_still_released(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The writer raising must not strand the close record or hide the sale.

        MUTATION: let the exception escape; skip the release; swallow it silently.
        """

        def _boom(_orphan: OrphanSale) -> None:
            raise OSError("disk full")

        executor, _, _ = build(client=_resolving_client(), record_orphan=_boom)
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.CRITICAL):
            await executor(candle())

        assert executor._pending == {}
        failed = _records(caplog, "orphan_sale_record_failed")
        assert len(failed) == 1
        assert vars(failed[0]).get("error_type") == "OSError"
        assert len(_records(caplog, "close_record_resolved")) == 1

    async def test_a_partial_sale_is_booked_and_kept_and_is_not_an_orphan_or_dropped(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """G6, PIN 1 OF `M5o-116`: no record is dropped and the remainder is kept for completion.

        **OVERTURNED BY R-OA AND R-OH (M5o P166), quoted.** This was
        `test_a_partial_sale_is_dropped_as_it_was_and_is_not_an_orphan` (*"PINNED FOR H5
        (R-OG-1 (c)): a PARTIAL fill keeps its current handling. U10's shape. The position is
        dropped though base remains, nothing is recorded as an orphan or a pending booking, and
        no fetch is made ... a later commit that changes this assertion is doing H5's work"*),
        asserting `"get_my_trades" not in client.venue_calls`, `SYMBOL not in portfolio.positions`
        and a `close_record_resolved` outcome of `filled_and_released`. This commit is H5's work.
        What survives of the subject: it is still NOT an orphan and NOT a pending booking. Now the
        part is booked, the position stays, and the resolution says `filled_part_booked`.

        MUTATION: route the partial to the orphan list; record it as a pending booking; drop the
        position (the old behaviour); label it released.
        """
        orphans: list[OrphanSale] = []
        partial = _sold(executed="0.2", quote="20.50000000")
        client = FakeClient(
            leg_answers={"CL": partial},
            trades_answers=[[sell_trade(order_id="77", quantity=D("0.2"), quote=D("20.50000000"))]],
        )
        executor, _, portfolio = build(
            client=client, portfolio=_held(), record_orphan=orphans.append
        )
        executor._pending[SYMBOL] = _close()

        with caplog.at_level(logging.WARNING):
            await executor(candle())

        assert orphans == []
        # The resolution's own two calls come first; the remainder's attempt follows on the same
        # bar and begins by re-reading the legs (R-OH (2)), which this fake does not serve.
        assert client.venue_calls[:2] == ["get_order", "get_my_trades"]
        position = portfolio.positions[SYMBOL]
        assert position.quantity == D("0.3")
        assert position.pending_booking is None
        assert executor._pending == {}
        resolved = _records(caplog, "close_record_resolved")
        assert len(resolved) == 1
        assert vars(resolved[0]).get("outcome") == "filled_part_booked"
