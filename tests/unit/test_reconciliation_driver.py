"""Tests for the reconciliation driver -- the budget, and the never-raising phases.

Separate from ``test_reconciliation_pass.py``, which tests the two functions
this drives. Nothing here asserts what a verdict *is*; it asserts what the
driver spends, what it swallows, and what it says.

No network and no clock: the client is a stub and the clock is injected.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from trading_bot.config.models import (
    AppConfig,
    BacktestConfig,
    ExchangeConfig,
    PairConfig,
    RiskConfig,
    RiskLimitsConfig,
    StrategyConfig,
    TradingConfig,
)
from trading_bot.core.enums import (
    EntrySettlementState,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    ProtectionState,
)
from trading_bot.core.exceptions import ExchangeConnectionError, OrderNotFoundError
from trading_bot.core.models import (
    Candle,
    Fee,
    Order,
    PendingBooking,
    Position,
    SaleSettlement,
    Trade,
)
from trading_bot.core.portfolio import Ledger, Portfolio
from trading_bot.exchange.ids import OrderListLeg, client_order_id
from trading_bot.execution import reconciliation_driver as driver_module
from trading_bot.execution.reconciliation import ExitFill, ProtectionAssessment
from trading_bot.execution.reconciliation_driver import (
    ReconciliationBudget,
    ReconciliationDriver,
)

NOW = datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc)
BAR = datetime(2026, 8, 15, 11, 0, tzinfo=timezone.utc)
QTY = Decimal("0.00100000")
STOP = Decimal("44117.09")
#: THE VENUE's numeric list id -- what `to_order` puts on `Order.order_list_id`.
VENUE_LIST_ID = "91590"
#: OURS, derived -- the shape `Position.order_list_id` carries in production.
#: Distinct from VENUE_LIST_ID on purpose: they were one constant until
#: M5g-14, and that is why no fixture could express the mismatch.
CLIENT_LIST_ID = "tb1-BTCUSDT-1786694400000-0-L"

BUDGET = ReconciliationBudget(
    dedup_interval=timedelta(minutes=1),
    max_calls=3,
    timeout_s=3.0,
    attempts=1,
)


def _candle(symbol: str = "BTCUSDT", timeframe: str = "1m") -> Candle:
    return Candle(
        symbol=symbol,
        timeframe=timeframe,
        open_time=BAR,
        open=Decimal("47000"),
        high=Decimal("47100"),
        low=Decimal("46900"),
        close=Decimal("47050"),
        volume=Decimal("10"),
        close_time=BAR + timedelta(minutes=1),
    )


class _StubClient:
    """Answers the enumeration, records the bounds, and refuses what it was not told.

    Point-query answers must be configured explicitly for the same reason the
    pass's stub demands a book: an empty or default answer from a venue call is
    a real classification, and a test getting one by default passes for a reason
    nobody chose.
    """

    def __init__(
        self,
        books: dict[str, list[Order]] | None = None,
        orders: dict[str, Order | Exception] | None = None,
        *,
        enumerate_error: Exception | None = None,
        trades: dict[str, list[Trade] | Exception] | None = None,
    ) -> None:
        #: Settlement answers by order id. An order id NOT here is answered by
        #: one fill mirroring the filled leg this stub already serves -- fee
        #: `0.00000000` USDT, the measured value -- and an order id with no
        #: such leg RAISES, so a call nobody configured cannot pass quietly.
        self._trades = trades or {}
        #: Every order id `get_my_trades` was asked for, IN ORDER. The instrument
        #: for R6: zero on diverged, partial and healthy passes, one per booking.
        self.settled: list[str] = []
        self.books = books if books is not None else {}
        self.orders = orders or {}
        self._enumerate_error = enumerate_error
        self.asked: list[str] = []
        self.queried: list[str] = []
        self.bounds: list[tuple[float | None, int | None]] = []

    async def get_own_open_orders(
        self, symbol: str, *, timeout_s: float | None = None, attempts: int | None = None
    ) -> list[Order]:
        self.asked.append(symbol)
        self.bounds.append((timeout_s, attempts))
        if self._enumerate_error is not None:
            raise self._enumerate_error
        return self.books[symbol]

    async def get_order(
        self,
        symbol: str,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> Order:
        key = client_order_id or ""
        self.queried.append(key)
        self.bounds.append((timeout_s, attempts))
        answer = self.orders[key]
        if isinstance(answer, Exception):
            raise answer
        return answer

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
        self.settled.append(order_id or "")
        self.bounds.append((timeout_s, attempts))
        if order_id in self._trades:
            answer = self._trades[order_id]
            if isinstance(answer, Exception):
                raise answer
            return list(answer)
        served = [*self.books.get(symbol, []), *self.orders.values()]
        for order in served:
            if (
                isinstance(order, Order)
                and order.order_id == order_id
                and order.filled_quantity > 0
            ):
                assert order.filled_quote_quantity is not None
                return [
                    Trade(
                        trade_id="1",
                        order_id=order.order_id,
                        symbol=symbol,
                        side=OrderSide.SELL,
                        quantity=order.filled_quantity,
                        price=STOP,
                        quote_quantity=order.filled_quote_quantity,
                        fee=Fee(amount=Decimal("0.00000000"), asset="USDT"),
                        filled_at=NOW,
                    )
                ]
        raise AssertionError(f"get_my_trades({order_id!r}) was not configured")


def _order(symbol: str, leg: OrderListLeg) -> Order:
    return Order(
        order_id="1",
        symbol=symbol,
        side=OrderSide.SELL,
        type=OrderType.STOP_LOSS,
        status=OrderStatus.NEW,
        quantity=QTY,
        stop_price=STOP,
        order_list_id=VENUE_LIST_ID,
        client_order_id=client_order_id(symbol, BAR, leg, generation=0),
    )


def _position(
    symbol: str,
    *,
    stamp: datetime | None = None,
    stop_loss: Decimal | None = STOP,
    take_profit: Decimal | None = None,
) -> Position:
    return Position(
        symbol=symbol,
        side=PositionSide.LONG,
        quantity=QTY,
        entry_price=Decimal("47000.00"),
        entry_bar_time=BAR,
        protection=ProtectionState.UNKNOWN,
        order_list_id=CLIENT_LIST_ID,
        last_reconciled_at=stamp,
        stop_loss=stop_loss,
        take_profit=take_profit,
    )


def _portfolio(*positions: Position) -> Portfolio:
    return Portfolio(
        free_quote=Decimal("10000"),
        positions={position.symbol: position for position in positions},
    )


TAKE = Decimal("49000.00")


def _single_position_config() -> AppConfig:
    """One 1m pair, `max_open_positions = 1`, a stop and a take-profit: `L = 2`.

    The shape C20b refused at load and P-3o admits. Built through the real
    `AppConfig`, so the budget under test is derived from validated config.
    """
    return AppConfig(
        strategy=StrategyConfig(name="sma_crossover"),
        backtesting=BacktestConfig(start_date="2024-01-01", end_date="2024-02-01"),
        trading=TradingConfig(pairs=[PairConfig(symbol="BTCUSDT", timeframe="1m")]),
        risk=RiskConfig(limits=RiskLimitsConfig(max_open_positions=1)),
        exchange=ExchangeConfig(),
    )


def _driver(portfolio: Portfolio, client: _StubClient, **kwargs: object) -> ReconciliationDriver:
    return ReconciliationDriver(
        portfolio=portfolio,
        client=client,  # type: ignore[arg-type]  # a scripted fake, deliberately partial
        budget=kwargs.pop("budget", BUDGET),  # type: ignore[arg-type]
        clock=kwargs.pop("clock", lambda: NOW),  # type: ignore[arg-type]
        persist_ledger=kwargs.pop("persist_ledger", None),  # type: ignore[arg-type]
        persist_positions=kwargs.pop("persist_positions", None),  # type: ignore[arg-type]
    )


# --------------------------------------------------------------------------
# The budget
# --------------------------------------------------------------------------
class TestBudget:
    def test_the_dedup_interval_is_the_shortest_enabled_timeframe(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """The driver fires on ANY pair's candle, so the shortest bar is what
        bounds staleness. Taking the longest would re-read on bars that taught
        it nothing about the fast pair."""
        from tests.unit.test_modes import write_settings

        settings = write_settings(tmp_path)

        budget = ReconciliationBudget.from_config(
            settings.config, timeframes={"BTCUSDT": "1m", "ETHUSDT": "5m"}
        )

        assert budget.dedup_interval == timedelta(minutes=1)

    def test_max_calls_is_the_position_limit_when_the_limit_covers_l_plus_one(
        self,
        tmp_path,  # type: ignore[no-untyped-def]
    ) -> None:
        """The coherence validator reserves `reconcile_deadline_s` for the call cap
        and every call is bounded by that deadline, so the reservation admits
        exactly that many calls. On the committed shape the limit is 3 and
        `L + 1` is 3, so the cap is the limit.

        THIS WAS `test_max_calls_is_the_position_limit`, and its assertion is
        unchanged; the name read as a rule and is now true only where the limit
        already covers `L + 1` (P-3o, `M5l-086`). The cases below the boundary
        are the next two tests.
        """
        from tests.unit.test_modes import write_settings

        settings = write_settings(tmp_path)

        budget = ReconciliationBudget.from_config(settings.config, timeframes={"BTCUSDT": "1m"})

        assert budget.max_calls == settings.config.risk.limits.max_open_positions

    def test_a_single_position_config_gets_a_call_cap_of_l_plus_one(self) -> None:
        """Limit 1 with a stop and a take-profit: the cap is 3, not 1.

        MUTATION: `max_calls = max_open_positions`, the old rule -- the cap
        reads 1 and this fails.
        """
        budget = ReconciliationBudget.from_config(
            _single_position_config(), timeframes={"BTCUSDT": "1m"}
        )

        assert budget.max_calls == 3

    def test_the_per_call_bound_is_the_reconcile_deadline_at_one_attempt(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """`attempts x timeout_s <= T_recon` admits exactly one attempt at the
        full deadline. The retry is not removed -- it moves to the CADENCE, since
        an unstamped position sorts first and is re-read next bar. That covers
        the PASS and not the resolver; see the docstring on `from_config`."""
        from tests.unit.test_modes import write_settings

        settings = write_settings(tmp_path)

        budget = ReconciliationBudget.from_config(settings.config, timeframes={"BTCUSDT": "1m"})

        assert budget.timeout_s == settings.config.risk.reconcile_deadline_s
        assert budget.attempts == 1

    def test_an_empty_timeframe_map_is_a_programming_error(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        """`_pair_timeframes` refuses an empty enabled-pair set at boot, naming
        config.yaml. Reaching here with none means the root was bypassed, so this
        raises rather than inventing a second refusal for one condition."""
        from tests.unit.test_modes import write_settings

        settings = write_settings(tmp_path)

        with pytest.raises(ValueError, match="at least one timeframe"):
            ReconciliationBudget.from_config(settings.config, timeframes={})


# --------------------------------------------------------------------------
# What the driver spends
# --------------------------------------------------------------------------
async def test_the_budget_reaches_the_client_on_every_call() -> None:
    """Both phases run inside one reserved slot, so both take the same bound.
    Omitting it inherits the client-wide policy -- tens of seconds -- and nothing
    reports that."""
    position = _position("BTCUSDT")
    client = _StubClient(
        {"BTCUSDT": []},
        orders={
            client_order_id("BTCUSDT", BAR, OrderListLeg.STOP_LOSS, generation=0): _order(
                "BTCUSDT", OrderListLeg.STOP_LOSS
            )
        },
    )

    await _driver(_portfolio(position), client)(_candle())

    assert client.bounds == [(3.0, 1), (3.0, 1)]


async def test_a_single_position_config_completes_a_position_with_two_unresolved_legs() -> None:
    """The `M5l-087` shape, now completing: limit 1, a stop and a take-profit, both
    legs absent from the book.

    Under C20b this configuration was refused at load, because the cap WAS the
    limit and one call is spent enumerating, leaving nothing for the two point
    queries (`M5l-086`, `M5l-087`: measured, neither a stop-only nor a
    stop-and-target position ever completed at one call). With the cap at
    `max(N, L + 1) = 3` the real pass and the real resolver spend one
    enumeration and two queries in ONE pass, and the position is stamped.

    MUTATION: `max_calls = max_open_positions`, the old rule -- the cap reads 1,
    the resolver gets nothing, `queried` is empty and the stamp stays `None`.
    """
    budget = ReconciliationBudget.from_config(
        _single_position_config(), timeframes={"BTCUSDT": "1m"}
    )
    position = _position("BTCUSDT", take_profit=TAKE)
    sl = client_order_id("BTCUSDT", BAR, OrderListLeg.STOP_LOSS, generation=0)
    tp = client_order_id("BTCUSDT", BAR, OrderListLeg.TAKE_PROFIT, generation=0)
    client = _StubClient(
        {"BTCUSDT": []},
        orders={
            sl: _order("BTCUSDT", OrderListLeg.STOP_LOSS),
            tp: _order("BTCUSDT", OrderListLeg.TAKE_PROFIT),
        },
    )

    await _driver(_portfolio(position), client, budget=budget)(_candle())

    assert client.asked == ["BTCUSDT"]
    assert sorted(client.queried) == sorted([sl, tp])
    assert position.last_reconciled_at == NOW


async def test_resolution_gets_the_calls_the_pass_did_not_spend(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`max_queries = max_calls - len(results)`, which is sound only because the
    pass makes exactly one call per returned assessment.

    **The REMAINDER is asserted through the log, not through the query count.**
    One position with one absent leg makes one query whether the remainder is
    two or three, so counting queries cannot see the subtraction at all. The
    summary carries the figure the driver actually computed.
    """
    position = _position("BTCUSDT")
    sl = client_order_id("BTCUSDT", BAR, OrderListLeg.STOP_LOSS, generation=0)
    client = _StubClient({"BTCUSDT": []}, orders={sl: _order("BTCUSDT", OrderListLeg.STOP_LOSS)})

    with caplog.at_level(logging.INFO):
        await _driver(_portfolio(position), client)(_candle())

    assert client.asked == ["BTCUSDT"]
    assert client.queried == [sl]
    summary = next(r for r in caplog.records if r.event == "reconciliation_pass")  # type: ignore[attr-defined]
    assert summary.queries == BUDGET.max_calls - 1  # type: ignore[attr-defined]


async def test_the_candle_is_a_trigger_not_a_subject() -> None:
    """Reconciliation visits every UNHELD open position on ANY pair's bar, so a
    BTCUSDT candle reconciles the ETHUSDT position too. That is what bounds
    staleness by the SHORTEST timeframe rather than the slowest position's. A
    held position is the exception (ruling A), pinned by
    `test_a_held_position_is_not_read_at_all` in test_reconciliation_pass.py."""
    client = _StubClient(
        {"BTCUSDT": [_order("BTCUSDT", OrderListLeg.STOP_LOSS)], "ETHUSDT": []},
        orders={
            client_order_id("ETHUSDT", BAR, OrderListLeg.STOP_LOSS, generation=0): _order(
                "ETHUSDT", OrderListLeg.STOP_LOSS
            )
        },
    )

    await _driver(_portfolio(_position("BTCUSDT"), _position("ETHUSDT")), client)(
        _candle(symbol="BTCUSDT")
    )

    assert sorted(client.asked) == ["BTCUSDT", "ETHUSDT"]


async def test_both_phases_share_one_clock_reading() -> None:
    """A two-phase reconciliation records the CYCLE it belongs to, not the moment
    its second half finished. The pass's dedup arithmetic and the resolver's
    stamp then agree by construction.

    **The fixture must be a position the RESOLVER stamps.** A position with
    nothing requested is stamped by the pass and never reaches the resolver's
    clock at all, so that fixture cannot express a second reading -- measured:
    the obvious version of this test passed unchanged under a mutation that gave
    the resolver its own `self._clock()` call. So this one requests a stop, has
    it come back absent, and lets the point query complete the reconciliation.
    """
    readings = iter([NOW, NOW + timedelta(hours=1)])
    position = _position("BTCUSDT")
    sl = client_order_id("BTCUSDT", BAR, OrderListLeg.STOP_LOSS, generation=0)
    client = _StubClient({"BTCUSDT": []}, orders={sl: OrderNotFoundError("Unknown order sent.")})

    await _driver(_portfolio(position), client, clock=lambda: next(readings))(_candle())

    assert position.protection is ProtectionState.DIVERGED
    assert position.last_reconciled_at == NOW


# --------------------------------------------------------------------------
# What the driver swallows
# --------------------------------------------------------------------------
async def test_a_failed_pass_skips_the_resolver_entirely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADDITION 3, and the two states are distinguished by CONTROL FLOW rather
    than by a value: the exception path returns. Handing the resolver an empty
    tuple would be indistinguishable from a successful pass with nothing to
    resolve -- the fake-default rule one level up, where an empty enumeration is
    a real classification rather than the absence of one.

    **The assertion is on INVOCATION, not on queries made.** Asserting
    ``client.queried == []`` would pass whether the resolver was skipped or
    called with an empty tuple, because an empty tuple makes no queries -- the
    test would then be blind to precisely the distinction it exists to draw.
    That is the same defect one level up, reproduced in the instrument.
    """
    called = False

    async def spy(**_kwargs: object) -> tuple[()]:
        nonlocal called
        called = True
        return ()

    monkeypatch.setattr(driver_module, "resolve_unresolved_legs", spy)
    client = _StubClient(enumerate_error=ExchangeConnectionError("reset"))

    await _driver(_portfolio(_position("BTCUSDT")), client)(_candle())

    assert called is False


async def test_a_failed_pass_does_not_escape_the_driver() -> None:
    """`_notify` catches a raising subscriber and logs an unstructured traceback,
    once per bar, forever, with no counter anywhere quarantining it. So the
    driver reports rather than raises."""
    client = _StubClient(enumerate_error=ExchangeConnectionError("reset"))

    await _driver(_portfolio(_position("BTCUSDT")), client)(_candle())


async def test_a_failed_resolver_does_not_escape_and_the_pass_verdicts_survive(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Different from a failed pass: the pass has already written what it
    learned, so its verdicts are reported unsharpened rather than discarded."""
    sl = client_order_id("BTCUSDT", BAR, OrderListLeg.STOP_LOSS, generation=0)
    client = _StubClient({"BTCUSDT": []}, orders={sl: ExchangeConnectionError("reset")})

    with caplog.at_level(logging.INFO):
        await _driver(_portfolio(_position("BTCUSDT")), client)(_candle())

    records = [r for r in caplog.records if r.name.endswith("reconciliation_driver")]
    assert [r.event for r in records] == [  # type: ignore[attr-defined]
        "reconciliation_phase_failed",
        "reconciliation_pass",
        "reconciliation_untrusted",
    ]


# --------------------------------------------------------------------------
# What the driver says
# --------------------------------------------------------------------------
async def test_a_pass_with_nothing_due_says_nothing(caplog: pytest.LogCaptureFixture) -> None:
    """This fires every bar on every pair. A line per quiet bar is how an
    operator learns to skim the ones that mean something."""
    position = _position("BTCUSDT", stamp=NOW)  # stamped now, so not due
    client = _StubClient({"BTCUSDT": []})

    with caplog.at_level(logging.DEBUG):
        await _driver(_portfolio(position), client)(_candle())

    assert [r for r in caplog.records if r.name.endswith("reconciliation_driver")] == []


async def test_a_pass_that_did_work_logs_one_summary_with_counts_by_state(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Counts cross as a SINGLE STRING FIELD: the `extra=` whitelist admits no
    mapping, and one would reach the JSON sink as an object and the plain sink as
    a Python repr -- the two-sink disagreement the whitelist exists to prevent."""
    client = _StubClient(
        {
            "BTCUSDT": [_order("BTCUSDT", OrderListLeg.STOP_LOSS)],
            "ETHUSDT": [_order("ETHUSDT", OrderListLeg.STOP_LOSS)],
        }
    )

    with caplog.at_level(logging.INFO):
        await _driver(_portfolio(_position("BTCUSDT"), _position("ETHUSDT")), client)(_candle())

    summaries = [
        r
        for r in caplog.records
        if r.name.endswith("reconciliation_driver") and r.event == "reconciliation_pass"  # type: ignore[attr-defined]
    ]
    assert len(summaries) == 1
    assert summaries[0].states == "active=2"  # type: ignore[attr-defined]
    assert summaries[0].positions == 2  # type: ignore[attr-defined]


async def test_untrusted_protection_warns_once_per_pass_naming_every_symbol(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """PER PASS, NOT PER POSITION. Repeating a persistent condition once per
    position per bar is what Q-B site 4's deferred design exists to avoid: it
    escalates a self-clearing condition at a DISTINCT MARKER and promotes it to
    terminal only after N cycles, because escalating a self-clearing condition at
    the same level as a terminal one is how a CRITICAL line stops being read.

    This is also the first consumer of the reasons the pass returns -- they
    cannot be recovered from a written Position, and a portfolio-wide refusal is
    exactly the situation an operator is owed a cause for.

    **TWO untrusted positions, deliberately.** With one, a per-position loop and
    a per-pass line emit exactly one record each and the fixture cannot express
    the difference -- the test would read as covering the rule while being blind
    to its inversion.
    """
    eth_sl = client_order_id("ETHUSDT", BAR, OrderListLeg.STOP_LOSS, generation=0)
    client = _StubClient(
        {"BTCUSDT": [], "ETHUSDT": [], "SOLUSDT": []},
        orders={eth_sl: OrderNotFoundError("Unknown order sent.")},
    )

    with caplog.at_level(logging.WARNING):
        await _driver(
            _portfolio(
                _position("BTCUSDT", stop_loss=None),
                _position("ETHUSDT"),
                _position("SOLUSDT"),
            ),
            client,
            budget=ReconciliationBudget(
                dedup_interval=timedelta(minutes=1), max_calls=4, timeout_s=3.0, attempts=1
            ),
        )(_candle())

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].symbols == "ETHUSDT,SOLUSDT"  # type: ignore[attr-defined]
    assert warnings[0].count == 2  # type: ignore[attr-defined]
    assert "no such order" in warnings[0].detail  # type: ignore[attr-defined]


async def test_a_fully_trusted_pass_does_not_warn(caplog: pytest.LogCaptureFixture) -> None:
    """The other direction. `ABSENT_BY_DESIGN` is the only trusted state today,
    so this is what a quiet pass looks like -- and when `ACTIVE` is admitted to
    the whitelist this line stops firing for healthy positions automatically,
    because the warning and the entry refusal are keyed off the same fact.

    DECLARED, and the obvious version of this note was BACKWARDS. Every verdict
    here being trusted is exactly what makes a WIDENED predicate visible -- a
    warning appears where none should, and measured, this test does fail when
    the predicate is forced true. What it cannot express is a NARROWED one:
    nothing here is untrusted, so removing states from the untrusted side is
    invisible. The test above is what bites for that direction.
    """
    client = _StubClient({"BTCUSDT": []})

    with caplog.at_level(logging.WARNING):
        await _driver(_portfolio(_position("BTCUSDT", stop_loss=None)), client)(_candle())

    assert [r for r in caplog.records if r.levelno == logging.WARNING] == []


# --------------------------------------------------------------------------
# Booking the exit
# --------------------------------------------------------------------------
#: RUN 3's OWN SHAPE, and the choice is a fixture-expressiveness decision
#: rather than flavour. The module's `QTY` of `0.00100000` divides EXACTLY into
#: any 8-dp total -- MEASURED -- so a test built on it computes the same answer
#: whether booking passes the venue's total through or derives a unit price
#: from it, and could not fail a mutation that swapped one for the other. This
#: quantity does not divide exactly, so the two routes give different figures
#: and the assertion below distinguishes them.
#:
#: The EXPONENT is load-bearing: `Decimal("0.02257")` is numerically equal to
#: this and does NOT reproduce the inexactness.
BOOK_QTY = Decimal("0.02257000")
#: What the entry actually cost, per unit. DELIBERATELY APART from the implied
#: exit price of ~79141.64, so a mutation that drops the entry term or books a
#: gross figure moves the answer instead of cancelling.
BOOK_ENTRY_FILL = Decimal("80756.69")
#: The REQUESTED limit, different again -- so a mutation reading `entry_price`
#: in place of `entry_fill_price` is visible rather than silently equal.
BOOK_ENTRY_LIMIT = Decimal("80700.00")
#: The venue's own `cummulativeQuoteQty` for the exit.
BOOK_TOTAL = Decimal("1786.22691640")
#: `total - entry_fill_price * quantity`, the exact route.
BOOK_EXACT = Decimal("-36.4515769000")
#: `((total / quantity) - entry_fill_price) * quantity`, the lossy route. It is
#: asserted NOT to be the answer, which is what makes the pass-through a
#: property of the code rather than of the numbers.
BOOK_VIA_DIVISION = Decimal("-36.45157689999999999999999998")


def _filled_leg(
    symbol: str,
    *,
    filled_quantity: Decimal = BOOK_QTY,
    filled_quote_quantity: Decimal | None = BOOK_TOTAL,
    leg: OrderListLeg = OrderListLeg.STOP_LOSS,
    status: OrderStatus = OrderStatus.FILLED,
) -> Order:
    """A protective leg the venue reports as FILLED (or, with ``status``, in another state).

    ``status`` arrived with M5o P166 (H5): a partly executed leg that is TERMINAL is now booked
    as a part, so the tests whose subject is the REFUSAL of a partial fill drive a LIVE one
    (``PARTIALLY_FILLED``), which still is not booked and still refuses.

    Routed through the REAL `classify_protection`, not a fabricated assessment:
    the driver calls the pass for real, so a fixture that hand-built an
    `ExitFill` would test the booking against a shape the classifier might
    never produce.
    """
    return Order(
        order_id="777",
        symbol=symbol,
        side=OrderSide.SELL,
        type=OrderType.STOP_LOSS,
        status=status,
        quantity=BOOK_QTY,
        filled_quantity=filled_quantity,
        filled_quote_quantity=filled_quote_quantity,
        stop_price=STOP,
        order_list_id=VENUE_LIST_ID,
        client_order_id=client_order_id(symbol, BAR, leg, generation=0),
        created_at=NOW,
    )


def _booking_position(
    symbol: str = "BTCUSDT", *, entry_fill_price: Decimal | None = BOOK_ENTRY_FILL
) -> Position:
    """A position that can be booked: sized like run 3's, with a cost basis."""
    return Position(
        symbol=symbol,
        side=PositionSide.LONG,
        quantity=BOOK_QTY,
        entry_price=BOOK_ENTRY_LIMIT,
        entry_fill_price=entry_fill_price,
        entry_bar_time=BAR,
        protection=ProtectionState.UNKNOWN,
        order_list_id=CLIENT_LIST_ID,
        last_reconciled_at=None,
        stop_loss=STOP,
    )


class _RecordingWriter:
    """Counts ledger writes and keeps what each one carried."""

    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[Ledger] = []
        self._error = error

    def __call__(self, ledger: Ledger) -> None:
        self.calls.append(ledger)
        if self._error is not None:
            raise self._error


async def test_a_complete_fill_books_the_venues_own_total_not_a_derived_price() -> None:
    """Row 1, and the assertion that makes the pass-through a code property.

    MUTATION: in `_book_exits`, replace
    `exit_quote_total=fill.filled_quote_quantity` with
    `exit_price=fill.filled_quote_quantity / fill.filled_quantity`.

    Both routes are asserted -- the exact one holds, the division one is
    asserted ABSENT -- so the test cannot be satisfied by a shape where they
    happen to agree. That is why `BOOK_QTY` is not the module's `QTY`.
    """
    portfolio = _portfolio(_booking_position())
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT")]})
    writer = _RecordingWriter()

    await _driver(portfolio, client, persist_ledger=writer)(_candle())

    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == BOOK_EXACT
    assert portfolio.ledger.realised_pnl != BOOK_VIA_DIVISION


async def test_a_booking_credits_the_total_verbatim_and_the_position_leaves() -> None:
    """The other two writes `close_position` makes, both asserted exactly.

    MUTATION: credit `fill.filled_quantity * (total / filled_quantity)` instead
    of the total, or drop the `del self.positions[symbol]`.
    """
    portfolio = _portfolio(_booking_position())
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT")]})

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    assert portfolio.free_quote == Decimal("10000") + BOOK_TOTAL
    assert "BTCUSDT" not in portfolio.positions
    assert portfolio.open_positions == []


async def test_a_second_pass_over_the_same_fill_books_nothing() -> None:
    """Idempotency BY DELETION -- no flag and no memo.

    MUTATION: make `close_position` leave the symbol in `positions`.

    The venue still reports the same filled leg on the second pass, which is
    exactly what a real one would do until the order ages out. Nothing else
    stops a double booking: `reconcile_open_positions` builds its work list
    from `portfolio.open_positions`, so the deleted symbol is never enumerated
    again.
    """
    portfolio = _portfolio(_booking_position())
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT")]})
    writer = _RecordingWriter()
    driver = _driver(portfolio, client, persist_ledger=writer)

    await driver(_candle())
    booked_once = portfolio.ledger
    credited_once = portfolio.free_quote

    await driver(_candle())

    assert portfolio.ledger == booked_once
    assert portfolio.free_quote == credited_once
    assert len(writer.calls) == 1  # the second pass had nothing to save
    assert client.asked == ["BTCUSDT"]  # and nothing to enumerate


def _supplying_fills() -> list[Trade]:
    """Two fills of `_filled_leg`'s order summing to `BOOK_QTY` and to `BOOK_TOTAL`.

    So a booking from the fills lands on `BOOK_EXACT`, the figure a priced exit
    books. FABRICATED: no capture holds an exit the venue did not price
    (`M5k-093`); the split is chosen, and the two sums are the fixture's own.
    """
    return [
        Trade(
            trade_id=trade_id,
            order_id="777",
            symbol="BTCUSDT",
            side=OrderSide.SELL,
            quantity=Decimal(quantity),
            price=STOP,
            quote_quantity=Decimal(quote),
            fee=Fee(amount=Decimal("0.00000000"), asset="USDT"),
            filled_at=NOW,
        )
        for trade_id, quantity, quote in (
            ("1", "0.01257000", "994.80000000"),
            ("2", "0.01000000", "791.42691640"),
        )
    ]


async def test_a_fill_with_no_quote_total_books_from_its_summed_fills_with_one_fetch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Row 2, CURED at 3b-2b -- a leg filled, the venue gave no total, and its fills supply it.

    MUTATION: ignore `fills_total`; fetch twice; label the source `"venue"`.

    Rewritten from `test_a_fill_with_no_quote_total_refuses_and_does_not_book`,
    which pinned the refusal the 3b ruling replaces. The stub RECORDS every
    `get_my_trades` before it answers, so "one fetch" is a count it could have
    failed. The fills are FABRICATED; see `_supplying_fills`.
    """
    portfolio = _portfolio(_booking_position())
    client = _StubClient(
        {"BTCUSDT": [_filled_leg("BTCUSDT", filled_quote_quantity=None)]},
        trades={"777": _supplying_fills()},
    )

    with caplog.at_level(logging.DEBUG):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    assert client.settled == ["777"]
    assert "BTCUSDT" not in portfolio.positions
    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == BOOK_EXACT
    booked = [r for r in caplog.records if getattr(r, "event", None) == "exit_booked"]
    assert len(booked) == 1
    assert vars(booked[0]).get("quote_total") == BOOK_TOTAL
    assert vars(booked[0]).get("quote_total_source") == "fills"
    assert [r for r in caplog.records if getattr(r, "event", None) == "exit_book_refused"] == []


async def test_a_partial_fill_on_a_live_leg_is_not_booked(caplog: pytest.LogCaptureFixture) -> None:
    """Row 3 -- today's behaviour for a leg that may still execute: refused, nothing fetched.

    **THE INPUT CHANGED AT M5o P166 (H5, R-OH) AND THE SUBJECT DID NOT.** This was
    `test_a_partial_fill_is_not_booked`, driving `_filled_leg("BTCUSDT", filled_quantity=partial)`
    -- a leg reported `FILLED`, which is TERMINAL and is now booked as a part
    (`test_a_terminal_partial_fill_books_its_part_and_never_sells`). A leg that is still LIVE
    (`PARTIALLY_FILLED`) may execute more, so H5's HALT stands for it: it is not booked, and it
    makes no settlement call.

    MUTATION: change the completeness test from `!=` to `<`, or delete it; drop the terminal
    test (a live leg's part is then booked).

    The position keeps `UNKNOWN`, so the existing `COMMITTED_RISK_UNKNOWN`
    interlock refuses entries portfolio-wide. This commit adds no
    `RefusalStage`; it NARROWS booking to complete fills.
    """
    portfolio = _portfolio(_booking_position())
    partial = Decimal("0.01000000")
    client = _StubClient(
        {
            "BTCUSDT": [
                _filled_leg("BTCUSDT", filled_quantity=partial, status=OrderStatus.PARTIALLY_FILLED)
            ]
        }
    )

    with caplog.at_level(logging.WARNING):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    refusals = [r for r in caplog.records if getattr(r, "event", None) == "exit_book_refused"]
    assert len(refusals) == 1
    assert "partial" in refusals[0].reason  # type: ignore[attr-defined]
    assert portfolio.ledger is None
    assert portfolio.positions["BTCUSDT"].protection is ProtectionState.UNKNOWN
    assert client.settled == []  # R-h: a partial makes no settlement call


async def test_an_over_fill_is_refused_by_the_same_test() -> None:
    """The `!=` half a `<` test would BOOK, on a state the venue cannot produce.

    MUTATION: `filled_quantity < position.quantity`.

    DECLARED: this asserts the conservative answer on an UNREACHABLE state --
    a leg's `executedQty` cannot exceed its `origQty`. It exists so the choice
    of `!=` over `<` is pinned rather than incidental, and it is the only test
    that distinguishes them.
    """
    portfolio = _portfolio(_booking_position())
    over = BOOK_QTY + Decimal("0.00000001")
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT", filled_quantity=over)]})

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    assert portfolio.ledger is None
    assert "BTCUSDT" in portfolio.positions


async def test_a_position_with_no_entry_fill_price_refuses_before_it_calls(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Row 5 -- checked HERE, so `unrealized_pnl`'s raise is never control flow.

    MUTATION: delete the `entry_fill_price is None` guard.

    Under it the call still refuses, because `_realised_from_total` raises --
    but it raises INTO the driver's phase `try`, which logs a phase failure and
    abandons every later booking in the pass. Asserted on the event name, which
    is what separates a decision from a caught exception.
    """
    portfolio = _portfolio(_booking_position(entry_fill_price=None))
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT")]})

    with caplog.at_level(logging.WARNING):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    events = [getattr(r, "event", None) for r in caplog.records]
    assert "exit_book_refused" in events
    assert "reconciliation_phase_failed" not in events
    assert portfolio.ledger is None
    assert "BTCUSDT" in portfolio.positions


# --------------------------------------------------------------------------
# The ladder's ORDER, pinned. `M5i-054`.
#
# **THIS IS THE ONE SITE WHERE THE BOOKABILITY CRITERIA'S ORDER IS
# OBSERVABLE**, because the three refusals carry three distinct operator
# messages. Everywhere else the criteria are checked the branches are
# indistinguishable by MESSAGE -- `_bookability`'s caller reads a `None` total
# from its exclusions (and, from 3b-2b, whether to fetch), and `_sell_and_book`
# maps two reasons onto one action.
#
# **AND IT WAS COMPLETELY UNPINNED UNTIL THESE TESTS.** Every driver fixture
# above varies exactly ONE axis, so no input makes two conditions true at once
# and a reorder of the ladder passed the entire suite in silence. MEASURED: all
# three pairwise transpositions killed ZERO tests before this block.
#
# **THEY EXIST TO MAKE A REORDER FAIL LOUDLY**, and the reorder is coming.
# `M5i-053`: the driver's order is the CANONICAL one a shared bookability
# predicate must adopt, because it is the only order that preserves every
# caller's observable behaviour -- `_bookability`'s caller was order-blind and
# `_sell_and_book` maps a SET of reasons to one action, so the driver's
# messages are the only thing a canonical order can break. Whoever writes
# Option 3 half (ii) should find that constraint from a failing test here, not
# from memory.
#
# **3b-2a REORDERED IT, BY RULING RATHER THAN BY DRIFT.** The project owner's
# Decision 1 decides P and C before Q, and the three tests that pinned Q first
# were rewritten to the new winners, their inputs unchanged. Every refusal here
# still makes ZERO `get_my_trades` calls, and each rewritten test says so.
#
# The order, DRIVEN rather than read off the source: partial beats
# absent-cost-basis beats no-quote-total. P > C > Q.
# --------------------------------------------------------------------------

#: A fill smaller than `BOOK_QTY`, so the completeness test fails.
BOOK_PARTIAL = Decimal("0.01000000")


def _two_condition_refusal(
    caplog: pytest.LogCaptureFixture,
) -> str:
    """The single refusal reason emitted by a two-condition pass.

    Asserting there is exactly ONE is part of the pin: a ladder that fell
    through and refused twice would be a different defect from one that
    refused in the wrong order, and this separates them.
    """
    refusals = [r for r in caplog.records if getattr(r, "event", None) == "exit_book_refused"]
    assert len(refusals) == 1, f"expected one refusal, got {len(refusals)}"
    return str(refusals[0].reason)  # type: ignore[attr-defined]


async def test_a_partial_fill_beats_a_missing_quote_total(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P + Q both true. **Row 3 wins, and nothing is fetched.** Decision 1.

    MUTATION: restore `A > Q > P > C`, putting Q ahead of P.

    Rewritten at 3b-2a from `test_no_quote_total_beats_a_partial_fill`, which
    pinned the old order: the same input, the winner and loser exchanged. The
    fixture's absent total is FABRICATED -- no capture holds one (`M5k-093`).

    **THE ABSENT HALF IS THE LOAD-BEARING ONE HERE, and unusually it is the
    whole test.** A reorder does not stop a refusal happening -- it makes the
    OTHER message fire -- so only asserting row 2's message ABSENT catches it.

    **ZERO `get_my_trades`, ON A STUB THAT WOULD RECORD ONE**: `_StubClient`
    appends to `settled` before it answers anything. DECLARED: that assertion
    abstains from the reorder -- the driver fetches for no refusal under either
    order -- and pins instead that a partial fill costs no call.
    """
    # **OVERTURNED INPUT, M5o P166 (H5), quoted.** Old: `_filled_leg("BTCUSDT",
    # filled_quantity=BOOK_PARTIAL, filled_quote_quantity=None)`, a `FILLED` (terminal) leg,
    # which is now booked as a part. The LIVE leg keeps the precedence this test pins.
    portfolio = _portfolio(_booking_position())
    client = _StubClient(
        {
            "BTCUSDT": [
                _filled_leg(
                    "BTCUSDT",
                    filled_quantity=BOOK_PARTIAL,
                    filled_quote_quantity=None,
                    status=OrderStatus.PARTIALLY_FILLED,
                )
            ]
        }
    )

    with caplog.at_level(logging.WARNING):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    reason = _two_condition_refusal(caplog)
    assert "partial" in reason
    assert "no quote total" not in reason
    assert client.settled == []
    assert portfolio.ledger is None
    assert "BTCUSDT" in portfolio.positions


async def test_a_partial_fill_beats_an_absent_cost_basis(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P + C both true. **Row 3 wins.** `M5i-054`.

    MUTATION: swap rows 3 and 5 in the ladder; or swap rows 2 and 5.

    The pair that matters most operationally: a partial fill means BASE IS
    STILL AT THE VENUE, where an absent cost basis says only that this bot
    cannot price what already happened. Reporting the cost basis here would
    describe a bookkeeping problem to an operator whose position is still
    half open.
    """
    # OVERTURNED INPUT, M5o P166 (H5), quoted. Old: `_filled_leg("BTCUSDT",
    # filled_quantity=BOOK_PARTIAL)` (`FILLED`, terminal, now booked as a part).
    portfolio = _portfolio(_booking_position(entry_fill_price=None))
    client = _StubClient(
        {
            "BTCUSDT": [
                _filled_leg(
                    "BTCUSDT",
                    filled_quantity=BOOK_PARTIAL,
                    status=OrderStatus.PARTIALLY_FILLED,
                )
            ]
        }
    )

    with caplog.at_level(logging.WARNING):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    reason = _two_condition_refusal(caplog)
    assert "partial" in reason
    assert "entry_fill_price" not in reason
    assert portfolio.ledger is None
    assert "BTCUSDT" in portfolio.positions


async def test_an_absent_cost_basis_beats_a_missing_quote_total(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """C + Q both true. **Row 5 wins, and nothing is fetched.** Decision 1.

    MUTATION: restore `A > Q > P > C`, putting Q ahead of C.

    Rewritten at 3b-2a from `test_no_quote_total_beats_an_absent_cost_basis`:
    the same input, the winner and loser exchanged. The fixture's absent total
    is FABRICATED (`M5k-093`). Zero `get_my_trades` on a stub that would record
    one, abstaining from the reorder for the reason the partial test states.
    """
    portfolio = _portfolio(_booking_position(entry_fill_price=None))
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT", filled_quote_quantity=None)]})

    with caplog.at_level(logging.WARNING):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    reason = _two_condition_refusal(caplog)
    assert "entry_fill_price" in reason
    assert "no quote total" not in reason
    assert client.settled == []
    assert portfolio.ledger is None
    assert "BTCUSDT" in portfolio.positions


async def test_all_three_conditions_at_once_report_the_partial_fill(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Q + P + C all true. **Row 3 wins.** The whole priority in one input.

    MUTATION: any reorder that does not leave row 3 first.

    Rewritten at 3b-2a from `test_all_three_conditions_at_once_report_the_first`,
    whose winner was row 2; the input is unchanged and its absent total
    FABRICATED (`M5k-093`). The three pairwise tests pin the order by
    transposition; this pins the WINNER outright, so a rotation -- which is two
    transpositions and could leave each pair looking locally right -- still
    fails here. Zero `get_my_trades`, as in the two above.
    """
    # OVERTURNED INPUT, M5o P166 (H5), quoted. Old: `_filled_leg("BTCUSDT",
    # filled_quantity=BOOK_PARTIAL, filled_quote_quantity=None)` (`FILLED`, terminal).
    portfolio = _portfolio(_booking_position(entry_fill_price=None))
    client = _StubClient(
        {
            "BTCUSDT": [
                _filled_leg(
                    "BTCUSDT",
                    filled_quantity=BOOK_PARTIAL,
                    filled_quote_quantity=None,
                    status=OrderStatus.PARTIALLY_FILLED,
                )
            ]
        }
    )

    with caplog.at_level(logging.WARNING):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    reason = _two_condition_refusal(caplog)
    assert "partial" in reason
    assert "no quote total" not in reason
    assert "entry_fill_price" not in reason
    assert client.settled == []


class TestATerminalPartialLegIsBookedAsAPart:
    """M5o P166 (H5, R-OH (1)): U10's shape. The driver BOOKS the executed part and never sells.

    The legs are `EXPIRED` having executed part of the quantity, as order 7022204's did.
    """

    @staticmethod
    def _expired(**kwargs: object) -> Order:
        return _filled_leg("BTCUSDT", status=OrderStatus.EXPIRED, **kwargs)  # type: ignore[arg-type]

    async def test_a_terminal_partial_fill_books_its_part_and_never_sells(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One settlement, the part's cash credited, the quantity reduced, its figure realised, one write.

        FABRICATED fill prices (the capture holds none for an expired leg). MUTATION: drop the
        terminal test (a live leg is booked too); refuse as before; book no realised figure (P166's
        accumulation, which this docstring said was the behaviour: ANNOTATED AT P167, R-OH-1 (1));
        skip the state write (the part is lost to a restart); credit the whole position's total.
        """
        portfolio = _portfolio(_booking_position())
        client = _StubClient(
            {
                "BTCUSDT": [
                    self._expired(filled_quantity=BOOK_PARTIAL, filled_quote_quantity=BOOK_TOTAL)
                ]
            }
        )
        ledger_writer, state_writes = _RecordingWriter(), []

        with caplog.at_level(logging.WARNING):
            await _driver(
                portfolio,
                client,
                persist_ledger=ledger_writer,
                persist_positions=lambda: state_writes.append("w"),
            )(_candle())

        position = portfolio.positions["BTCUSDT"]
        assert client.settled == ["777"]
        assert position.quantity == BOOK_QTY - BOOK_PARTIAL
        assert position.exited_quantity == BOOK_PARTIAL
        assert position.exited_net_quote == BOOK_TOTAL
        assert position.booked_exit_order_ids == ("777",)
        assert portfolio.free_quote == Decimal("10000") + BOOK_TOTAL
        # **OVERTURNED BY R-OH-1 (1), quoted.** Old: `assert portfolio.ledger is None`, with the
        # docstring's "no realised". The part realises BOOK_TOTAL less its share of the entry
        # cost: 80756.69 x 0.01 = 807.5669, so 1786.22691640 - 807.56690000 = 978.66001640.
        assert position.exited_cost == Decimal("807.56690000")
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == Decimal("978.66001640")
        assert ledger_writer.calls == []
        assert state_writes == ["w"]
        events = [getattr(r, "event", None) for r in caplog.records]
        assert events.count("exit_part_booked") == 1
        assert "exit_book_refused" not in events

    async def test_a_terminal_partial_with_no_quote_total_books_from_its_fills(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The 3b ruling at the driver's partial: the total is the sum of the leg's own fills.

        FABRICATED absent total (`M5k-093`). MUTATION: label the source `venue`; refuse.
        """
        portfolio = _portfolio(_booking_position())
        fill = Trade(
            trade_id="1",
            order_id="777",
            symbol="BTCUSDT",
            side=OrderSide.SELL,
            quantity=BOOK_PARTIAL,
            price=STOP,
            quote_quantity=Decimal("790.00000000"),
            fee=Fee(amount=Decimal("0.79000000"), asset="USDT"),
            filled_at=NOW,
        )
        client = _StubClient(
            {"BTCUSDT": [self._expired(filled_quantity=BOOK_PARTIAL, filled_quote_quantity=None)]},
            trades={"777": [fill]},
        )

        with caplog.at_level(logging.WARNING):
            await _driver(portfolio, client)(_candle())

        booked = [r for r in caplog.records if getattr(r, "event", None) == "exit_part_booked"]
        assert len(booked) == 1
        assert vars(booked[0]).get("quote_total") == Decimal("790.00000000")
        assert vars(booked[0]).get("quote_total_source") == "fills"
        assert portfolio.positions["BTCUSDT"].exited_net_quote == Decimal("789.21000000")

    async def test_a_terminal_partial_with_no_cost_basis_is_booked_as_a_pending_part(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A part with no entry cost books its cash and quantity and waits for the figure.

        **OVERTURNED TWICE, quoted.** P166's `..._needs_no_cost_basis_to_be_booked_as_cash`
        asserted `exited_quantity == BOOK_PARTIAL` and `free_quote == 10000 + BOOK_TOTAL`;
        P167's `..._is_refused_and_retried` asserted one `exit_part_book_failed` at CRITICAL,
        `exited_quantity == 0`, `free_quote == 10000` and `ledger is None`. The owner's R-OH-2
        (1): *"A part whose entry cost is unknown becomes a pending part-booking carrying the
        leg's fills."* Now the cash and quantity are booked, the part is pending, no realised
        figure exists and nothing is refused.

        MUTATION: refuse as P167 did; book a realised figure with no cost.
        """
        portfolio = _portfolio(_booking_position(entry_fill_price=None))
        client = _StubClient(
            {
                "BTCUSDT": [
                    self._expired(filled_quantity=BOOK_PARTIAL, filled_quote_quantity=BOOK_TOTAL)
                ]
            }
        )

        with caplog.at_level(logging.WARNING):
            await _driver(portfolio, client)(_candle())

        events = [getattr(r, "event", None) for r in caplog.records]
        assert "exit_part_book_failed" not in events
        booked = [r for r in caplog.records if getattr(r, "event", None) == "exit_part_booked"]
        assert len(booked) == 1
        assert vars(booked[0]).get("pending_part") is True
        position = portfolio.positions["BTCUSDT"]
        assert position.exited_quantity == BOOK_PARTIAL
        assert [p.order_id for p in position.pending_parts] == ["777"]
        assert position.exited_cost == Decimal("0")
        assert portfolio.free_quote == Decimal("10000") + BOOK_TOTAL
        assert portfolio.ledger is None

    async def test_a_leg_whose_part_is_booked_is_not_read_again_even_if_it_equals_what_is_left(
        self,
    ) -> None:
        """Half the position executed: after the part is booked, the leg's quantity EQUALS the remainder.

        Without the skip it would classify as a COMPLETE exit and be booked a second time through
        `close_position`. MUTATION: delete the booked-order skip ahead of the classification.
        """
        position = _booking_position()
        portfolio = _portfolio(position)
        half = BOOK_QTY / 2
        portfolio.book_partial_exit(
            "BTCUSDT",
            order_id="777",
            quantity=half,
            quote_total=BOOK_TOTAL,
            fee=Fee(amount=Decimal("0"), asset="USDT"),
            now=NOW,
        )
        free = portfolio.free_quote
        ledger_after_the_setup = portfolio.ledger
        client = _StubClient(
            {"BTCUSDT": [self._expired(filled_quantity=half, filled_quote_quantity=BOOK_TOTAL)]}
        )

        await _driver(portfolio, client)(_candle())

        assert client.settled == []
        assert "BTCUSDT" in portfolio.positions
        # **OVERTURNED BY R-OH-1 (1), quoted.** Old: `assert portfolio.ledger is None`. The setup's
        # own part now realises a figure, so "nothing was booked again" is asserted as the ledger
        # being exactly what the setup left, which a second booking would move.
        assert portfolio.ledger == ledger_after_the_setup
        assert portfolio.free_quote == free

    async def test_a_part_the_ledger_refuses_is_a_critical_and_leaves_the_position_as_it_was(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A fee in another asset cannot be subtracted: refused before any write, said at CRITICAL.

        MUTATION: swallow the failure silently (no line), or write before refusing.
        """
        portfolio = _portfolio(_booking_position())
        bnb = Trade(
            trade_id="1",
            order_id="777",
            symbol="BTCUSDT",
            side=OrderSide.SELL,
            quantity=BOOK_PARTIAL,
            price=STOP,
            quote_quantity=Decimal("790.00000000"),
            fee=Fee(amount=Decimal("0.001"), asset="USDT"),
            filled_at=NOW,
        )
        # A fee in the QUOTE asset that exceeds the proceeds: `book_partial_exit` refuses it.
        too_big = bnb.model_copy(update={"fee": Fee(amount=Decimal("900"), asset="USDT")})
        client = _StubClient(
            {"BTCUSDT": [self._expired(filled_quantity=BOOK_PARTIAL, filled_quote_quantity=None)]},
            trades={"777": [too_big]},
        )

        with caplog.at_level(logging.WARNING):
            await _driver(portfolio, client)(_candle())

        failed = [r for r in caplog.records if getattr(r, "event", None) == "exit_part_book_failed"]
        assert len(failed) == 1
        assert failed[0].levelno == logging.CRITICAL
        position = portfolio.positions["BTCUSDT"]
        assert position.exited_quantity == Decimal("0")
        assert portfolio.free_quote == Decimal("10000")


async def test_the_absent_cost_basis_refusal_names_the_cost_basis(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Row 5's MESSAGE, which nothing asserted until now. `M5i-054`.

    MUTATION: give row 5 row 2's or row 3's text.

    `test_a_position_with_no_entry_fill_price_refuses_before_it_calls` above
    asserts only that `exit_book_refused` occurred, because its subject is that
    the refusal is a DECISION rather than a caught exception. So rows 2 and 3
    had their reasons pinned and row 5 did not -- and a shared predicate that
    merged row 5's text into another row's would have passed.

    It also pins what the text must NOT say. The requested `entry_price` is
    measured wrong by up to 76.65 per unit, so the message names it as not a
    substitute; a reader told only "cannot be priced" might reach for it.
    """
    portfolio = _portfolio(_booking_position(entry_fill_price=None))
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT")]})

    with caplog.at_level(logging.WARNING):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    reason = _two_condition_refusal(caplog)
    assert "entry_fill_price" in reason
    assert "not a substitute" in reason
    # ...and it is NOT either of its neighbours.
    assert "no quote total" not in reason
    assert "partial" not in reason


async def test_each_refusal_states_this_callers_consequence(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The half the predicate does NOT supply. **Nothing pinned this before.**

    MUTATION: drop the consequence and emit `verdict.reason` alone; or give
    both rows the same clause.

    **MEASURED at (ii)b's phase 1: dropping the consequence half killed ZERO
    of the 15 reason assertions in this module.** Every one of them matches on
    a FACT substring -- "no quote total", "partial", "entry_fill_price", "not
    a substitute" -- and all four live in `classify_bookability`. So the whole
    caller-owned half of every refusal message was unheld, and a rewiring that
    silently dropped it would have shipped green. This is that hole.

    **ROW 2 LEFT THIS TEST AT 3b-2b, WITH ITS REFUSAL.** Its clause -- *"the
    position is closed at the venue with nothing booked"* -- belonged to a
    refusal the 3b ruling replaced: a fill the venue did not price now books
    from its own fills, and
    `test_a_fill_with_no_quote_total_books_from_its_summed_fills_with_one_fetch`
    pins that. What remains is row 3's clause against row 5's, which appends
    NONE. Both are asserted, so neither collapsing the two onto one clause nor
    dropping row 3's passes; and row 2's clause is asserted absent from both,
    because nothing refuses with it any more.
    """
    # Row 3 -- a partial fill, on a LIVE leg. (OVERTURNED INPUT, M5o P166 (H5), quoted. Old:
    # `_filled_leg("BTCUSDT", filled_quantity=BOOK_PARTIAL)`, `FILLED` and terminal, now booked.)
    portfolio = _portfolio(_booking_position())
    client = _StubClient(
        {
            "BTCUSDT": [
                _filled_leg(
                    "BTCUSDT",
                    filled_quantity=BOOK_PARTIAL,
                    status=OrderStatus.PARTIALLY_FILLED,
                )
            ]
        }
    )
    with caplog.at_level(logging.WARNING):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())
    partial = _two_condition_refusal(caplog)
    assert "partial" in partial, "the FACT half, from the predicate"
    assert "keeps its untrusted protection" in partial, (
        "row 3's CONSEQUENCE half -- TRUE here, and the exact inverse at `_go_naked`"
    )

    caplog.clear()

    # Row 5 -- no cost basis. Its consequence clause is EMPTY by the mapping.
    portfolio = _portfolio(_booking_position(entry_fill_price=None))
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT")]})
    with caplog.at_level(logging.WARNING):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())
    no_basis = _two_condition_refusal(caplog)
    assert "entry_fill_price" in no_basis, "the FACT half, from the predicate"
    # ...and the consequences are NOT interchangeable.
    assert "keeps its untrusted protection" not in no_basis
    assert "closed at the venue" not in partial
    assert "closed at the venue" not in no_basis


async def test_a_pass_with_no_fill_books_nothing_and_saves_nothing() -> None:
    """Row 4 -- no leg reported a fill, so nothing is booked and nothing saved.

    MUTATION: book unconditionally, or save once per pass regardless of
    `booked`. The second is the one worth catching: an unconditional save
    fsyncs the file every bar on a bot that is doing nothing.

    **THIS FIXTURE CLASSIFIES `DIVERGED`, NOT HEALTHY, AND ITS NAME SAID
    OTHERWISE UNTIL `M5k-007`.** `_booking_position` carries `BOOK_QTY`
    0.02257000 where `_order` rests `QTY` 0.00100000, so the quantity
    comparison in `classify_protection` diverges. The assertions below are
    unchanged and still pin what the name says -- both meanings of row 4 have
    `exit_fill is None` -- but the healthy pass is pinned by
    `test_a_healthy_active_pass_escalates_nothing`, not here.
    """
    portfolio = _portfolio(_booking_position())
    client = _StubClient({"BTCUSDT": [_order("BTCUSDT", OrderListLeg.STOP_LOSS)]})
    writer = _RecordingWriter()

    await _driver(portfolio, client, persist_ledger=writer)(_candle())

    assert portfolio.ledger is None
    assert "BTCUSDT" in portfolio.positions
    assert writer.calls == []


async def test_a_diverged_pass_with_no_fill_escalates_at_critical(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Row 4's sixth state -- A5, and the branch that did not exist before it.

    MUTATION: delete the `_escalate_unbookable_divergence` call, or lower the
    level to WARNING.

    The fixture is the producer-(b) shape: a requested stop absent from the
    enumeration, which a point query answers `OrderNotFoundError`, so the
    resolver returns `DIVERGED` carrying no `ExitFill`. Nothing reported a
    fill, so nothing can be priced and the position may describe base the
    account no longer holds.

    ABSTENTION DECLARED: this cannot tell a branch keyed on
    `assessment.state` from one keyed on `exit_fill is None` alone, because
    both fire here. `test_a_healthy_active_pass_escalates_nothing` is what
    separates them.
    """
    position = _position("BTCUSDT")
    sl = client_order_id("BTCUSDT", BAR, OrderListLeg.STOP_LOSS, generation=0)
    client = _StubClient({"BTCUSDT": []}, orders={sl: OrderNotFoundError("Unknown order sent.")})

    with caplog.at_level(logging.CRITICAL):
        await _driver(_portfolio(position), client)(_candle())

    escalations = [r for r in caplog.records if getattr(r, "event", None) == "exit_unbookable"]
    assert len(escalations) == 1
    assert escalations[0].levelno == logging.CRITICAL
    assert getattr(escalations[0], "symbol", None) == "BTCUSDT"


async def test_a_healthy_active_pass_escalates_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The HARD CONSTRAINT: the branch reads the state, not the absent fill.

    MUTATION: widen the guard to `exit_fill is None` alone.

    Row 4 covers the ordinary healthy pass -- ACTIVE, PENDING,
    ABSENT_BY_DESIGN -- which is most bars on most positions, so a guard keyed
    on the absent fill alone would emit CRITICAL every minute on a bot doing
    nothing. This fixture rests the requested stop at its requested trigger
    for the requested quantity, which classifies ACTIVE.
    """
    position = _position("BTCUSDT")
    client = _StubClient({"BTCUSDT": [_order("BTCUSDT", OrderListLeg.STOP_LOSS)]})

    with caplog.at_level(logging.DEBUG):
        await _driver(_portfolio(position), client)(_candle())

    assert [r for r in caplog.records if getattr(r, "event", None) == "exit_unbookable"] == []
    assert [r for r in caplog.records if r.levelno >= logging.CRITICAL] == []
    assert position.protection is ProtectionState.ACTIVE
    assert client.settled == []  # a pass with no fill makes no settlement call


async def test_the_escalation_books_nothing_and_saves_nothing() -> None:
    """R6: zero venue calls inside `_book_exits`, and the ledger untouched.

    MUTATION: route the diverged case into `close_position`, or save once per
    pass regardless of `booked`.

    A DIVERGED pass has no fill, so there is no quote total to book and no
    figure to accrue. The position is RETAINED -- deleting it would assert
    that the venue closed it, which is the one thing this state does not
    establish.
    """
    position = _position("BTCUSDT")
    sl = client_order_id("BTCUSDT", BAR, OrderListLeg.STOP_LOSS, generation=0)
    client = _StubClient({"BTCUSDT": []}, orders={sl: OrderNotFoundError("Unknown order sent.")})
    portfolio = _portfolio(position)
    writer = _RecordingWriter()

    await _driver(portfolio, client, persist_ledger=writer)(_candle())

    assert portfolio.ledger is None
    assert "BTCUSDT" in portfolio.positions
    assert writer.calls == []
    # THE CALL THE R6 CLAIM IS ABOUT, read at last: until the fee commit this
    # test named "zero venue calls" and asserted nothing that read one.
    assert client.settled == []


async def test_the_escalation_crosses_the_state_as_a_value_not_a_member(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`ProtectionState` is a `str, Enum`, so equality cannot pin this.

    MUTATION: pass `assessment.state` where `assessment.state.value` is sent.

    A member compares EQUAL to its own value, so `record.state == "diverged"`
    passes under the exact mutation it would be written for. Only the type
    separates them: `json.dumps` emits the value while `PlainFormatter` calls
    `str()` and gets `ProtectionState.DIVERGED`, and the two sinks then
    disagree about one field.
    """
    position = _position("BTCUSDT")
    sl = client_order_id("BTCUSDT", BAR, OrderListLeg.STOP_LOSS, generation=0)
    client = _StubClient({"BTCUSDT": []}, orders={sl: OrderNotFoundError("Unknown order sent.")})

    with caplog.at_level(logging.CRITICAL):
        await _driver(_portfolio(position), client)(_candle())

    (escalation,) = [r for r in caplog.records if getattr(r, "event", None) == "exit_unbookable"]
    state = escalation.state  # type: ignore[attr-defined]
    assert type(state) is str
    assert state == ProtectionState.DIVERGED.value


async def test_the_ledger_is_saved_once_per_pass_not_once_per_booking() -> None:
    """Ruling 7, and it needs TWO closing positions to express.

    MUTATION: move the `self._persist_ledger(ledger)` call inside the loop.

    `store.save` is whole-file and fsync'd at ~41.6 ms median on this volume,
    and a save per booking writes a file whose final content is identical. A
    one-position fixture cannot tell the two apart -- which is why this test
    carries two and asserts the COUNT, not merely that a save happened.
    """
    portfolio = _portfolio(_booking_position("BTCUSDT"), _booking_position("ETHUSDT"))
    client = _StubClient(
        {
            "BTCUSDT": [_filled_leg("BTCUSDT")],
            "ETHUSDT": [_filled_leg("ETHUSDT")],
        }
    )
    writer = _RecordingWriter()

    await _driver(portfolio, client, persist_ledger=writer)(_candle())

    assert portfolio.positions == {}
    # BOTH booked into one day, so the ledger carries their sum...
    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == BOOK_EXACT * 2
    # ...and reached disk exactly once.
    assert len(writer.calls) == 1
    assert writer.calls[0].realised_pnl == BOOK_EXACT * 2


async def test_a_raising_save_logs_critical_and_leaves_memory_booked(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ruling 6, and the residual it names rather than hides.

    MUTATION: let the save exception escape, or log it at ERROR.

    APPLY, THEN SAVE: the booking is already in memory when the write fails, so
    the position is gone and no later pass can enumerate it. Disk is one pass
    stale and nothing revisits it. CRITICAL is a level above the executor's
    persist failures deliberately -- those refuse BEFORE the venue call and
    cost one trade, this one has nothing left to refuse.
    """
    portfolio = _portfolio(_booking_position())
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT")]})
    writer = _RecordingWriter(error=OSError("no space left on device"))

    with caplog.at_level(logging.CRITICAL):
        await _driver(portfolio, client, persist_ledger=writer)(_candle())

    critical = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(critical) == 1
    assert getattr(critical[0], "event", None) == "ledger_unwritable"
    assert getattr(critical[0], "error_type", None) == "OSError"
    # Memory is booked; only the durable copy is behind.
    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == BOOK_EXACT
    assert "BTCUSDT" not in portfolio.positions


async def test_booking_without_a_writer_is_the_pre_commit_behaviour() -> None:
    """A driver with no `persist_ledger` still books; it just persists nothing.

    MUTATION: raise or skip the booking when `_persist_ledger is None`.

    The default is `None`, so every existing construction in this file goes
    through this path -- and booking is a portfolio concern, not a persistence
    one. Getting this backwards would make the ledger depend on whether a
    writer happened to be wired.
    """
    portfolio = _portfolio(_booking_position())
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT")]})

    await _driver(portfolio, client)(_candle())

    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == BOOK_EXACT


async def test_a_position_that_is_not_the_portfolios_own_refuses_loudly(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The orphan guard, on a state that is CURRENTLY UNREACHABLE.

    MUTATION: delete the identity check.

    An orphan is an order list resting at the venue with no `Position`, so it
    cannot pair with an assessment -- every entry in `results` came from
    `portfolio.open_positions`. Orphans bypass booking STRUCTURALLY. This
    forces the state a future edit could create, by swapping the portfolio's
    object for an equal-but-distinct one after the pass has run, and asserts it
    is refused rather than silently no-ops through `close_position`'s
    absent-symbol return.

    DECLARED: it drives `_book_exits` directly. The pass cannot produce this
    input, so a test going through `__call__` would be asserting against a
    fixture the code path forbids.
    """
    portfolio = _portfolio(_booking_position())
    assessment = ProtectionAssessment(
        state=ProtectionState.UNKNOWN,
        reason="forced",
        exit_fill=ExitFill(
            order_id="777",
            filled_quantity=BOOK_QTY,
            filled_quote_quantity=BOOK_TOTAL,
        ),
    )
    stranger = _booking_position()  # equal in value, not the portfolio's object
    driver = _driver(portfolio, _StubClient({"BTCUSDT": []}))

    with pytest.raises(ValueError, match="orphan"):
        await driver._book_exits([(stranger, assessment)], now=NOW)

    # And through `__call__` the same failure is contained, not raised.
    with caplog.at_level(logging.ERROR):
        await driver(_candle())
    assert portfolio.ledger is None


# --------------------------------------------------------------------------
# P-3i: the calls one phase spent, including settlement outside `max_calls`
# --------------------------------------------------------------------------
def _phase_calls_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The accounting line, selected by logger name and event and never by position."""
    return [
        record
        for record in caplog.records
        if record.name == "trading_bot.execution.reconciliation_driver"
        and vars(record).get("event") == "reconciliation_phase_calls"
    ]


def _booking_and_a_resolving_position() -> tuple[Portfolio, _StubClient]:
    """BTC: a filled stop in the book, so it BOOKS (one settlement fetch). ETH: its
    stop absent from the book, so the pass reserves one leg and the resolver
    makes one point query. Pass 2 + point query 1 + settlement 1 = 4 calls."""
    eth_sl = client_order_id("ETHUSDT", BAR, OrderListLeg.STOP_LOSS, generation=0)
    client = _StubClient(
        {"BTCUSDT": [_filled_leg("BTCUSDT")], "ETHUSDT": []},
        orders={eth_sl: _order("ETHUSDT", OrderListLeg.STOP_LOSS)},
        trades={"777": [_trade()]},
    )
    return _portfolio(_booking_position(), _position("ETHUSDT")), client


async def test_a_phase_that_settles_reports_its_calls_beyond_the_cap(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The overrun P-3i names, made visible: with a cap of 3, one phase made 2
    enumerations, 1 point query and 1 settlement fetch -- 4 calls.

    MUTATION: do not count the settlement at the branch this booking takes --
    `settlements` is 0, no line is emitted, and this fails.
    """
    portfolio, client = _booking_and_a_resolving_position()

    with caplog.at_level(logging.INFO):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    assert client.settled == ["777"]
    lines = _phase_calls_lines(caplog)
    assert len(lines) == 1
    fields = vars(lines[0])
    assert fields.get("pass_calls") == 2
    assert fields.get("point_queries") == 1
    assert fields.get("settlements") == 1
    assert fields.get("max_calls") == BUDGET.max_calls == 3


async def test_the_point_queries_are_the_ones_made_not_the_headroom(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A cap of 4 leaves a REMAINDER of 2 point queries, and one was made.

    The pass line's `queries` field carries the remainder (`M5g-085`), so a line
    that copied it would read 2 here. It reads 1, derived from the legs the
    resolver actually left behind.

    MUTATION: `point_queries = remainder` -- 2, and this fails.
    """
    portfolio, client = _booking_and_a_resolving_position()
    budget = ReconciliationBudget(
        dedup_interval=timedelta(minutes=1), max_calls=4, timeout_s=3.0, attempts=1
    )

    with caplog.at_level(logging.INFO):
        await _driver(portfolio, client, budget=budget, persist_ledger=_RecordingWriter())(
            _candle()
        )

    lines = _phase_calls_lines(caplog)
    assert len(lines) == 1
    assert vars(lines[0]).get("point_queries") == 1
    summaries = [r for r in caplog.records if vars(r).get("event") == "reconciliation_pass"]
    assert len(summaries) == 1
    assert vars(summaries[0]).get("queries") == 2


async def test_an_unpriced_exit_that_settles_is_counted_too(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The venue gave no quote total, so the one settlement fetch ALSO supplies it
    (3b-2b): a second branch of `_book_exits` reaches `_settle`, and it is
    counted like the first.

    MUTATION: do not count at this branch -- `settlements` is 0, no line is
    emitted, and this fails. Without this test that mutation killed nothing.
    """
    client = _StubClient(
        {"BTCUSDT": [_filled_leg("BTCUSDT", filled_quote_quantity=None)]},
        trades={"777": [_trade()]},
    )

    with caplog.at_level(logging.INFO):
        await _driver(_portfolio(_booking_position()), client, persist_ledger=_RecordingWriter())(
            _candle()
        )

    assert client.settled == ["777"]
    lines = _phase_calls_lines(caplog)
    assert len(lines) == 1
    assert vars(lines[0]).get("settlements") == 1
    assert vars(lines[0]).get("pass_calls") == 1
    assert vars(lines[0]).get("point_queries") == 0


async def test_a_failed_resolver_leaves_the_point_query_count_absent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The resolver raises (ETH's leg was never configured on the stub), so how
    many queries it made is unknown. The key is ABSENT, never `null` and never a
    guess; the booking still happened, so the line is still emitted."""
    client = _StubClient(
        {"BTCUSDT": [_filled_leg("BTCUSDT")], "ETHUSDT": []}, trades={"777": [_trade()]}
    )
    portfolio = _portfolio(_booking_position(), _position("ETHUSDT"))

    with caplog.at_level(logging.INFO):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    lines = _phase_calls_lines(caplog)
    assert len(lines) == 1
    assert "point_queries" not in vars(lines[0])
    assert vars(lines[0]).get("settlements") == 1
    assert vars(lines[0]).get("pass_calls") == 2


async def test_a_phase_with_no_settlement_logs_no_calls_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The line is for the overrun and fires only when settlement made a call; a
    quiet pass with a resting leg must not emit one every bar.

    ABSTAINS under the mutation that leaves a settlement uncounted, by design;
    it holds the other direction. MUTATION: emit whenever the phase booked or
    not -- this fails.
    """
    client = _StubClient({"BTCUSDT": [_order("BTCUSDT", OrderListLeg.STOP_LOSS)]})

    with caplog.at_level(logging.INFO):
        await _driver(_portfolio(_position("BTCUSDT")), client)(_candle())

    assert _phase_calls_lines(caplog) == []


# --------------------------------------------------------------------------
# Settlement: one fetch per bookable exit, net of the fee, and what a failure does
# --------------------------------------------------------------------------
_ZERO_USDT = Fee(amount=Decimal("0.00000000"), asset="USDT")

#: The booking line's settlement fields: one set, shared with both executor
#: lines through `execution/booking_line.py`.
_SEVEN = ("order_id", "quantity", "fee", "fee_asset", "fills", "filled_at", "order_created_at")


def _trade(
    *,
    order_id: str = "777",
    quantity: Decimal = BOOK_QTY,
    quote: Decimal = BOOK_TOTAL,
    fee: Fee = _ZERO_USDT,
) -> Trade:
    """One fill of `_filled_leg`'s order. The zero USDT fee is the MEASURED value."""
    return Trade(
        trade_id="1",
        order_id=order_id,
        symbol="BTCUSDT",
        side=OrderSide.SELL,
        quantity=quantity,
        price=STOP,
        quote_quantity=quote,
        fee=fee,
        filled_at=NOW,
    )


async def test_a_bookable_exit_fetches_once_and_books_net_of_its_fee() -> None:
    """ONE settlement read, bounded like every reconciliation call, and the fee subtracted.

    FABRICATED fee `0.37000000` USDT -- every captured fee is zero, so a real
    one could not tell a booking net of the fee from one that ignores it.
    MUTATION: fetch twice, drop the bound, or book without the fee.
    """
    portfolio = _portfolio(_booking_position())
    fee = Fee(amount=Decimal("0.37000000"), asset="USDT")
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT")]}, trades={"777": [_trade(fee=fee)]})

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    assert client.settled == ["777"]
    assert client.bounds[-1] == (BUDGET.timeout_s, BUDGET.attempts)
    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == BOOK_EXACT - Decimal("0.37000000")
    assert portfolio.free_quote == Decimal("10000") + BOOK_TOTAL - Decimal("0.37000000")


async def test_the_booking_line_carries_the_settlement_it_was_booked_net_of(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`exit_booked` carries all SEVEN settlement fields, read so an absent one FAILS.

    Answers `M5k-052`: until this test nothing read the line. TWO fills whose
    fees and times differ from each other and from the leg's creation time,
    so a line that logged one fill's fee, the EARLIEST fill time, the creation
    time as the fill time, or a fixed count would each fail. FABRICATED fees:
    every captured fee is zero. MUTATION: drop any of the seven fields, swap
    `order_created_at` and `filled_at`, or take `min` where `settle_exit`
    takes `max`.

    **READ THROUGH `vars()`, NOT BY ATTRIBUTE -- R3.** An `extra=` field is an
    instance attribute of the `LogRecord`, so `line.fee_asset` on a line that
    lacks it raises `AttributeError` before any comparison runs: a CRASH, not
    a kill, under `M5i-115`, and P29 measured exactly that. `.get()` turns the
    absence into a `None` the `==` rejects, as an `AssertionError`.
    """
    portfolio = _portfolio(_booking_position())
    first_quote = Decimal("1582.84000000")
    early = _trade(
        quantity=Decimal("0.02000000"),
        quote=first_quote,
        fee=Fee(amount=Decimal("0.30000000"), asset="USDT"),
    ).model_copy(update={"filled_at": NOW + timedelta(seconds=2)})
    late = _trade(
        quantity=Decimal("0.00257000"),
        quote=BOOK_TOTAL - first_quote,
        fee=Fee(amount=Decimal("0.07000000"), asset="USDT"),
    ).model_copy(update={"trade_id": "2", "filled_at": NOW + timedelta(seconds=5)})
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT")]}, trades={"777": [early, late]})

    with caplog.at_level(logging.INFO):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    booked = [r for r in caplog.records if getattr(r, "event", None) == "exit_booked"]
    assert len(booked) == 1
    line = vars(booked[0])
    assert {key: line.get(key) for key in _SEVEN} == {
        "order_id": "777",
        # The settlement's own sum, 0.02000000 + 0.00257000.
        "quantity": BOOK_QTY,
        "fee": Decimal("0.37000000"),
        "fee_asset": "USDT",
        "fills": 2,
        # The LATEST fill's matching-engine time ...
        "filled_at": (NOW + timedelta(seconds=5)).isoformat(),
        # ... and the leg's CREATION time, from `_filled_leg`, which is neither.
        "order_created_at": NOW.isoformat(),
    }
    assert str(line.get("fee")) == "0.37000000"  # the exponent, which `==` cannot see


async def test_an_unknown_order_creation_time_is_absent_from_exit_booked(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A leg record with no timestamp: the key is ABSENT, never `null`.

    MUTATION: emit `"order_created_at": None` -- the driver's own behaviour
    until the helper, and what `.get()` alone could not tell from absence.
    The other six fields are asserted present, so a line missing entirely
    cannot pass by containing nothing.
    """
    portfolio = _portfolio(_booking_position())
    leg = _filled_leg("BTCUSDT").model_copy(update={"created_at": None})
    client = _StubClient({"BTCUSDT": [leg]}, trades={"777": [_trade()]})

    with caplog.at_level(logging.INFO):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    (record,) = [r for r in caplog.records if getattr(r, "event", None) == "exit_booked"]
    line = vars(record)
    assert "order_created_at" not in line
    assert {key: key in line for key in _SEVEN if key != "order_created_at"} == {
        key: True for key in _SEVEN if key != "order_created_at"
    }


@pytest.mark.parametrize("failing", ["BTCUSDT", "ETHUSDT"])
async def test_a_failed_settlement_skips_that_position_and_books_the_other(failing: str) -> None:
    """R-g: SKIP AND CONTINUE. Parametrised over which symbol fails, so one run has it FIRST.

    MUTATION: `return` where the skip continues -- the later symbol then books
    nothing in the run where the failure comes first.
    """
    eth_leg = _filled_leg("ETHUSDT").model_copy(update={"order_id": "778"})
    portfolio = _portfolio(_booking_position("BTCUSDT"), _booking_position("ETHUSDT"))
    failing_id = "777" if failing == "BTCUSDT" else "778"
    client = _StubClient(
        {"BTCUSDT": [_filled_leg("BTCUSDT")], "ETHUSDT": [eth_leg]},
        trades={failing_id: ExchangeConnectionError("timed out")},
    )
    writer = _RecordingWriter()

    await _driver(portfolio, client, persist_ledger=writer)(_candle())

    booked = "ETHUSDT" if failing == "BTCUSDT" else "BTCUSDT"
    assert failing in portfolio.positions
    assert booked not in portfolio.positions
    assert sorted(client.settled) == ["777", "778"]
    assert len(writer.calls) == 1


async def test_the_save_runs_when_a_later_position_raises() -> None:
    """The persist sits in a `finally`: an exit booked before a raise still reaches disk.

    MUTATION: move `_persist_booked` out of the `finally`. DECLARED: drives
    `_book_exits` directly, as the orphan-guard test above does, because the
    pass cannot hand it an orphan.
    """
    position = _booking_position()
    portfolio = _portfolio(position)
    client = _StubClient({"BTCUSDT": []}, trades={"777": [_trade()]})
    writer = _RecordingWriter()
    fill = ExitFill(order_id="777", filled_quantity=BOOK_QTY, filled_quote_quantity=BOOK_TOTAL)
    filled = ProtectionAssessment(state=ProtectionState.UNKNOWN, reason="filled", exit_fill=fill)
    driver = _driver(portfolio, client, persist_ledger=writer)

    with pytest.raises(ValueError, match="orphan"):
        await driver._book_exits(
            [(position, filled), (_booking_position("ETHUSDT"), filled)], now=NOW
        )

    assert "BTCUSDT" not in portfolio.positions
    assert len(writer.calls) == 1


@pytest.mark.parametrize(
    "trades",
    [
        [],
        [_trade(quantity=Decimal("0.02000000"))],
    ],
    ids=["no_fills", "short_fills"],
)
async def test_a_settlement_the_ledger_refuses_skips_and_keeps_the_position(
    trades: list[Trade], caplog: pytest.LogCaptureFixture
) -> None:
    """Ruling 5: caught around `settle_exit` at WARNING, and the position waits for a later pass.

    FABRICATED rows. MUTATION: let `FeeFillsIncompleteError` propagate -- the
    pass then logs a phase failure instead of a refusal -- or book anyway.

    **The `foreign_fee` row LEFT at R2**: a fee in an asset this ledger
    cannot subtract is terminal and is HELD, not refused -- see
    `test_an_unbookable_settlement_is_held_after_one_fetch`.
    """
    portfolio = _portfolio(_booking_position())
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT")]}, trades={"777": trades})

    with caplog.at_level(logging.WARNING):
        await _driver(portfolio, client)(_candle())

    watched = {"exit_book_refused", "reconciliation_phase_failed"}
    events = [getattr(r, "event", None) for r in caplog.records]
    assert [e for e in events if e in watched] == ["exit_book_refused"]
    assert "BTCUSDT" in portfolio.positions
    assert portfolio.ledger is None


async def test_a_lagging_fill_list_is_retried_and_books_on_the_next_pass() -> None:
    """A short list on one pass, the whole list on the next: kept, then booked once.

    MUTATION: drop the position on a short list, or never re-fetch it.
    """
    portfolio = _portfolio(_booking_position())
    answers: dict[str, list[Trade] | Exception] = {"777": [_trade(quantity=Decimal("0.02000000"))]}
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT")]}, trades=answers)
    ticks = iter([NOW, NOW + timedelta(minutes=2)])
    driver = _driver(portfolio, client, clock=lambda: next(ticks))

    await driver(_candle())
    assert "BTCUSDT" in portfolio.positions

    answers["777"] = [_trade()]
    await driver(_candle())

    assert client.settled == ["777", "777"]
    assert "BTCUSDT" not in portfolio.positions
    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == BOOK_EXACT


# --------------------------------------------------------------------------
# R2 with ruling A: a terminal refusal HOLDS the position, and no pass visits it again
# --------------------------------------------------------------------------
#: The two terminal refusals, FABRICATED -- no captured SELL fill carries a
#: non-USDT fee, and none is a buy. Each is otherwise a complete fill of
#: `_filled_leg`'s order, so only the refusal's cause differs.
_TERMINAL = {
    "foreign_fee": [_trade(fee=Fee(amount=Decimal("0.00000100"), asset="BTC"))],
    "non_sell": [_trade().model_copy(update={"side": OrderSide.BUY})],
}
_CAUSE = {"foreign_fee": "foreign_fee_asset", "non_sell": "non_sell_fill"}


def _held_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event", None) == "exit_settlement_held"]


@pytest.mark.parametrize("refusal", ["foreign_fee", "non_sell"])
async def test_an_unbookable_settlement_is_held_after_one_fetch(
    refusal: str, caplog: pytest.LogCaptureFixture
) -> None:
    """R2 + RULING A: one fetch, one CRITICAL, the mark -- then nothing, on any later pass.

    Pass 2 runs two minutes on, past the one-minute dedup interval, so the
    position is DUE: only ruling A keeps the pass away from it. MUTATION:
    refuse at WARNING instead of holding, or drop ruling A's filter.

    **THE PROTECTION ASSERTION PINS THE STATE, NOT THE HOLD'S WRITE.** The
    reconciliation pass already wrote `UNKNOWN` before `_book_exits` ran:
    `classify_protection`'s filled-leg branch returns it, and the resolver's
    verdicts are `UNKNOWN` or `DIVERGED` only. So this assertion CANNOT
    detect deletion of `hold_settlement`'s protection write -- MEASURED by
    P34's out-of-tree probe, `SITE C start=ACTIVE`, pre-hold `'unknown'`.
    `test_the_driver_hold_writes_unknown_over_a_trusted_state` pins the write.
    """
    position = _booking_position()
    portfolio = _portfolio(position)
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT")]}, trades={"777": _TERMINAL[refusal]})
    ticks = iter([NOW, NOW + timedelta(minutes=2)])
    driver = _driver(portfolio, client, clock=lambda: next(ticks))

    with caplog.at_level(logging.DEBUG):
        await driver(_candle())

        assert client.settled == ["777"]
        lines = _held_lines(caplog)
        assert len(lines) == 1  # asserted, never unpacked: a ValueError is a crash (M5i-115)
        line = lines[0]
        assert line.levelno == logging.CRITICAL
        assert vars(line).get("cause") == _CAUSE[refusal]
        assert vars(line).get("order_id") == "777"
        assert position.settlement_hold is True
        assert position.protection is ProtectionState.UNKNOWN
        assert portfolio.positions["BTCUSDT"] is position
        assert portfolio.ledger is None
        asked, queried = list(client.asked), list(client.queried)

        await driver(_candle())

    assert client.asked == asked
    assert client.queried == queried
    assert client.settled == ["777"]
    assert len(_held_lines(caplog)) == 1
    assert [r for r in caplog.records if getattr(r, "event", None) == "exit_book_refused"] == []


# --------------------------------------------------------------------------
# 3b-2b: a missing total supplied from the fills -- when the supply fails,
# and when the venue's own total and its fills disagree
# --------------------------------------------------------------------------
async def test_an_unpriced_fill_whose_fills_fall_short_is_refused_and_kept() -> None:
    """Variant L on the supply: fills short of the fill are refused, the position kept.

    FABRICATED: no total and a short fill list. MUTATION: book a short sum, or
    drop the position -- either would put a figure the fills do not account for
    in the ledger, or lose the position the next pass would retry.
    """
    portfolio = _portfolio(_booking_position())
    client = _StubClient(
        {"BTCUSDT": [_filled_leg("BTCUSDT", filled_quote_quantity=None)]},
        trades={"777": [_trade(quantity=Decimal("0.02000000"), quote=Decimal("1582.80000000"))]},
    )

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    assert client.settled == ["777"]
    assert "BTCUSDT" in portfolio.positions
    assert portfolio.ledger is None


async def test_a_venue_total_that_disagrees_with_its_fills_books_the_venue_and_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """H at the driver: the VENUE'S total is booked, and ONE WARNING names both, with the asset.

    FABRICATED: the fills sum to `1786.20000000` against the venue's
    `BOOK_TOTAL` -- a DIFFERING sum, so both a booking of the wrong figure and
    a missing warning are visible. MUTATION: omit the warning, or book the sum.
    """
    portfolio = _portfolio(_booking_position())
    fills_sum = Decimal("1786.20000000")
    client = _StubClient(
        {"BTCUSDT": [_filled_leg("BTCUSDT")]},
        trades={"777": [_trade(quote=fills_sum)]},
    )

    with caplog.at_level(logging.DEBUG):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == BOOK_EXACT
    warned = [
        r for r in caplog.records if getattr(r, "event", None) == "exit_quote_totals_disagree"
    ]
    assert len(warned) == 1
    fields = vars(warned[0])
    assert warned[0].levelno == logging.WARNING
    assert fields.get("venue_quote_total") == BOOK_TOTAL
    assert fields.get("fills_quote_total") == fills_sum
    assert fields.get("quote_asset") == "USDT"
    assert fields.get("site") == "reconciliation"
    assert fields.get("order_id") == "777"
    booked = [r for r in caplog.records if getattr(r, "event", None) == "exit_booked"]
    assert len(booked) == 1
    assert vars(booked[0]).get("quote_total") == BOOK_TOTAL
    assert vars(booked[0]).get("quote_total_source") == "venue"


async def test_a_foreign_fee_on_the_supplying_fetch_holds_after_one_fetch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R2 on the Q path: the one fetch that would supply the total finds a BTC fee -- HELD.

    FABRICATED BTC fee and no total. Pass 2 runs two minutes on, so only
    ruling A keeps it away. The hold line OMITS `quote_total`: the venue gave
    none and nothing was supplied. MUTATION: refuse at WARNING, or fetch again.
    """
    position = _booking_position()
    portfolio = _portfolio(position)
    client = _StubClient(
        {"BTCUSDT": [_filled_leg("BTCUSDT", filled_quote_quantity=None)]},
        trades={"777": _TERMINAL["foreign_fee"]},
    )
    ticks = iter([NOW, NOW + timedelta(minutes=2)])
    driver = _driver(portfolio, client, clock=lambda: next(ticks))

    with caplog.at_level(logging.DEBUG):
        await driver(_candle())
        await driver(_candle())

    assert client.settled == ["777"]
    lines = _held_lines(caplog)
    assert len(lines) == 1
    assert "quote_total" not in vars(lines[0])
    assert position.settlement_hold is True
    assert portfolio.ledger is None


def _cancelled_leg() -> Order:
    """The stop leg as the executor's close leaves it: CANCELED, nothing executed."""
    return Order(
        order_id="9",
        symbol="BTCUSDT",
        side=OrderSide.SELL,
        type=OrderType.STOP_LOSS,
        status=OrderStatus.CANCELED,
        quantity=BOOK_QTY,
        filled_quantity=Decimal("0"),
        stop_price=STOP,
        order_list_id=VENUE_LIST_ID,
        client_order_id=client_order_id("BTCUSDT", BAR, OrderListLeg.STOP_LOSS, generation=0),
    )


async def test_a_held_position_with_cancelled_legs_is_never_escalated(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """RULING A precedes classification: a held position never reaches the DIVERGED escalation.

    The executor-held shape -- its list cancelled by the close, nothing
    resting, the stop point-queried as CANCELED -- classifies DIVERGED with no
    fill, which escalates `exit_unbookable` at CRITICAL on EVERY pass for an
    unheld position (P30's measurement). Two due passes here, and none of it
    happens. MUTATION: drop ruling A's filter.
    """
    position = _booking_position()
    position.hold_settlement()
    sl = client_order_id("BTCUSDT", BAR, OrderListLeg.STOP_LOSS, generation=0)
    client = _StubClient({"BTCUSDT": []}, orders={sl: _cancelled_leg()})
    ticks = iter([NOW, NOW + timedelta(minutes=2)])
    driver = _driver(_portfolio(position), client, clock=lambda: next(ticks))

    with caplog.at_level(logging.DEBUG):
        await driver(_candle())
        await driver(_candle())

    assert [r for r in caplog.records if getattr(r, "event", None) == "exit_unbookable"] == []
    assert (client.asked, client.queried, client.settled) == ([], [], [])


async def test_the_driver_stores_nothing_across_passes() -> None:
    """M5e: the hold is on the POSITION; the driver's own attributes are untouched by it.

    MUTATION: remember the held symbol on the driver instead -- a new
    attribute, whatever else it still does.
    """
    portfolio = _portfolio(_booking_position())
    client = _StubClient(
        {"BTCUSDT": [_filled_leg("BTCUSDT")]}, trades={"777": _TERMINAL["foreign_fee"]}
    )
    driver = _driver(portfolio, client)
    before = set(vars(driver))

    await driver(_candle())

    assert portfolio.positions["BTCUSDT"].settlement_hold is True
    assert set(vars(driver)) == before


@pytest.mark.parametrize("refusal", ["foreign_fee", "non_sell"])
async def test_the_driver_hold_writes_unknown_over_a_trusted_state(
    refusal: str, caplog: pytest.LogCaptureFixture
) -> None:
    """PIN-5 at the driver: `_settle`'s hold writes `UNKNOWN` over a TRUSTED state.

    **A trusted state is UNREACHABLE at this site in production.** The
    resolver's verdicts are `UNKNOWN` or `DIVERGED` only, and
    `classify_protection`'s filled-leg branch returns `UNKNOWN`, so every
    pass writes an untrusted state before `_book_exits` hands `_settle` a
    fill. This test pins the write as DEFENCE IN DEPTH, per the project
    owner's ruling PIN-5, by driving `_settle` directly below the pass --
    precedent: `test_the_save_runs_when_a_later_position_raises`, which
    drives `_book_exits` the same way. MUTATION: delete the protection write
    from `hold_settlement`.
    """
    position = _booking_position().model_copy(update={"protection": ProtectionState.ACTIVE})
    portfolio = _portfolio(position)
    client = _StubClient({"BTCUSDT": []}, trades={"777": _TERMINAL[refusal]})
    fill = ExitFill(order_id="777", filled_quantity=BOOK_QTY, filled_quote_quantity=BOOK_TOTAL)
    driver = _driver(portfolio, client)
    assert position.protection is ProtectionState.ACTIVE

    with caplog.at_level(logging.DEBUG):
        result = await driver._settle("BTCUSDT", fill)

    assert result is None
    assert position.protection is ProtectionState.UNKNOWN
    assert position.settlement_hold is True
    lines = _held_lines(caplog)
    assert len(lines) == 1
    assert lines[0].levelno == logging.CRITICAL
    assert vars(lines[0]).get("cause") == _CAUSE[refusal]


# --------------------------------------------------------------------------
# P-3a + P-3b (M5l P93): a settlement that cannot be read is retried up to a
# limit and then HELD; an unpriced exit's failure lines say so
# --------------------------------------------------------------------------
_OWNERS_RESOLUTION_SENTENCE = (
    "A restart re-settles from the record: the boot books it if the fills now read, and "
    "otherwise refuses the boot (then use the release tool)."
)
_UNPRICED_CLAUSE = (
    "the venue gave no quote total for this exit, so its fills are the only source of one"
)
#: The three ways a settlement read fails and waiting can cure. FABRICATED.
_UNREADABLE: dict[str, list[Trade] | Exception] = {
    "transport": ExchangeConnectionError("timed out"),
    "no_fills": [],
    "short_fills": [_trade(quantity=Decimal("0.02000000"))],
}


class _Pass:
    """A clock the test moves by hand, two minutes a pass: past the one-minute dedup."""

    def __init__(self) -> None:
        self.passes = 0
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now

    def advance(self) -> None:
        self.passes += 1
        self.now = NOW + timedelta(minutes=2 * self.passes)


def _timeout_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event", None) == "settlement_timeout_held"]


def _failure_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if getattr(r, "event", None) in ("exit_settlement_deferred", "exit_book_refused")
    ]


@pytest.mark.parametrize("failure", ["transport", "no_fills", "short_fills"])
async def test_a_settlement_that_cannot_be_read_is_held_at_the_fifth_failed_pass(
    failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    """P-3b, the owner's P92-1 and P92-2: four retries, then HOLD with one CRITICAL.

    Parametrised over the three failures waiting can cure -- a transport error
    and the two shapes of an incomplete list -- so a count that skips either
    kind fails its row. Passes 1 to 4 keep the position unheld and say it at
    WARNING; pass 5 holds it and says it ONCE at CRITICAL, with no WARNING
    beside it; pass 6 makes no venue call at all (ruling A). MUTATIONS: the
    bound off by one (`>` for `>=`), a transport failure not counted, an
    incomplete list not counted, the hold without the CRITICAL, the CRITICAL
    without `hold_settlement`.
    """
    position = _booking_position()
    portfolio = _portfolio(position)
    client = _StubClient(
        {"BTCUSDT": [_filled_leg("BTCUSDT")]}, trades={"777": _UNREADABLE[failure]}
    )
    tick = _Pass()
    driver = _driver(portfolio, client, clock=tick)

    with caplog.at_level(logging.DEBUG):
        for expected in range(1, 5):
            await driver(_candle())
            assert position.failed_settlement_passes == expected
            assert position.settlement_hold is False
            assert len(_failure_lines(caplog)) == expected
            assert _timeout_lines(caplog) == []
            tick.advance()

        await driver(_candle())

        assert position.failed_settlement_passes == 5
        assert position.settlement_hold is True
        assert position.protection is ProtectionState.UNKNOWN
        assert len(_failure_lines(caplog)) == 4  # the fifth pass added no WARNING
        lines = _timeout_lines(caplog)
        assert len(lines) == 1  # asserted, never unpacked: a ValueError is a crash (M5i-115)
        assert lines[0].levelno == logging.CRITICAL
        assert client.settled == ["777"] * 5
        assert portfolio.positions["BTCUSDT"] is position
        assert portfolio.ledger is None
        asked, queried = list(client.asked), list(client.queried)

        tick.advance()
        await driver(_candle())

    assert client.asked == asked
    assert client.queried == queried
    assert client.settled == ["777"] * 5
    assert len(_timeout_lines(caplog)) == 1
    assert position.failed_settlement_passes == 5


async def test_the_timeout_critical_names_the_limit_and_ends_with_the_owners_sentence(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The CRITICAL's fields, read through `vars()` so an absent one is an assertion.

    A PRICED exit: `quote_total` is present, and the failure's own text is the
    `reason`. The resolution ends with the owner's sentence VERBATIM (P92-1).
    MUTATION: drop the sentence, the limit, or the quantity.
    """
    portfolio = _portfolio(_booking_position())
    client = _StubClient(
        {"BTCUSDT": [_filled_leg("BTCUSDT")]}, trades={"777": _UNREADABLE["transport"]}
    )
    tick = _Pass()
    driver = _driver(portfolio, client, clock=tick)

    with caplog.at_level(logging.DEBUG):
        for _ in range(5):
            await driver(_candle())
            tick.advance()

    lines = _timeout_lines(caplog)
    assert len(lines) == 1
    fields = vars(lines[0])
    assert fields.get("site") == "reconciliation"
    assert fields.get("order_id") == "777"
    assert fields.get("quantity") == BOOK_QTY
    assert fields.get("failed_passes") == 5
    assert fields.get("limit") == 5
    assert fields.get("quote_total") == BOOK_TOTAL
    assert "ExchangeConnectionError" in str(fields.get("reason"))
    assert _UNPRICED_CLAUSE not in str(fields.get("reason"))
    resolution = fields.get("resolution")
    assert isinstance(resolution, str)
    assert resolution.endswith(_OWNERS_RESOLUTION_SENTENCE)
    assert "DO NOT SELL IT BY HAND" in resolution


async def test_a_settlement_that_reads_before_the_limit_books_and_ignores_the_count() -> None:
    """Four failed passes, then a whole list: booked, the position gone, nothing held.

    MUTATION: hold on any failed pass at all, or never book once the count is
    non-zero.
    """
    position = _booking_position()
    portfolio = _portfolio(position)
    answers: dict[str, list[Trade] | Exception] = {"777": ExchangeConnectionError("timed out")}
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT")]}, trades=answers)
    tick = _Pass()
    driver = _driver(portfolio, client, clock=tick, persist_ledger=_RecordingWriter())

    for _ in range(4):
        await driver(_candle())
        tick.advance()
    assert position.failed_settlement_passes == 4
    answers["777"] = [_trade()]
    await driver(_candle())

    assert "BTCUSDT" not in portfolio.positions
    assert position.settlement_hold is False
    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == BOOK_EXACT


@pytest.mark.parametrize("failure", ["transport", "short_fills"])
@pytest.mark.parametrize("priced", [True, False], ids=["priced", "unpriced"])
async def test_an_unpriced_exits_failure_lines_say_the_venue_gave_no_total(
    failure: str, priced: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """P-3a, the owner's P92-5: a clause in BOTH failure lines when the fill was unpriced.

    The deferred line carries it in its message and the refusal in its
    `reason`; a priced exit's lines carry neither. The fifth pass's CRITICAL
    carries it in its `reason` and omits `quote_total`, as the hold line does.
    MUTATIONS: the clause always present (the priced rows fail), never present
    (the unpriced rows fail), or on one line only (one `failure` row fails).
    """
    quote = BOOK_TOTAL if priced else None
    portfolio = _portfolio(_booking_position())
    client = _StubClient(
        {"BTCUSDT": [_filled_leg("BTCUSDT", filled_quote_quantity=quote)]},
        trades={"777": _UNREADABLE[failure]},
    )
    tick = _Pass()
    driver = _driver(portfolio, client, clock=tick)

    with caplog.at_level(logging.DEBUG):
        await driver(_candle())
        failures = _failure_lines(caplog)
        assert len(failures) == 1
        text = failures[0].getMessage() + " " + str(vars(failures[0]).get("reason"))
        assert (_UNPRICED_CLAUSE in text) is (not priced)
        for _ in range(4):
            tick.advance()
            await driver(_candle())

    criticals = _timeout_lines(caplog)
    assert len(criticals) == 1
    fields = vars(criticals[0])
    assert (_UNPRICED_CLAUSE in str(fields.get("reason"))) is (not priced)
    assert ("quote_total" in fields) is priced


async def test_the_retry_count_is_on_the_position_and_the_driver_stores_nothing() -> None:
    """M5e and R2: the count is memory on `Position`, and the driver's own attributes do not move.

    Also pins that the count is NOT in the persisted record: `P-3b's retry
    count lives in memory and resets on restart`. MUTATION: remember the count
    on the driver instead, or add the field to the store's record.
    """
    from trading_bot.persistence import store

    position = _booking_position()
    portfolio = _portfolio(position)
    client = _StubClient(
        {"BTCUSDT": [_filled_leg("BTCUSDT")]}, trades={"777": _UNREADABLE["transport"]}
    )
    tick = _Pass()
    driver = _driver(portfolio, client, clock=tick)
    before = set(vars(driver))

    for _ in range(3):
        await driver(_candle())
        tick.advance()

    assert position.failed_settlement_passes == 3
    assert set(vars(driver)) == before
    assert "failed_settlement_passes" not in store.PositionRecord.model_fields
    assert _booking_position().failed_settlement_passes == 0


# --------------------------------------------------------------------------
# P-3h (M5l P93): the booking is computed from the entry's own quote total, and says so
# --------------------------------------------------------------------------
#: `BOOK_ENTRY_FILL x BOOK_QTY` to the cent: what the entry actually cost, as the
#: venue's own total would report it, at exponent -8.
BOOK_ENTRY_TOTAL = Decimal("1822.67849330")


async def test_a_booking_is_computed_from_the_entry_total_and_its_line_carries_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`exit total - entry total`, both the venue's: exponent -8, where the price route is -10.

    Equal in VALUE to `BOOK_EXACT`, so the exponent is what tells the routes
    apart. MUTATIONS: ignore the total (exponent -10), drop the field from the
    `exit_booked` line, or build the position without it.
    """
    assert BOOK_ENTRY_FILL * BOOK_QTY == BOOK_ENTRY_TOTAL  # the fixture is coherent
    position = _booking_position().model_copy(update={"entry_quote_total": BOOK_ENTRY_TOTAL})
    portfolio = _portfolio(position)
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT")]})

    with caplog.at_level(logging.INFO):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == BOOK_EXACT
    assert portfolio.ledger.realised_pnl.as_tuple().exponent == -8
    booked = [r for r in caplog.records if getattr(r, "event", None) == "exit_booked"]
    assert len(booked) == 1
    assert vars(booked[0]).get("entry_quote_total") == BOOK_ENTRY_TOTAL
    assert vars(booked[0]).get("realised") == BOOK_EXACT


async def test_a_booking_with_no_entry_total_uses_the_quotient_and_omits_the_field(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The fallback, unchanged: exponent -10, and the line OMITS the field (never `null`).

    MUTATION: write `entry_quote_total: None` for an absent total.
    """
    portfolio = _portfolio(_booking_position())
    client = _StubClient({"BTCUSDT": [_filled_leg("BTCUSDT")]})

    with caplog.at_level(logging.INFO):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == BOOK_EXACT
    assert portfolio.ledger.realised_pnl.as_tuple().exponent == -10
    booked = [r for r in caplog.records if getattr(r, "event", None) == "exit_booked"]
    assert len(booked) == 1
    assert "entry_quote_total" not in vars(booked[0])


# --------------------------------------------------------------------------
# M5o H1: a pending entry settlement is retried on the reconciliation pass
# --------------------------------------------------------------------------
ENTRY_ORDER_ID = "55"
#: The entry bought 0.001 BTC at 46,990.00: 46.99 quote against the 47.00 the position was
#: debited when its fills were unread (0.001 x the 47,000.00 limit), so a late settlement
#: credits back exactly 0.01.
PENDING_ESTIMATE = Decimal("47.0000000")
PENDING_QUOTE = Decimal("46.99000000")
WORKING_ID = client_order_id("BTCUSDT", BAR, OrderListLeg.WORKING, generation=0)


def _pending_entry(symbol: str = "BTCUSDT", *, attempts: int = 3) -> Position:
    """An entry that filled and whose fills the dispatch could not read (M5o H1)."""
    position = _position(symbol)
    position.entry_settlement = EntrySettlementState.PENDING_SETTLEMENT
    position.entry_settlement_attempts = attempts
    position.entry_debit_estimate = PENDING_ESTIMATE
    return position


def _entry_order(symbol: str = "BTCUSDT") -> Order:
    return Order(
        order_id=ENTRY_ORDER_ID,
        symbol=symbol,
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        status=OrderStatus.FILLED,
        quantity=QTY,
        filled_quantity=QTY,
        client_order_id=WORKING_ID,
    )


def _entry_trade(*, quote: Decimal = PENDING_QUOTE, asset: str = "BTC") -> Trade:
    return Trade(
        trade_id="9",
        order_id=ENTRY_ORDER_ID,
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        quantity=QTY,
        price=Decimal("46990.00"),
        quote_quantity=quote,
        fee=Fee(amount=Decimal("0.00000000"), asset=asset),
        filled_at=NOW,
    )


def _entry_client(
    *, trades: list[Trade] | Exception | None = None, books: dict[str, list[Order]] | None = None
) -> _StubClient:
    return _StubClient(
        books if books is not None else {"BTCUSDT": [_order("BTCUSDT", OrderListLeg.STOP_LOSS)]},
        {WORKING_ID: _entry_order()},
        trades={ENTRY_ORDER_ID: [_entry_trade()] if trades is None else trades},
    )


def _ledgered(*positions: Position) -> Portfolio:
    portfolio = _portfolio(*positions)
    portfolio.free_quote = Decimal("9953.00")
    portfolio.ledger = Ledger(realised_pnl=Decimal("1.0"), pnl_date=NOW.date(), trades_count=1)
    return portfolio


def _entry_events(caplog: pytest.LogCaptureFixture, event: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event", None) == event]


async def test_a_pending_entry_is_settled_on_the_next_pass_and_the_debit_trued_up(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The cure: one `get_order`, one `get_my_trades`, the cost basis lands, the balance is trued up.

    9953.00 + 47.0000000 - 46.99000000 = 9953.01 exactly. MUTATION: skip the retry; settle
    without calling `complete_entry_settlement` (the position stays pending); credit the
    wrong sign. Persisted through the ledger writer, once, because a ledger exists.
    """
    position = _pending_entry()
    portfolio = _ledgered(position)
    client = _entry_client()
    writer = _RecordingWriter()

    with caplog.at_level(logging.INFO):
        await _driver(portfolio, client, persist_ledger=writer)(_candle())

    assert position.entry_settlement is EntrySettlementState.SETTLED
    assert position.entry_quote_total == PENDING_QUOTE
    assert position.entry_fill_price == Decimal("46990")
    assert position.entry_debit_estimate is None
    assert portfolio.free_quote == Decimal("9953.01")
    assert client.settled == [ENTRY_ORDER_ID]
    assert WORKING_ID in client.queried
    assert len(writer.calls) == 1
    (line,) = _entry_events(caplog, "entry_settled_late")
    assert vars(line).get("failed_attempts") == 3


async def test_a_late_settlement_records_a_quote_fee_and_trues_the_debit_up_against_it() -> None:
    """M5o P168 (H3, R-OE): the late settlement's fee reaches the position and the balance.

    The same fixture with a `0.01` USDT commission: 9953.00 + 47.00 - (46.99 + 0.01) = 9953.00,
    where the fee-less run credits 9953.01. MUTATION: true up against the total alone; drop
    `position.entry_fees = settlement.fees`.
    """
    position = _pending_entry()
    portfolio = _ledgered(position)
    fee = Fee(amount=Decimal("0.01000000"), asset="USDT")
    trade = _entry_trade().model_copy(update={"fee": fee})
    client = _entry_client(trades=[trade])

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    assert position.entry_settlement is EntrySettlementState.SETTLED
    assert position.entry_fees == (fee,)
    assert portfolio.free_quote == Decimal("9953.00")


async def test_a_failed_retry_counts_the_attempt_and_stays_pending(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The failure is counted on the position (and so persisted), not swallowed silently.

    MUTATION: do not increment; clear the pending state on a failure (which would stop
    retrying and leave a position with no cost basis that nothing is waiting on).
    """
    position = _pending_entry(attempts=3)
    portfolio = _ledgered(position)
    client = _entry_client(trades=ExchangeConnectionError("reset"))
    writer = _RecordingWriter()

    with caplog.at_level(logging.INFO):
        await _driver(portfolio, client, persist_ledger=writer)(_candle())

    assert position.entry_settlement is EntrySettlementState.PENDING_SETTLEMENT
    assert position.entry_settlement_attempts == 4
    assert portfolio.free_quote == Decimal("9953.00")
    (line,) = _entry_events(caplog, "entry_settlement_retry_failed")
    assert vars(line).get("failed_attempts") == 4
    assert len(writer.calls) == 1  # the counted attempt is persisted


async def test_the_attempt_ceiling_stops_the_retry_and_says_so_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Three executor attempts plus five passes is eight: at 8 the driver stops, CRITICAL once.

    The position is at 7, fails to 8 (the CRITICAL), and the next pass makes no call at all.
    MUTATION: no ceiling (retried for ever); the CRITICAL on every pass at the ceiling.
    """
    position = _pending_entry(attempts=7)
    portfolio = _ledgered(position)
    client = _entry_client(trades=ExchangeConnectionError("reset"))
    # AN ADVANCING CLOCK, AND IT IS WHAT MAKES THE LATER PASSES REAL. The driver's default
    # clock here is the constant `NOW`; after the first pass the position's stamp equals it,
    # `_is_due` asks `now - stamp > interval`, and the position is never visited again -- so
    # the "no further call" assertions below held vacuously and survived a mutation that
    # deleted the ceiling (the M5o survey's q14, `M5o-061`). Two minutes a pass against a
    # one-minute dedup interval makes every pass due.
    ticks = iter(NOW + timedelta(minutes=2 * n) for n in range(10))
    driver = _driver(
        portfolio, client, persist_ledger=_RecordingWriter(), clock=lambda: next(ticks)
    )

    with caplog.at_level(logging.INFO):
        await driver(_candle())
        asked_after_first = len(client.queried)
        await driver(_candle())
        await driver(_candle())

    assert position.entry_settlement_attempts == 8
    assert len(_entry_events(caplog, "entry_settlement_abandoned")) == 1
    assert len(_entry_events(caplog, "entry_settlement_retry_failed")) == 1
    # the later passes re-read the book (the stamp) but never the entry
    assert client.queried.count(WORKING_ID) == 1
    assert asked_after_first >= 1


def _pending_entry_with_a_part(*, attempts: int) -> Position:
    """A pending entry of QTY that sold a quarter of itself while its cost was unknown (R-OH-2 (1))."""
    position = _pending_entry(attempts=attempts)
    position.record_pending_part(
        order_id="777", quantity=Decimal("0.00025000"), net_quote=Decimal("11.50000000")
    )
    return position


async def test_a_pending_part_completes_when_the_entry_settles_on_a_later_pass(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """FIXTURE H5c-2 at the driver: the entry read books the part's figure in the same step.

    The entry bought 0.001 for 46.99; the part, 0.00025 for a net 11.50, has share
    46.99 x 0.00025 / 0.001 = 11.7475 and realises -0.2475; the ledger started at 1.0, so it reads
    0.7525. The settlement is for the quantity BOUGHT (0.001) though the position holds 0.00075.
    MUTATION: do not complete the parts after the settlement; compare the settlement with
    `quantity` (the pass counts a failed attempt and the part waits for ever).
    """
    position = _pending_entry_with_a_part(attempts=3)
    portfolio = _ledgered(position)
    client = _entry_client()

    with caplog.at_level(logging.INFO):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    assert position.entry_settlement is EntrySettlementState.SETTLED
    assert position.pending_parts == ()
    assert position.exited_cost == Decimal("11.74750000")
    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == Decimal("0.75250000")
    completed = _entry_events(caplog, "exit_pending_part_completed")
    assert len(completed) == 1
    line = completed[0]
    assert vars(line).get("realised") == Decimal("-0.24750000")
    assert vars(line).get("allocated_cost") == Decimal("11.74750000")


async def test_the_ceiling_with_a_pending_part_holds_the_position_with_one_critical(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R-OH-2 (1): *"after the bound, one CRITICAL and the record is held, never dropped"*.

    The position is at 7 attempts, fails to 8: ONE `CRITICAL` naming the pending part, the
    position held, the part still pending and its cash still in the balance, and the next pass
    makes no call. The generic abandonment line ("stays protected") is NOT emitted: it would be
    false for a position that sold part of itself. MUTATION: no hold; the generic line; the
    CRITICAL on every pass; delete the part.
    """
    position = _pending_entry_with_a_part(attempts=7)
    portfolio = _ledgered(position)
    client = _entry_client(trades=ExchangeConnectionError("reset"))
    ticks = iter(NOW + timedelta(minutes=2 * n) for n in range(10))
    driver = _driver(
        portfolio, client, persist_ledger=_RecordingWriter(), clock=lambda: next(ticks)
    )

    with caplog.at_level(logging.INFO):
        await driver(_candle())
        await driver(_candle())

    critical = _entry_events(caplog, "close_booking_abandoned")
    assert len(critical) == 1
    assert critical[0].levelno == logging.CRITICAL
    assert vars(critical[0]).get("pending_parts") == 1
    assert vars(critical[0]).get("pending_quantity") == Decimal("0.00025000")
    assert _entry_events(caplog, "entry_settlement_abandoned") == []
    assert position.settlement_hold is True
    assert [p.order_id for p in position.pending_parts] == ["777"]
    assert portfolio.positions["BTCUSDT"] is position
    assert client.queried.count(WORKING_ID) == 1  # the later pass made no entry read


async def test_the_retry_spends_only_the_calls_the_pass_left_of_its_cap() -> None:
    """Two positions, a cap of 3: the enumeration takes 2, so 1 is spare and a retry needs 2.

    Nothing is retried and no attempt is counted. This is the pin on `M5o-040`'s
    construction: the coherence term `calls x T_recon` is unchanged because the retry
    only spends what the pass left. MUTATION: ignore `spare`, or count a deferred
    position as an attempt.
    """
    btc = _pending_entry("BTCUSDT")
    eth = _pending_entry("ETHUSDT")
    portfolio = _ledgered(btc, eth)
    client = _StubClient(
        {
            "BTCUSDT": [_order("BTCUSDT", OrderListLeg.STOP_LOSS)],
            "ETHUSDT": [_order("ETHUSDT", OrderListLeg.STOP_LOSS)],
        },
        {},
        trades={},
    )

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    assert client.settled == []
    assert WORKING_ID not in client.queried
    assert (btc.entry_settlement_attempts, eth.entry_settlement_attempts) == (3, 3)


async def test_a_settled_position_is_never_retried() -> None:
    """The default state asks the venue nothing: every existing pass is unchanged by H1."""
    portfolio = _ledgered(_position("BTCUSDT"))
    client = _StubClient({"BTCUSDT": [_order("BTCUSDT", OrderListLeg.STOP_LOSS)]})

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    assert client.settled == []
    assert client.queried == []


async def test_a_cost_basis_cured_on_a_pass_books_an_exit_that_filled_on_the_same_pass() -> None:
    """U13's chain closed from the other end: settle first, then book.

    The position's entry fills were unread, and its stop leg FILLED. Without the retry
    the booking is refused (`NO_COST_BASIS`) and the trade is unbooked; with it, the pass
    reads the entry, then books the exit net of the cost basis it just learned.
    MUTATION: run the retry after `_book_exits`.
    """
    position = _booking_position(entry_fill_price=None)
    position.entry_settlement = EntrySettlementState.PENDING_SETTLEMENT
    position.entry_settlement_attempts = 3
    entry_quote = BOOK_QTY * BOOK_ENTRY_FILL
    position.entry_debit_estimate = BOOK_QTY * BOOK_ENTRY_LIMIT
    portfolio = _portfolio(position)
    portfolio.free_quote = Decimal("9000")
    entry = Order(
        order_id=ENTRY_ORDER_ID,
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        status=OrderStatus.FILLED,
        quantity=BOOK_QTY,
        filled_quantity=BOOK_QTY,
        client_order_id=WORKING_ID,
    )
    entry_trade = _entry_trade(quote=entry_quote).model_copy(update={"quantity": BOOK_QTY})
    client = _StubClient(
        {"BTCUSDT": [_filled_leg("BTCUSDT")]},
        {WORKING_ID: entry},
        trades={ENTRY_ORDER_ID: [entry_trade]},
    )

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    assert "BTCUSDT" not in portfolio.positions  # booked and gone
    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == BOOK_EXACT
    assert client.settled[0] == ENTRY_ORDER_ID  # the entry was read BEFORE the exit's fills


# --------------------------------------------------------------------------
# M5o H2 (R-OG): a SALE owed to the books is serviced by the entry's settlement
# --------------------------------------------------------------------------
#: The sale a position was owed: 0.001 BTC sold for 47.50, the venue's own total, no fee.
OWED_TOTAL = Decimal("47.50000000")


def _owed_position(symbol: str = "BTCUSDT", *, attempts: int = 0) -> Position:
    """A position that was SOLD while its cost basis was unknown: it carries the sale."""
    position = _pending_entry(symbol, attempts=attempts)
    position.entry_debit_estimate = None
    position.pending_booking = PendingBooking(
        order_id="777",
        quantity=QTY,
        quote_total=OWED_TOTAL,
        total_source="venue",
        settlement=SaleSettlement(
            fee=Fee(amount=Decimal("0.00000000"), asset="USDT"), filled_at=NOW, fill_count=1
        ),
    )
    return position


async def test_a5_a_forced_close_that_sold_less_than_bought_books_once_its_entry_settles(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """M5o P172 step 3(a), fixture A5 of section 134, in this module's numbers.

    The position bought 0.001 for 46.99 and a forced close with held unknown sold 0.00099 (the
    free base, floored to the lot step) for 46.53, recorded as a pending booking. The entry then
    settles with a base fee of 0.000005, so held is floor(0.000995) = 0.00099: the sale equals held
    and the booking completes, **once**. Realised 46.53 - 46.99 = **-0.46**, the ledger 1.0 - 0.46
    = 0.54, the proceeds credited once (9953.00 + 46.53 = 9999.53). **THIS TEST HOLDS THE SUM AND
    NOT THE HELD FIGURE, DECLARED**: `complete_pending_booking` has no quantity check, so no
    mutation of held moves it; its mutations are the booking's own (credit twice, book from the
    requested entry price), which the neighbouring test in this module already kills.
    """
    position = _pending_entry()
    position.entry_debit_estimate = None
    position.record_sale_intent(Decimal("0.00099000"))
    position.pending_booking = PendingBooking(
        order_id="777",
        quantity=Decimal("0.00099000"),
        quote_total=Decimal("46.53000000"),
        total_source="venue",
        settlement=SaleSettlement(
            fee=Fee(amount=Decimal("0.00000000"), asset="USDT"), filled_at=NOW, fill_count=1
        ),
    )
    portfolio = _ledgered(position)
    portfolio.lot_steps = {"BTCUSDT": Decimal("0.00001000")}
    based = _entry_trade().model_copy(
        update={"fee": Fee(amount=Decimal("0.00000500"), asset="BTC")}
    )
    client = _entry_client(trades=[based])

    with caplog.at_level(logging.INFO):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    assert "BTCUSDT" not in portfolio.positions
    assert portfolio.free_quote == Decimal("9999.53000000")
    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == Decimal("0.54000000")
    lines = _entry_events(caplog, "close_booked")
    assert len(lines) == 1
    assert vars(lines[0]).get("realised") == Decimal("-0.46000000")


async def test_a3_a_stop_fill_short_of_held_books_its_part_and_leaves_the_remainder() -> None:
    """M5o P172 step 3(a), fixture A3 of section 134, the driver's half, in this module's numbers.

    Bought 0.0123 for 984.00, held 0.01229, legs requested for 0.01228. The stop FILLS 0.01228
    for 957.84 (the stub's settlement carries a zero fee, so the part realises
    957.84 - 982.4 = **-24.56**; the fee's netting is pinned by the executor's half of A3). The fill
    is complete against its own request and PARTIAL against held, so it books as a part: the position
    keeps 0.00002 bought-less-sold, 0.00001 sellable. MUTATION: judge completeness against the bought
    quantity (survey `i7`), which reads the fill as the whole position and closes it.
    """
    position = _booking_position()
    position.quantity = Decimal("0.01230000")
    position.entry_fill_price = Decimal("80000.00")
    position.entry_quote_total = Decimal("984.00")
    position.protective_quantity = Decimal("0.01228000")
    position.record_held(Decimal("0.01229000"), Decimal("0"))
    portfolio = _portfolio(position)
    leg = _filled_leg(
        "BTCUSDT",
        filled_quantity=Decimal("0.01228000"),
        filled_quote_quantity=Decimal("957.84000000"),
    ).model_copy(update={"quantity": Decimal("0.01228000")})
    client = _StubClient({"BTCUSDT": [leg]})

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    kept = portfolio.positions.get("BTCUSDT")
    assert kept is not None
    assert kept.exited_quantity == Decimal("0.01228000")
    assert kept.quantity == Decimal("0.00002000")
    assert kept.sellable_quantity == Decimal("0.00001000")
    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == Decimal("-24.56000000")


async def test_a_pending_booking_books_on_the_pass_its_entry_settles_and_not_before(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """F2: the read FAILS on one bar, SUCCEEDS on the next, and the realised figure is exact.

    47.50000000 - 46.99000000 - 0.00000000 = 0.51000000, and it lands on the ledger's 1.0
    to make 1.51000000. The first bar counts the failure and books NOTHING; the second
    books through `close_position`, credits the proceeds once, and the position is gone.
    MUTATION: book on the failed bar; skip `complete_pending_booking` after the entry
    settles; credit the proceeds twice; compute the realised figure from the requested
    entry price.
    """
    position = _owed_position()
    portfolio = _ledgered(position)
    writer = _RecordingWriter()

    failing = _entry_client(trades=ExchangeConnectionError("reset"))
    with caplog.at_level(logging.INFO):
        await _driver(portfolio, failing, persist_ledger=writer)(_candle())

    assert position.entry_settlement_attempts == 1
    assert position.pending_booking is not None
    assert "BTCUSDT" in portfolio.positions
    assert portfolio.free_quote == Decimal("9953.00")
    assert portfolio.ledger is not None and portfolio.ledger.realised_pnl == Decimal("1.0")
    assert _entry_events(caplog, "close_booked") == []
    # A pending booking is NOT reconciled: no enumeration of the open orders at all.
    assert failing.asked == []

    caplog.clear()
    working = _entry_client()
    with caplog.at_level(logging.INFO):
        await _driver(portfolio, working, persist_ledger=writer)(_candle())

    assert "BTCUSDT" not in portfolio.positions
    assert portfolio.free_quote == Decimal("10000.50000000")
    assert portfolio.ledger.realised_pnl == Decimal("1.51000000")
    assert portfolio.ledger.trades_count == 2
    lines = _entry_events(caplog, "close_booked")
    assert len(lines) == 1, "the sale was not booked exactly once"
    fields = vars(lines[0])
    assert fields.get("realised") == Decimal("0.51000000")
    assert fields.get("quote_total") == OWED_TOTAL
    assert fields.get("quote_total_source") == "venue"
    assert fields.get("entry_quote_total") == PENDING_QUOTE
    assert fields.get("booked_after_pending") is True
    assert fields.get("order_id") == "777"
    assert len(writer.calls) == 2  # the counted failure, then the booking


async def test_the_pending_booking_line_names_the_entry_fee_it_was_booked_net_of(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """PIN (P169, H4's first code commit): `_book_pending`'s `close_booked` line carries the fee fields.

    The sale owed was 47.50; the entry settles at 46.99 with a 0.01 USDT commission, so the booking
    is 47.50 - (46.99 + 0.01) = **0.50** and the line says so: `entry_fees` names the asset beside
    the amount and `entry_fee_quote` is the part the ledger netted. MUTATION: drop the fee fields
    from the line (survey `s18`: no test read them), or drop the fee from the cost.
    """
    position = _owed_position()
    portfolio = _ledgered(position)
    fee = Fee(amount=Decimal("0.01000000"), asset="USDT")
    client = _entry_client(trades=[_entry_trade().model_copy(update={"fee": fee})])

    with caplog.at_level(logging.INFO):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    lines = _entry_events(caplog, "close_booked")
    assert len(lines) == 1, "the sale was not booked exactly once"
    fields = vars(lines[0])
    assert fields.get("realised") == Decimal("0.50000000")
    assert fields.get("booked_after_pending") is True
    assert fields.get("entry_fees") == "USDT=0.01000000"
    assert fields.get("entry_fee_quote") == Decimal("0.01000000")
    assert "entry_fee_unrecorded" not in fields


def test_the_driver_holds_no_commission_book_so_no_dispatch_path_awaits_a_refresh() -> None:
    """M5o P171 (R-OI-1 (2)): *"any dispatch path awaiting it is a defect"*, pinned structurally.

    **OVERTURNED BY R-OI-1 (2), quoted.** The three tests that stood here
    (`test_the_driver_refreshes_the_commission_rates_once_per_call_before_its_pass`,
    `test_a_book_that_raises_cannot_stop_the_reconciliation_pass` and
    `test_a_driver_without_a_book_refreshes_nothing`) encoded the refresh hosted on the driver's
    candle handler, which the ruling makes a defect: the refresh runs only on the timer task. Old
    assertions, in the order named: `book.refreshes == 1` and `order[:2] == ["refresh", "clock"]`;
    `order[:2] == ["refresh", "clock"]` with a `commission_refresh` phase failure line;
    `order[:1] == ["clock"]` for a driver built with no book.

    MUTATION: give the driver its `commission_rates` argument back.
    """
    import inspect

    parameters = inspect.signature(ReconciliationDriver.__init__).parameters

    assert "commission_rates" not in parameters
    assert not hasattr(_driver(_portfolio(), _StubClient()), "_commission_rates")


async def test_the_attempt_ceiling_holds_a_pending_booking_with_one_critical_and_deletes_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """F3: a persistent failure raises ONE CRITICAL at the ceiling and the record is HELD.

    The count restarts at the sale and the ceiling is `ENTRY_SETTLEMENT_ATTEMPT_LIMIT` (8): at
    7 this failure makes it 8 (the CRITICAL); the next bar makes NO call and says nothing more,
    and the position, its booking and its entry are exactly as they were. MUTATION: no ceiling
    (retried for ever); the CRITICAL on every bar at the ceiling; drop the position or its
    booking at the ceiling.
    """
    position = _owed_position(attempts=7)
    portfolio = _ledgered(position)
    failing = _entry_client(trades=ExchangeConnectionError("reset"))

    with caplog.at_level(logging.INFO):
        await _driver(portfolio, failing, persist_ledger=_RecordingWriter())(_candle())

    assert position.entry_settlement_attempts == 8
    critical = _entry_events(caplog, "close_booking_abandoned")
    assert len(critical) == 1
    assert critical[0].levelno == logging.CRITICAL
    fields = vars(critical[0])
    assert fields.get("owed_quote_total") == OWED_TOTAL
    assert fields.get("owed_quote_total_source") == "venue"
    assert fields.get("limit") == 8
    resolution = fields.get("resolution")
    assert isinstance(resolution, str)
    assert "DO NOT SELL IT BY HAND" in resolution
    # The old abandonment line is NOT the one a sold position gets.
    assert _entry_events(caplog, "entry_settlement_abandoned") == []

    caplog.clear()
    settled_before = list(failing.settled)
    with caplog.at_level(logging.INFO):
        await _driver(portfolio, failing, persist_ledger=_RecordingWriter())(_candle())

    assert failing.settled == settled_before  # no call at the ceiling
    assert _entry_events(caplog, "close_booking_abandoned") == []
    # HELD, never deleted: counted, sold, still owing its booking.
    assert portfolio.positions["BTCUSDT"] is position
    assert position.pending_booking is not None
    assert position.entry_settlement is EntrySettlementState.PENDING_SETTLEMENT
    assert portfolio.free_quote == Decimal("9953.00")


async def test_a_pending_booking_is_read_on_its_own_symbols_bar_and_on_no_other() -> None:
    """The cadence is the symbol's own timeframe, with no state held in the driver.

    MUTATION: service it on any pair's bar (the other pair's bar would spend two calls on
    a position that has not had a new bar), or drop the symbol test and never service it.
    """
    position = _owed_position()
    portfolio = _ledgered(position)
    client = _entry_client()

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle("ETHUSDT"))

    assert client.settled == []  # a bar of another pair: nothing was read
    assert position.pending_booking is not None

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle("BTCUSDT"))

    assert client.settled == [ENTRY_ORDER_ID]
    assert "BTCUSDT" not in portfolio.positions


async def test_two_pending_bookings_on_two_pairs_are_each_booked_on_their_own_bar() -> None:
    """F8: BTCUSDT and ETHUSDT both owe a sale; each books on its own bar, and not the other's.

    The ledger carries both realised figures, exactly. MUTATION: book both on the first
    bar; key the retry on the first position found; book the second pair's sale with the
    first pair's entry total.
    """
    btc = _owed_position("BTCUSDT")
    eth = _owed_position("ETHUSDT")
    portfolio = _ledgered(btc, eth)
    eth_working = client_order_id("ETHUSDT", BAR, OrderListLeg.WORKING, generation=0)
    eth_entry = _entry_order("ETHUSDT").model_copy(
        update={"order_id": "56", "client_order_id": eth_working}
    )
    eth_trade = _entry_trade(quote=Decimal("46.50000000"), asset="ETH").model_copy(
        update={"order_id": "56", "symbol": "ETHUSDT", "trade_id": "10"}
    )
    client = _StubClient(
        {},
        {WORKING_ID: _entry_order(), eth_working: eth_entry},
        trades={ENTRY_ORDER_ID: [_entry_trade()], "56": [eth_trade]},
    )

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle("BTCUSDT"))

    assert client.settled == [ENTRY_ORDER_ID]
    assert "BTCUSDT" not in portfolio.positions
    assert "ETHUSDT" in portfolio.positions  # its own bar has not come

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle("ETHUSDT"))

    assert client.settled == [ENTRY_ORDER_ID, "56"]
    assert "ETHUSDT" not in portfolio.positions
    assert portfolio.ledger is not None
    # 1.0 + (47.50 - 46.99) + (47.50 - 46.50), each at the venue's exponent.
    assert portfolio.ledger.realised_pnl == Decimal("2.51000000")
    assert portfolio.ledger.trades_count == 3


async def test_a_pending_booking_is_never_enumerated_or_stamped_by_the_reconciliation_pass() -> (
    None
):
    """The position is SOLD and its legs are cancelled: reading them would only mislead.

    An unheld neighbour is reconciled on the same bar (one enumeration, its own symbol) and the
    owed position is not enumerated, not classified and not stamped, so its stamp ages and
    `POSITION_STALE` can refuse entries while a booking is owed. MUTATION: drop the
    `pending_booking is None` filter from the due set (the `DIVERGED` verdict then re-stamps it
    every bar, hiding the owed sale).
    """
    owed = _owed_position("BTCUSDT")
    neighbour = _position("ETHUSDT")
    portfolio = _ledgered(owed, neighbour)
    client = _StubClient({"ETHUSDT": [_order("ETHUSDT", OrderListLeg.STOP_LOSS)]})

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle("ETHUSDT"))

    assert client.asked == ["ETHUSDT"]
    assert owed.last_reconciled_at is None
    assert owed.protection is ProtectionState.UNKNOWN
    assert owed.pending_booking is not None
    assert neighbour.last_reconciled_at == NOW


async def test_a_pending_booking_is_serviced_on_a_bar_where_a_neighbour_is_also_reconciled() -> (
    None
):
    """The service has TWO entrances, and the second runs after the pass and the entry retries.

    BTCUSDT owes a booking and ETHUSDT is an ordinary due position, so the pass is not empty on
    BTCUSDT's own bar; the sale is still booked from what the pass left of its calls. MUTATION:
    drop the service call from the non-empty path (the empty-pass entrance alone then books
    only when every position is owed, and a neighbour starves a sale forever).
    """
    owed = _owed_position("BTCUSDT")
    neighbour = _position("ETHUSDT")
    portfolio = _ledgered(owed, neighbour)
    client = _StubClient(
        {"ETHUSDT": [_order("ETHUSDT", OrderListLeg.STOP_LOSS)]},
        {WORKING_ID: _entry_order()},
        trades={ENTRY_ORDER_ID: [_entry_trade()]},
    )

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle("BTCUSDT"))

    assert client.asked == ["ETHUSDT"]  # the neighbour was reconciled on this bar
    assert client.settled == [ENTRY_ORDER_ID]
    assert "BTCUSDT" not in portfolio.positions  # and the sale was booked beside it


async def test_a_pending_booking_spends_only_what_the_pass_left(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The service takes the spare calls and no more: a budget of one call reads nothing.

    A settlement costs two calls (`get_order` and `get_my_trades`). MUTATION: ignore the
    spare and read anyway; or count one call per settlement.
    """
    position = _owed_position()
    portfolio = _ledgered(position)
    client = _entry_client()
    one_call = ReconciliationBudget(
        dedup_interval=timedelta(minutes=1), max_calls=1, timeout_s=3.0, attempts=1
    )

    await _driver(portfolio, client, budget=one_call, persist_ledger=_RecordingWriter())(_candle())

    assert client.settled == [] and client.queried == []
    assert position.entry_settlement_attempts == 0  # not counted: nothing was tried
    assert position.pending_booking is not None


# --------------------------------------------------------------------------
# M5o H2b (R-OG-1 a): a SALE whose own fills are unread is settled by its own order id
# --------------------------------------------------------------------------
SALE_ORDER_ID = "777"


def _unmeasured_owed(
    *,
    entry_settled: bool,
    sale_attempts: int = 0,
    entry_attempts: int = 0,
    venue_total: Decimal | None = OWED_TOTAL,
) -> Position:
    """A position SOLD whose sale's fills are unread (`settlement is None`), as the booking is."""
    position = _owed_position(attempts=entry_attempts)
    position.pending_booking = PendingBooking(
        order_id=SALE_ORDER_ID,
        quantity=QTY,
        quote_total=venue_total,
        total_source=None if venue_total is None else "venue",
        settlement=None,
    )
    position.sale_settlement_attempts = sale_attempts
    if entry_settled:
        position.entry_settlement = EntrySettlementState.SETTLED
        position.entry_quote_total = PENDING_QUOTE
        position.entry_fill_price = Decimal("46990")
    return position


def _sale_trade(
    *, quote: Decimal = OWED_TOTAL, fee_asset: str = "USDT", side: OrderSide = OrderSide.SELL
) -> Trade:
    return Trade(
        trade_id="31",
        order_id=SALE_ORDER_ID,
        symbol="BTCUSDT",
        side=side,
        quantity=QTY,
        price=Decimal("47500.00"),
        quote_quantity=quote,
        fee=Fee(amount=Decimal("0.00000000"), asset=fee_asset),
        filled_at=NOW,
    )


def _both_client(
    *, sale: list[Trade] | Exception | None = None, entry: list[Trade] | Exception | None = None
) -> _StubClient:
    return _StubClient(
        {},
        {WORKING_ID: _entry_order()},
        trades={
            SALE_ORDER_ID: [_sale_trade()] if sale is None else sale,
            ENTRY_ORDER_ID: [_entry_trade()] if entry is None else entry,
        },
    )


async def test_a_sale_whose_fills_were_unreadable_is_read_on_a_later_bar_and_booked_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """G1 (driver half): the sale's fills fail on one bar, read on the next, and it books ONCE.

    The entry is already measured, so the sale leg is the only thing the booking waits for.
    47.50 - 46.99 - 0 = 0.51 on the ledger's 1.0, credited once. The first bar counts one
    failed attempt on the SALE leg, calls nothing but the sale's order id, books nothing and
    leaves the entry counter alone. MUTATION: read the sale by the entry's order id; book on
    the failed bar; leave the booking unmeasured after a read; count on the entry counter.
    """
    position = _unmeasured_owed(entry_settled=True)
    portfolio = _ledgered(position)
    writer = _RecordingWriter()

    failing = _both_client(sale=ExchangeConnectionError("reset"))
    with caplog.at_level(logging.INFO):
        await _driver(portfolio, failing, persist_ledger=writer)(_candle())

    assert failing.settled == [SALE_ORDER_ID]
    assert position.sale_settlement_attempts == 1
    assert position.entry_settlement_attempts == 0
    assert position.pending_booking is not None and not position.pending_booking.measured
    assert "BTCUSDT" in portfolio.positions
    assert _entry_events(caplog, "close_booked") == []
    assert len(_entry_events(caplog, "sale_settlement_retry_failed")) == 1

    caplog.clear()
    working = _both_client()
    with caplog.at_level(logging.INFO):
        await _driver(portfolio, working, persist_ledger=writer)(_candle())

    assert working.settled == [SALE_ORDER_ID]
    assert "BTCUSDT" not in portfolio.positions
    assert portfolio.free_quote == Decimal("10000.50")
    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == Decimal("1.51000000")
    assert portfolio.ledger.trades_count == 2
    lines = _entry_events(caplog, "close_booked")
    assert len(lines) == 1, "the sale was not booked exactly once"
    fields = vars(lines[0])
    assert fields.get("realised") == Decimal("0.51000000")
    assert fields.get("quote_total") == OWED_TOTAL
    assert fields.get("quote_total_source") == "venue"
    assert fields.get("booked_after_pending") is True
    assert len(_entry_events(caplog, "sale_settled_late")) == 1

    caplog.clear()
    with caplog.at_level(logging.INFO):
        await _driver(portfolio, working, persist_ledger=writer)(_candle())
    assert _entry_events(caplog, "close_booked") == []  # nothing to book twice
    assert portfolio.ledger.trades_count == 2


async def test_both_legs_unreadable_then_each_read_on_a_different_pass_books_once_after_both(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """G2: the sale and the entry both fail, then the sale reads, then the entry reads.

    Bar 1 counts one failure on EACH leg. Bar 2 reads the sale and still fails the entry:
    the booking is measured on one leg and NOTHING is booked, though the sale is known.
    Bar 3 reads the entry and books once, exactly, with the ledger and the balance moved
    once. MUTATION: book as soon as the sale is measured; book when the entry settles
    without the sale; count both failures on one counter; book on each leg's read.
    """
    position = _unmeasured_owed(entry_settled=False, entry_attempts=0)
    portfolio = _ledgered(position)
    writer = _RecordingWriter()
    down = ExchangeConnectionError("reset")

    with caplog.at_level(logging.INFO):
        first = _both_client(sale=down, entry=down)
        await _driver(portfolio, first, persist_ledger=writer)(_candle())
    assert first.settled == [SALE_ORDER_ID, ENTRY_ORDER_ID]
    assert position.sale_settlement_attempts == 1
    assert position.entry_settlement_attempts == 1

    with caplog.at_level(logging.INFO):
        second = _both_client(entry=down)
        await _driver(portfolio, second, persist_ledger=writer)(_candle())
    assert position.pending_booking is not None and position.pending_booking.measured
    assert position.entry_settlement is EntrySettlementState.PENDING_SETTLEMENT
    assert position.entry_settlement_attempts == 2
    assert "BTCUSDT" in portfolio.positions
    assert _entry_events(caplog, "close_booked") == []
    assert portfolio.free_quote == Decimal("9953.00")
    assert portfolio.ledger is not None and portfolio.ledger.trades_count == 1

    with caplog.at_level(logging.INFO):
        third = _both_client()
        await _driver(portfolio, third, persist_ledger=writer)(_candle())
    # The sale was already measured, so only the entry is read on the last bar.
    assert third.settled == [ENTRY_ORDER_ID]
    assert "BTCUSDT" not in portfolio.positions
    assert portfolio.ledger.trades_count == 2
    assert portfolio.ledger.realised_pnl == Decimal("1.51000000")
    assert len(_entry_events(caplog, "close_booked")) == 1


async def test_a_sale_with_no_venue_total_takes_the_sum_of_its_fills_and_says_so(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The venue gave no quote total, so the fills supply it, labelled `fills`.

    MUTATION: label it `venue`; book with no total; leave the booking's total None after a read.
    """
    position = _unmeasured_owed(entry_settled=True, venue_total=None)
    portfolio = _ledgered(position)

    with caplog.at_level(logging.INFO):
        await _driver(portfolio, _both_client(), persist_ledger=_RecordingWriter())(_candle())

    lines = _entry_events(caplog, "close_booked")
    assert len(lines) == 1
    fields = vars(lines[0])
    assert fields.get("quote_total") == OWED_TOTAL
    assert fields.get("quote_total_source") == "fills"
    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == Decimal("1.51000000")


async def test_a_venue_total_that_the_fills_do_not_sum_to_is_kept_and_warned_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The venue's total wins when it exists, and one WARNING names both figures.

    MUTATION: book the fills' sum; stay silent; warn on every read.
    """
    position = _unmeasured_owed(entry_settled=True)
    portfolio = _ledgered(position)
    client = _both_client(sale=[_sale_trade(quote=Decimal("47.40000000"))])

    with caplog.at_level(logging.INFO):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    warnings = _entry_events(caplog, "exit_quote_totals_disagree")
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert portfolio.ledger is not None
    assert portfolio.ledger.realised_pnl == Decimal("1.51000000")  # the venue's 47.50, not 47.40


async def test_the_sale_legs_ceiling_raises_one_critical_naming_the_leg_and_reads_no_more(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The sale leg has its own ceiling of 8: at 7 this failure makes it 8 (one CRITICAL).

    The next bar makes NO call, says nothing more and does not claim a booking failed:
    waiting for a leg is not an error. The record is HELD, never deleted. MUTATION: no
    ceiling on the sale leg; the CRITICAL on every bar; the ceiling spent on the entry's
    counter; `_book_pending` logging a failure for an unmeasured sale.
    """
    position = _unmeasured_owed(entry_settled=True, sale_attempts=7)
    portfolio = _ledgered(position)
    down = ExchangeConnectionError("reset")

    with caplog.at_level(logging.INFO):
        failing = _both_client(sale=down)
        await _driver(portfolio, failing, persist_ledger=_RecordingWriter())(_candle())

    assert position.sale_settlement_attempts == 8
    critical = _entry_events(caplog, "close_booking_abandoned")
    assert len(critical) == 1
    assert critical[0].levelno == logging.CRITICAL
    fields = vars(critical[0])
    assert fields.get("leg") == "sale"
    assert fields.get("limit") == 8
    resolution = fields.get("resolution")
    assert isinstance(resolution, str) and "DO NOT SELL IT BY HAND" in resolution

    caplog.clear()
    quiet = _both_client()
    with caplog.at_level(logging.INFO):
        await _driver(portfolio, quiet, persist_ledger=_RecordingWriter())(_candle())

    assert quiet.settled == []
    assert _entry_events(caplog, "close_booking_abandoned") == []
    assert _entry_events(caplog, "close_pending_booking_failed") == []
    assert portfolio.positions["BTCUSDT"] is position
    assert position.pending_booking is not None and not position.pending_booking.measured
    assert portfolio.free_quote == Decimal("9953.00")


async def test_a_sale_paid_a_fee_in_another_asset_is_held_at_once_and_never_retried(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R2 applies to the sale leg: a fee the ledger cannot subtract is terminal.

    One fetch, one CRITICAL, the position HELD with its booking kept; the next bar reads
    nothing. MUTATION: count it as a retryable failure; book it; drop the booking.
    """
    position = _unmeasured_owed(entry_settled=True)
    portfolio = _ledgered(position)
    client = _both_client(sale=[_sale_trade(fee_asset="BNB")])

    with caplog.at_level(logging.INFO):
        await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    assert client.settled == [SALE_ORDER_ID]
    assert position.settlement_hold is True
    assert position.pending_booking is not None and not position.pending_booking.measured
    assert position.sale_settlement_attempts == 0
    held = _entry_events(caplog, "exit_settlement_held")
    assert len(held) == 1 and held[0].levelno == logging.CRITICAL
    assert _entry_events(caplog, "close_booked") == []

    again = _both_client(sale=[_sale_trade(fee_asset="BNB")])
    await _driver(portfolio, again, persist_ledger=_RecordingWriter())(_candle())
    assert again.settled == []
    assert portfolio.positions["BTCUSDT"] is position


async def test_the_sale_leg_is_charged_one_call_and_the_entry_leg_waits_for_the_next_bar() -> None:
    """Spare-call accounting: the sale costs 1, the entry 2, and neither is half-spent.

    With ONE spare call and both legs owed, the sale is read and the entry is not even
    counted. MUTATION: charge the sale two calls (nothing is read); ignore the spare; read
    the entry anyway.
    """
    position = _unmeasured_owed(entry_settled=False)
    portfolio = _ledgered(position)
    client = _both_client()
    one_call = ReconciliationBudget(
        dedup_interval=timedelta(minutes=1), max_calls=1, timeout_s=3.0, attempts=1
    )

    await _driver(portfolio, client, budget=one_call, persist_ledger=_RecordingWriter())(_candle())

    assert client.settled == [SALE_ORDER_ID]
    assert client.queried == []
    assert position.entry_settlement_attempts == 0
    assert position.pending_booking is not None and position.pending_booking.measured
    assert "BTCUSDT" in portfolio.positions


async def test_a_sale_leg_is_read_on_its_own_symbols_bar_and_on_no_other() -> None:
    """The sale leg keeps the entry leg's cadence: the position's own symbol's bar.

    MUTATION: service it on any pair's bar.
    """
    position = _unmeasured_owed(entry_settled=True)
    portfolio = _ledgered(position)
    client = _both_client()

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle("ETHUSDT"))
    assert client.settled == []

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle("BTCUSDT"))
    assert client.settled == [SALE_ORDER_ID]
    assert "BTCUSDT" not in portfolio.positions


# --------------------------------------------------------------------------
# M5o H2c (R-OG-2 a): the entry order id is DERIVED, not stored, and the derivation is pinned
# --------------------------------------------------------------------------
#: The derived ids as LITERALS. They are what the scheme (Q-C section 6) produces for BTCUSDT
#: and the bar `BAR` (2026-08-15T11:00Z, 1786791600000 ms), computed once and written out so a
#: change to the scheme fails here and does not silently address another order.
WORKING_GEN_0 = "tb1-BTCUSDT-1786791600000-0-W"
WORKING_GEN_3 = "tb1-BTCUSDT-1786791600000-3-W"


def test_the_entry_order_id_is_derived_from_the_symbol_the_bar_and_the_generation_and_pinned() -> (
    None
):
    """R-OG-2 (a): the id is a pure function of the position's own ids, and these are its values.

    The literals are the pin. The function is deterministic (the same arguments, the same
    string), and each argument moves the result: another generation, another symbol, another
    leg. MUTATION: change the scheme's separator, suffix or millisecond base (a literal here
    fails); read the generation from the wrong place (the generation case fails).
    """
    first = client_order_id("BTCUSDT", BAR, OrderListLeg.WORKING, generation=0)

    assert first == WORKING_GEN_0
    assert client_order_id("BTCUSDT", BAR, OrderListLeg.WORKING, generation=0) == first
    assert client_order_id("BTCUSDT", BAR, OrderListLeg.WORKING, generation=3) == WORKING_GEN_3
    assert (
        client_order_id("ETHUSDT", BAR, OrderListLeg.WORKING, generation=0)
        == "tb1-ETHUSDT-1786791600000-0-W"
    )
    assert (
        client_order_id("BTCUSDT", BAR, OrderListLeg.STOP_LOSS, generation=0)
        == "tb1-BTCUSDT-1786791600000-0-SL"
    )
    assert WORKING_ID == WORKING_GEN_0


async def test_the_entry_read_addresses_the_derived_id_with_the_generation_the_list_id_carries() -> (
    None
):
    """R-OG-2 (a): `_retry_one_entry` stores no entry id; it derives it, and from the right inputs.

    The position's list id names generation 3 and its `entry_bar_time` is `BAR`, so the order
    asked for by client id is exactly `WORKING_GEN_3`, once, and never the generation-0 id.
    MUTATION: ignore the generation (the generation-0 id is asked for); derive from the list id's
    bar instead of the position's; store an id and ask for that.
    """
    position = _pending_entry()
    position.order_list_id = "tb1-BTCUSDT-1786791600000-3-L"
    portfolio = _ledgered(position)
    entry = _entry_order().model_copy(update={"client_order_id": WORKING_GEN_3})
    # M5o P171 (R-OI-1 (6)): the pass reconciles a position at the generation its list id carries,
    # so the leg resting under that list is named at generation 3 too. The book held a
    # generation-0 leg here while the pass read every position at generation 0, which was the
    # premise `_NO_GENERATION_SOURCE` recorded; no assertion below changes.
    resting = _order("BTCUSDT", OrderListLeg.STOP_LOSS).model_copy(
        update={
            "client_order_id": client_order_id("BTCUSDT", BAR, OrderListLeg.STOP_LOSS, generation=3)
        }
    )
    client = _StubClient(
        {"BTCUSDT": [resting]},
        {WORKING_GEN_3: entry},
        trades={ENTRY_ORDER_ID: [_entry_trade()]},
    )

    await _driver(portfolio, client, persist_ledger=_RecordingWriter())(_candle())

    assert client.queried.count(WORKING_GEN_3) == 1
    assert WORKING_GEN_0 not in client.queried
    assert position.entry_settlement is EntrySettlementState.SETTLED
