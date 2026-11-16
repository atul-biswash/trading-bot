"""Tests for the composition root -- boot, teardown, and the observable stream.

Hermetic: no network and no real time. Both leaf adapters are injected --
``client`` is a scripted :class:`FakeRootClient` and ``stream`` a
:class:`FakeStream`-- so the boot path under test is byte-for-byte the one
production takes. Injecting a whole *provider* would skip the step that wires
the provider to the client, and that step is exactly what the ownership
behaviour depends on.

The ten refusal stages are driven through the **real** ``RiskManager.evaluate``
rather than hand-built assessments, and that stays the point of the test even
now that ``evaluate`` reports the stage itself. A hand-built assessment asserts
only that pydantic stored what it was handed; making ``evaluate`` actually take
each branch is what pins the label to the code path. Its fixtures are borrowed
from ``test_risk_manager`` for the same reason -- they are the setups already
proven to reach those branches.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from contextlib import contextmanager
from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

import pytest
from binance.exceptions import BinanceAPIException

from tests.unit.test_live_engine import FakeMarketDataProvider, ScriptedStrategy
from tests.unit.test_live_engine import candle as engine_candle
from tests.unit.test_risk_manager import (
    NOW,
    SYMBOL,
    TIMEFRAME,
    FakeProvider,
    build_manager,
    buy,
    candle,
    entry_levels,
    long_position,
    multi_pairs,
    ohlcv,
    risk_config,
    symbol_info,
)
from trading_bot.config.models import StopLossConfig, TakeProfitConfig
from trading_bot.core.assessment import EntryIntent, ExitIntent
from trading_bot.core.enums import (
    CommissionSource,
    EntrySettlementState,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    PositionSizingMethod,
    ProtectionState,
    RefusalStage,
    RiskRule,
    SignalAction,
    StopType,
)
from trading_bot.core.exceptions import (
    CommissionRateUnavailableError,
    ConfigError,
    ExchangeAPIError,
    ExchangeConnectionError,
    OrderNotFoundError,
    StrategyNotFoundError,
    TradingBotError,
)
from trading_bot.core.interfaces import (
    CandleHandler,
    ExchangeClient,
    MarketDataStream,
)
from trading_bot.core.models import (
    Balance,
    Candle,
    CommissionRate,
    DustClose,
    Fee,
    FeeBlock,
    OcoOrderListRequest,
    Order,
    OrderList,
    OrderListEntry,
    OrderRequest,
    OrphanSale,
    OtocoOrderListRequest,
    OtoOrderListRequest,
    PendingBooking,
    PendingPart,
    Position,
    Signal,
    SymbolInfo,
    Ticker,
    Trade,
)
from trading_bot.core.portfolio import DaySummary, Ledger, Portfolio
from trading_bot.engine.live_engine import TradingEngine
from trading_bot.engine.modes import (
    IntentLogger,
    LiveSystem,
    _BootCloser,
    _build_signal_handler,
    _commission_refresh_loop,
    _pair_timeframes,
    _restore_pending,
    _restored_position,
    _seed_portfolio,
    _to_position_record,
    live_system,
)
from trading_bot.exchange.ids import (
    OrderListLeg,
    client_order_id,
    close_client_order_id,
    list_client_order_id,
)
from trading_bot.exchange.models import translate_binance_error
from trading_bot.execution.executor import PendingClose, PendingPlacement
from trading_bot.execution.reconciliation_driver import (
    ReconciliationBudget,
    ReconciliationDriver,
)
from trading_bot.execution.restoration import Restore
from trading_bot.persistence import store
from trading_bot.risk.manager import PairContext, RiskAssessment, RiskManager
from trading_bot.utils.helpers import utc_now
from trading_bot.utils.instance_lock import acquire as acquire_instance_lock
from trading_bot.utils.logger import surplus_fields

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import Iterator, Mapping, Sequence
    from pathlib import Path

D = Decimal

_KEY = (SYMBOL, TIMEFRAME)

#: RUN 3's SHAPE, mirrored from ``test_reconciliation_driver`` rather than
#: imported: this file already imports fixtures from ``test_risk_manager`` and
#: that is the one cross-module test coupling in the tree, deliberately kept
#: singular. Four constants are cheaper than a second such edge.
#:
#: The EXPONENT is what makes them expressive -- ``0.02257000`` does not divide
#: exactly into the total, so the exact route and the divide-then-multiply
#: route give different figures and the assertion tells them apart.
_BOOK_QTY = D("0.02257000")
_BOOK_ENTRY_FILL = D("80756.69")
_BOOK_TOTAL = D("1786.22691640")
_BOOK_EXACT = D("-36.4515769000")
#: A FABRICATED exit fee in the quote asset, 0.1% of `_BOOK_TOTAL` rounded to
#: the venue's eight places. Every captured fee is zero; see the booking test.
_BOOK_FEE = Fee(amount=D("1.78622692"), asset="USDT")
#: The bar the position was entered on, and therefore the bar its leg ids
#: encode. The leg and the position must agree or the compare set is empty.
_BOOK_BAR = datetime(2026, 8, 15, 11, 0, tzinfo=timezone.utc)

#: The only logger whose records these tests own. Other collaborators log into
#: the same caplog buffer, so records are always selected by name.
_MODES_LOGGER = "trading_bot.engine.modes"


@pytest.fixture(autouse=True)
def _isolate_run_artefacts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point every relative run-artefact path at ``tmp_path``, for the whole module.

    **AUTOUSE AND MODULE-WIDE, because it is not a convenience.**
    ``live_system`` now calls ``store.load()``, whose default
    ``DEFAULT_STORE_PATH`` is the RELATIVE ``data/state.json``. Without this,
    every boot test in this file would read the operator's real state file --
    so the suite's result would depend on an untracked artefact that only a
    live run produces. A valid one would seed the executor with somebody's
    pending placements; a corrupt one would fail this entire file with
    ``StoreCorruptError`` and name a cause that has nothing to do with the
    tree.

    That is not hypothetical in the ordinary sense: ``data/state.json`` does
    not exist today precisely because nothing has written it yet, and the
    commit adding this is the one that gives it a reader.

    ``DEFAULT_LOCK_PATH`` is relative for the same reason and is covered by the
    same ``chdir``, which is defence rather than a fix -- no test in this file
    reaches the unparameterised ``acquire_instance_lock()`` today.

    ``chdir`` rather than patching ``DEFAULT_STORE_PATH``: a default argument
    is bound at function definition, so rebinding the module constant would
    not change what ``load()`` reads, and a test that patched it would pass
    while pinning nothing.
    """
    monkeypatch.chdir(tmp_path)


# --------------------------------------------------------------------------
# Scripted fakes
# --------------------------------------------------------------------------
#: Module-level so it can be a default argument: ruff's B008 forbids calling a
#: function in a signature default.
_DEFAULT_TICKER_LAST = D("100")

#: Distinguishes "no client id was given, derive one" from an explicit ``None``,
#: which is a real venue state -- the placement response returns ``null`` when a
#: list terminates in the same call.
_UNSET_CLIENT_ID = "<derive>"

#: A bar far enough in the past to be unmistakably not "now" -- the boot scan
#: must match on SYMBOL alone, since `entry_bar_time` is unknowable after a
#: restart, and a fixture whose bar happened to be current could hide a matcher
#: that compared it.
_LIST_BAR = datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc)


def _live_list_for(
    symbol: str,
    *,
    status: str = "EXECUTING",
    client_id: str | None = _UNSET_CLIENT_ID,
) -> OrderList:
    """One entry of the boot scan's enumeration, as `get_all_order_lists` returns it.

    ``client_id`` defaults to a correctly derived id for ``symbol``. Passing one
    explicitly is how a fixture expresses a list that is NOT ours -- which is
    the only way the prefix-matching regression can be caught.
    """
    return OrderList(
        order_list_id="255471",
        symbol=symbol,
        list_client_order_id=(
            list_client_order_id(symbol, _LIST_BAR) if client_id is _UNSET_CLIENT_ID else client_id
        ),
        list_status_type="EXEC_STARTED",
        list_order_status=status,
    )


class FakeRootClient(ExchangeClient):
    """Serves the boot calls -- symbol info, balances, tickers -- and counts closes."""

    def __init__(
        self,
        *,
        balances: list[Balance] | None = None,
        unknown_symbols: frozenset[str] = frozenset(),
        journal: list[str] | None = None,
        balances_error: Exception | None = None,
        ticker_last: Decimal = _DEFAULT_TICKER_LAST,
        order_lists: list[OrderList] | None = None,
        order_lists_error: Exception | None = None,
        own_open_orders: list[Order] | None = None,
        my_trades: list[Trade] | None = None,
        quote_assets: Mapping[str, str] | None = None,
        all_orders: Mapping[str, list[Order]] | None = None,
        all_orders_error: Exception | None = None,
        all_orders_error_on_call: int | None = None,
        all_orders_pages: list[list[Order]] | None = None,
        commission_takers: Mapping[str, Decimal] | None = None,
        commission_symbol_errors: Mapping[str, Exception] | None = None,
        commission_account_error: Exception | None = None,
        commission_account_taker: Decimal | None = None,
    ) -> None:
        #: M5o P170 (H4, R-OI (1)): the commission rates the boot reads. Every symbol answers
        #: ZERO unless told otherwise, which is Testnet and which leaves every existing test as
        #: it was. The calls are recorded in ``commission_calls`` and NOT in the journal, so a
        #: test that compares the whole journal is unmoved by the boot's new reads.
        self._commission_takers = dict(commission_takers) if commission_takers is not None else {}
        self._commission_symbol_errors = (
            dict(commission_symbol_errors) if commission_symbol_errors is not None else {}
        )
        self._commission_account_error = commission_account_error
        self._commission_account_taker = (
            commission_account_taker if commission_account_taker is not None else D("0")
        )
        self.commission_calls: list[tuple[str, str | None, float | None, int | None]] = []
        #: R-OG-1 (b): what the boot's listing of recent orders returns, by symbol.
        self._all_orders = dict(all_orders) if all_orders is not None else {}
        self._all_orders_error = all_orders_error
        #: R-OG-2 (c): the 1-based call number the error is raised on (`None` is every call),
        #: so a test can let page one through and fail page two.
        self._all_orders_error_on_call = all_orders_error_on_call
        #: Pages answered in call order INSTEAD of the scripted listing, for a venue that
        #: misbehaves (a page that does not advance, ids that descend).
        self._all_orders_pages = all_orders_pages
        self.all_orders_calls: list[tuple[str, datetime, datetime, int | None]] = []
        self.all_orders_continuations: list[tuple[str, str, int | None]] = []
        self.all_orders_log: list[
            tuple[str, datetime | None, datetime | None, str | None, int | None]
        ] = []
        self._balances = (
            balances
            if balances is not None
            else [Balance(asset="USDT", free=D("5000"), locked=D("0"))]
        )
        #: A symbol's venue-reported quote asset where it is not USDT. ``None``
        #: leaves every pair USDT-quoted, which is what every test in this file
        #: assumed before P-3g's refusal made the assumption checked.
        self._quote_assets = dict(quote_assets) if quote_assets is not None else {}
        self._unknown = unknown_symbols
        self._journal = journal if journal is not None else []
        self._balances_error = balances_error
        self._ticker_last = ticker_last
        self._order_lists = order_lists if order_lists is not None else []
        self._order_lists_error = order_lists_error
        #: ``None`` KEEPS THE RAISE, which is what leaves every existing test
        #: in this file byte-for-byte unchanged: no boot path calls this, so a
        #: default answer here would let the fixture decide a result nobody
        #: chose. Only the end-to-end booking test supplies one.
        self._own_open_orders = own_open_orders
        #: ``None`` KEEPS THE RAISE, for ``own_open_orders``' reason above. Only
        #: the end-to-end booking test supplies fills, because booking now
        #: settles its fee before it writes.
        self._my_trades = my_trades
        self.symbol_info_calls: list[str] = []
        self.order_list_calls = 0
        self.close_calls = 0

    async def get_symbol_info(self, symbol: str) -> SymbolInfo:
        self.symbol_info_calls.append(symbol)
        self._journal.append(f"symbol_info:{symbol}")
        if symbol in self._unknown:
            raise ExchangeAPIError(f"Unknown symbol: {symbol!r}")
        info = symbol_info(symbol=symbol)
        quote = self._quote_assets.get(symbol)
        return info if quote is None else info.model_copy(update={"quote_asset": quote})

    async def get_balances(self) -> list[Balance]:
        self._journal.append("balances")
        if self._balances_error is not None:
            raise self._balances_error
        return list(self._balances)

    async def get_klines(
        self, symbol: str, timeframe: str, *, limit: int = 500, **ranged: Any
    ) -> list[Candle]:
        self._journal.append(f"seed:{symbol}/{timeframe}")
        return []

    async def close(self) -> None:
        self.close_calls += 1
        self._journal.append("close_client")

    async def get_ticker(self, symbol: str) -> Ticker:
        self._journal.append(f"ticker:{symbol}")
        return Ticker(
            symbol=symbol,
            bid=D("100"),
            ask=D("100"),
            last=self._ticker_last,
            timestamp=NOW,
        )

    async def create_order(self, request: OrderRequest) -> Order:  # pragma: no cover
        raise NotImplementedError

    async def cancel_order(self, symbol: str, order_id: str) -> Order:  # pragma: no cover
        raise NotImplementedError

    async def get_my_trades(
        self,
        symbol: str,
        *,
        order_id: str | None = None,
        limit: int | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> list[Trade]:
        """Raises unless configured. No boot path reads fills, and an unconfigured
        answer from a venue call is a real classification no test should get by
        accident. The end-to-end booking test configures one.

        Present because ``ExchangeClient`` is an ABC: without it this fake is
        unconstructible, and MEASURED there are 84 construction sites in this
        module alone. mypy would have reported ``Success`` throughout -- it
        flags a missing abstract method only at a construction site, and
        ``tests/`` is outside ``files``.
        """
        if self._my_trades is None:
            raise NotImplementedError
        return list(self._my_trades)

    async def get_open_orders(self, symbol: str | None = None) -> list[Order]:  # pragma: no cover
        raise NotImplementedError

    async def get_own_open_orders(
        self,
        symbol: str,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> list[Order]:
        """The reconciliation enumeration. Raises unless a book was supplied.

        See ``_own_open_orders``: the raise is the default because no boot path
        reaches here, and an unconfigured answer from a venue call is a real
        classification that no test should get by accident.
        """
        if self._own_open_orders is None:
            raise NotImplementedError
        self._journal.append(f"own_open_orders:{symbol}")
        return list(self._own_open_orders)

    async def get_order(  # pragma: no cover
        self,
        symbol: str,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> Order:
        raise NotImplementedError

    async def get_all_order_lists(
        self,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> list[OrderList]:
        """The boot's live-order-list scan. Empty by default: the ordinary boot.

        It stopped being ``NotImplementedError`` when ``live_system`` began
        calling it -- every test of the boot path reaches it now, so a raise
        here would make the fixture, not the code, decide the result.
        """
        self.order_list_calls += 1
        self._journal.append("order_lists")
        if self._order_lists_error is not None:
            raise self._order_lists_error
        return list(self._order_lists)

    async def get_commission_rate(
        self,
        symbol: str,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> CommissionRate:
        self.commission_calls.append(("symbol", symbol, timeout_s, attempts))
        error = self._commission_symbol_errors.get(symbol)
        if error is not None:
            raise error
        return CommissionRate(
            symbol=symbol,
            taker=self._commission_takers.get(symbol, D("0")),
            source=CommissionSource.SYMBOL_ENDPOINT,
        )

    async def get_account_commission_rate(
        self,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> CommissionRate:
        self.commission_calls.append(("account", None, timeout_s, attempts))
        if self._commission_account_error is not None:
            raise self._commission_account_error
        return CommissionRate(
            symbol=None,
            taker=self._commission_account_taker,
            source=CommissionSource.ACCOUNT_ENDPOINT,
        )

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
        """The boot's listing of its own recent orders. Empty by default: the ordinary boot.

        R-OG-1 (b), R-OG-2 (c). Every boot over a file that holds a save time reaches it, so
        a raise here would make the fixture, not the code, decide the result. It answers by
        symbol in ASCENDING order id, as the venue is DOCUMENTED to, in the port's two forms
        and no other: a window returns the orders created inside it, a continuation the
        orders whose id is at least ``from_order_id``; either form returns at most ``limit``
        (the venue's default of 500 when none is stated). Windowed calls are recorded in
        ``all_orders_calls`` (so a test can read the windows), continuations in
        ``all_orders_continuations``, and every call in ``all_orders_log``. A scripted
        ``all_orders_pages`` answers calls in order instead, for a venue that misbehaves.
        """
        if (from_order_id is None) == (start_time is None or end_time is None) or (
            from_order_id is not None and (start_time is not None or end_time is not None)
        ):
            raise ValueError("the fake serves a window or a continuation, never both or neither")
        self.all_orders_log.append((symbol, start_time, end_time, from_order_id, limit))
        self._journal.append(f"all_orders:{symbol}")
        if from_order_id is None:
            self.all_orders_calls.append((symbol, start_time, end_time, limit))  # type: ignore[arg-type]
        else:
            self.all_orders_continuations.append((symbol, from_order_id, limit))
        call_number = len(self.all_orders_log)
        if self._all_orders_error is not None and (
            self._all_orders_error_on_call is None or self._all_orders_error_on_call == call_number
        ):
            raise self._all_orders_error
        if self._all_orders_pages is not None:
            return list(self._all_orders_pages[call_number - 1])
        # Numeric ids ascend; a test's non-numeric id (`SELL-9`) sorts after them and is never
        # reached by a continuation, which is a numeric cursor.
        everything = sorted(
            self._all_orders.get(symbol, []),
            key=lambda order: (0, int(order.order_id)) if order.order_id.isdigit() else (1, 0),
        )
        if from_order_id is not None:
            chosen = [
                order
                for order in everything
                if order.order_id.isdigit() and int(order.order_id) >= int(from_order_id)
            ]
        else:
            assert start_time is not None and end_time is not None
            chosen = [
                order
                for order in everything
                if order.created_at is None or start_time <= order.created_at <= end_time
            ]
        return chosen[: 500 if limit is None else limit]

    async def create_otoco_order_list(  # pragma: no cover
        self,
        request: OtocoOrderListRequest,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        raise NotImplementedError

    async def create_oto_order_list(  # pragma: no cover
        self,
        request: OtoOrderListRequest,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        raise NotImplementedError

    async def create_oco_order_list(  # pragma: no cover
        self,
        request: OcoOrderListRequest,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        raise NotImplementedError

    async def cancel_order_list(  # pragma: no cover
        self,
        symbol: str,
        order_list_id: int,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        """Raises. **A WRITE, and no boot path may reach one.**

        The composition-root tests drive boot, teardown and the store; none of
        them closes a position. Raising keeps it that way -- an unconfigured
        answer from a venue WRITE is not something a test should get by
        default, which is this fake's stated rule for ``get_own_open_orders``.
        """
        raise NotImplementedError


class FakeStream(MarketDataStream):
    """Records lifecycle calls so teardown ordering is observable."""

    def __init__(self, journal: list[str] | None = None) -> None:
        self._journal = journal if journal is not None else []
        self.handlers: dict[tuple[str, str], CandleHandler] = {}
        self.start_calls = 0
        self.stop_calls = 0

    def subscribe(self, symbol: str, timeframe: str, handler: CandleHandler) -> None:
        self.handlers[(symbol, timeframe)] = handler

    async def start(self) -> None:
        self.start_calls += 1
        self._journal.append("stream_start")

    async def stop(self) -> None:
        self.stop_calls += 1
        self._journal.append("stream_stop")


class BoomRiskManager(RiskManager):
    """A risk manager whose ``evaluate`` raises, to exercise the handler's catch."""

    def evaluate(self, signal: Signal, *, portfolio: Portfolio) -> RiskAssessment:
        raise RuntimeError("risk exploded")


class BoomIntentLogger(IntentLogger):
    """An intent logger whose ``record`` raises."""

    async def record(self, signal: Signal, assessment: RiskAssessment) -> None:
        raise RuntimeError("logger exploded")


# --------------------------------------------------------------------------
# Settings builder
# --------------------------------------------------------------------------
_PAIRS_BLOCK = """    - symbol: {symbol}
      timeframe: {timeframe}
      enabled: {enabled}
"""


def write_settings(
    tmp_path: Path,
    *,
    pairs: tuple[tuple[str, str, bool], ...] = ((SYMBOL, TIMEFRAME, True),),
    base_currency: str = "USDT",
    mode: str = "testnet",
    strategy: str = "sma_crossover",
    commission_override: str | None = None,
) -> Any:
    """Write a minimal config.yaml and load it through the real settings path.

    ``commission_override`` (M5o P171, H7 preparation; additive) writes
    ``exchange.testnet_commission_rate_override`` exactly as typed.
    """
    from trading_bot.config.settings import get_settings

    # An empty tuple has to render as an explicit `[]`: a bare `pairs:` with no
    # block under it parses as None, which pydantic rejects for a list field --
    # so the test would fail at config load rather than reaching the guard.
    block = (
        "  pairs: []\n"
        if not pairs
        else "  pairs:\n"
        + "".join(
            _PAIRS_BLOCK.format(symbol=symbol, timeframe=timeframe, enabled=str(enabled).lower())
            for symbol, timeframe, enabled in pairs
        )
    )
    path = tmp_path / "modes_config.yaml"
    path.write_text(
        f"mode: {mode}\n"
        "trading:\n"
        f"  base_currency: {base_currency}\n"
        f"{block}"
        "risk:\n  reconcile_deadline_s: 2.3\n"
        + (
            ""
            if commission_override is None
            else f"exchange:\n  testnet_commission_rate_override: {commission_override}\n"
        )
        + f"strategy:\n  name: {strategy}\n"
        "backtesting:\n  start_date: '2024-01-01'\n  end_date: '2024-02-01'\n"
        "logging:\n  console: false\n  file:\n    enabled: false\n",
        encoding="utf-8",
    )
    get_settings.cache_clear()
    return get_settings(str(path))


def default_pairs() -> dict[str, PairContext]:
    return {SYMBOL: PairContext(timeframe=TIMEFRAME, symbol_info=symbol_info())}


# --------------------------------------------------------------------------
# The ten refusal paths, driven through the real evaluate()
# --------------------------------------------------------------------------
Case = tuple[Signal, RiskAssessment, "Mapping[str, PairContext]"]


def _case_unknown_pair() -> Case:
    manager, _ = build_manager()
    signal = buy(symbol="DOGEUSDT")
    return (
        signal,
        manager.evaluate(signal, portfolio=Portfolio(free_quote=D("10000"))),
        default_pairs(),
    )


def _case_no_reference_price() -> Case:
    manager, _ = build_manager()
    signal = Signal(symbol=SYMBOL, action=SignalAction.BUY, timestamp=NOW)
    return (
        signal,
        manager.evaluate(signal, portfolio=Portfolio(free_quote=D("10000"))),
        default_pairs(),
    )


def _case_nothing_to_close() -> Case:
    manager, _ = build_manager()
    signal = Signal(symbol=SYMBOL, action=SignalAction.CLOSE, price=D("100"), timestamp=NOW)
    return (
        signal,
        manager.evaluate(signal, portfolio=Portfolio(free_quote=D("1000"))),
        default_pairs(),
    )


def _case_unsupported_action() -> Case:
    manager, _ = build_manager()
    signal = Signal(symbol=SYMBOL, action=SignalAction.SELL, price=D("100"), timestamp=NOW)
    return (
        signal,
        manager.evaluate(signal, portfolio=Portfolio(free_quote=D("10000"))),
        default_pairs(),
    )


def _case_no_mark_price() -> Case:
    """An open ETHUSDT position the provider has no candle for: equity is unknown."""
    pairs = multi_pairs(SYMBOL, "ETHUSDT")
    manager, _ = build_manager(provider=FakeProvider(candles={}), pairs=pairs)
    portfolio = Portfolio(
        free_quote=D("10000"), positions={"ETHUSDT": long_position(symbol="ETHUSDT")}
    )
    signal = buy()
    return signal, manager.evaluate(signal, portfolio=portfolio), pairs


def _case_committed_risk_unknown() -> Case:
    """A PRICEABLE open position with no computable stop, while stops are ON.

    Distinct from `_case_no_mark_price` in exactly one fact: the provider has a
    candle for the position, so equity is knowable and only its *forward* risk
    is not. The signal names a different symbol so `ALREADY_IN_POSITION` cannot
    be what fires.
    """
    pairs = multi_pairs(SYMBOL, "ETHUSDT")
    manager, _ = build_manager(
        provider=FakeProvider(candles={SYMBOL: candle(), "ETHUSDT": candle(symbol="ETHUSDT")}),
        pairs=pairs,
    )
    portfolio = Portfolio(
        free_quote=D("10000"),
        positions={"ETHUSDT": long_position(symbol="ETHUSDT")},  # no stop level
    )
    signal = buy()
    return signal, manager.evaluate(signal, portfolio=portfolio), pairs


def _case_position_stale() -> Case:
    """A priceable, TRUSTED position whose last complete reconciliation is old.

    Built on an OLD STAMP rather than `None`, deliberately. `None` is maximally
    stale too, but folding both into one case would make a mutation of the
    `None` branch and a mutation of the comparison indistinguishable here; each
    gets its own test in `test_risk_manager.py` so each stays attributable.

    `ABSENT_BY_DESIGN` with a stop level is the pairing that reaches the pricing
    arm, so this position is computable and cannot be what
    `COMMITTED_RISK_UNKNOWN` fires on -- this case must isolate staleness, and
    the adjacency between the two guards is pinned separately by an input that
    trips both.
    """
    pairs = multi_pairs(SYMBOL, "ETHUSDT")
    manager, _ = build_manager(
        provider=FakeProvider(candles={SYMBOL: candle(), "ETHUSDT": candle(symbol="ETHUSDT")}),
        pairs=pairs,
    )
    portfolio = Portfolio(
        free_quote=D("10000"),
        positions={
            "ETHUSDT": long_position(
                symbol="ETHUSDT",
                stop_loss=D("90"),
                protection=ProtectionState.ABSENT_BY_DESIGN,
                last_reconciled_at=NOW - timedelta(hours=1),
            )
        },
    )
    signal = buy()
    return signal, manager.evaluate(signal, portfolio=portfolio), pairs


def _case_unmanaged_holding() -> Case:
    """A material base holding the bot did not open, on the signal's symbol.

    `positions` is empty and that is doing double duty: it keeps NO_MARK_PRICE
    and COMMITTED_RISK_UNKNOWN silent (nothing to price, nothing uncomputable),
    and it keeps ALREADY_IN_POSITION silent -- which is precisely the hazard
    this refusal exists for. Without it the BUY would pyramid onto the holding.
    """
    pairs = default_pairs()
    manager, _ = build_manager(pairs=pairs)
    portfolio = Portfolio(
        free_quote=D("10000"),
        positions={},
        unmanaged_holdings={SYMBOL: D("0.5")},
    )
    signal = buy()
    return signal, manager.evaluate(signal, portfolio=portfolio), pairs


def _case_fee_asset_blocked() -> Case:
    """A symbol whose entry was charged commission in a third asset (M5o P172, R-OI (6)).

    `positions` is empty for the reason the neighbouring cases give: the block is a fact about the
    symbol and nothing else may fire ahead of it.
    """
    pairs = default_pairs()
    manager, _ = build_manager(pairs=pairs)
    portfolio = Portfolio(
        free_quote=D("10000"),
        positions={},
        fee_blocks={SYMBOL: FeeBlock(asset="BNB", entry_bar_time=NOW)},
    )
    signal = buy()
    return signal, manager.evaluate(signal, portfolio=portfolio), pairs


def _case_live_order_list() -> Case:
    """An order list of OURS still working at the venue on the signal's symbol.

    `positions` is empty and doing the same double duty as the unmanaged-holding
    case: nothing to price, nothing uncomputable, and `ALREADY_IN_POSITION`
    silent -- which is exactly the hazard. A restart forgets the `Position`, so
    the BUY would pyramid onto a live list without this guard.
    (ANNOTATED AT M5l P81, C32a: a restart now restores a position whose record
    the store holds; the guard serves a live list of ours with no restored
    position.)
    """
    pairs = default_pairs()
    manager, _ = build_manager(pairs=pairs)
    portfolio = Portfolio(
        free_quote=D("10000"),
        positions={},
        blocked_symbols={SYMBOL: "venue list 255471 is still working"},
    )
    signal = buy()
    return signal, manager.evaluate(signal, portfolio=portfolio), pairs


def _case_limit_refused() -> Case:
    manager, _ = build_manager()
    signal = buy()
    return signal, manager.evaluate(signal, portfolio=Portfolio(free_quote=D("0"))), default_pairs()


def _case_atr_unavailable() -> Case:
    """ATR needs period + 1 clean bars; 14 bars for a 14-period ATR is one short."""
    pairs = default_pairs()
    manager, _ = build_manager(
        config=risk_config(
            stop_loss=StopLossConfig(type=StopType.ATR, atr_period=14),
            take_profit=TakeProfitConfig(enabled=False),
        ),
        provider=FakeProvider(frames={SYMBOL: ohlcv(14)}, candles={SYMBOL: candle()}),
        pairs=pairs,
    )
    signal = buy()
    return signal, manager.evaluate(signal, portfolio=Portfolio(free_quote=D("10000"))), pairs


def _case_stop_unplaceable() -> Case:
    """A 0.1% stop on a 1.00 tick collapses onto entry: representable, not a raise."""
    pairs = {SYMBOL: PairContext(timeframe=TIMEFRAME, symbol_info=symbol_info(price_tick="1.00"))}
    manager, _ = build_manager(
        config=risk_config(
            stop_loss=StopLossConfig(percent=D("0.1")),
            take_profit=TakeProfitConfig(enabled=False),
        ),
        pairs=pairs,
    )
    signal = buy("100")
    return signal, manager.evaluate(signal, portfolio=Portfolio(free_quote=D("10000"))), pairs


def _case_size_not_tradeable() -> Case:
    pairs = {SYMBOL: PairContext(timeframe=TIMEFRAME, symbol_info=symbol_info(min_notional="5000"))}
    manager, _ = build_manager(pairs=pairs)
    signal = buy()
    return signal, manager.evaluate(signal, portfolio=Portfolio(free_quote=D("500"))), pairs


def _case_unaffordable() -> Case:
    """Equity is 10050, almost all deployed in ETHUSDT; a 100-quote order still won't fit."""
    pairs = multi_pairs(SYMBOL, "ETHUSDT")
    manager, _ = build_manager(
        config=risk_config(method=PositionSizingMethod.FIXED_AMOUNT),
        provider=FakeProvider(candles={"ETHUSDT": candle(symbol="ETHUSDT")}),
        pairs=pairs,
    )
    portfolio = Portfolio(
        free_quote=D("50"),
        # A trusted stop, so this case refuses on affordability rather than on
        # an uncomputable committed risk one guard earlier.
        positions={
            "ETHUSDT": long_position(
                symbol="ETHUSDT",
                quantity="100",
                entry="100",
                stop_loss=D("99"),
                protection=ProtectionState.ABSENT_BY_DESIGN,
            )
        },
    )
    signal = buy()
    return signal, manager.evaluate(signal, portfolio=portfolio), pairs


# Fourteen paths, one row each. Defined at module level rather than inline in
# `parametrize` so the correspondence to `evaluate`'s branches stays readable.
_STAGE_CASES = [
    (RefusalStage.UNKNOWN_PAIR, _case_unknown_pair),
    (RefusalStage.NO_REFERENCE_PRICE, _case_no_reference_price),
    (RefusalStage.NOTHING_TO_CLOSE, _case_nothing_to_close),
    (RefusalStage.UNSUPPORTED_ACTION, _case_unsupported_action),
    (RefusalStage.NO_MARK_PRICE, _case_no_mark_price),
    (RefusalStage.POSITION_STALE, _case_position_stale),
    (RefusalStage.COMMITTED_RISK_UNKNOWN, _case_committed_risk_unknown),
    (RefusalStage.LIMIT_REFUSED, _case_limit_refused),
    (RefusalStage.LIVE_ORDER_LIST, _case_live_order_list),
    (RefusalStage.UNMANAGED_HOLDING, _case_unmanaged_holding),
    (RefusalStage.FEE_ASSET_BLOCKED, _case_fee_asset_blocked),
    (RefusalStage.ATR_UNAVAILABLE, _case_atr_unavailable),
    (RefusalStage.STOP_UNPLACEABLE, _case_stop_unplaceable),
    (RefusalStage.SIZE_NOT_TRADEABLE, _case_size_not_tradeable),
    (RefusalStage.UNAFFORDABLE, _case_unaffordable),
]


class TestRefusalStages:
    """What `evaluate` reports, and -- for inputs that trip two guards -- which
    guard it reports.

    The stage is now read off the assessment rather than inferred from it, so
    these tests assert `evaluate`'s own answer. What they still have to pin is
    its **guard order**: an input satisfying one guard cannot detect a reorder,
    because whichever guard runs first is the one that fires either way. Only an
    input satisfying *two* guards distinguishes the orderings, and each ordering
    test below supplies one.
    """

    @pytest.mark.parametrize(
        ("expected", "build"), _STAGE_CASES, ids=[stage.value for stage, _ in _STAGE_CASES]
    )
    def test_every_refusal_path_reports_its_stage(self, expected: RefusalStage, build: Any) -> None:
        """The anti-rot test: each case makes the real evaluate() take one branch."""
        _signal, assessment, _pairs = build()

        assert not assessment.approved
        assert assessment.stage is expected

    def test_the_cases_cover_every_stage(self) -> None:
        """Every member is a reachable path -- there is no unreachable value
        left in the enum for a future refusal to default into."""
        covered = {stage for stage, _ in _STAGE_CASES}
        assert covered == set(RefusalStage)

    def test_a_close_for_an_unknown_symbol_is_unknown_pair_not_nothing_to_close(self) -> None:
        """Pins the pair-context check ahead of the CLOSE dispatch.

        Both guards hold for this input. `evaluate` resolves the pair context
        first, which is right: a CLOSE for a symbol it has no filters for cannot
        be priced or sized, so "we do not know this pair" is the more
        fundamental answer than "there is nothing open in it".
        """
        manager, _ = build_manager()
        signal = Signal(symbol="DOGEUSDT", action=SignalAction.CLOSE, price=D("100"), timestamp=NOW)
        assessment = manager.evaluate(signal, portfolio=Portfolio(free_quote=D("1000")))

        assert assessment.stage is RefusalStage.UNKNOWN_PAIR

    def test_an_unknown_symbol_without_a_price_is_unknown_pair(self) -> None:
        """Pins the pair-context check ahead of the reference-price check.

        Both guards hold for this input. The ten parametrized cases each satisfy
        exactly one guard, so none of them can detect this swap.
        """
        manager, _ = build_manager()
        signal = Signal(symbol="DOGEUSDT", action=SignalAction.BUY, timestamp=NOW)
        assessment = manager.evaluate(signal, portfolio=Portfolio(free_quote=D("10000")))

        assert assessment.stage is RefusalStage.UNKNOWN_PAIR

    def test_a_close_without_a_price_is_no_reference_price(self) -> None:
        """Pins the reference-price check ahead of the CLOSE dispatch.

        Both guards hold for this input, and the price check winning is right:
        an exit still needs a price to be priced at.
        """
        manager, _ = build_manager()
        signal = Signal(symbol=SYMBOL, action=SignalAction.CLOSE, timestamp=NOW)
        assessment = manager.evaluate(signal, portfolio=Portfolio(free_quote=D("10000")))

        assert assessment.stage is RefusalStage.NO_REFERENCE_PRICE

    def test_a_limit_refusal_beats_an_unavailable_atr(self) -> None:
        """Pins the limit check ahead of the ATR bridge.

        Both guards hold: the portfolio already holds BTCUSDT, which trips
        ALREADY_IN_POSITION in `_approve`, *and* the buffer is one bar short of
        what a 14-period ATR needs, so `_atr_value` returns None. The limits win,
        which is right -- there is no point pricing a stop for an entry that is
        refused outright, and the ATR bridge is the more expensive check.

        This is the only adjacent pair on the approved path that is separately
        satisfiable; `decision` is bound before both guards, so a swap still
        compiles and reports the wrong stage rather than crashing. See the M4b
        entry in docs/PHASE_HISTORY.md for the pairs left unpinned and why.
        """
        pairs = {SYMBOL: PairContext(timeframe=TIMEFRAME, symbol_info=symbol_info())}
        manager, _ = build_manager(
            config=risk_config(
                stop_loss=StopLossConfig(type=StopType.ATR, atr_period=14),
                take_profit=TakeProfitConfig(enabled=False),
            ),
            # 14 bars is one short of the atr_period + 1 the bridge demands.
            provider=FakeProvider(frames={SYMBOL: ohlcv(14)}, candles={SYMBOL: candle()}),
            pairs=pairs,
        )
        # A trusted stop, so committed risk is computable and the pair under
        # test is genuinely limits-versus-ATR.
        portfolio = Portfolio(
            free_quote=D("10000"),
            positions={
                SYMBOL: long_position(
                    stop_loss=D("99"), protection=ProtectionState.ABSENT_BY_DESIGN
                )
            },
        )

        assessment = manager.evaluate(buy(), portfolio=portfolio)

        assert assessment.stage is RefusalStage.LIMIT_REFUSED
        assert assessment.decision is not None
        assert assessment.decision.rule is RiskRule.ALREADY_IN_POSITION


# --------------------------------------------------------------------------
# The log schema
# --------------------------------------------------------------------------
def _records(caplog: pytest.LogCaptureFixture, event: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event", None) == event]


def _fields(record: logging.LogRecord) -> dict[str, object]:
    return surplus_fields(record)


async def _emit_one(
    caplog: pytest.LogCaptureFixture, signal: Signal, assessment: RiskAssessment, pairs: Any
) -> logging.LogRecord:
    """Emit one assessment and return the record *this module* produced.

    Filtered by logger name rather than taking ``caplog.records[0]``:
    ``at_level`` lowers the capture handler's level globally, so a collaborator
    that logs on its own -- ``RiskManager.evaluate`` emits "Risk approved" at
    INFO -- lands in the same buffer whenever an earlier test has left the root
    level low. That made this helper pass in isolation and fail in a full run.
    """
    logger = IntentLogger(pairs=pairs)
    with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
        await logger.record(signal, assessment)
    mine = [record for record in caplog.records if record.name == _MODES_LOGGER]
    assert len(mine) == 1
    return mine[0]


class TestLogSchema:
    async def test_a_refusal_carries_the_full_refusal_field_set(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        signal, assessment, pairs = _case_limit_refused()

        record = await _emit_one(caplog, signal, assessment, pairs)

        assert _fields(record) == {
            "event": "risk_refused",
            "symbol": SYMBOL,
            "timeframe": TIMEFRAME,
            "action": "BUY",
            "signal_ts": NOW.isoformat(),
            "stage": "limit_refused",
            "rule_fired": "no_equity",
            "reason": assessment.reason,
        }

    async def test_rule_fired_is_present_on_a_limit_refusal(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        signal, assessment, pairs = _case_no_mark_price()

        record = await _emit_one(caplog, signal, assessment, pairs)

        assert _fields(record)["rule_fired"] == "no_mark_price"

    @pytest.mark.parametrize(
        "build",
        [
            _case_atr_unavailable,
            _case_stop_unplaceable,
            _case_size_not_tradeable,
            _case_unaffordable,
        ],
        ids=["atr", "stop", "sizing", "affordability"],
    )
    async def test_rule_fired_is_absent_on_the_post_approve_refusals(
        self, caplog: pytest.LogCaptureFixture, build: Any
    ) -> None:
        """These four carry a decision whose `approved` is True and whose rule is
        None, which is why the schema branches on `approved` and never on rule
        presence. Absent, not null."""
        signal, assessment, pairs = build()

        record = await _emit_one(caplog, signal, assessment, pairs)

        assert assessment.decision is not None
        assert assessment.decision.approved
        assert "rule_fired" not in _fields(record)

    async def test_timeframe_is_absent_when_the_pair_is_unknown(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Signal carries no timeframe, so it is resolved through `pairs` -- and
        an unknown pair is precisely the case that has no entry there."""
        signal, assessment, pairs = _case_unknown_pair()

        record = await _emit_one(caplog, signal, assessment, pairs)

        assert "timeframe" not in _fields(record)
        assert _fields(record)["stage"] == "unknown_pair"

    async def test_an_approved_entry_carries_the_intent_field_set(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        manager, _ = build_manager()
        signal = buy("100.00")
        assessment = manager.evaluate(signal, portfolio=Portfolio(free_quote=D("10000")))
        assert assessment.approved

        record = await _emit_one(caplog, signal, assessment, default_pairs())

        fields = _fields(record)
        assert fields["event"] == "intent_dispatched"
        assert fields["side"] == "BUY"
        assert fields["order_type"] == "LIMIT"
        # NOT asserted equal to each other: `entry_limit` is a placeholder equal
        # to the reference until the commit that derives it, and a test that
        # pinned the equality would encode the placeholder as correct. That the
        # two are distinct FIELDS from distinct sources is pinned below, on an
        # intent built with them unequal.
        assert fields["entry"] == assessment.intent.entry_limit
        assert fields["reference"] == assessment.intent.reference_price
        # Priced off the derived limit 100.10, not the close: 2% and 4% of it.
        assert fields["stop"] == D("98.10")
        assert fields["take_profit"] == D("104.10")
        assert "stage" not in fields
        assert "rule_fired" not in fields

    async def test_the_entry_line_reports_the_limit_and_the_reference_separately(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Applied slippage must be visible in one record rather than inferred
        from two, so `entry` and `reference` are two fields from two sources.

        Built directly with them UNEQUAL, which the type permits -- the
        invariant is `entry_limit >= reference_price`, not equality. The manager
        cannot yet produce an unequal pair, so a test routed through it could
        not tell one field read twice from two fields read once.
        """
        levels = entry_levels(entry="100.10")
        intent = EntryIntent(
            symbol=SYMBOL,
            side=OrderSide.BUY,
            quantity=D("1"),
            reference_price=D("100.00"),
            entry_limit=D("100.10"),
            levels=levels,
        )
        assessment = RiskAssessment(
            symbol=SYMBOL, approved=True, reason="ok", stage=None, intent=intent
        )
        signal = Signal(symbol=SYMBOL, action=SignalAction.BUY, price=D("100.00"), timestamp=NOW)

        record = await _emit_one(caplog, signal, assessment, default_pairs())

        fields = _fields(record)
        assert fields["entry"] == D("100.10")
        assert fields["reference"] == D("100.00")
        assert fields["entry"] != fields["reference"]

    async def test_an_approved_exit_omits_the_protective_levels(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An exit closes a position rather than opening one to protect, so its
        intent carries no levels -- absent fields, not null ones."""
        manager, _ = build_manager()
        portfolio = Portfolio(free_quote=D("0"), positions={SYMBOL: long_position(quantity="0.75")})
        signal = Signal(symbol=SYMBOL, action=SignalAction.CLOSE, price=D("123.45"), timestamp=NOW)
        assessment = manager.evaluate(signal, portfolio=portfolio)
        assert assessment.intent is not None
        assert assessment.intent.side is OrderSide.SELL

        record = await _emit_one(caplog, signal, assessment, default_pairs())

        fields = _fields(record)
        assert fields["side"] == "SELL"
        assert fields["quantity"] == D("0.75")
        assert fields["order_type"] == "MARKET"
        assert "stop" not in fields
        assert "take_profit" not in fields
        # A CLOSE dispatches MARKET, so "at what price" is unknown until it
        # fills and a field that would have to lie is omitted. Absent, not null.
        # Until this commit nothing asserted these -- the exit line carried
        # `entry` and no test would have failed if it stopped, or started.
        assert "entry" not in fields
        assert "reference" not in fields

    async def test_no_field_is_ever_null(self, caplog: pytest.LogCaptureFixture) -> None:
        """Absent, not null -- checked across every refusal path at once."""
        for _stage, build in _STAGE_CASES:
            caplog.clear()
            signal, assessment, pairs = build()
            record = await _emit_one(caplog, signal, assessment, pairs)
            assert None not in _fields(record).values()

    async def test_enums_cross_as_values_so_both_sinks_agree(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A `str, Enum` member reaches JSON as its value but text as
        `str(member)`. Passing `.value` is what keeps `action=BUY` from becoming
        `action=SignalAction.BUY` in exactly one of the two sinks."""
        from trading_bot.utils.logger import JsonFormatter, PlainFormatter

        signal, assessment, pairs = _case_limit_refused()
        record = await _emit_one(caplog, signal, assessment, pairs)

        assert "action=BUY" in PlainFormatter("%(message)s").format(record)
        assert '"action": "BUY"' in JsonFormatter().format(record)
        assert "SignalAction" not in PlainFormatter("%(message)s").format(record)

    async def test_the_pid_reaches_both_sinks_with_the_same_value(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """D5, and it needs the two-sink shape for the reason the enum test does.

        `record.process` is a NATIVE LogRecord attribute, so `surplus_fields`
        filters it out and it cannot arrive through `extra=`. Each sink
        therefore needs its own line -- `%(process)d` in the plain format, an
        explicit `"pid"` key in the JSON payload -- and two independent lines
        are exactly what can disagree. Catches either one being removed, and
        catches them rendering different values.
        """
        import os

        from trading_bot.utils.logger import _PLAIN_FORMAT, JsonFormatter, PlainFormatter

        signal, assessment, pairs = _case_limit_refused()
        record = await _emit_one(caplog, signal, assessment, pairs)

        plain = PlainFormatter(_PLAIN_FORMAT).format(record)
        rendered = JsonFormatter().format(record)

        assert f"pid={os.getpid()}" in plain
        assert f'"pid": {os.getpid()}' in rendered

    async def test_decimals_render_identically_and_exactly_in_both_sinks(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from trading_bot.utils.logger import JsonFormatter, PlainFormatter

        manager, _ = build_manager()
        signal = buy("100.00")
        assessment = manager.evaluate(signal, portfolio=Portfolio(free_quote=D("10000")))
        record = await _emit_one(caplog, signal, assessment, default_pairs())

        # 100.10, not 100.00: `entry` is the derived limit. The close is on the
        # same record as `reference`, and both render exactly in both sinks.
        assert "entry=100.10" in PlainFormatter("%(message)s").format(record)
        assert '"entry": "100.10"' in JsonFormatter().format(record)
        assert "reference=100.00" in PlainFormatter("%(message)s").format(record)

    async def test_no_log_field_collides_with_a_reserved_record_attribute(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """`Logger.makeRecord` raises at the call site on a reserved name, so a
        collision would surface as a KeyError from inside the handler."""
        emitted: set[str] = set()
        for _stage, build in _STAGE_CASES:
            caplog.clear()
            signal, assessment, pairs = build()
            emitted |= set(_fields(await _emit_one(caplog, signal, assessment, pairs)))

        reserved = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
            "message",
            "asctime",
        }
        assert emitted & reserved == set()


# --------------------------------------------------------------------------
# The chained handler
# --------------------------------------------------------------------------
def build_handler(
    *,
    risk: RiskManager | None = None,
    intent_logger: IntentLogger | None = None,
    portfolio: Portfolio | None = None,
    pairs: Mapping[str, PairContext] | None = None,
    executor: Any = None,
) -> Any:
    resolved_pairs = pairs if pairs is not None else default_pairs()
    manager, _ = build_manager(pairs=resolved_pairs)
    return _build_signal_handler(
        risk=risk if risk is not None else manager,
        intent_logger=intent_logger
        if intent_logger is not None
        else IntentLogger(pairs=resolved_pairs),
        portfolio=portfolio if portfolio is not None else Portfolio(free_quote=D("10000")),
        pairs=resolved_pairs,
        executor=executor,
    )


class TestChainedHandler:
    async def test_an_approved_signal_reaches_the_intent_logger(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        handler = build_handler()
        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            await handler(buy("100.00"), candle())

        assert len(_records(caplog, "intent_dispatched")) == 1

    async def test_a_raising_risk_manager_is_named_and_contained(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        pairs = default_pairs()
        boom, _ = build_manager(pairs=pairs)
        handler = build_handler(
            risk=BoomRiskManager(
                config=risk_config(),
                provider=FakeProvider(frames={SYMBOL: ohlcv(50)}, candles={SYMBOL: candle()}),
                pairs=pairs,
            ),
            pairs=pairs,
        )
        assert boom is not None

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            await handler(buy(), candle())  # must not raise

        failures = _records(caplog, "collaborator_failed")
        assert len(failures) == 1
        assert _fields(failures[0])["collaborator"] == "risk_manager"
        assert _fields(failures[0])["error_type"] == "RuntimeError"
        # The chain stopped: nothing downstream ran.
        assert _records(caplog, "intent_dispatched") == []

    async def test_a_raising_intent_logger_is_named_and_contained(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        pairs = default_pairs()
        handler = build_handler(intent_logger=BoomIntentLogger(pairs=pairs), pairs=pairs)

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            await handler(buy("100.00"), candle())  # must not raise

        failures = _records(caplog, "collaborator_failed")
        assert len(failures) == 1
        assert _fields(failures[0])["collaborator"] == "intent_logger"

    async def test_the_engines_own_catch_never_fires(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The load-bearing assertion. `_emit` catches with a bare
        `except Exception` and no structured fields, and the engine's failure
        counter is fed only from `_evaluate` -- so anything escaping this handler
        would be an unstructured traceback every bar, forever, with no
        quarantine. Driven through the real engine so the catch is the real one.
        """
        pairs = default_pairs()
        provider = FakeMarketDataProvider({_KEY: 100})
        strategy = ScriptedStrategy(result=buy("100.00"))
        engine = TradingEngine(provider, {_KEY: strategy})
        engine.on_signal(build_handler(intent_logger=BoomIntentLogger(pairs=pairs), pairs=pairs))
        await engine.start()

        with caplog.at_level(logging.DEBUG):
            await provider.emit(engine_candle())

        assert "Signal handler failed" not in caplog.text
        assert len(_records(caplog, "collaborator_failed")) == 1


# --------------------------------------------------------------------------
# Boot: the fail-fast refusals
# --------------------------------------------------------------------------
class TestBootRefusals:
    async def test_a_non_live_mode_is_refused_as_missing_not_forbidden(
        self, tmp_path: Path
    ) -> None:
        settings = write_settings(tmp_path, mode="paper")
        client = FakeRootClient()

        with pytest.raises(ConfigError, match="No composition root exists for mode 'paper'"):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the refusal precedes the body

        # Refused before anything was built, so there is nothing to close.
        assert client.close_calls == 0

    def test_a_duplicate_symbol_refuses_and_names_both_timeframes(self, tmp_path: Path) -> None:
        settings = write_settings(tmp_path, pairs=((SYMBOL, "1m", True), (SYMBOL, "5m", True)))

        with pytest.raises(ConfigError) as exc_info:
            _pair_timeframes(settings)

        message = str(exc_info.value)
        assert SYMBOL in message
        assert "1m" in message
        assert "5m" in message

    async def test_a_duplicate_symbol_refuses_the_boot(self, tmp_path: Path) -> None:
        settings = write_settings(tmp_path, pairs=((SYMBOL, "1m", True), (SYMBOL, "5m", True)))
        client = FakeRootClient()

        with pytest.raises(ConfigError, match="two timeframes"):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the refusal precedes the body

        # Pure check, so it costs no round trip -- and the client still closes.
        assert client.symbol_info_calls == []
        assert client.close_calls == 1

    def test_a_disabled_duplicate_does_not_refuse(self, tmp_path: Path) -> None:
        """`enabled_pairs` filters first, so a disabled second entry is not a clash."""
        settings = write_settings(tmp_path, pairs=((SYMBOL, "1m", True), (SYMBOL, "5m", False)))
        assert _pair_timeframes(settings) == {SYMBOL: "1m"}

    def test_no_pairs_at_all_refuses_and_says_the_list_is_empty(self, tmp_path: Path) -> None:
        """`TradingEngine.start` already rejects this, but with a bare ValueError
        -- not a TradingBotError -- several steps later, with a REST client and a
        WebSocket already open. Refusing here is the same answer, earlier, in a
        vocabulary that names config.yaml."""
        settings = write_settings(tmp_path, pairs=())

        with pytest.raises(ConfigError) as exc_info:
            _pair_timeframes(settings)

        message = str(exc_info.value)
        assert "trading.pairs is empty" in message
        assert "config.yaml" in message

    def test_all_pairs_disabled_refuses_and_says_so_distinctly(self, tmp_path: Path) -> None:
        """The two empty cases need opposite fixes, so they must not share a
        message. This is the one an operator hits after toggling a pair off to
        debug something and forgetting to toggle it back."""
        settings = write_settings(tmp_path, pairs=((SYMBOL, "1m", False), ("ETHUSDT", "5m", False)))

        with pytest.raises(ConfigError) as exc_info:
            _pair_timeframes(settings)

        message = str(exc_info.value)
        assert "all 2 configured pair(s) have enabled: false" in message
        assert "trading.pairs is empty" not in message

    def test_one_enabled_pair_is_enough(self, tmp_path: Path) -> None:
        settings = write_settings(tmp_path, pairs=((SYMBOL, "1m", True), ("ETHUSDT", "5m", False)))
        assert _pair_timeframes(settings) == {SYMBOL: "1m"}

    @pytest.mark.parametrize(
        ("pairs", "expected"),
        [
            ((), "trading.pairs is empty"),
            (((SYMBOL, "1m", False),), "have enabled: false"),
        ],
        ids=["empty", "all-disabled"],
    )
    async def test_an_empty_pair_set_refuses_the_boot(
        self, tmp_path: Path, pairs: Any, expected: str
    ) -> None:
        settings = write_settings(tmp_path, pairs=pairs)
        client = FakeRootClient()

        with pytest.raises(ConfigError, match=expected):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the refusal precedes the body

        # Pure check: refused before any round trip, and the client still closes.
        assert client.symbol_info_calls == []
        assert client.close_calls == 1

    async def test_an_unprimeable_symbol_refuses_the_boot(self, tmp_path: Path) -> None:
        settings = write_settings(tmp_path, pairs=(("DOGEUSDT", "1m", True),))
        client = FakeRootClient(unknown_symbols=frozenset({"DOGEUSDT"}))

        with pytest.raises(ExchangeAPIError, match="DOGEUSDT"):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the refusal precedes the body

        assert client.close_calls == 1

    async def test_a_missing_quote_asset_refuses_the_boot(self, tmp_path: Path) -> None:
        # The pair is quoted in BUSD too (P-3g): a USDT pair on a BUSD portfolio is
        # refused by `_require_one_quote_asset` before the account is read, and this
        # test is about the LATER refusal, an account with no BUSD entry.
        settings = write_settings(tmp_path, base_currency="BUSD")
        client = FakeRootClient(
            balances=[Balance(asset="USDT", free=D("5000"), locked=D("0"))],
            quote_assets={SYMBOL: "BUSD"},
        )

        with pytest.raises(ConfigError, match="no BUSD balance entry"):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the refusal precedes the body

        assert client.close_calls == 1

    async def test_a_zero_balance_is_a_valid_state_and_boots(self, tmp_path: Path) -> None:
        """get_balances returns every asset including zeros, so absent means
        absent -- and zero is a state the account can legitimately be in."""
        settings = write_settings(tmp_path)
        client = FakeRootClient(balances=[Balance(asset="USDT", free=D("0"), locked=D("0"))])

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.portfolio.free_quote == D("0")


class _WriteForbiddenClient(FakeRootClient):
    """A boot client for which ANY venue write fails the test and is recorded.

    The five writes on the port are listed by name. ``FakeRootClient`` already
    raises ``NotImplementedError`` from two of them, which a boot that caught
    broad exceptions could swallow; this one raises ``AssertionError`` and ALSO
    appends to ``writes``, so a test asserts the list is empty and a swallowed
    raise still leaves its mark.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.writes: list[str] = []

    def _forbid(self, name: str) -> None:
        self.writes.append(name)
        raise AssertionError(f"venue write {name} during a boot that must refuse first")

    async def create_order(self, request: OrderRequest) -> Order:
        self._forbid("create_order")
        raise AssertionError  # pragma: no cover - _forbid raised

    async def cancel_order(self, symbol: str, order_id: str) -> Order:
        self._forbid("cancel_order")
        raise AssertionError  # pragma: no cover - _forbid raised

    async def create_otoco_order_list(self, *args: Any, **kwargs: Any) -> Any:
        self._forbid("create_otoco_order_list")

    async def create_oto_order_list(self, *args: Any, **kwargs: Any) -> Any:
        self._forbid("create_oto_order_list")

    async def create_oco_order_list(self, *args: Any, **kwargs: Any) -> Any:
        self._forbid("create_oco_order_list")

    async def cancel_order_list(self, *args: Any, **kwargs: Any) -> Any:
        self._forbid("cancel_order_list")


class TestOneQuoteAssetPerPortfolio:
    """P-3g: an enabled pair quoted outside the portfolio's asset refuses the boot.

    The check is `_require_one_quote_asset`, called in `live_system` right after
    `_prime_pairs`. Its subject is the venue-reported quote asset against
    `trading.base_currency`, so the fakes here set the venue's answer through
    `FakeRootClient(quote_assets=...)` and never touch config.
    """

    async def test_a_usdt_pair_is_accepted(self, tmp_path: Path) -> None:
        """Catches the refusal firing on the ordinary case, which every other boot
        test also exercises -- this one names it, and asserts the boot got far
        enough to seed the portfolio in the quote asset."""
        settings = write_settings(tmp_path)
        client = _WriteForbiddenClient()

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.portfolio.quote_asset == "USDT"

        assert client.writes == []

    async def test_a_pair_quoted_in_another_asset_refuses_before_any_venue_write(
        self, tmp_path: Path
    ) -> None:
        """Catches the check being absent: a EUR pair on a USDT portfolio booted.

        The client fails on any write and records it, so the empty ``writes``
        asserts the refusal came first.
        """
        settings = write_settings(tmp_path, pairs=(("BTCEUR", "1m", True),))
        client = _WriteForbiddenClient(quote_assets={"BTCEUR": "EUR"})

        with pytest.raises(ConfigError, match="quote asset EUR"):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the refusal precedes the body

        assert client.writes == []
        assert client.close_calls == 1

    async def test_the_refusal_names_the_pair_and_both_assets_and_the_assumption(
        self, tmp_path: Path
    ) -> None:
        """Catches a message that omits what an operator must act on.

        Two pairs, one of them right: the message names the offending pair, its
        quote asset and the portfolio's, says why it matters, and does NOT name
        the pair that was fine as an offender.
        """
        settings = write_settings(tmp_path, pairs=((SYMBOL, "1m", True), ("ETHEUR", "5m", True)))
        client = FakeRootClient(quote_assets={"ETHEUR": "EUR"})

        with pytest.raises(ConfigError) as caught:
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the refusal precedes the body

        message = str(caught.value)
        assert "ETHEUR (quote asset EUR)" in message
        assert "portfolio's quote asset, USDT" in message
        assert "Settlement, sizing and fees assume one quote asset" in message
        assert f"{SYMBOL} (quote asset" not in message

    async def test_the_refusal_precedes_every_account_read_and_the_seeding(
        self, tmp_path: Path
    ) -> None:
        """Catches the refusal moving later in the boot (the ordering test).

        The journal shows the symbols were primed, because that is where the
        quote asset is learned, and shows NO account read, no order-list read,
        no seed and no stream: the refusal is the next thing after the priming.
        """
        journal: list[str] = []
        settings = write_settings(tmp_path, pairs=(("BTCEUR", "1m", True),))
        client = FakeRootClient(journal=journal, quote_assets={"BTCEUR": "EUR"})

        with pytest.raises(ConfigError):
            async with live_system(settings, client=client, stream=FakeStream(journal)):
                pass  # pragma: no cover - the refusal precedes the body

        assert journal == ["symbol_info:BTCEUR", "close_client"]


class TestQuoteAssetMatching:
    """`_seed_portfolio` takes a snapshot rather than reading one, so these need
    no client at all -- the boot reads balances once and hands the sequence to
    both consumers."""

    def test_matching_is_case_insensitive_on_both_sides(self) -> None:
        """`trading.base_currency` carries no validator of its own, so this code
        has to be correct standing alone. The Commit-2 validator is defence in
        depth, not a substitute."""
        balances = [Balance(asset="usdt", free=D("12"), locked=D("0"))]

        portfolio = _seed_portfolio(balances, quote_asset="uSdT")

        assert portfolio.free_quote == D("12")

    def test_the_normalised_form_is_what_lands_on_the_portfolio(self) -> None:
        """It is interpolated into refusal messages and future code will compare it."""
        balances = [Balance(asset="usdt", free=D("1"), locked=D("0"))]

        portfolio = _seed_portfolio(balances, quote_asset="usdt")

        assert portfolio.quote_asset == "USDT"

    async def test_a_lowercase_base_currency_in_config_still_boots(self, tmp_path: Path) -> None:
        settings = write_settings(tmp_path, base_currency="usdt")
        client = FakeRootClient()

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.portfolio.quote_asset == "USDT"
            assert system.portfolio.free_quote == D("5000")


class TestTheBootReadsBalancesOnce:
    """One account read, shared by the seeded portfolio and the holdings
    snapshot. The saved round trip is the smaller half: two reads could disagree
    if a balance moved between them, and the two consumers would then describe
    different accounts."""

    async def test_the_boot_reads_balances_exactly_once(self, tmp_path: Path) -> None:
        """Arity. `FakeRootClient` journals every call, so a second read is
        visible as a second entry rather than inferred from a counter."""
        # A SECOND ENABLED PAIR, because the holding below now EXCLUDES its
        # own pair from the boot gate (M5h-321b). This test is about the
        # recording, not the refusal; one pair alone would stop the boot
        # before it reached its subject. "ETHUSDT" carries no holding.
        settings = write_settings(
            tmp_path, pairs=((SYMBOL, TIMEFRAME, True), ("ETHUSDT", TIMEFRAME, True))
        )
        journal: list[str] = []
        client = FakeRootClient(
            balances=[
                Balance(asset="USDT", free=D("5000"), locked=D("0")),
                Balance(asset="BTC", free=D("0.5"), locked=D("0")),
            ],
            journal=journal,
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            # Both consumers ran: the portfolio is seeded AND the holding was
            # snapshotted, so the single read fed both rather than one of them.
            assert system.portfolio.free_quote == D("5000")
            assert system.portfolio.unmanaged_holdings == {SYMBOL: D("0.5")}

        assert journal.count("balances") == 1

    async def test_both_consumers_receive_the_same_snapshot_object(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """IDENTITY, not arity, and the two are different claims.

        One `get_balances` call can still hand the consumers different objects
        -- a defensive copy at either call site would do it -- and two objects
        are free to diverge later even though they agree now. Counting calls
        cannot see that; `is` can.

        The fixture can express it: `FakeRootClient.get_balances` returns
        `list(self._balances)`, a NEW list per call, so under a second read the
        two consumers would genuinely hold different objects and this assertion
        would fail rather than coincidentally hold.
        """
        from trading_bot.engine import modes

        seen: list[Sequence[Balance]] = []
        real_seed = modes._seed_portfolio
        real_snapshot = modes._snapshot_unmanaged_holdings

        # The signature is MIRRORED here, so it is a second place it lives.
        # Every restored field is forwarded rather than dropped: swallowing one
        # would make this wrapper silently disable that restore for every test
        # that monkeypatches through it.
        #
        # **THE MIRROR DRIFTED AT C3 AND THE FAILURE WAS A `TypeError`, WHICH
        # IS THE GOOD OUTCOME.** Adding two keyword-only parameters to
        # `_seed_portfolio` left this stub accepting the old three, and the
        # boot's call raised `unexpected keyword argument 'daily_history'`. A
        # `**kwargs`-swallowing stub would have kept passing while quietly
        # dropping both new fields on every test routed through it -- the
        # restore disabled, silently, exactly as the paragraph above warns.
        # Mirror it explicitly and let it break loudly.
        def recording_seed(
            balances: Sequence[Balance],
            *,
            quote_asset: str,
            ledger: Ledger | None = None,
            daily_history: dict[date, DaySummary] | None = None,
            lifetime_realised: Decimal | None = None,
        ) -> Portfolio:
            seen.append(balances)
            return real_seed(
                balances,
                quote_asset=quote_asset,
                ledger=ledger,
                daily_history=daily_history,
                lifetime_realised=lifetime_realised,
            )

        async def recording_snapshot(
            client: ExchangeClient,
            *,
            balances: Sequence[Balance],
            pairs: Mapping[str, PairContext],
            portfolio: Portfolio,
        ) -> None:
            seen.append(balances)
            await real_snapshot(client, balances=balances, pairs=pairs, portfolio=portfolio)

        monkeypatch.setattr(modes, "_seed_portfolio", recording_seed)
        monkeypatch.setattr(modes, "_snapshot_unmanaged_holdings", recording_snapshot)

        # A SECOND ENABLED PAIR, because the holding below now EXCLUDES its
        # own pair from the boot gate (M5h-321b). This test is about the
        # recording, not the refusal; one pair alone would stop the boot
        # before it reached its subject. "ETHUSDT" carries no holding.
        settings = write_settings(
            tmp_path, pairs=((SYMBOL, TIMEFRAME, True), ("ETHUSDT", TIMEFRAME, True))
        )
        client = FakeRootClient(
            balances=[
                Balance(asset="USDT", free=D("5000"), locked=D("0")),
                Balance(asset="BTC", free=D("0.5"), locked=D("0")),
            ]
        )

        async with live_system(settings, client=client, stream=FakeStream()):
            pass

        assert len(seen) == 2
        assert seen[0] is seen[1]


class TestUnmanagedHoldings:
    """The boot snapshot. Counted toward equity, never adopted as positions."""

    async def test_a_material_base_holding_is_recorded_but_never_a_position(
        self, tmp_path: Path
    ) -> None:
        """Adopting would manufacture the stopless state at every boot and would
        eventually have the bot sell an asset a human bought. Ignoring it would
        let a BUY pass ALREADY_IN_POSITION and pyramid onto it."""
        # A SECOND ENABLED PAIR, because the holding below now EXCLUDES its
        # own pair from the boot gate (M5h-321b). This test is about the
        # recording, not the refusal; one pair alone would stop the boot
        # before it reached its subject. "ETHUSDT" carries no holding.
        settings = write_settings(
            tmp_path, pairs=((SYMBOL, TIMEFRAME, True), ("ETHUSDT", TIMEFRAME, True))
        )
        client = FakeRootClient(
            balances=[
                Balance(asset="USDT", free=D("5000"), locked=D("0")),
                Balance(asset="BTC", free=D("0.5"), locked=D("0")),
            ]
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.portfolio.unmanaged_holdings == {SYMBOL: D("0.5")}
            assert system.portfolio.positions == {}  # never adopted
            assert not system.portfolio.has_position(SYMBOL)
            assert system.portfolio.has_unmanaged_holding(SYMBOL)

    async def test_the_recorded_quantity_is_total_because_equity_asks_what_is_owned(
        self, tmp_path: Path
    ) -> None:
        """Locked base is owned. Excluding it understates the denominator every
        sizing decision divides by."""
        # A SECOND ENABLED PAIR, because the holding below now EXCLUDES its
        # own pair from the boot gate (M5h-321b). This test is about the
        # recording, not the refusal; one pair alone would stop the boot
        # before it reached its subject. "ETHUSDT" carries no holding.
        settings = write_settings(
            tmp_path, pairs=((SYMBOL, TIMEFRAME, True), ("ETHUSDT", TIMEFRAME, True))
        )
        client = FakeRootClient(
            balances=[
                Balance(asset="USDT", free=D("5000"), locked=D("0")),
                Balance(asset="BTC", free=D("0.4"), locked=D("0.1")),
            ]
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.portfolio.unmanaged_holdings == {SYMBOL: D("0.5")}

    async def test_materiality_uses_free_because_dust_means_unsellable(
        self, tmp_path: Path
    ) -> None:
        """The two thresholds do NOT agree, and the asymmetry is deliberate.
        Equity asks what is owned (`total`); materiality asks whether this is
        dust, and dust is defined by sellability -- locked base cannot be sold,
        so it cannot help clear the threshold. Here free x 100 = 1 is below the
        symbol's min_notional of 10, so the holding does not block the pair even
        though its total value is 100.
        """
        settings = write_settings(tmp_path)
        client = FakeRootClient(
            balances=[
                Balance(asset="USDT", free=D("5000"), locked=D("0")),
                Balance(asset="BTC", free=D("0.01"), locked=D("0.99")),
            ]
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.portfolio.unmanaged_holdings == {}

    async def test_dust_below_min_notional_does_not_block_the_pair(self, tmp_path: Path) -> None:
        """A holding too small to sell must not refuse a symbol forever."""
        settings = write_settings(tmp_path)
        client = FakeRootClient(
            balances=[
                Balance(asset="USDT", free=D("5000"), locked=D("0")),
                Balance(asset="BTC", free=D("0.000001"), locked=D("0")),
            ]
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.portfolio.unmanaged_holdings == {}

    # ----------------------------------------------------------------------
    # The boot-time live-order-list scan (B2) and the nothing-tradeable exit (V2)
    # ----------------------------------------------------------------------
    async def test_a_live_list_of_ours_blocks_only_its_own_symbol(self, tmp_path: Path) -> None:
        """B2 refuses ONE symbol. Catches B1 -- a whole-boot refusal -- creeping in.

        Two pairs enabled, one carrying a live list of ours: the boot completes
        and the other pair stays tradeable. A B1 implementation would raise here.
        """
        settings = write_settings(
            tmp_path, pairs=((SYMBOL, TIMEFRAME, True), ("ETHUSDT", TIMEFRAME, True))
        )
        client = FakeRootClient(order_lists=[_live_list_for(SYMBOL)])

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert set(system.portfolio.blocked_symbols) == {SYMBOL}
            assert not system.portfolio.is_blocked("ETHUSDT")
            assert client.order_list_calls == 1  # one call, account-wide

    async def test_a_terminal_list_does_not_block(self, tmp_path: Path) -> None:
        """Catches the liveness test inverted -- the whole mechanism firing on
        the fourteen finished lists this account already carries."""
        settings = write_settings(tmp_path)
        client = FakeRootClient(order_lists=[_live_list_for(SYMBOL, status="ALL_DONE")])

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.portfolio.blocked_symbols == {}

    async def test_an_unrecognised_list_status_blocks(self, tmp_path: Path) -> None:
        """R-LV: the TERMINAL test is a blacklist, so an unknown status blocks.

        Catches a reviewer or author reaching for `resolution._is_live`, whose
        whitelist defaults the other way -- correctly, for its own caller.

        TWO pairs, so V2 does not fire and swallow the property under test. A
        one-pair fixture asserts B2 and V2 at once and cannot tell them apart --
        which it did, on the first run of this test.
        """
        settings = write_settings(
            tmp_path, pairs=((SYMBOL, TIMEFRAME, True), ("ETHUSDT", TIMEFRAME, True))
        )
        client = FakeRootClient(order_lists=[_live_list_for(SYMBOL, status="SOME_NEW_STATE")])

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.portfolio.is_blocked(SYMBOL)
            assert not system.portfolio.is_blocked("ETHUSDT")

    async def test_a_failed_enumeration_blocks_every_enabled_symbol(self, tmp_path: Path) -> None:
        """R-FC, and the highest-value mutation here: catches FAIL-OPEN.

        The call is account-wide, so its failure carries no symbol-specific
        information. Blocking one symbol -- or none -- would assert knowledge
        about the others that the boot does not have.
        """
        settings = write_settings(
            tmp_path, pairs=((SYMBOL, TIMEFRAME, True), ("ETHUSDT", TIMEFRAME, True))
        )
        client = FakeRootClient(order_lists_error=ExchangeAPIError("venue unreachable"))

        # "excluded", not "blocked": R5 gave the refusal a SECOND cause, so a
        # message asserting every pair is blocked would now be false whenever
        # one of them is merely pending. The cause is named per symbol in the
        # body instead -- see `TestTheBootGateSeesPending`.
        with pytest.raises(ConfigError, match="every enabled pair is excluded"):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the boot refuses before the body runs

    async def test_a_foreign_list_id_does_not_block(self, tmp_path: Path) -> None:
        """Catches prefix matching. `tb1-garbage` is ours-looking and is not ours;
        the library's own tag is not either. Refusing a symbol on somebody else's
        string is the failure the parse-don't-prefix rule exists to prevent."""
        settings = write_settings(tmp_path)
        client = FakeRootClient(
            order_lists=[
                _live_list_for(SYMBOL, client_id="x-HNA2TXFJ7f3a91"),
                _live_list_for(SYMBOL, client_id="tb1-garbage"),
                _live_list_for(SYMBOL, client_id=None),
            ]
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.portfolio.blocked_symbols == {}

    async def test_a_live_list_on_an_unconfigured_symbol_warns_and_blocks_nothing(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R-NE. `evaluate` already refuses an unconfigured symbol at
        UNKNOWN_PAIR, so a block would be a second mechanism for a refusal that
        already happens -- but the operator still needs telling."""
        settings = write_settings(tmp_path)
        client = FakeRootClient(order_lists=[_live_list_for("DOGEUSDT")])

        with caplog.at_level(logging.WARNING):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                assert system.portfolio.blocked_symbols == {}

        records = [r for r in caplog.records if r.name == "trading_bot.engine.modes"]
        assert any(getattr(r, "symbol", None) == "DOGEUSDT" for r in records)

    async def test_a_blocked_symbol_is_not_priced_and_not_counted_in_equity(self) -> None:
        """M2, and it catches M1 creeping back.

        `unmanaged_holdings` is summed by `equity` and enumerated by
        `marked_symbols`, and a symbol it cannot price refuses PORTFOLIO-WIDE
        under NO_MARK_PRICE. A block must not buy that coupling.
        """
        portfolio = Portfolio(
            free_quote=D("1000"),
            blocked_symbols={SYMBOL: "venue list 255471 is still working"},
        )

        assert portfolio.is_blocked(SYMBOL)
        assert portfolio.marked_symbols() == []
        assert portfolio.equity({}) == D("1000")

    async def test_the_boot_survives_when_one_pair_of_two_is_blocked(self, tmp_path: Path) -> None:
        """V2 is a FLOOR, not a policy: it fires only when nothing is left."""
        settings = write_settings(
            tmp_path, pairs=((SYMBOL, TIMEFRAME, True), ("ETHUSDT", TIMEFRAME, True))
        )
        client = FakeRootClient(order_lists=[_live_list_for(SYMBOL)])

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.portfolio.is_blocked(SYMBOL)

    async def test_the_boot_exits_when_every_enabled_pair_is_blocked(self, tmp_path: Path) -> None:
        """V2. A bot with nothing tradeable would otherwise connect, seed, and
        refuse every signal silently -- `M5_NUMBERS.md`'s "looks healthy while
        never trading". The message names each blocked symbol and its reason."""
        settings = write_settings(tmp_path)
        client = FakeRootClient(order_lists=[_live_list_for(SYMBOL)])

        with pytest.raises(ConfigError, match="nothing this bot can trade") as excinfo:
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the boot refuses before the body runs

        assert SYMBOL in str(excinfo.value)
        assert "255471" in str(excinfo.value)

    # ----------------------------------------------------------------------
    # The single-instance lock's wiring (D1). The lock itself is pinned in
    # tests/unit/test_instance_lock.py; these two pin where it sits.
    # ----------------------------------------------------------------------
    async def test_an_injected_client_does_not_take_the_lock(self, tmp_path: Path) -> None:
        """L1. Catches unconditional acquisition.

        An injected client authenticates nothing, so there is no venue access to
        serialise -- and acquiring anyway would make every test in this file
        contend for one lock file, serialising a suite over a resource that
        exists to serialise PROCESSES. That this test's own neighbours all pass
        is the other half of the evidence.
        """
        settings = write_settings(tmp_path)

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()):
            # Nothing holds it, so a bystander can take it.
            with acquire_instance_lock(tmp_path / ".bot.lock"):
                pass

    async def test_the_lock_is_taken_before_the_client_is_built(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """R-ORDER, and R-C beneath it: a refused instance must never authenticate.

        Catches the acquisition moved after client construction -- which reads
        as harmless and is not: a second process would sign in, prime symbols
        and read balances before being told to stop.

        `client=None` is what makes this reachable at all, since L1 gates
        acquisition on exactly that.
        """
        order: list[str] = []
        settings = write_settings(tmp_path)
        lock_path = tmp_path / ".bot.lock"

        from trading_bot.engine import modes as modes_module

        real_acquire = modes_module.acquire_instance_lock

        @contextmanager
        def recording_acquire(path: Path = lock_path) -> Iterator[None]:
            order.append("lock")
            with real_acquire(lock_path):
                yield

        class RecordingBinanceClient:
            @staticmethod
            async def create(_settings: Any) -> FakeRootClient:
                order.append("client")
                return FakeRootClient()

        monkeypatch.setattr(modes_module, "acquire_instance_lock", recording_acquire)
        monkeypatch.setattr(
            "trading_bot.exchange.binance_client.BinanceClient", RecordingBinanceClient
        )

        async with live_system(settings, stream=FakeStream()):
            pass

        assert order == ["lock", "client"]

    async def test_the_quote_asset_is_never_counted_as_an_unmanaged_holding(
        self, tmp_path: Path
    ) -> None:
        """It is already `free_quote`; counting it here would double it into equity."""
        settings = write_settings(tmp_path)
        client = FakeRootClient(balances=[Balance(asset="USDT", free=D("5000"), locked=D("0"))])

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.portfolio.unmanaged_holdings == {}
            assert system.portfolio.free_quote == D("5000")

    async def test_an_unpriceable_asset_is_ignored_with_a_warning_not_a_refusal(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Refusing the boot over an asset the bot does not trade is overreach.
        The resulting equity error is conservative -- understated -- and the
        warning is what stops it being invisible.

        **ROUTED, NOT WEAKENED (`M5g-080`).** This asserted the per-asset line
        at WARNING. Those lines are now DEBUG and one WARNING summary carries
        the fact, so the assertion follows the detail down a level rather than
        being dropped: it still demands the asset be NAMED, which is the half
        an operator can act on.
        """
        settings = write_settings(tmp_path)
        client = FakeRootClient(
            balances=[
                Balance(asset="USDT", free=D("5000"), locked=D("0")),
                Balance(asset="DOGE", free=D("1000"), locked=D("0")),  # no enabled pair
            ]
        )

        with caplog.at_level(logging.DEBUG, logger="trading_bot.engine.modes"):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                assert system.portfolio.unmanaged_holdings == {}

        messages = [r.getMessage() for r in caplog.records if r.name == "trading_bot.engine.modes"]
        assert any("DOGE" in m and "EXCLUDED FROM EQUITY" in m for m in messages)

    async def test_many_excluded_assets_produce_exactly_one_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """THE DEFECT (`M5g-080`). Catches the collapse being reverted.

        Run 2 put 501 of these into a 609-line log -- 82.3% of the run, and 501
        of its 503 WARNING lines -- so a B2 block line would have sat among them
        at an adjacent level. EXACT count, never `>=`: `M5g-097` is what an
        inequality costs, and over-counting is the direction this defect failed
        in.
        """
        settings = write_settings(tmp_path)
        client = FakeRootClient(
            balances=[
                Balance(asset="USDT", free=D("5000"), locked=D("0")),
                *(Balance(asset=f"COIN{n}", free=D("1000"), locked=D("0")) for n in range(25)),
            ]
        )

        with caplog.at_level(logging.WARNING, logger="trading_bot.engine.modes"):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass

        # **The assertion is on EVERY warning this logger emitted, not on the
        # summaries.** Filtering by event name first would count one summary
        # whether or not 25 per-asset lines came back beside it -- the flood is
        # exactly what must fail here, so the total is what is asserted.
        warned = [
            r
            for r in caplog.records
            if r.name == "trading_bot.engine.modes" and r.levelno == logging.WARNING
        ]
        assert len(warned) == 1
        assert getattr(warned[0], "event", None) == "boot_assets_excluded"
        assert warned[0].excluded_count == 25  # type: ignore[attr-defined]
        assert "25 asset(s) are EXCLUDED FROM EQUITY" in warned[0].getMessage()

    async def test_no_excluded_assets_produce_no_summary_at_all(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Catches a summary that reports zero.

        Silence is the pass, matching the B2 scan beside it. A line saying
        "0 asset(s) excluded" would fire on every healthy boot forever, which is
        the banner this collapse exists to remove rather than relocate.
        """
        settings = write_settings(tmp_path)
        client = FakeRootClient(balances=[Balance(asset="USDT", free=D("5000"), locked=D("0"))])

        with caplog.at_level(logging.DEBUG, logger="trading_bot.engine.modes"):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass

        assert [
            r for r in caplog.records if getattr(r, "event", None) == "boot_assets_excluded"
        ] == []

    async def test_the_per_asset_detail_is_complete_at_debug(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Catches the detail being sampled into the summary, or dropped.

        An operator debugging equity needs every excluded asset, not an
        arbitrary five of five hundred -- a sample reads as the whole set. The
        full list survives at DEBUG; the summary carries no names at all.
        """
        settings = write_settings(tmp_path)
        client = FakeRootClient(
            balances=[
                Balance(asset="USDT", free=D("5000"), locked=D("0")),
                Balance(asset="DOGE", free=D("1000"), locked=D("0")),
                Balance(asset="SHIB", free=D("2000"), locked=D("0")),
            ]
        )

        with caplog.at_level(logging.DEBUG, logger="trading_bot.engine.modes"):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass

        debug = [
            r.getMessage()
            for r in caplog.records
            if r.name == "trading_bot.engine.modes" and r.levelno == logging.DEBUG
        ]
        assert any("DOGE" in m and "EXCLUDED FROM EQUITY" in m for m in debug)
        assert any("SHIB" in m and "EXCLUDED FROM EQUITY" in m for m in debug)

    async def test_a_non_ascii_asset_name_cannot_break_the_summary(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Catches an asset name being interpolated back into the summary.

        Run 2's account really held assets named `这是测试币` and `币安人生`. The
        summary is unbreakable by them because it carries NO name -- only a
        count and the quote asset -- and this pins that property rather than
        trusting it. The DEBUG line does carry the name, and must survive it.
        """
        settings = write_settings(tmp_path)
        client = FakeRootClient(
            balances=[
                Balance(asset="USDT", free=D("5000"), locked=D("0")),
                Balance(asset="这是测试币", free=D("999"), locked=D("0")),
            ]
        )

        with caplog.at_level(logging.DEBUG, logger="trading_bot.engine.modes"):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass

        summaries = [
            r for r in caplog.records if getattr(r, "event", None) == "boot_assets_excluded"
        ]
        assert len(summaries) == 1
        assert "这是测试币" not in summaries[0].getMessage()
        assert "1 asset(s) are EXCLUDED FROM EQUITY" in summaries[0].getMessage()

        debug = [
            r.getMessage()
            for r in caplog.records
            if r.name == "trading_bot.engine.modes" and r.levelno == logging.DEBUG
        ]
        assert any("这是测试币" in m for m in debug)

    async def test_the_escalation_is_a_boot_warning_never_critical(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An unmanaged holding is an ordinary state of a shared account and will
        be true on many boots. At CRITICAL it would train an operator to skim the
        level that carries the one condition nothing can resolve."""
        # A SECOND ENABLED PAIR, because the holding below now EXCLUDES its
        # own pair from the boot gate (M5h-321b). This test is about the
        # recording, not the refusal; one pair alone would stop the boot
        # before it reached its subject. "ETHUSDT" carries no holding.
        settings = write_settings(
            tmp_path, pairs=((SYMBOL, TIMEFRAME, True), ("ETHUSDT", TIMEFRAME, True))
        )
        client = FakeRootClient(
            balances=[
                Balance(asset="USDT", free=D("5000"), locked=D("0")),
                Balance(asset="BTC", free=D("0.5"), locked=D("0")),
            ]
        )

        with caplog.at_level(logging.WARNING, logger="trading_bot.engine.modes"):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass

        ours = [r for r in caplog.records if r.name == "trading_bot.engine.modes"]
        assert any(r.levelno == logging.WARNING and SYMBOL in r.getMessage() for r in ours)
        assert not any(r.levelno >= logging.CRITICAL for r in ours)

    async def test_the_snapshot_is_taken_before_any_socket(self, tmp_path: Path) -> None:
        """It joins the other four boot refusals ahead of anything going live.

        It has to be priced over REST for exactly this reason: the provider's
        buffers are empty until `start()`, and `start()` runs after this context
        manager has yielded -- so `last_candle` has nothing to give at boot.
        """
        # A SECOND ENABLED PAIR, because the holding below now EXCLUDES its
        # own pair from the boot gate (M5h-321b). This test is about the
        # recording, not the refusal; one pair alone would stop the boot
        # before it reached its subject. "ETHUSDT" carries no holding.
        settings = write_settings(
            tmp_path, pairs=((SYMBOL, TIMEFRAME, True), ("ETHUSDT", TIMEFRAME, True))
        )
        journal: list[str] = []
        stream = FakeStream(journal=journal)
        client = FakeRootClient(
            balances=[
                Balance(asset="USDT", free=D("5000"), locked=D("0")),
                Balance(asset="BTC", free=D("0.5"), locked=D("0")),
            ],
            journal=journal,
        )

        async with live_system(settings, client=client, stream=stream) as system:
            assert system.portfolio.unmanaged_holdings == {SYMBOL: D("0.5")}
            assert journal.index("balances") < journal.index(f"ticker:{SYMBOL}")
            # Nothing has gone live: the snapshot is complete and the stream has
            # never been started.
            assert stream.start_calls == 0
            assert "stream_start" not in journal

    def test_a_close_on_an_unmanaged_symbol_finds_nothing_to_close(self) -> None:
        """ "The bot never sells it" is enforced by the EXISTING code path -- no
        Position is constructed, so `_exit_assessment` takes its NOTHING_TO_CLOSE
        branch. No new guard, which is the point."""
        manager, _ = build_manager()
        portfolio = Portfolio(free_quote=D("10000"), unmanaged_holdings={SYMBOL: D("0.5")})

        assessment = manager.evaluate(
            Signal(symbol=SYMBOL, action=SignalAction.CLOSE, price=D("100"), timestamp=NOW),
            portfolio=portfolio,
        )

        assert assessment.stage is RefusalStage.NOTHING_TO_CLOSE

    def test_an_unmanaged_holding_counts_toward_equity(self) -> None:
        """The denominator of every sizing decision and of the daily-loss cap."""
        portfolio = Portfolio(free_quote=D("1000"), unmanaged_holdings={SYMBOL: D("2")})
        assert portfolio.equity({SYMBOL: D("150")}) == D("1300")

    def test_equity_raises_when_an_unmanaged_holding_cannot_be_marked(self) -> None:
        portfolio = Portfolio(free_quote=D("1000"), unmanaged_holdings={SYMBOL: D("2")})
        with pytest.raises(ValueError, match="no mark price for unmanaged holding"):
            portfolio.equity({})


# --------------------------------------------------------------------------
# Boot: what gets assembled
# --------------------------------------------------------------------------
class TestBootAssembly:
    async def test_the_container_carries_every_collaborator(self, tmp_path: Path) -> None:
        settings = write_settings(tmp_path)

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            assert isinstance(system, LiveSystem)
            assert system.settings is settings
            assert isinstance(system.engine, TradingEngine)
            assert isinstance(system.risk, RiskManager)
            assert isinstance(system.intent_logger, IntentLogger)
            assert system.pairs.keys() == {SYMBOL}
            assert system.pairs[SYMBOL].timeframe == TIMEFRAME

    async def test_the_root_wires_the_watchdog_to_the_provider_and_the_engine(
        self, tmp_path: Path
    ) -> None:
        """P-3l: the engine owns a watchdog, arms it with the pairs, and a bar through
        the provider reaches it -- so the chain observer is connected, not merely built.

        The task starts with the engine and is gone when the root's teardown has run.
        """
        settings = write_settings(tmp_path)
        stream = FakeStream()

        async with live_system(settings, client=FakeRootClient(), stream=stream) as system:
            watchdog = system.engine.watchdog
            assert watchdog is not None
            assert not watchdog.running
            await system.engine.start()
            assert watchdog.running
            assert watchdog.watched == [(SYMBOL, TIMEFRAME)]
            armed_at = watchdog.last_arrival(SYMBOL, TIMEFRAME)
            assert armed_at is not None

            # The monotonic clock ticks in ~15 ms steps on Windows, so a bar
            # delivered at once would read as the same instant it was armed at.
            await asyncio.sleep(0.05)
            await stream.handlers[(SYMBOL, TIMEFRAME)](candle("100"))

            arrived_at = watchdog.last_arrival(SYMBOL, TIMEFRAME)
            assert arrived_at is not None
            assert arrived_at > armed_at

        assert not watchdog.running

    async def test_the_container_is_frozen(self, tmp_path: Path) -> None:
        settings = write_settings(tmp_path)

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            with pytest.raises(FrozenInstanceError):
                system.portfolio = Portfolio()  # type: ignore[misc]

    async def test_symbol_info_is_fetched_once_per_distinct_symbol(self, tmp_path: Path) -> None:
        """One round trip per symbol, not per pair: the cache is symbol-keyed."""
        settings = write_settings(tmp_path, pairs=((SYMBOL, "1m", True), ("ETHUSDT", "5m", True)))
        client = FakeRootClient()

        async with live_system(settings, client=client, stream=FakeStream()):
            pass

        assert client.symbol_info_calls == [SYMBOL, "ETHUSDT"]

    async def test_exactly_one_signal_handler_is_registered(self, tmp_path: Path) -> None:
        settings = write_settings(tmp_path)

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            handlers = system.engine._signal_handlers
            assert len(handlers) == 1

    async def test_the_wired_handler_produces_the_intent_stream(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """End to end through the assembled root: a signal in, a schema line out."""
        settings = write_settings(tmp_path)

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
                await system.engine._emit(buy("100.00"), candle())

        assert len(_records(caplog, "intent_dispatched")) == 1

    async def test_the_portfolio_is_a_boot_snapshot(self, tmp_path: Path) -> None:
        """Nothing mutates it in M4a; it is a photograph, not yet a ledger."""
        settings = write_settings(tmp_path)
        client = FakeRootClient(balances=[Balance(asset="USDT", free=D("777"), locked=D("3"))])

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            before = system.portfolio.free_quote
            await system.engine._emit(buy("100.00"), candle())
            assert system.portfolio.free_quote == before == D("777")


class _ReadableRootClient(FakeRootClient):
    """A root client that also answers the reconciler's enumeration.

    ``FakeRootClient`` raises ``NotImplementedError`` for it, which is right for
    every test that must not reach the venue. The reconciler does reach it, so
    this narrows the fake exactly as far as the driver needs and no further.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.enumerations: list[str] = []

    async def get_own_open_orders(
        self, symbol: str, *, timeout_s: float | None = None, attempts: int | None = None
    ) -> list[Order]:
        self.enumerations.append(symbol)
        return []


def _unprotected_position(symbol: str) -> Position:
    """An open position with nothing requested: classifies ABSENT_BY_DESIGN.

    Chosen because that is the one verdict the pass STAMPS on a first read, so
    ``last_reconciled_at`` moves from ``None`` to a datetime and gives the
    behavioural test below an observable marker that no other collaborator
    writes.
    """
    return Position(
        symbol=symbol,
        side=PositionSide.LONG,
        quantity=D("0.001"),
        entry_price=D("47000"),
        entry_bar_time=NOW,
        protection=ProtectionState.UNKNOWN,
    )


class TestReconcileThenDecide:
    """The reconciler subscribes to candles, and it subscribes FIRST."""

    async def test_candle_subscribers_run_reconcile_then_resolve_then_decide(
        self, tmp_path: Path
    ) -> None:
        """Registration order, which is a consequence of WHERE each registration
        happens: this root subscribes before it yields, and `TradingEngine.start`
        subscribes only when `run()` is called afterwards. Nothing asserted that,
        and an inversion's symptom -- evaluation reading a bar-old ledger -- is
        silent.

        THREE subscribers now, and the middle one is what makes Option 4
        correct: the executor resolves an ambiguous write from the previous bar
        out of THIS bar's fresh budget, before the engine can dispatch anything
        new. Moving it after the engine's hook would resolve the ambiguity only
        after a second placement had already been decided on a portfolio that
        does not know about the first.
        """
        settings = write_settings(tmp_path)

        async with live_system(
            settings, client=_ReadableRootClient(), stream=FakeStream()
        ) as system:
            await system.engine.start()

            handlers = system.provider._handlers  # type: ignore[attr-defined]
            assert handlers[0] is system.reconciler
            assert handlers[1] is system.executor
            assert handlers[2].__self__ is system.engine  # type: ignore[attr-defined]

    async def test_a_later_subscriber_already_sees_the_reconciliation_from_the_same_candle(
        self, tmp_path: Path
    ) -> None:
        """THE PROPERTY THE OTHER TWO TESTS EXIST TO PROTECT, and neither pins it.

        Registration order and `_notify`'s iteration order can both hold while
        evaluation on bar N still reads bar N-1's ledger -- a driver that
        SCHEDULED its work instead of performing it inline would satisfy both
        and break this. So this observes the effect rather than the order: a spy
        registered immediately after the reconciler, with no intervening await
        for a scheduled task to sneak through, reads the marker the pass writes.

        The spy sits at index 2, after the reconciler and the executor,
        and the engine's hook at index 3, so a write
        visible to the spy was necessarily complete before the engine ran --
        `_notify` awaits its subscribers in turn.
        """
        settings = write_settings(tmp_path)
        stream = FakeStream()
        seen_by_spy: list[datetime | None] = []

        async with live_system(settings, client=_ReadableRootClient(), stream=stream) as system:
            position = _unprotected_position(SYMBOL)
            system.portfolio.positions[SYMBOL] = position

            async def spy(candle: Candle) -> None:
                seen_by_spy.append(position.last_reconciled_at)

            system.provider.on_candle(spy)
            await system.engine.start()

            assert position.last_reconciled_at is None
            await stream.handlers[(SYMBOL, TIMEFRAME)](engine_candle())

        assert len(seen_by_spy) == 1, "the spy did not run: the candle never reached _notify"
        assert seen_by_spy[0] is not None


# --------------------------------------------------------------------------
# Teardown and ownership
# --------------------------------------------------------------------------
class TestTeardown:
    async def test_the_client_is_closed_exactly_once_on_the_normal_path(
        self, tmp_path: Path
    ) -> None:
        settings = write_settings(tmp_path)
        client = FakeRootClient()

        async with live_system(settings, client=client, stream=FakeStream()):
            assert client.close_calls == 0

        assert client.close_calls == 1

    async def test_the_provider_does_not_close_an_injected_client(self, tmp_path: Path) -> None:
        """`owns_client = client is None`, so under injection the provider closes
        nothing -- which is exactly why the root has to."""
        settings = write_settings(tmp_path)
        client = FakeRootClient()

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            await system.provider.stop()
            assert client.close_calls == 0

        assert client.close_calls == 1

    async def test_the_stream_stops_before_the_client_closes(self, tmp_path: Path) -> None:
        journal: list[str] = []
        settings = write_settings(tmp_path)
        client = FakeRootClient(journal=journal)
        stream = FakeStream(journal)

        async with live_system(settings, client=client, stream=stream) as system:
            await system.engine.start()
        assert journal.index("stream_stop") < journal.index("close_client")
        assert journal[-1] == "close_client"

    async def test_the_client_closes_when_the_body_raises(self, tmp_path: Path) -> None:
        settings = write_settings(tmp_path)
        client = FakeRootClient()

        with pytest.raises(RuntimeError, match="body exploded"):
            async with live_system(settings, client=client, stream=FakeStream()):
                raise RuntimeError("body exploded")

        assert client.close_calls == 1

    async def test_the_client_closes_when_engine_construction_raises(self, tmp_path: Path) -> None:
        """The window the nested `finally` exists for: the provider is built and
        its stream owns a second connection, but `engine` is never bound. A
        single `finally` naming `engine` would raise UnboundLocalError here and
        mask the real error."""
        settings = write_settings(tmp_path, strategy="no_such_strategy")
        client = FakeRootClient()
        stream = FakeStream()

        with pytest.raises(StrategyNotFoundError, match="no_such_strategy"):
            async with live_system(settings, client=client, stream=stream):
                pass  # pragma: no cover - construction fails first

        assert client.close_calls == 1
        assert stream.stop_calls == 1  # the provider was still torn down

    async def test_a_balances_failure_closes_the_client(self, tmp_path: Path) -> None:
        settings = write_settings(tmp_path)
        client = FakeRootClient(balances_error=ExchangeAPIError("account unavailable"))

        with pytest.raises(ExchangeAPIError, match="account unavailable"):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the refusal precedes the body

        assert client.close_calls == 1

    async def test_stopping_a_never_started_engine_does_not_raise(self, tmp_path: Path) -> None:
        """The root's inner `finally` runs whether or not `run()` was ever
        called, so `stop()` has to tolerate an engine that never started.

        **The assertion was `>= 1` and is now exact (`M5g-093`).** It drove this
        path all along and could see only half of it: `>= 1` catches a teardown
        that never happened and is blind to one that happened three times, which
        is precisely the direction the missing idempotence guards failed in. An
        expressive fixture whose assertion did not look.

        One is the whole count, and it is reached the long way: both
        `engine.stop()` calls return early -- the engine never started, so it
        started no provider and has nothing to release -- and the single
        `stream.stop()` comes from the root's own `provider.stop()`.
        """
        settings = write_settings(tmp_path)
        stream = FakeStream()

        async with live_system(settings, client=FakeRootClient(), stream=stream) as system:
            assert stream.start_calls == 0
            await system.engine.stop()  # explicit, before the finally does it again

        assert stream.stop_calls == 1


# --------------------------------------------------------------------------
# A refusal has to fail *cleanly*, all the way out to the process exit code
# --------------------------------------------------------------------------
class TestBootRefusalsReachTheCli:
    """A fail-fast that fails ugly is half-built.

    Every boot refusal now propagates out of an ``async with``, through
    ``asyncio.run``, to ``main``'s ``except TradingBotError``. What the operator
    must see is the message and a non-zero status -- not a traceback.
    """

    @pytest.mark.parametrize(
        "exc_type",
        [ConfigError, ExchangeAPIError, StrategyNotFoundError],
        ids=["config", "exchange", "strategy"],
    )
    def test_every_refusal_type_is_caught_by_the_cli_handler(self, exc_type: type) -> None:
        """All four refusal classes raise one of these, and `main` catches the
        common base -- so none of them can reach the user as a traceback."""
        assert issubclass(exc_type, TradingBotError)

    def test_the_cli_exits_non_zero_without_a_traceback(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Driven through the real ``main``: parser, settings, logging, dispatch.

        The paper-mode refusal is the one that needs no client at all, so this
        stays hermetic while exercising the identical except-clause every other
        refusal lands in.

        Startup provenance is replaced with an accepted verdict: ``main``
        refuses ``run`` before dispatch otherwise, and this test's subject is
        the refusal dispatch raises.
        """
        import trading_bot.main as cli
        from trading_bot.main import main

        class _AcceptedProvenance:
            accepted = True
            refusal_reasons: tuple[str, ...] = ()

            def log_fields(self) -> dict[str, str | int | bool]:
                return {"verdict": "accepted"}

        monkeypatch.setattr(cli, "collect_provenance", lambda *_a, **_k: _AcceptedProvenance())

        path = tmp_path / "cli_config.yaml"
        path.write_text(
            "mode: paper\n"
            "strategy:\n  name: sma_crossover\n"
            "backtesting:\n  start_date: '2024-01-01'\n  end_date: '2024-02-01'\n"
            "logging:\n  console: false\n  file:\n    enabled: false\n",
            encoding="utf-8",
        )

        root = logging.getLogger()
        saved_handlers, saved_level = list(root.handlers), root.level
        try:
            code = main(["--config", str(path), "run"])
        finally:
            root.handlers[:] = saved_handlers
            root.setLevel(saved_level)

        assert code == 1
        assert "Traceback" not in capsys.readouterr().err


# --------------------------------------------------------------------------
# The store's reader
# --------------------------------------------------------------------------
#: The seven values a restored record carries, written once so the test that
#: saves them and the test that reads them back cannot drift apart. Every money
#: value keeps trailing zeros, so a `str` comparison catches a `Decimal` that
#: round-tripped through a `float` and came back numerically equal.
_STORED = store.PendingRecord(
    symbol=SYMBOL,
    entry_bar_time=_LIST_BAR,
    generation=0,
    quantity=D("0.02310000"),
    entry_limit=D("60123.45000000"),
    stop_loss=D("58000.00000000"),
    take_profit=D("63000.00000000"),
    protective_quantity=None,
)

#: The same seven values in the executor's type. Written out rather than mapped
#: by a helper: a helper here would be the mapping under test, comparing it
#: against itself.
_EXPECTED = PendingPlacement(
    symbol=SYMBOL,
    entry_bar_time=_LIST_BAR,
    generation=0,
    quantity=D("0.02310000"),
    entry_limit=D("60123.45000000"),
    stop_loss=D("58000.00000000"),
    take_profit=D("63000.00000000"),
)


class TestTheStoreIsReadAtBoot:
    """Piece 1 gains a reader: the root restores what a dead process could not resolve.

    The previous commit made the executor WRITE its pending set through a
    callable the root injects, and nothing read it -- a write path with no
    reader, deliberately. These pin the other half.

    **Every test here writes through the store's own ``save``**, at its own
    default path, which under the module's ``chdir`` fixture lands inside
    ``tmp_path``. Hand-writing JSON would pin this file's idea of the format
    rather than the format, and the round trip is the thing being tested.
    """

    async def test_a_ledger_dated_today_reaches_realised_today_through_the_root(
        self, tmp_path: Path
    ) -> None:
        """The restore's whole point: a same-day restart no longer forgets.

        MUTATION: drop the `ledger=` argument from the `_seed_portfolio` call,
        which is the state every run before this commit was in. `realised_today`
        then reads `Decimal(0)` and the daily-loss limit's realised term is back
        to being structurally dead.

        Driven through `live_system` rather than `_restore_ledger` alone,
        because the mapping being correct and the mapping being CALLED are
        different claims and only the second was ever missing.

        **THE STORED COUNT IS 3 AND NOT 0, DELIBERATELY.** This test is named
        for the restore reaching the domain, and with a stored `trades_count`
        of 0 it could not see `_restore_ledger` DROPPING that field: the
        expected `Ledger` defaults to 0 too, so both sides agreed by accident.
        A fixture that cannot express the mutation abstains no matter what the
        test is called. MEASURED: with 3 stored and the field dropped, this
        fails at `trades_count=0 != 3`.
        """
        settings = write_settings(tmp_path)
        today = datetime.now(timezone.utc)
        stored = store.LedgerRecord(
            realised_pnl=D("-35.38691640"), pnl_date=today.date(), trades_count=3
        )
        store.save(store.PersistedState(ledger=stored))

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            assert system.portfolio.ledger == Ledger(
                realised_pnl=D("-35.38691640"), pnl_date=today.date(), trades_count=3
            )
            assert system.portfolio.realised_today(today) == D("-35.38691640")
            # Exactness, not equality: a value that lost its scale through a
            # float hop would still compare equal.
            assert str(system.portfolio.realised_today(today)) == "-35.38691640"

    async def test_a_ledger_dated_yesterday_reads_zero_but_is_still_held(
        self, tmp_path: Path
    ) -> None:
        """Restore is UNCONDITIONAL; staleness is a read-side derivation.

        MUTATION: filter by date in `_restore_ledger` -- return `None` for a
        ledger not dated today. `realised_today` would still read zero, so a
        test asserting only the read would PASS. The `ledger ==` assertion is
        the one that bites, and both are here for exactly that reason.

        Why it matters that the record survives: a boot-time filter cannot tell
        "yesterday, correctly zero today" from "today, wrongly discarded" when
        the clock or the file is off by a boundary, and the discarded figure has
        no other record.
        """
        settings = write_settings(tmp_path)
        now = datetime.now(timezone.utc)
        yesterday = (now - timedelta(days=1)).date()
        stored = store.LedgerRecord(realised_pnl=D("-99.5"), pnl_date=yesterday)
        store.save(store.PersistedState(ledger=stored))

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            # HELD, not discarded.
            assert system.portfolio.ledger == Ledger(realised_pnl=D("-99.5"), pnl_date=yesterday)
            # And READ as zero, because the day has rolled.
            assert system.portfolio.realised_today(now) == D("0")

    async def test_a_missing_store_leaves_the_ledger_absent(self, tmp_path: Path) -> None:
        """ABSENT, not zero, and the boot writes nothing.

        MUTATION: have `_restore_ledger` return `Ledger(realised_pnl=D("0"),
        ...)` for a missing store. Every reader would behave identically --
        `realised_today` returns zero either way -- so only the `is None`
        assertion can catch it, and the distinction is the one `store.py`
        documents as load-bearing.
        """
        settings = write_settings(tmp_path)
        assert not (tmp_path / "data" / "state.json").exists()

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            assert system.portfolio.ledger is None
            assert system.portfolio.realised_today(datetime.now(timezone.utc)) == D("0")

        # Boot performs NO write: the store is untouched until a placement.
        assert not (tmp_path / "data" / "state.json").exists()

    async def test_a_stored_pending_record_maps_to_the_executors_type_field_for_field(
        self, tmp_path: Path
    ) -> None:
        """The whole point: a record survives the process that could not resolve it.

        **RENAMED AT M5l P83 (C33), from
        ``test_a_restored_record_reaches_the_executor_field_for_field``**: since
        C32a the record no longer reaches the executor through the root, and
        the test's subject is the mapping alone, on ``_restore_pending``.

        Equality on a frozen dataclass compares ALL SEVEN fields, so this cannot
        rot when an eighth is added -- it fails instead, which is the correct
        response to a field the mapping forgot.

        **CHANGED AT M5l P81 (C32a), under the owner's ruled-overturn
        authority.** The owner's Q3(a) resolves a restored placement AT BOOT,
        which overturns the first-candle resolution this test used to pin
        through the root: *"It also pins that NOTHING RESOLVES AT BOOT"*. Its
        subject -- the store-to-executor mapping, field for field, through a
        real JSON round trip -- is now pinned where the mapping lives, on
        ``_restore_pending`` over what ``store.load`` returns. The old
        assertions read ``assert list(system.executor._pending) == [SYMBOL]``
        and ``assert restored == _EXPECTED`` inside ``live_system``. MUTATION:
        drop a field in ``_restore_pending``.
        """
        store.save(store.PersistedState(pending=(_STORED,)))
        # The isolation is asserted, not assumed: this is what proves the module
        # fixture redirected the read away from the repository's own `data/`.
        assert (tmp_path / "data" / "state.json").exists()

        records = _restore_pending(store.load())

        assert len(records) == 1
        restored = records[0]
        assert restored == _EXPECTED
        # Exactness, not equality: `Decimal("0.0231") == Decimal("0.02310000")`
        # is True, so `==` alone would not catch a value that lost its scale
        # on the way through JSON.
        assert str(restored.quantity) == "0.02310000"
        assert str(restored.entry_limit) == "60123.45000000"
        assert isinstance(restored, PendingPlacement)
        assert str(restored.stop_loss) == "58000.00000000"
        assert str(restored.take_profit) == "63000.00000000"
        assert restored.entry_bar_time.tzinfo is not None

    async def test_a_corrupt_store_refuses_the_boot_before_any_venue_call(
        self, tmp_path: Path
    ) -> None:
        """The ruling: refuse, and refuse before a socket, a signature or a credential.

        **The journal is what makes this a real ordering assertion.** An
        exception raised after the client had primed symbols and read balances
        would satisfy ``pytest.raises`` identically, so asserting only that
        ``StoreCorruptError`` escaped would pin the refusal and not its
        position. ``FakeRootClient`` records every call it serves; the
        assertion is that it served none.

        ``close_calls == 0`` is deliberate and is NOT a leak this commit
        introduces. The refusal happens before ``resolved_client`` is bound, so
        there is nothing to close -- exactly as the mode-check refusal above it
        has always behaved. An injected client on this path is the caller's to
        close, because the root never took it.
        """
        settings = write_settings(tmp_path)
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "state.json").write_text("{ truncated", encoding="utf-8")
        journal: list[str] = []
        client = FakeRootClient(journal=journal)

        with pytest.raises(store.StoreCorruptError) as excinfo:
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the boot must not reach here

        assert "not valid JSON" in str(excinfo.value)
        assert journal == []
        assert client.symbol_info_calls == []
        assert client.order_list_calls == 0
        assert client.close_calls == 0

    async def test_a_truncated_record_refuses_the_boot_too(self, tmp_path: Path) -> None:
        """A parseable file can still be corrupt, and this is the case that motivated it.

        ``stop_loss`` and ``take_profit`` are REQUIRED keys carrying a nullable
        type. A record missing them is valid JSON and would have parsed as an
        UNPROTECTED placement had they defaulted -- silently, in the direction
        that under-states protection. This drives that through the root rather
        than through ``load`` alone, so the refusal is pinned where an operator
        meets it.
        """
        settings = write_settings(tmp_path)
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "state.json").write_text(
            '{"schema": 1, "ledger": null, "pending": [{"symbol": "BTCUSDT", '
            '"entry_bar_time": "2026-08-14T12:00:00+00:00", "generation": 0, '
            '"quantity": "1", "entry_limit": "2"}]}',
            encoding="utf-8",
        )
        client = FakeRootClient()

        with pytest.raises(store.StoreCorruptError):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the boot must not reach here

        assert client.symbol_info_calls == []

    async def test_no_store_is_a_first_boot_and_not_corruption(self, tmp_path: Path) -> None:
        """``load`` returns ``None`` for a missing file, and that path must be ordinary.

        Conflating it with corruption would refuse every first boot, which is
        the failure a store that raises on everything would produce.
        """
        settings = write_settings(tmp_path)
        assert not (tmp_path / "data" / "state.json").exists()

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            assert system.executor._pending == {}

    async def test_a_restored_ledger_survives_the_next_pending_write(self, tmp_path: Path) -> None:
        """The root owns the WHOLE state, and owning it means not erasing half of it.

        ``store.save`` is whole-file. The executor supplies only ``pending``, so
        a root that started from a fresh ``PersistedState()`` when a store
        existed would write the first placement and silently DELETE the
        ledger -- the whole-file clobber this ownership exists to prevent,
        arriving from inside the owner.

        The ledger value is run 3's real realised loss, so a reader of this test
        can see what would have been lost.

        **Now also asserts the DOMAIN side.** Until the restore this could only
        check that the bytes survived a round trip through a store nothing read;
        the same ledger must now reach ``Portfolio`` as well, so the two halves
        -- durable and in-memory -- are pinned in one place.

        **THE STORED COUNT IS 3 AND NOT 0, DELIBERATELY**, and it makes this
        test bite on the WHOLE record rather than on two of its three fields.
        With 0 stored, a `trades_count` dropped by the restore and a
        `trades_count` dropped by the write BOTH left every assertion here
        passing -- the survival this test is named for was unobservable in the
        one field that was not surviving.
        """
        settings = write_settings(tmp_path)
        ledger = store.LedgerRecord(
            realised_pnl=D("-35.38691640"), pnl_date=date(2026, 8, 27), trades_count=3
        )
        store.save(store.PersistedState(ledger=ledger))

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            assert system.portfolio.ledger == Ledger(
                realised_pnl=D("-35.38691640"), pnl_date=date(2026, 8, 27), trades_count=3
            )
            writer = system.executor._persist_pending
            assert writer is not None
            writer((_EXPECTED,))

        after = store.load()
        assert after is not None
        assert after.ledger == ledger
        assert str(after.ledger.realised_pnl) == "-35.38691640"
        assert after.pending == (_STORED,)

    async def test_a_netted_placement_keeps_its_protective_quantity_through_write_and_restore(
        self, tmp_path: Path
    ) -> None:
        """M5o P170 (H4, R-OI (2)): the executor's pending set is written WITH the netted quantity
        and read back WITH it, because a re-place or a resolved `PLACED_LIVE` must reproduce the
        legs that were sent.

        MUTATION: the writer's record conversion drops the field (a restart forgets it); the
        restore mapping drops it (a restored placement opens an un-netted position).
        """
        netted = D("0.02300000")
        settings = write_settings(tmp_path)

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            writer = system.executor._persist_pending
            assert writer is not None
            writer((replace(_EXPECTED, protective_quantity=netted),))

        after = store.load()
        assert after is not None
        assert after.pending == (_STORED.model_copy(update={"protective_quantity": netted}),)
        restored = _restore_pending(after)
        assert restored == (replace(_EXPECTED, protective_quantity=netted),)

    async def test_a_ledger_write_preserves_the_pending_set(self, tmp_path: Path) -> None:
        """THE CLOBBER GUARD, in the direction the pending writer cannot test.

        MUTATION: drop `pending=persisted.pending` from `_persist_ledger`.

        `store.save` is WHOLE-FILE, so two writers each owning one slice must
        each carry the other across. The pending closure passes
        `ledger=persisted.ledger`; this one passes `pending=persisted.pending`.
        Drop either and the next write of one slice ERASES the other -- and it
        erases silently, because a whole-file write of a valid state is
        indistinguishable afterwards from a correct one.

        Driven in the order that bites: pending FIRST, then a ledger write.
        The reverse order would pass under the mutation, since there would be
        no pending set to lose.

        **THE WRITTEN COUNT IS 3 AND NOT 0, DELIBERATELY, and this is the PURE
        WRITE-SIDE proof** -- the domain ledger is constructed here rather than
        restored, so no read-path mapping stands between the value and the
        file. With the count defaulting to 0 on both sides, `_persist_ledger`
        omitting `trades_count` was invisible to every assertion in this class.
        """
        settings = write_settings(tmp_path)

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            pending_writer = system.executor._persist_pending
            assert pending_writer is not None
            pending_writer((_EXPECTED,))  # a placement lands first

            ledger_writer = system.reconciler._persist_ledger
            assert ledger_writer is not None
            ledger_writer(
                Ledger(realised_pnl=D("-35.38691640"), pnl_date=date(2026, 8, 27), trades_count=3)
            )

        after = store.load()
        assert after is not None
        # BOTH slices survive. The ledger is what was just written...
        assert after.ledger == store.LedgerRecord(
            realised_pnl=D("-35.38691640"), pnl_date=date(2026, 8, 27), trades_count=3
        )
        # ...and the pending set was NOT erased by writing it.
        assert after.pending == (_STORED,)

    async def test_a_pending_write_after_a_ledger_write_preserves_the_ledger(
        self, tmp_path: Path
    ) -> None:
        """The same guard from the other side, so neither writer is trusted alone.

        MUTATION: pass `ledger=persisted.ledger` in `_persist_pending`.

        **THE LEDGER IS NOW ACCRUED INTO THE PORTFOLIO, NOT FABRICATED, AND
        THAT IS THE WHOLE CORRECTION.** This test drove `_persist_ledger` with a
        hand-made `Ledger` the portfolio never held, then asserted a pending
        write preserved it. That encoded the OLD contract -- *"the pending
        writer preserves whatever ledger was last written"* -- and it cannot
        express the new one, because the value it checks for exists nowhere but
        the test.

        Production has no such state: `_book_exits` passes
        `self._portfolio.ledger`, so the writer and the portfolio are always the
        same object's field. Accruing through `record_realised_pnl` reproduces
        that, and the assertion then means what it says -- the pending write
        carried the ledger the portfolio actually holds.
        """
        settings = write_settings(tmp_path)

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            system.portfolio.record_realised_pnl(
                D("-12.5"), now=datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)
            )
            ledger = system.portfolio.ledger
            assert ledger is not None

            ledger_writer = system.reconciler._persist_ledger
            assert ledger_writer is not None
            ledger_writer(ledger)

            pending_writer = system.executor._persist_pending
            assert pending_writer is not None
            pending_writer((_EXPECTED,))

        after = store.load()
        assert after is not None
        assert after.pending == (_STORED,)
        # No store at boot, so the ledger starts absent and one accrual rolls
        # it into existence: count 1.
        assert after.ledger == store.LedgerRecord(
            realised_pnl=D("-12.5"), pnl_date=date(2026, 9, 3), trades_count=1
        )

    async def test_the_ledger_writer_is_injected(self, tmp_path: Path) -> None:
        """The root wires it, and a driver without one keeps the old behaviour.

        MUTATION: drop `persist_ledger=` from the root's driver construction.

        **THIS TEST READ `..._and_nothing_calls_it` UNTIL THIS COMMIT**, and
        the clause was true for exactly one commit: `_book_exits` is the caller
        that has now arrived. The name is corrected rather than annotated,
        because a test name describes the tree rather than recording an
        observation of it. What it pins is unchanged -- the wiring, and that
        `None` is still the default.
        """
        settings = write_settings(tmp_path)

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            assert system.reconciler._persist_ledger is not None  # the root wires it

        # And a driver built without one is the old behaviour.
        bare = ReconciliationDriver(
            portfolio=Portfolio(free_quote=D("100")),
            client=FakeRootClient(),
            budget=ReconciliationBudget.from_config(
                settings.config, timeframes={SYMBOL: TIMEFRAME}
            ),
        )
        assert bare._persist_ledger is None

    async def test_a_booked_exit_reaches_state_json_through_the_root(self, tmp_path: Path) -> None:
        """END TO END: a venue fill becomes a non-null ledger on disk.

        MUTATION: drop the `self._book_exits(...)` call from
        `ReconciliationDriver.__call__`.

        **THE CLAIM THIS COMMIT MAKES, AND THE ONLY TEST THAT MAKES IT
        WHOLE.** Every other test here drives one closure or one method; this
        one runs the real chain -- enumeration, `classify_protection`, the
        booking, `close_position`, `record_realised_pnl`, the ledger closure
        and `store.save` -- and reads the file afterwards. `data/state.json`
        has read `"ledger": null` after every run this project has ever made,
        and this is what changes that.

        The path is TEMPORARY: the module's autouse `_isolate_run_artefacts`
        chdirs to `tmp_path`, so the relative `DEFAULT_STORE_PATH` resolves
        under it and the operator's real state file is never touched.

        **THE FEE IS NON-ZERO, AND FABRICATED.** Every captured commission is
        `0.00000000`, and a zero fee booked net and a zero fee ignored write
        the same figure to disk -- so under it this test could not tell the
        whole chain from one that dropped the fee anywhere between
        `settle_exit` and `store.save`. `_BOOK_FEE` makes the two differ.
        """
        settings = write_settings(tmp_path)
        leg = Order(
            order_id="777",
            symbol=SYMBOL,
            side=OrderSide.SELL,
            type=OrderType.STOP_LOSS,
            status=OrderStatus.FILLED,
            quantity=_BOOK_QTY,
            filled_quantity=_BOOK_QTY,
            filled_quote_quantity=_BOOK_TOTAL,
            stop_price=D("79141.56"),
            order_list_id="371839",
            client_order_id=client_order_id(
                SYMBOL, _BOOK_BAR, OrderListLeg.STOP_LOSS, generation=0
            ),
            created_at=NOW,
        )
        client = FakeRootClient(
            own_open_orders=[leg],
            my_trades=[
                Trade(
                    trade_id="1",
                    order_id="777",
                    symbol=SYMBOL,
                    side=OrderSide.SELL,
                    quantity=_BOOK_QTY,
                    price=D("79141.56"),
                    quote_quantity=_BOOK_TOTAL,
                    fee=_BOOK_FEE,
                    filled_at=NOW,
                )
            ],
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            system.portfolio.positions[SYMBOL] = Position(
                symbol=SYMBOL,
                side=PositionSide.LONG,
                quantity=_BOOK_QTY,
                entry_price=D("80700.00"),
                entry_fill_price=_BOOK_ENTRY_FILL,
                entry_bar_time=_BOOK_BAR,
                protection=ProtectionState.UNKNOWN,
                stop_loss=D("79141.56"),
            )
            # The candle is a TRIGGER, not a subject: the reconciler ignores
            # its symbol and visits every open position.
            await system.reconciler(engine_candle())

        after = store.load()
        assert after is not None
        assert after.ledger is not None  # NOT null, for the first time
        # NET of the venue's fee, on disk: -36.4515769000 - 1.78622692.
        assert after.ledger.realised_pnl == _BOOK_EXACT - _BOOK_FEE.amount
        assert after.ledger.realised_pnl == D("-38.2378038200")
        assert SYMBOL not in system.portfolio.positions

    async def test_the_next_write_carries_exactly_what_the_executor_holds_after_boot(
        self, tmp_path: Path
    ) -> None:
        """A restored record is in ``_pending``, so it is in what the writer writes.

        **RENAMED AT M5l P83 (C33), from
        ``test_a_restored_record_is_rewritten_not_dropped_by_the_next_write``**:
        since C32a this fixture's placement is dropped at boot, so nothing is
        "rewritten", and the subject is that the next write carries what the
        executor holds.

        Catches a restore that seeds a SEPARATE collection: the executor would
        resolve the record correctly and then erase it from disk on the next
        write, reintroducing the crash window the restore exists to close.

        **ONE PAIR, RESTORED**, for the reason
        ``test_a_stored_pending_record_maps_to_the_executors_type_field_for_field`` states:
        the record is a PLACEMENT, and the boot gate excludes closes only.

        **CHANGED AT M5l P81 (C32a), under the owner's ruled-overturn
        authority: Q3(a) resolves the placement at boot.** This fixture's venue
        carries no order list, so the placement is dropped as never placed and
        the next write does not carry it. Its subject stands -- what the
        executor holds is what the next write writes -- asserted for the state
        Q3(a) leaves. The old assertion read ``assert after.pending ==
        (_STORED,)``. MUTATION: ``DropNotPlaced`` keeps its record.
        """
        settings = write_settings(tmp_path)
        store.save(store.PersistedState(pending=(_STORED,)))

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            assert system.executor._pending == {}  # dropped at boot as never placed
            writer = system.executor._persist_pending
            assert writer is not None
            writer(tuple(system.executor._pending.values()))

        after = store.load()
        assert after is not None
        assert after.pending == ()


class TestThePendingWriteCarriesTheLiveLedger:
    """The defect of 2026-09-06, and the closure change that closes it.

    **MEASURED.** Between 06:15 and 10:16 the bot closed four positions --
    ``-6.9908540000``, ``+1.4531076000``, ``+0.9816510000``, ``+1.1078115000``
    -- and every close's pending DELETION rewrote ``data/state.json`` with the
    boot snapshot. The file's mtime was ``10:16:03``, the instant of the last
    booking; its contents read ``-135.8406927000``, the value from two days
    earlier. The live accrual never reached disk.

    **C5b's tests could not see it and were not wrong to miss it.** They assert
    the in-memory accrual, which was correct throughout. What was missing was a
    COLLABORATOR -- the executor holds no ledger writer -- and no test of the
    executor can observe a writer that was never injected. It took the root's
    own tests, which is where the closure lives.

    **The fixtures here differ from `-135.84` deliberately.** A test whose
    ledger is ``None``, or whose before and after agree, cannot express a stale
    snapshot at all: the wrong value and the right one would be the same value.
    """

    async def test_a_pending_write_carries_the_ledger_accrued_after_boot(
        self, tmp_path: Path
    ) -> None:
        """**THE DEFECT'S EXACT SHAPE, reproduced.**

        MUTATION: restore `ledger=persisted.ledger` in `_persist_pending`.

        A ledger is on disk at boot, the process books something new, and then
        an ordinary pending write happens. Under the defect that write stamps
        the BOOT value back over the accrual -- which is what four bookings hit
        on 2026-09-06. The two values are far apart and of opposite sign, so a
        write carrying the wrong one cannot coincidentally pass.
        """
        settings = write_settings(tmp_path)
        store.save(
            store.PersistedState(
                ledger=store.LedgerRecord(
                    realised_pnl=D("-135.8406927000"), pnl_date=date(2026, 9, 4)
                )
            )
        )

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            system.portfolio.record_realised_pnl(
                D("1.1078115000"), now=datetime(2026, 9, 6, 4, 16, tzinfo=timezone.utc)
            )
            writer = system.executor._persist_pending
            assert writer is not None
            writer((_EXPECTED,))

        after = store.load()
        assert after is not None
        # The stored ledger is dated 09-04 and the accrual is on 09-06, so this
        # ROLLS: the new day's count starts at this booking, hence 1 and not 2.
        assert after.ledger == store.LedgerRecord(
            realised_pnl=D("1.1078115000"), pnl_date=date(2026, 9, 6), trades_count=1
        )
        assert after.pending == (_STORED,)

    async def test_the_close_completion_is_exactly_one_save(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """**ONE `os.replace`, asserted as a COUNT and not as content.**

        MUTATION: issue the ledger write and the pending deletion as two
        sequential saves.

        Two saves producing the right final file would pass any content
        assertion, so the count is the only thing that can fail on it. And the
        count matters: between the two writes the file holds a pending set that
        no longer matches the ledger beside it, and a crash there leaves the
        deletion durable with the accrual lost -- the very split this closure
        change exists to remove.

        Driven through `_release_close`, which is what `_execute_close` calls
        once its outcome is known. DECLARED: this covers the COMPLETION, not the
        whole close -- the record's write before the cancel is a separate,
        necessary save, and it is not counted here.
        """
        settings = write_settings(tmp_path)
        saves: list[store.PersistedState] = []
        real_save = store.save

        def _counting_save(state: store.PersistedState, *args: object, **kwargs: object) -> None:
            saves.append(state)
            real_save(state, *args, **kwargs)  # type: ignore[arg-type]

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            system.executor._pending[SYMBOL] = _EXPECTED
            system.portfolio.record_realised_pnl(
                D("1.1078115000"), now=datetime(2026, 9, 6, 4, 16, tzinfo=timezone.utc)
            )
            monkeypatch.setattr("trading_bot.persistence.store.save", _counting_save)
            system.executor._release_close(SYMBOL)

        assert len(saves) == 1, [s.ledger for s in saves]
        # ONE state carrying BOTH facts: the symbol is gone AND the accrual is in.
        assert saves[0].pending == ()
        # No store at boot; one accrual rolls the absent ledger into being.
        assert saves[0].ledger == store.LedgerRecord(
            realised_pnl=D("1.1078115000"), pnl_date=date(2026, 9, 6), trades_count=1
        )

    async def test_a_pending_write_after_a_booking_does_not_revert_the_ledger(
        self, tmp_path: Path
    ) -> None:
        """**BOTH BOOKING PATHS, and only one of them refreshes the cache.**

        MUTATION: restore `ledger=persisted.ledger` in `_persist_pending`.

        The reconciler books a venue-triggered fill and writes the ledger, so
        the closure's cached slice is CORRECT at that instant. Then the executor
        books a close -- through `close_position`, touching no writer -- and an
        ordinary pending write follows. Under the defect that write carries the
        reconciler's value and silently discards the executor's.

        **AN EARLIER DRAFT OF THIS TEST ABSTAINED, and the reason is worth more
        than the test.** It booked once, wrote the ledger, then wrote pending --
        so the cache was warm and the mutation read the right value BY ACCIDENT.
        It reproduced the RECONCILER's shape, where the cache is refreshed by
        the same act that changes the ledger, and the executor's path is
        precisely the one where that does not happen. Predicting the mutation's
        failure set is what exposed it: the test was named for the defect and
        could not fail on it.
        """
        settings = write_settings(tmp_path)

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            # The reconciler books, and DOES refresh the cached slice.
            system.portfolio.record_realised_pnl(
                D("-54.5551917000"), now=datetime(2026, 9, 6, 4, 0, tzinfo=timezone.utc)
            )
            ledger_writer = system.reconciler._persist_ledger
            assert ledger_writer is not None
            first = system.portfolio.ledger
            assert first is not None
            ledger_writer(first)

            # The EXECUTOR books, through no writer at all. The cache is now
            # behind, and nothing in the process knows it.
            system.portfolio.record_realised_pnl(
                D("1.1078115000"), now=datetime(2026, 9, 6, 4, 16, tzinfo=timezone.utc)
            )

            pending_writer = system.executor._persist_pending
            assert pending_writer is not None
            pending_writer((_EXPECTED,))

        after = store.load()
        assert after is not None
        # TWO accruals, both on 2026-09-06, so the second continues the day
        # rather than starting one: count 2. The count is as much a thing the
        # pending writer must not revert as the total is.
        assert after.ledger == store.LedgerRecord(
            realised_pnl=D("-53.4473802000"), pnl_date=date(2026, 9, 6), trades_count=2
        )

    async def test_an_absent_ledger_stays_absent_through_a_pending_write(
        self, tmp_path: Path
    ) -> None:
        """`None` is a real state and must not become a zero ledger.

        MUTATION: build a `LedgerRecord` unconditionally from
        `portfolio.ledger`.

        The store documents absent-versus-zero as load-bearing: an absent ledger
        means never accrued, where a zero one means accrued to nothing. A
        closure that constructed a record from a `None` portfolio ledger would
        raise; one that defaulted it to zero would erase the distinction.
        """
        settings = write_settings(tmp_path)

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            assert system.portfolio.ledger is None
            writer = system.executor._persist_pending
            assert writer is not None
            writer((_EXPECTED,))

        after = store.load()
        assert after is not None
        assert after.ledger is None
        assert after.pending == (_STORED,)


class TestHistoryAndLifetimeCrossTheRoot:
    """The two fields C1 shaped and C2 accumulated, wired in both directions.

    **BEFORE THIS COMMIT EVERY TEST HERE WAS UNWRITEABLE AS A KILL.** Both
    closures rebuilt a frozen ``PersistedState`` from named keywords and named
    neither field, so both reverted to their defaults on every save; and no
    restorer existed, so nothing read them back. Mutations deleting either
    field abstained on all 1543 tests. The class exists because an unwired
    field is indistinguishable from a wired one when nothing looks.

    **THE ERASURE IS THE SUBJECT, NOT THE PLUMBING.** A write-only C3 would
    have been worse than no C3: history would reach disk, boot would ignore it,
    and the run's first save would rebuild the state without it -- the
    whole-file clobber the root owns the state to prevent, arriving from inside
    the owner. ``test_a_restored_history_survives_the_next_pending_write`` is
    the test that fails if either closure stops carrying it.

    Placed at the END OF THE FILE, after
    ``TestThePendingWriteCarriesTheLiveLedger`` closes. Opening a class
    anywhere inside another class ends that class and silently reparents its
    remaining methods -- measured at C2, where a class placed beside its
    subject absorbed 48 tests and every one of them still passed.
    """

    async def test_a_history_and_a_lifetime_total_round_trip_through_the_root(
        self, tmp_path: Path
    ) -> None:
        """Both directions in one test, because either alone is half a claim.

        MUTATION: drop ``daily_history`` from ``_restore_history``'s call site,
        or from either ``PersistedState`` construction.

        The two days differ in sign, magnitude and count, so a mapping that
        transposed them or collapsed them onto one key cannot land on the right
        answer. The exponents are run-3 shaped -- ``-2.8077840000`` does not
        survive a float hop -- so a value that lost its scale fails the ``str``
        assertion even where it compares equal.
        """
        settings = write_settings(tmp_path)
        store.save(
            store.PersistedState(
                daily_history={
                    date(2026, 9, 8): store.DayRecord(realised=D("-2.8077840000"), trades_count=4),
                    date(2026, 9, 9): store.DayRecord(realised=D("4.0960280000"), trades_count=2),
                },
                lifetime_realised=D("1.2882440000"),
            )
        )

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            # INBOUND: the store's shape became the domain's own type.
            assert system.portfolio.daily_history == {
                date(2026, 9, 8): DaySummary(realised=D("-2.8077840000"), trades_count=4),
                date(2026, 9, 9): DaySummary(realised=D("4.0960280000"), trades_count=2),
            }
            assert system.portfolio.lifetime_realised == D("1.2882440000")
            assert str(system.portfolio.lifetime_realised) == "1.2882440000"

            writer = system.executor._persist_pending
            assert writer is not None
            writer((_EXPECTED,))

        # OUTBOUND: and back out again, unchanged, through a closure that
        # names neither field's source as `persisted`.
        after = store.load()
        assert after is not None
        assert after.daily_history == {
            date(2026, 9, 8): store.DayRecord(realised=D("-2.8077840000"), trades_count=4),
            date(2026, 9, 9): store.DayRecord(realised=D("4.0960280000"), trades_count=2),
        }
        assert after.lifetime_realised == D("1.2882440000")

    async def test_a_restored_history_survives_the_next_pending_write(self, tmp_path: Path) -> None:
        """**THE ERASURE GUARD.** A restored history must outlive the first save.

        MUTATION: drop ``daily_history=`` from EITHER ``PersistedState``
        construction, or read it from ``persisted`` instead of the portfolio.

        This is the test whose absence made a write-only C3 lossy. Both
        closures rebuild a FROZEN state from named keywords, so a field they do
        not name reverts to its default -- ``{}`` -- and `store.save` is
        whole-file. The restored day would therefore be deleted from disk by
        the very next placement, with no error and a valid-looking file.

        **The pending writer is driven, not the ledger writer**, because the
        pending writer is the one the executor calls on every placement: it is
        the first save of a normal run and therefore the first chance to erase.
        """
        settings = write_settings(tmp_path)
        store.save(
            store.PersistedState(
                daily_history={
                    date(2026, 9, 8): store.DayRecord(realised=D("-2.8077840000"), trades_count=4)
                },
                lifetime_realised=D("-2.8077840000"),
            )
        )

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            writer = system.executor._persist_pending
            assert writer is not None
            writer((_EXPECTED,))  # the first save of the run

        after = store.load()
        assert after is not None
        assert after.daily_history == {
            date(2026, 9, 8): store.DayRecord(realised=D("-2.8077840000"), trades_count=4)
        }
        assert after.lifetime_realised == D("-2.8077840000")
        assert after.pending == (_STORED,)

    async def test_a_held_orphan_sale_survives_both_writers_and_is_not_duplicated(
        self, tmp_path: Path
    ) -> None:
        """R-OG-1 (b): the orphan sales the file holds ride EVERY save, from either closure.

        MUTATION: drop ``orphan_sales=`` from ``_persist_pending``, from ``_persist_ledger``,
        or from the boot's own state; read the slice from ``persisted`` after it has been
        rebound. The same erasure the history guard above exists for: both closures rebuild a
        FROZEN state from named keywords, so a field they do not name reverts to ``()`` and
        the whole-file save deletes a sale the operator has not yet entered.
        """
        settings = write_settings(tmp_path)
        held = store.OrphanSaleRecord(
            symbol="BTCUSDT",
            order_id="9001",
            client_order_id="tb1-BTCUSDT-1-0-CL",
            quantity=D("0.5"),
            quote_total=D("1810.57726950"),
            order_time=datetime(2026, 9, 8, 22, 0, tzinfo=timezone.utc),
            recorded_at=datetime(2026, 9, 8, 22, 1, tzinfo=timezone.utc),
        )
        store.save(store.PersistedState(orphan_sales=(held,)))

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            writer = system.executor._persist_pending
            ledger_writer = system.reconciler._persist_ledger
            assert writer is not None and ledger_writer is not None
            writer((_EXPECTED,))
            mid = store.load()
            ledger_writer(Ledger(realised_pnl=D("1.0"), pnl_date=date(2026, 9, 9), trades_count=1))

        after = store.load()
        assert mid is not None and after is not None
        assert mid.orphan_sales == (held,)
        assert after.orphan_sales == (held,)

    async def test_an_orphan_the_executor_records_is_written_once_per_order_id(
        self, tmp_path: Path
    ) -> None:
        """R-OG-1 (b): the executor's hook appends to the list every save carries.

        A second report of the same venue order id adds nothing. MUTATION: append without
        the order-id check; do not stamp ``recorded_at``; write the record to a list the
        closures do not read.
        """
        settings = write_settings(tmp_path)
        orphan = OrphanSale(
            symbol="BTCUSDT",
            order_id="9002",
            client_order_id="tb1-BTCUSDT-2-0-CL",
            quantity=D("0.25"),
            quote_total=None,
            order_time=datetime(2026, 9, 9, 3, 0, tzinfo=timezone.utc),
        )

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            sink = system.executor._record_orphan
            writer = system.executor._persist_pending
            assert sink is not None and writer is not None
            sink(orphan)
            sink(orphan)
            writer(())

        after = store.load()
        assert after is not None
        assert len(after.orphan_sales) == 1
        record = after.orphan_sales[0]
        assert record.order_id == "9002"
        assert record.quote_total is None
        assert record.order_time == orphan.order_time
        assert record.recorded_at.tzinfo is not None

    async def test_a_utc_midnight_roll_inside_the_root_reaches_disk(self, tmp_path: Path) -> None:
        """A day ENDING in-process becomes a history entry on disk.

        MUTATION: drop ``daily_history=`` or ``lifetime_realised=`` from
        ``_persist_pending``.

        The round-trip test above proves a history the root was HANDED comes
        back; this proves one the root PRODUCES gets out. They are different
        claims: the first passes even if the portfolio's own accumulation never
        reaches the closure, because the value was already in the state object.

        Two accruals spanning a UTC midnight, because one cannot roll. The
        outgoing day is asserted on total AND count -- a push that carried the
        day but lost its count would satisfy a total-only check.
        """
        settings = write_settings(tmp_path)

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            system.portfolio.record_realised_pnl(
                D("-2.8077840000"), now=datetime(2026, 9, 8, 22, 0, tzinfo=timezone.utc)
            )
            system.portfolio.record_realised_pnl(
                D("2.2781952000"), now=datetime(2026, 9, 9, 1, 25, tzinfo=timezone.utc)
            )
            writer = system.executor._persist_pending
            assert writer is not None
            writer((_EXPECTED,))

        after = store.load()
        assert after is not None
        # The day that ENDED, with its own count...
        assert after.daily_history == {
            date(2026, 9, 8): store.DayRecord(realised=D("-2.8077840000"), trades_count=1)
        }
        # ...the accumulator holding exactly it, since it is the only day to
        # have rolled...
        assert after.lifetime_realised == D("-2.8077840000")
        # ...and the CURRENT day still in the ledger, not in history.
        assert after.ledger == store.LedgerRecord(
            realised_pnl=D("2.2781952000"), pnl_date=date(2026, 9, 9), trades_count=1
        )

    async def test_the_lifetime_total_distinguishes_absent_from_zero(self, tmp_path: Path) -> None:
        """Three states, not two: never accrued, accrued to nothing, non-zero.

        MUTATION: restore an absent lifetime total as ``Decimal(0)``, or write
        ``portfolio.lifetime_realised or Decimal(0)``.

        ``None`` means no UTC day has ever rolled. ``Decimal(0)`` means days
        HAVE rolled and their totals netted out. Those are different facts
        about the account and the round trip must not flatten either into the
        other -- the same absent-versus-zero ruling ``_restore_ledger`` already
        carries for the ledger itself.

        A two-state test would pass under the flattening mutation: it is only
        the ZERO case sitting beside the ABSENT case that can fail it.
        """
        settings = write_settings(tmp_path)

        # 1. ABSENT -- no store at all.
        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            assert system.portfolio.lifetime_realised is None

        # 2. ABSENT -- a store that has never rolled a day.
        store.save(store.PersistedState())
        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            assert system.portfolio.lifetime_realised is None

        # 3. ZERO -- days rolled and netted out. NOT the same fact as absent.
        store.save(store.PersistedState(lifetime_realised=D("0")))
        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            assert system.portfolio.lifetime_realised == D("0")
            assert system.portfolio.lifetime_realised is not None

        # 4. NON-ZERO -- itself, exactly, scale intact.
        store.save(store.PersistedState(lifetime_realised=D("-0.5295888000")))
        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            assert system.portfolio.lifetime_realised == D("-0.5295888000")
            assert str(system.portfolio.lifetime_realised) == "-0.5295888000"


#: A restored close, in the store's shape. Its symbol is what makes the boot
#: gate below fire; the quantity and bar are the run-3 values the rest of this
#: file uses, so a reader sees the same position throughout.
_STORED_CLOSE = store.PendingCloseRecord(
    kind="close",
    symbol=SYMBOL,
    entry_bar_time=_LIST_BAR,
    generation=0,
    quantity=D("0.02310000"),
)


class TestTheBootGateSeesPending:
    """R5: a symbol holding a restored pending record is not tradeable.

    **THE ZOMBIE THIS CLOSES, and it was reachable with no boot refusal at
    all.** A close interrupted by process death leaves a `PendingClose` on
    disk. `_restore_pending` puts it back into `_pending` at every subsequent
    boot; the executor's dispatch guard refuses every entry on that symbol; and
    nothing clears it, because `Position` is in-process only, so `RiskManager`
    refuses the `CLOSE` at `NOTHING_TO_CLOSE` before anything reaches the path
    that would release the record. A single-pair bot in that state booted
    clean, connected, seeded history and refused every signal for ever --
    `docs/M5_NUMBERS.md`'s "the bot looks healthy while never trading", reached
    by a route `_require_something_tradeable` could not see because the wedge
    lives in the executor's `_pending` and the check reads
    `portfolio.blocked_symbols`.

    **WHAT THESE TESTS DO NOT PIN, said plainly.** Nothing here asserts what a
    resolution does with the record: that is an open ruling, and no test in
    this class would change if it were decided either way.

    Placed at the END OF THE FILE, after `TestHistoryAndLifetimeCrossTheRoot`
    closes. Opening a class inside another ends that class and silently
    reparents its remaining methods -- measured at C2, where a class placed
    beside its subject absorbed 48 tests and all of them still passed.
    """

    async def test_the_only_pair_holding_a_pending_close_refuses_the_boot(
        self, tmp_path: Path
    ) -> None:
        """**R5's subject.** One pair, one restored close, nothing blocked.

        MUTATION: drop `pending` from the exclusion in
        `_require_something_tradeable`.

        Under it this boots happily and idles for ever, which is the exact
        state the ruling exists to end. `blocked_symbols` is asserted EMPTY so
        the refusal cannot be passing for the pre-existing reason.
        """
        settings = write_settings(tmp_path)
        store.save(store.PersistedState(pending=(_STORED_CLOSE,)))

        with pytest.raises(ConfigError, match="every enabled pair is excluded"):
            async with live_system(settings, client=FakeRootClient(), stream=FakeStream()):
                pass  # pragma: no cover - the boot refuses before the body runs

    async def test_one_pending_pair_of_two_still_boots(self, tmp_path: Path) -> None:
        """**THE REFUSAL IS EMPTINESS, NOT PRESENCE**, exactly as it is for blocked.

        MUTATION: make the check refuse whenever ANY pair is pending.

        This is V2's own distinction from B1 -- "with two pairs enabled and one
        blocked it does not fire" -- carried to the second cause. A bot that
        stopped over one unresolved close while another pair was perfectly
        tradeable would be strictly worse than the zombie it replaced.
        """
        settings = write_settings(
            tmp_path, pairs=((SYMBOL, TIMEFRAME, True), ("ETHUSDT", TIMEFRAME, True))
        )
        store.save(store.PersistedState(pending=(_STORED_CLOSE,)))

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            assert system.portfolio.blocked_symbols == {}
            assert list(system.executor._pending) == [SYMBOL]

    async def test_the_refusal_names_pending_as_the_cause(self, tmp_path: Path) -> None:
        """**THE CAUSE, NOT MERELY THE REFUSAL.** A message that reported the
        wrong reason would be a false marker, and worse than a vague one.

        MUTATION: report the blocked reason for a pending symbol.

        Asserted on the pending wording AND on the ABSENCE of the blocked
        wording, because the refusal text contains both vocabularies and a
        substring check for the first alone would pass under a message that
        said both. Nothing is blocked here, so "still working at the venue"
        must not appear.
        """
        settings = write_settings(tmp_path)
        store.save(store.PersistedState(pending=(_STORED_CLOSE,)))

        with pytest.raises(ConfigError) as excinfo:
            async with live_system(settings, client=FakeRootClient(), stream=FakeStream()):
                pass  # pragma: no cover - the boot refuses before the body runs

        message = str(excinfo.value)
        assert "a close this bot started is UNRESOLVED" in message
        assert SYMBOL in message
        assert "still working at the venue" not in message

    async def test_a_blocked_and_a_pending_pair_both_render(self, tmp_path: Path) -> None:
        """**THE `KeyError` GUARD.** Two pairs, two different causes, none left.

        MUTATION: build the detail line by looking each symbol up in
        `blocked_symbols`, which is what the code did while that was the only
        cause.

        Under it the refusal raises `KeyError: 'ETHUSDT'` while trying to
        render itself -- MEASURED against the pre-change expression -- so the
        operator gets a traceback naming a dictionary instead of the two things
        they have to fix. That failure is INVISIBLE to every other test here:
        each of them excludes both pairs by the SAME cause, which keeps the
        lookup total by accident. Only a mixed set reaches it.
        """
        settings = write_settings(
            tmp_path, pairs=((SYMBOL, TIMEFRAME, True), ("ETHUSDT", TIMEFRAME, True))
        )
        # BTCUSDT is blocked by a live list; ETHUSDT is excluded for pending.
        store.save(
            store.PersistedState(
                pending=(
                    store.PendingCloseRecord(
                        kind="close",
                        symbol="ETHUSDT",
                        entry_bar_time=_LIST_BAR,
                        generation=0,
                        quantity=D("0.72000000"),
                    ),
                )
            )
        )
        client = FakeRootClient(order_lists=[_live_list_for(SYMBOL)])

        with pytest.raises(ConfigError) as excinfo:
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the boot refuses before the body runs

        message = str(excinfo.value)
        # BOTH causes rendered, each against its own symbol.
        assert "still working at the venue" in message
        assert "a close this bot started is UNRESOLVED" in message
        assert f"  {SYMBOL}: " in message
        assert "  ETHUSDT: " in message

    async def test_the_only_pair_holding_a_pending_placement_still_boots(
        self, tmp_path: Path
    ) -> None:
        """**THE DEADLOCK THE NARROWING PREVENTS, and it is the whole ruling.**

        MUTATION: drop `if record.kind == "close"` from the set passed to
        `_require_something_tradeable`, restoring R5's behaviour.

        Under it this boot REFUSES. That looks like the same safety the close
        case buys and is its opposite: a restored placement is resolved against
        the venue by `OrderExecutor.__call__` on the first candle and released,
        so refusing to boot prevents the very tick that would clear it. The bot
        refuses, restarts, refuses again, and the state causing it can never be
        reached -- an unrecoverable loop produced by the check meant to stop an
        unproductive one. A close has no such path, which is why it still
        refuses; see the test above.

        ONE pair, deliberately: two would boot under the mutation as well, and
        the test would pin nothing.

        **CHANGED AT M5l P81 (C32a), under the owner's ruled-overturn
        authority: Q3(a) resolves the placement at boot.** With no order list at
        this fixture's venue it is dropped as never placed, so no placement
        reaches the boot gate and the mutation above now ABSTAINS here -- it
        has nothing left to exclude. The subject stands: the only pair holding a
        restored placement still boots. The old assertion read ``assert
        list(system.executor._pending) == [SYMBOL]``. MUTATION: ``DropNotPlaced``
        keeps its record.
        """
        settings = write_settings(tmp_path)
        store.save(store.PersistedState(pending=(_STORED,)))

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            # It booted, and the placement was resolved at boot rather than
            # held for the first candle.
            assert system.executor._pending == {}
            assert system.portfolio.blocked_symbols == {}

    async def test_a_placement_and_a_close_exclude_only_the_close(self, tmp_path: Path) -> None:
        """Both kinds coexist in one `_pending`, and the boot survives it.

        MUTATION: drop the kind filter -- both kinds exclude, so both pairs go
        and the boot refuses.

        **WHAT THIS DOES NOT CATCH, declared rather than discovered.** It does
        NOT catch the filter being INVERTED. Exactly one symbol is excluded
        either way, so the boot succeeds under both, and the two assertions
        below read `_pending` and `blocked_symbols` -- neither of which the boot
        gate writes. An earlier draft of this docstring claimed the inversion
        was caught here; it is not, and the claim was removed rather than the
        test being stretched to justify it.

        The inversion is caught by the SINGLE-PAIR pair above:
        `..._pending_close_refuses_the_boot` and
        `..._pending_placement_still_boots` differ in outcome under it, because
        with one pair the exclusion count decides the boot. A mixed set cannot,
        which is exactly why both single-pair tests exist.

        **CHANGED AT M5l P81 (C32a), under the owner's ruled-overturn
        authority: Q3(a) resolves the placement at boot**, so only the close
        reaches the executor; the placement is dropped as never placed. The old
        assertion read ``assert set(system.executor._pending) == {SYMBOL,
        "ETHUSDT"}``. MUTATION: ``DropNotPlaced`` keeps its record.
        """
        settings = write_settings(
            tmp_path, pairs=((SYMBOL, TIMEFRAME, True), ("ETHUSDT", TIMEFRAME, True))
        )
        store.save(
            store.PersistedState(
                pending=(
                    _STORED,  # BTCUSDT: a placement -- resolvable, does not exclude
                    store.PendingCloseRecord(
                        kind="close",
                        symbol="ETHUSDT",
                        entry_bar_time=_LIST_BAR,
                        generation=0,
                        quantity=D("0.72000000"),
                    ),
                )
            )
        )

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            # Only the close is held: the placement was resolved at boot.
            assert set(system.executor._pending) == {"ETHUSDT"}
            assert system.portfolio.blocked_symbols == {}


class TestAnUnconfirmedCloseStopsTrading:
    """M5h-321a, end to end: the resolution's retained position refuses entries.

    **THE GAP THIS CLOSES WAS OBSERVED, NOT ARGUED.** Before this, a P2/P4
    resolution dropped the position, and a probe driving the real executor and
    then the real `RiskManager` got `approved=True` with the reason *"within all
    risk limits: 0/3 positions"* -- and `dispatch` placed an OTOCO list. Base
    inventory could still be at the venue and the bot would enter again on top
    of it.

    **THE EXECUTOR IS THE ROOT'S, AND THE PORTFOLIO OBJECT IS SHARED.** The
    resolution runs on `live_system`'s own executor, so the write side is the
    real one; the verdict comes from a `build_manager` manager reading THE SAME
    `system.portfolio`. That sharing is the coupling under test -- one component
    writes `protection`, another reads it -- and it is what a test assembling
    both by hand would fail to exercise.

    **THE MANAGER IS BUILT SEPARATELY FOR ONE MEASURED REASON: `live_system`'s
    OWN MANAGER CANNOT PRICE THE POSITION.** `FakeStream` delivers no candles,
    so the provider holds none, so `_mark_prices` finds no mark and `evaluate`
    refuses at `NO_MARK_PRICE` before reaching any guard this class is about.
    `build_manager`'s default `FakeProvider` prices `SYMBOL`, which is the only
    difference between the two. Stated rather than hidden, because "end to end"
    would otherwise overclaim.

    This file already carries the tree's one cross-module fixture edge, so both
    halves are reachable here and nowhere else without adding a second.

    **`FakeRootClient.get_order` RAISES**, so the resolution takes the
    failed-query branch. That is deliberate rather than convenient: an
    unanswered query is the state in which retaining matters most, since
    nothing at all is known about the sell.
    """

    @staticmethod
    def _wedged(system: LiveSystem) -> None:
        """Put the system into the state a P2/P4 resolution leaves behind."""
        # ACTIVE, so committed risk is COMPUTABLE before the resolution. The
        # refusal below must be produced by the resolution, not inherited from
        # a fixture that was already untrusted.
        system.portfolio.positions[SYMBOL] = long_position(
            protection=ProtectionState.ACTIVE, stop_loss=D("95")
        )
        system.executor._pending[SYMBOL] = PendingClose(
            symbol=SYMBOL, entry_bar_time=NOW, generation=0, quantity=D("1")
        )

    async def test_an_entry_is_refused_after_an_unconfirmed_close(self, tmp_path: Path) -> None:
        """**THE TEST THIS COMMIT EXISTS FOR.**

        MUTATION: drop the position on the unconfirmed branch, as the code did
        before M5h-321a.

        Asserted on the STAGE, not merely on nothing being placed: a test that
        checked only for an absent order would pass if the entry were refused
        for any unrelated reason -- an exhausted budget, a stale ledger -- and
        would keep passing after the guard it exists to pin was removed.

        **THE ENTRY IS TRIED ON A DIFFERENT SYMBOL, AND IT HAS TO BE.**
        `ALREADY_IN_POSITION` refuses the resolved symbol whether or not this
        commit exists, so probing that one would pass on the retention alone
        and say nothing about the mark. MEASURED while writing this: the
        same-symbol version could not even establish its own "before" baseline,
        because the position is present from the start. Only a second symbol
        reaches the PORTFOLIO-WIDE guard, which is the half the mark buys.

        The stage is `COMMITTED_RISK_UNKNOWN` rather than a limit rule, because
        `evaluate` checks forward risk it cannot price BEFORE the limits.
        """
        settings = write_settings(tmp_path)
        other = "ETHUSDT"
        manager, _ = build_manager(
            pairs=multi_pairs(SYMBOL, other),
            provider=FakeProvider(
                frames={SYMBOL: ohlcv(50), other: ohlcv(50)},
                candles={SYMBOL: candle(), other: candle()},
            ),
        )

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            self._wedged(system)
            # BEFORE: trusted protection, so committed risk is computable and
            # an entry ELSEWHERE is permitted. Without this the test could not
            # tell a guard that fired from a fixture refusing all along.
            assert manager.evaluate(buy(symbol=other), portfolio=system.portfolio).approved

            await system.executor(candle())  # the P2/P4 resolution

            assert SYMBOL in system.portfolio.positions
            assert system.portfolio.positions[SYMBOL].protection is ProtectionState.UNKNOWN
            assert system.executor._pending == {}  # the lock still cleared

            verdict = manager.evaluate(buy(symbol=other), portfolio=system.portfolio)
            assert not verdict.approved
            assert verdict.stage is RefusalStage.COMMITTED_RISK_UNKNOWN

    async def test_an_exit_is_still_permitted_after_an_unconfirmed_close(
        self, tmp_path: Path
    ) -> None:
        """**EXITS ARE NEVER TRAPPED**, and the whole ruling rests on it.

        MUTATION: route `SignalAction.CLOSE` through the committed-risk gate.

        Retaining the position refuses entries deliberately. If it refused
        EXITS too, the guard would have trapped the very position it exists to
        protect -- `CLAUDE.md`: a limit that could trap an open position would
        be a risk rule that creates risk. `evaluate` dispatches CLOSE before
        `_mark_prices` and before the committed-risk check, so an exit never
        reaches either; nothing pinned that until now.
        """
        settings = write_settings(tmp_path)

        exit_manager, _ = build_manager()

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            self._wedged(system)
            await system.executor(candle())

            closing = Signal(
                symbol=SYMBOL, action=SignalAction.CLOSE, price=D("100"), timestamp=NOW
            )
            verdict = exit_manager.evaluate(closing, portfolio=system.portfolio)

            assert verdict.approved, verdict.reason
            assert verdict.stage is None


def _holding(asset: str = "BTC", free: str = "0.5") -> FakeRootClient:
    """A client whose account holds material base the bot did not open."""
    return FakeRootClient(
        balances=[
            Balance(asset="USDT", free=D("5000"), locked=D("0")),
            Balance(asset=asset, free=D(free), locked=D("0")),
        ]
    )


class TestTheBootGateHasThreeCauses:
    """M5h-321b: untracked inventory is the third thing that stops a symbol.

    **THE ISOLATION TESTS BELOW EXIST BECAUSE A REFUSAL PROVES NOTHING ABOUT
    ITS CAUSE.** With three exclusions available, a boot that stops tells you
    only that SOMETHING excluded every pair. If a test arranges two of them at
    once, removing either leaves the refusal intact and the test cannot show
    the one it names did any work -- the masking that cost R3 its verdict one
    commit ago, moved to the boot gate. So each of the three tests here
    arranges exactly ONE cause and asserts on the wording that cause produces.

    **`unmanaged_holdings` IS READ AND NEVER WRITTEN**, here or anywhere in
    this commit: it stays the boot snapshot taken before any `Position` exists.
    (ANNOTATED AT M5l P81, C32a: from C32a the boot restores positions before
    that snapshot, which skips their symbols instead.)
    """

    async def test_only_a_blocked_symbol_refuses_and_names_the_list(self, tmp_path: Path) -> None:
        """ISOLATION 1: a live order list, and nothing else.

        MUTATION: drop `blocked_symbols` from the exclusion.

        No holding and no pending record, so the live list is the only thing
        that can stop this boot.
        """
        settings = write_settings(tmp_path)
        client = FakeRootClient(order_lists=[_live_list_for(SYMBOL)])

        with pytest.raises(ConfigError) as excinfo:
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the boot refuses before the body runs

        message = str(excinfo.value)
        assert "still working at the venue" in message
        assert "a close this bot started is UNRESOLVED" not in message
        assert "the base asset that this bot did not open" not in message

    async def test_only_a_pending_close_refuses_and_names_the_record(self, tmp_path: Path) -> None:
        """ISOLATION 2: a restored close, and nothing else.

        MUTATION: drop `pending` from the exclusion.

        The default client holds only USDT, so no holding is recorded, and no
        list is live.
        """
        settings = write_settings(tmp_path)
        store.save(store.PersistedState(pending=(_STORED_CLOSE,)))

        with pytest.raises(ConfigError) as excinfo:
            async with live_system(settings, client=FakeRootClient(), stream=FakeStream()):
                pass  # pragma: no cover - the boot refuses before the body runs

        message = str(excinfo.value)
        assert "a close this bot started is UNRESOLVED" in message
        assert "still working at the venue" not in message
        assert "the base asset that this bot did not open" not in message

    async def test_only_an_unmanaged_holding_refuses_and_names_the_inventory(
        self, tmp_path: Path
    ) -> None:
        """**ISOLATION 3, and the cause this commit adds.**

        MUTATION: drop `unmanaged_holdings` from the exclusion.

        Under it this boots clean, connects, seeds history and refuses every
        signal for ever at `RefusalStage.UNMANAGED_HOLDING` -- the risk layer
        was refusing those entries all along while the gate could not see them.
        No list is live and no record is restored, so the holding is the only
        thing that can stop this boot: the mutation cannot be carried by
        another cause.
        """
        settings = write_settings(tmp_path)

        with pytest.raises(ConfigError) as excinfo:
            async with live_system(settings, client=_holding(), stream=FakeStream()):
                pass  # pragma: no cover - the boot refuses before the body runs

        message = str(excinfo.value)
        assert "the base asset that this bot did not open" in message
        assert "0.5" in message  # the quantity, so an operator knows what to sell
        assert "still working at the venue" not in message
        assert "a close this bot started is UNRESOLVED" not in message

    async def test_a_blocked_and_an_unmanaged_pair_both_render(self, tmp_path: Path) -> None:
        """MULTI-CAUSE: two symbols, two different causes, none left.

        MUTATION: build the detail line from one collection only.

        The `KeyError` guard from R5, extended to the third cause: a symbol
        excluded for holding inventory is absent from `blocked_symbols`, so a
        message that looked every symbol up there could not render itself.
        """
        settings = write_settings(
            tmp_path, pairs=((SYMBOL, TIMEFRAME, True), ("ETHUSDT", TIMEFRAME, True))
        )
        # BTCUSDT blocked by a live list; ETHUSDT excluded for holding ETH.
        client = FakeRootClient(
            balances=[
                Balance(asset="USDT", free=D("5000"), locked=D("0")),
                Balance(asset="ETH", free=D("2"), locked=D("0")),
            ],
            order_lists=[_live_list_for(SYMBOL)],
        )

        with pytest.raises(ConfigError) as excinfo:
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the boot refuses before the body runs

        message = str(excinfo.value)
        assert "still working at the venue" in message
        assert "the base asset that this bot did not open" in message
        assert f"  {SYMBOL}: " in message
        assert "  ETHUSDT: " in message

    async def test_a_symbol_with_two_causes_reports_the_more_immediate_one(
        self, tmp_path: Path
    ) -> None:
        """PRECEDENCE, asserted rather than left to the reader.

        MUTATION: reorder the branches so the holding wins.

        One symbol, BOTH blocked and holding inventory. The documented order is
        blocked > pending > unmanaged, by how immediately the venue is
        committed: a working order list is money in a live order right now, and
        it is the action to take first. The other cause is deliberately NOT
        reported -- the line names one action, and this asserts which.
        """
        settings = write_settings(tmp_path)
        client = FakeRootClient(
            balances=[
                Balance(asset="USDT", free=D("5000"), locked=D("0")),
                Balance(asset="BTC", free=D("0.5"), locked=D("0")),
            ],
            order_lists=[_live_list_for(SYMBOL)],
        )

        with pytest.raises(ConfigError) as excinfo:
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the boot refuses before the body runs

        message = str(excinfo.value)
        assert "still working at the venue" in message
        assert "the base asset that this bot did not open" not in message

    async def test_one_unmanaged_pair_of_two_still_boots(self, tmp_path: Path) -> None:
        """BOUNDARY: the refusal is emptiness, not presence.

        MUTATION: refuse whenever ANY pair carries a holding.

        V2's own distinction from B1 -- "with two pairs enabled and one excluded
        it does not fire" -- carried to the third cause.
        """
        settings = write_settings(
            tmp_path, pairs=((SYMBOL, TIMEFRAME, True), ("ETHUSDT", TIMEFRAME, True))
        )

        async with live_system(settings, client=_holding(), stream=FakeStream()) as system:
            assert system.portfolio.has_unmanaged_holding(SYMBOL)
            assert not system.portfolio.has_unmanaged_holding("ETHUSDT")

    async def test_a_restored_placement_still_boots_on_one_pair(self, tmp_path: Path) -> None:
        """**M5h-314's RULING, RE-PINNED AT THE THIRD GATE CHANGE.**

        MUTATION: add a placement back as a cause.

        A placement lock is SELF-HEALING -- the executor resolves it against
        the venue on the first candle -- so refusing to boot over one prevents
        the very tick that clears it: refuse, restart, refuse again. This is
        the property most likely to be lost to a defensive edit while the gate
        is being extended, which is why it is asserted again here rather than
        left to the class that introduced it.

        **CHANGED AT M5l P81 (C32a), under the owner's ruled-overturn
        authority: Q3(a) resolves the placement at boot**, so it still boots
        and the placement is dropped as never placed. The mutation above now
        abstains here, for the reason the pending-gate test states. The old
        assertion read ``assert list(system.executor._pending) == [SYMBOL]``.
        MUTATION: ``DropNotPlaced`` keeps its record.
        """
        settings = write_settings(tmp_path)
        store.save(store.PersistedState(pending=(_STORED,)))

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            assert system.executor._pending == {}
            assert system.portfolio.blocked_symbols == {}


class _ClosingRootClient(FakeRootClient):
    """A root client that can run Q-C 4b's close: leg reads, cancel, confirm, sell, settle.

    The protective legs answer quiet -- nothing executed -- before and after the
    cancel, so the plan and the confirm both say SELL. The close id (`-CL`)
    re-reads the same sell `create_order` returned. Every venue round trip is
    recorded in ``calls``, so a test can assert what was NOT asked.
    """

    def __init__(self, *, sell: Order, settlement: list[Trade] | Exception) -> None:
        super().__init__()
        self._sell = sell
        self._settlement = settlement
        self.calls: list[str] = []

    async def get_order(
        self,
        symbol: str,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> Order:
        self.calls.append("get_order")
        if (client_order_id or "").rsplit("-", 1)[-1] == "CL":
            return self._sell
        return Order(
            order_id="9",
            symbol=symbol,
            side=OrderSide.SELL,
            type=OrderType.STOP_LOSS,
            status=OrderStatus.NEW,
            quantity=_BOOK_QTY,
            filled_quantity=D("0"),
        )

    async def cancel_order_list(
        self,
        symbol: str,
        order_list_id: int,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        self.calls.append("cancel_order_list")
        return _live_list_for(symbol)

    async def create_order(self, request: OrderRequest) -> Order:
        self.calls.append("create_order")
        return self._sell

    async def get_my_trades(
        self,
        symbol: str,
        *,
        order_id: str | None = None,
        limit: int | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> list[Trade]:
        self.calls.append("get_my_trades")
        if isinstance(self._settlement, Exception):
            raise self._settlement
        return list(self._settlement)


class _RestartedCloseClient(FakeRootClient):
    """The venue a restart meets after `_ClosingRootClient`'s close (C32b-3).

    The position's list at ``_BOOK_BAR`` is ALL_DONE: the entry filled and the
    close cancelled both protective legs unexecuted. The close's sell answers
    by its client id as ``sell``; its fills are ``settlement``. Every round
    trip is recorded in ``calls``.
    """

    def __init__(self, *, sell: Order, settlement: list[Trade]) -> None:
        super().__init__(
            order_lists=[
                OrderList(
                    order_list_id="255471",
                    symbol=SYMBOL,
                    list_client_order_id=list_client_order_id(SYMBOL, _BOOK_BAR),
                    list_status_type="ALL_DONE",
                    list_order_status="ALL_DONE",
                    orders=tuple(
                        OrderListEntry(
                            symbol=SYMBOL,
                            order_id=f"B-{leg.value}",
                            client_order_id=client_order_id(SYMBOL, _BOOK_BAR, leg),
                        )
                        for leg in (
                            OrderListLeg.WORKING,
                            OrderListLeg.STOP_LOSS,
                            OrderListLeg.TAKE_PROFIT,
                        )
                    ),
                )
            ],
            my_trades=settlement,
        )
        self._sell = sell
        self.calls: list[str] = []

    async def get_order(
        self,
        symbol: str,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> Order:
        self.calls.append("get_order")
        if order_id is None:
            assert (client_order_id or "").endswith("-CL")
            return self._sell
        working = order_id == f"B-{OrderListLeg.WORKING.value}"
        return Order(
            order_id=order_id,
            symbol=symbol,
            side=OrderSide.BUY if working else OrderSide.SELL,
            type=OrderType.LIMIT if working else OrderType.STOP_LOSS,
            status=OrderStatus.FILLED if working else OrderStatus.CANCELED,
            quantity=_BOOK_QTY,
            filled_quantity=_BOOK_QTY if working else D("0"),
            average_price=_BOOK_ENTRY_FILL if working else None,
        )

    async def get_my_trades(
        self,
        symbol: str,
        *,
        order_id: str | None = None,
        limit: int | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> list[Trade]:
        self.calls.append("get_my_trades")
        return await super().get_my_trades(symbol, order_id=order_id)


class TestADeferredSettlementAcrossARestart:
    """F2 in `docs/NEXT_MILESTONE.md`, driven end to end rather than seeded.

    Placed at the END OF THE FILE, after the last class closes, for the reason
    `TestTheBootGateSeesPending` gives.
    """

    async def test_a_close_deferred_before_a_restart_is_booked_at_boot(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """DEFER, PERSIST, RESTART, BOOK -- through two real roots and the real store.

        Root 1 holds a position and closes it through the executor's own
        `dispatch`: the sell FILLS and its settlement read fails in transport,
        so Site A DEFERS -- the record the root's writer put on disk before the
        cancel stays there, beside the position's own record. Root 2 boots
        fresh from that store, as a restart does. Its boot reads the list (the
        legs cancelled by the close) and the close's sell by its client id
        (FILLED), settles it, and books it ledger-only; the close record goes.

        **CHANGED AT M5l P82 (C32b-3), under the owner's ruled-overturn
        authority: Q13 and P81 amendment 1's final design book such a close at
        boot.** The old test was
        `test_a_close_deferred_before_a_restart_is_released_unbooked_after_it`,
        asserting that root 2 booted holding the record
        (``list(system.executor._pending) == [SYMBOL]``), that its first candle
        released it with ``second.calls == ["get_order"]``, one CRITICAL
        ``close_record_resolved`` with outcome ``filled_and_released``, and
        ``after.ledger is None``. Its subject -- a close deferred before a
        restart -- stands. MUTATION: keep the close record beside a filled sell.

        TWO pairs, as before, so a symbol the boot handles wrongly does not
        also refuse the whole boot.
        """
        settings = write_settings(
            tmp_path, pairs=((SYMBOL, TIMEFRAME, True), ("ETHUSDT", TIMEFRAME, True))
        )
        sold = Order(
            order_id="777",
            symbol=SYMBOL,
            side=OrderSide.SELL,
            type=OrderType.MARKET,
            status=OrderStatus.FILLED,
            quantity=_BOOK_QTY,
            filled_quantity=_BOOK_QTY,
            filled_quote_quantity=_BOOK_TOTAL,
        )
        close = Signal(
            symbol=SYMBOL, action=SignalAction.CLOSE, price=D("100"), timestamp=NOW, strategy="t"
        )
        exit_ok = RiskAssessment(
            symbol=SYMBOL,
            approved=True,
            reason="ok",
            stage=None,
            intent=ExitIntent(
                symbol=SYMBOL, side=OrderSide.SELL, quantity=_BOOK_QTY, reference_price=D("100")
            ),
        )

        # ROOT 1: the sell fills, the settlement read fails, Site A defers.
        first = _ClosingRootClient(sell=sold, settlement=ExchangeConnectionError("timed out"))
        async with live_system(settings, client=first, stream=FakeStream()) as system:
            system.portfolio.positions[SYMBOL] = Position(
                symbol=SYMBOL,
                side=PositionSide.LONG,
                quantity=_BOOK_QTY,
                entry_price=D("80700.00"),
                entry_fill_price=_BOOK_ENTRY_FILL,
                entry_bar_time=_BOOK_BAR,
                protection=ProtectionState.UNKNOWN,
                order_list_id=list_client_order_id(SYMBOL, _BOOK_BAR),
                venue_order_list_id=255471,
                stop_loss=D("79141.56"),
                take_profit=D("83000.00"),
            )
            await system.executor.dispatch(close, exit_ok, candle())

            assert first.calls.count("create_order") == 1
            assert first.calls.count("get_my_trades") == 1
            assert system.executor._pending[SYMBOL].kind == "close"
            assert system.executor._settlement_deferrals == {SYMBOL: 0}
            assert system.portfolio.ledger is None

        between = store.load()
        assert between is not None
        assert [(r.kind, r.symbol) for r in between.pending] == [("close", SYMBOL)]
        assert [r.symbol for r in between.positions] == [SYMBOL]

        # ROOT 2: a fresh boot from that store. The sell's fill now reads.
        usdt_fill = Trade(
            trade_id="1",
            order_id="777",
            symbol=SYMBOL,
            side=OrderSide.SELL,
            quantity=_BOOK_QTY,
            price=D("79141.56"),
            quote_quantity=_BOOK_TOTAL,
            fee=_BOOK_FEE,
            filled_at=NOW,
        )
        second = _RestartedCloseClient(sell=sold, settlement=[usdt_fill])
        with caplog.at_level(logging.DEBUG):
            async with live_system(settings, client=second, stream=FakeStream()) as system:
                assert system.executor._pending == {}
                assert SYMBOL not in system.portfolio.positions
                assert system.portfolio.free_quote == D("5000")
                ledger = system.portfolio.ledger
                assert ledger is not None
                assert ledger.realised_pnl == _BOOK_EXACT - _BOOK_FEE.amount
                assert ledger.trades_count == 1

                await system.executor(candle())

                assert system.executor._pending == {}
                assert system.portfolio.ledger is not None
                assert system.portfolio.ledger.trades_count == 1

        assert second.calls.count("get_my_trades") == 1
        booked = [
            r
            for r in caplog.records
            if r.name == _MODES_LOGGER and vars(r).get("event") == "boot_exit_booked"
        ]
        assert len(booked) == 1
        assert "leg" not in vars(booked[0])
        assert vars(booked[0]).get("close_client_order_id", "").endswith("-CL")
        resolved = [
            r
            for r in caplog.records
            if r.name == "trading_bot.execution.executor"
            and vars(r).get("event") == "close_record_resolved"
        ]
        assert resolved == []

        after = store.load()
        assert after is not None
        assert after.pending == ()
        assert after.positions == ()
        assert after.ledger is not None
        assert after.ledger.trades_count == 1

    async def test_a_held_close_keeps_a_held_record_with_no_position_after_a_restart(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R2's RESTART: HOLD, PERSIST, RESTART, HOLD AGAIN -- re-derived at boot.

        Root 1 closes through `dispatch`; the sell FILLS and its fee is BTC,
        so Site A HOLDS: the position is marked and KEPT, the record stays in
        memory and on disk beside the position's own record. Root 2 boots from
        that store, reads the sell FILLED by its client id, and settles it: the
        BTC fee is terminal, so the exit is HELD -- the position's record kept
        with no `Position`, the symbol blocked, one CRITICAL -- and the close
        record goes. FABRICATED BTC fee.

        **CHANGED AT M5l P82 (C32b-3), under the owner's ruled-overturn
        authority: Q5(b) and P81 amendment 1's final design keep a held record
        with no Position.** The old test was
        `test_a_held_close_is_released_unbooked_after_a_restart`, asserting that
        root 2 booted holding the close record, that its first candle released
        it with ``second.calls == ["get_order"]`` and one CRITICAL
        ``close_record_resolved`` with outcome ``filled_and_released``, and that
        ``after.pending == ()``. Its subject -- a held close across a restart --
        stands. MUTATION: defer at Site A instead of holding, release the
        record at the hold, or keep the close record beside a filled sell.
        """
        settings = write_settings(
            tmp_path, pairs=((SYMBOL, TIMEFRAME, True), ("ETHUSDT", TIMEFRAME, True))
        )
        sold = Order(
            order_id="777",
            symbol=SYMBOL,
            side=OrderSide.SELL,
            type=OrderType.MARKET,
            status=OrderStatus.FILLED,
            quantity=_BOOK_QTY,
            filled_quantity=_BOOK_QTY,
            filled_quote_quantity=_BOOK_TOTAL,
        )
        btc_fill = Trade(
            trade_id="1",
            order_id="777",
            symbol=SYMBOL,
            side=OrderSide.SELL,
            quantity=_BOOK_QTY,
            price=D("79141.56"),
            quote_quantity=_BOOK_TOTAL,
            fee=Fee(amount=D("0.00000100"), asset="BTC"),
            filled_at=NOW,
        )
        close = Signal(
            symbol=SYMBOL, action=SignalAction.CLOSE, price=D("100"), timestamp=NOW, strategy="t"
        )
        exit_ok = RiskAssessment(
            symbol=SYMBOL,
            approved=True,
            reason="ok",
            stage=None,
            intent=ExitIntent(
                symbol=SYMBOL, side=OrderSide.SELL, quantity=_BOOK_QTY, reference_price=D("100")
            ),
        )

        # ROOT 1: the sell fills, its fee is BTC, Site A HOLDS.
        first = _ClosingRootClient(sell=sold, settlement=[btc_fill])
        async with live_system(settings, client=first, stream=FakeStream()) as system:
            system.portfolio.positions[SYMBOL] = Position(
                symbol=SYMBOL,
                side=PositionSide.LONG,
                quantity=_BOOK_QTY,
                entry_price=D("80700.00"),
                entry_fill_price=_BOOK_ENTRY_FILL,
                entry_bar_time=_BOOK_BAR,
                protection=ProtectionState.UNKNOWN,
                order_list_id=list_client_order_id(SYMBOL, _BOOK_BAR),
                venue_order_list_id=255471,
                stop_loss=D("79141.56"),
                take_profit=D("83000.00"),
            )
            await system.executor.dispatch(close, exit_ok, candle())

            assert first.calls.count("create_order") == 1
            assert first.calls.count("get_my_trades") == 1
            assert getattr(system.executor._pending.get(SYMBOL), "kind", None) == "close"
            assert system.executor._settlement_deferrals == {}
            assert system.portfolio.positions[SYMBOL].settlement_hold is True
            assert system.portfolio.ledger is None

        between = store.load()
        assert between is not None
        assert [(r.kind, r.symbol) for r in between.pending] == [("close", SYMBOL)]
        assert [r.symbol for r in between.positions] == [SYMBOL]

        # ROOT 2: a fresh boot from that store; the same BTC fee holds again.
        second = _RestartedCloseClient(sell=sold, settlement=[btc_fill])
        with caplog.at_level(logging.DEBUG):
            async with live_system(settings, client=second, stream=FakeStream()) as system:
                assert system.executor._pending == {}
                assert SYMBOL not in system.portfolio.positions
                assert SYMBOL in system.portfolio.blocked_symbols

                await system.executor(candle())

                assert system.executor._pending == {}
                assert system.portfolio.ledger is None

        assert second.calls.count("get_my_trades") == 1
        held = [
            r
            for r in caplog.records
            if r.name == _MODES_LOGGER and vars(r).get("event") == "exit_settlement_held"
        ]
        assert [(r.levelno, vars(r).get("site")) for r in held] == [(logging.CRITICAL, "boot")]
        resolved = [
            r
            for r in caplog.records
            if r.name == "trading_bot.execution.executor"
            and vars(r).get("event") == "close_record_resolved"
        ]
        assert resolved == []
        after = store.load()
        assert after is not None
        assert after.pending == ()
        assert after.positions == between.positions
        assert after.ledger is None

    async def test_a_reconciler_hold_leaves_nothing_on_disk(self, tmp_path: Path) -> None:
        """R2 at the driver, through the root: the hold is IN MEMORY, and nothing reaches the store.

        A venue-triggered stop fills and its fee is BNB, so the driver HOLDS
        the position. There is no close record at this site and nothing is
        booked, so the store holds nothing a restart could read back: after a
        restart the trade is in the ledger only if an operator entered it.
        FABRICATED BNB fee. MUTATION: refuse at WARNING instead of holding.
        """
        settings = write_settings(tmp_path)
        leg = Order(
            order_id="777",
            symbol=SYMBOL,
            side=OrderSide.SELL,
            type=OrderType.STOP_LOSS,
            status=OrderStatus.FILLED,
            quantity=_BOOK_QTY,
            filled_quantity=_BOOK_QTY,
            filled_quote_quantity=_BOOK_TOTAL,
            stop_price=D("79141.56"),
            order_list_id="371839",
            client_order_id=client_order_id(
                SYMBOL, _BOOK_BAR, OrderListLeg.STOP_LOSS, generation=0
            ),
            created_at=NOW,
        )
        client = FakeRootClient(
            own_open_orders=[leg],
            my_trades=[
                Trade(
                    trade_id="1",
                    order_id="777",
                    symbol=SYMBOL,
                    side=OrderSide.SELL,
                    quantity=_BOOK_QTY,
                    price=D("79141.56"),
                    quote_quantity=_BOOK_TOTAL,
                    fee=Fee(amount=D("0.00001000"), asset="BNB"),
                    filled_at=NOW,
                )
            ],
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            position = Position(
                symbol=SYMBOL,
                side=PositionSide.LONG,
                quantity=_BOOK_QTY,
                entry_price=D("80700.00"),
                entry_fill_price=_BOOK_ENTRY_FILL,
                entry_bar_time=_BOOK_BAR,
                protection=ProtectionState.UNKNOWN,
                stop_loss=D("79141.56"),
            )
            system.portfolio.positions[SYMBOL] = position
            await system.reconciler(engine_candle())

            assert position.settlement_hold is True
            assert system.portfolio.positions.get(SYMBOL) is position
            assert system.portfolio.ledger is None

        assert store.load() is None


#: A second symbol, for the tests below that need a position the save must
#: KEEP beside the one it removes. Not a configured pair: the root's writers
#: serialise every open position and consult no pair list, and the boot gate
#: that will (the owner's R5) is C32's.
_OTHER = "ETHUSDT"
#: The release tool's command, as every boot message that leaves a record names it.
_RELEASE = "python scripts/release_position.py --symbol <SYMBOL>"


def _open_position(
    symbol: str = SYMBOL,
    *,
    generation: int = 0,
    list_id: str | None = None,
    bar: datetime = _LIST_BAR,
) -> Position:
    """An open position as the executor builds one, with OUR list id by default.

    Every requested money value keeps trailing zeros and the fill differs from
    the limit, so a record that took ``entry_fill_price`` for ``entry_limit``,
    or lost a scale through a float, cannot compare equal.
    """
    return Position(
        symbol=symbol,
        side=PositionSide.LONG,
        quantity=D("0.02310000"),
        entry_price=D("60123.45000000"),
        entry_fill_price=D("60100.12000000"),
        entry_bar_time=bar,
        protection=ProtectionState.UNKNOWN,
        order_list_id=(
            list_client_order_id(symbol, bar, generation=generation) if list_id is None else list_id
        ),
        venue_order_list_id=255471,
        stop_loss=D("58000.00000000"),
        take_profit=D("63000.00000000"),
    )


def _position_record(
    symbol: str = SYMBOL, *, generation: int = 0, bar: datetime = _LIST_BAR
) -> store.PositionRecord:
    """What ``_open_position``'s position must become on disk, written out.

    Written out rather than mapped by a helper, for ``_EXPECTED``'s reason: a
    helper here would be the mapping under test, compared against itself.
    """
    return store.PositionRecord(
        kind="position",
        symbol=symbol,
        entry_bar_time=bar,
        generation=generation,
        quantity=D("0.02310000"),
        entry_limit=D("60123.45000000"),
        stop_loss=D("58000.00000000"),
        take_profit=D("63000.00000000"),
        protective_quantity=None,
        entry_dust=D("0"),
        settlement="settled",
        settlement_attempts=0,
        pending_booking=None,
        sale_settlement_attempts=0,
        exited_quantity=D("0"),
        exited_net_quote=D("0"),
        booked_exit_order_ids=(),
        exited_cost=D("0"),
        pending_parts=(),
        entry_fees=None,
    )


def _unrecorded(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The skip's CRITICAL lines, by logger name and event, never by position."""
    return [
        r
        for r in caplog.records
        if r.name == _MODES_LOGGER and vars(r).get("event") == "position_record_skipped"
    ]


class TestPositionRecordsCrossTheRoot:
    """P-3k's writers (C30): each save carries a record per open position, read live.

    Both of the root's closures serialise ``portfolio.open_positions`` at the
    moment they write, so a record arrives in the save that follows the
    position's construction and leaves in the save that follows its removal.
    Nothing here reads the records back: boot restores them only from C32.
    """

    async def test_a_closure_serialises_the_positions_open_when_it_writes(
        self, tmp_path: Path
    ) -> None:
        """LIVE, not a snapshot. MUTATION: serialise a snapshot taken at closure creation.

        The position opens AFTER the root is built, which is the only order a
        snapshot cannot see. The record is compared whole, so a dropped or
        swapped field fails here too.
        """
        settings = write_settings(tmp_path)

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            system.portfolio.positions[SYMBOL] = _open_position()
            writer = system.executor._persist_pending
            assert writer is not None
            writer(())

        after = store.load()
        assert after is not None
        assert after.positions == (_position_record(),)
        # Exactness, not equality: `Decimal("0.0231") == Decimal("0.02310000")`.
        assert str(after.positions[0].quantity) == "0.02310000"
        assert str(after.positions[0].entry_limit) == "60123.45000000"

    async def test_a_reconciler_booking_removes_its_record_in_the_same_save(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ONE save carries the accrual, drops the booked record and keeps the other.

        MUTATION: ``_persist_ledger`` omits ``positions``.

        **THE SECOND POSITION IS WHAT MAKES THIS BITE.** With the booked
        position alone, a writer that omitted positions would write none -- the
        very absence this test expects -- and pass. The neighbour's stamp is
        fresh, so the pass does not visit it and needs no venue answer for it.
        """
        settings = write_settings(tmp_path)
        leg = Order(
            order_id="777",
            symbol=SYMBOL,
            side=OrderSide.SELL,
            type=OrderType.STOP_LOSS,
            status=OrderStatus.FILLED,
            quantity=_BOOK_QTY,
            filled_quantity=_BOOK_QTY,
            filled_quote_quantity=_BOOK_TOTAL,
            stop_price=D("79141.56"),
            order_list_id="371839",
            client_order_id=client_order_id(
                SYMBOL, _BOOK_BAR, OrderListLeg.STOP_LOSS, generation=0
            ),
            created_at=NOW,
        )
        client = FakeRootClient(
            own_open_orders=[leg],
            my_trades=[
                Trade(
                    trade_id="1",
                    order_id="777",
                    symbol=SYMBOL,
                    side=OrderSide.SELL,
                    quantity=_BOOK_QTY,
                    price=D("79141.56"),
                    quote_quantity=_BOOK_TOTAL,
                    fee=_BOOK_FEE,
                    filled_at=NOW,
                )
            ],
        )
        saves: list[store.PersistedState] = []
        real_save = store.save

        def _counting_save(state: store.PersistedState, *args: object, **kwargs: object) -> None:
            saves.append(state)
            real_save(state, *args, **kwargs)  # type: ignore[arg-type]

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            system.portfolio.positions[SYMBOL] = Position(
                symbol=SYMBOL,
                side=PositionSide.LONG,
                quantity=_BOOK_QTY,
                entry_price=D("80700.00"),
                entry_fill_price=_BOOK_ENTRY_FILL,
                entry_bar_time=_BOOK_BAR,
                protection=ProtectionState.UNKNOWN,
                order_list_id=list_client_order_id(SYMBOL, _BOOK_BAR),
                stop_loss=D("79141.56"),
            )
            neighbour = _open_position(_OTHER)
            neighbour.last_reconciled_at = datetime.now(timezone.utc)
            system.portfolio.positions[_OTHER] = neighbour
            monkeypatch.setattr("trading_bot.persistence.store.save", _counting_save)
            await system.reconciler(engine_candle())

        assert len(saves) == 1
        assert saves[0].ledger is not None  # the accrual is in this save...
        assert saves[0].positions == (_position_record(_OTHER),)  # ...and so is the swap

    async def test_an_executor_close_removes_its_record_in_its_removal_write(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The close's removal write drops its position's record and keeps the rest.

        MUTATION: omit ``positions`` from that write -- ``_persist_pending``,
        which every executor write goes through.

        Driven as ``_sold_unbooked``'s caller ends: ``_drop_position_unbooked``
        and then ``_release_close``. The neighbour is what makes an omitted
        field visible, as in the reconciler's test above.
        """
        settings = write_settings(tmp_path)
        saves: list[store.PersistedState] = []
        real_save = store.save

        def _counting_save(state: store.PersistedState, *args: object, **kwargs: object) -> None:
            saves.append(state)
            real_save(state, *args, **kwargs)  # type: ignore[arg-type]

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            system.portfolio.positions[SYMBOL] = _open_position()
            system.portfolio.positions[_OTHER] = _open_position(_OTHER)
            system.executor._pending[SYMBOL] = PendingClose(
                symbol=SYMBOL, entry_bar_time=_LIST_BAR, generation=0, quantity=D("0.02310000")
            )
            monkeypatch.setattr("trading_bot.persistence.store.save", _counting_save)
            system.executor._drop_position_unbooked(SYMBOL)
            system.executor._release_close(SYMBOL)

        assert len(saves) == 1
        assert saves[0].pending == ()
        assert saves[0].positions == (_position_record(_OTHER),)

    async def test_a_held_position_keeps_its_record(self, tmp_path: Path) -> None:
        """The owner's Q5(b). MUTATION: drop held positions from serialisation.

        A hold writes nothing itself, so what keeps the record is every later
        save still serialising the held position.
        """
        settings = write_settings(tmp_path)

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            position = _open_position()
            position.hold_settlement()
            system.portfolio.positions[SYMBOL] = position
            writer = system.executor._persist_pending
            assert writer is not None
            writer(())

        after = store.load()
        assert after is not None
        assert after.positions == (_position_record(),)

    def test_the_generation_round_trips_through_the_list_id(self) -> None:
        """Q9: parsed from our list id. MUTATION: hard-code 0.

        Generation 1, because 0 is what a hard-coded value would also produce.
        """
        record = _to_position_record(_open_position(generation=1))

        assert record == _position_record(generation=1)

    def test_a_pending_settlement_survives_into_the_record(self) -> None:
        """M5o H1, R-OD: a restart must not forget that a settlement is still owed.

        Written out beside ``_position_record``, not mapped by a helper. Attempts
        of 4 and not 0 or 1, so a hard-coded value cannot also produce it.
        MUTATION: write ``"settled"`` and ``0`` for every record.
        """
        position = _open_position()
        position.entry_settlement = EntrySettlementState.PENDING_SETTLEMENT
        position.entry_settlement_attempts = 4

        record = _to_position_record(position)

        assert (record.settlement, record.settlement_attempts) == ("pending_settlement", 4)
        assert record == store.PositionRecord(
            **{
                **_position_record().model_dump(),
                "settlement": "pending_settlement",
                "settlement_attempts": 4,
            }
        )

    @pytest.mark.parametrize(
        ("recorded", "attempts", "total", "state", "kept"),
        [
            pytest.param(
                "pending_settlement", 4, None, EntrySettlementState.PENDING_SETTLEMENT, 4, id="owed"
            ),
            pytest.param(
                "pending_settlement",
                4,
                D("1387.39000000"),
                EntrySettlementState.SETTLED,
                0,
                id="the-boot-read-the-total",
            ),
            pytest.param("settled", 0, None, EntrySettlementState.SETTLED, 0, id="was-settled"),
        ],
    )
    def test_a_restored_position_keeps_a_settlement_it_still_owes(
        self,
        recorded: Literal["settled", "pending_settlement"],
        attempts: int,
        total: Decimal | None,
        state: EntrySettlementState,
        kept: int,
    ) -> None:
        """The boot's own read of the entry's total cures it; nothing else does.

        A record that says pending stays pending, with its attempt count, unless
        the boot's GET returned the quote total. MUTATION: restore every position
        settled; or keep pending even when the total arrived (the second row).
        """
        record = store.PositionRecord(
            **{
                **_position_record().model_dump(),
                "settlement": recorded,
                "settlement_attempts": attempts,
            }
        )
        decision = Restore(
            record=record,
            order_list=_our_list(),
            entry_fill_price=None if total is None else D("60056.40000000"),
            entry_quote_total=total,
        )

        position = _restored_position(record, decision)

        assert (position.entry_settlement, position.entry_settlement_attempts) == (state, kept)
        assert position.entry_debit_estimate is None

    @pytest.mark.parametrize(
        ("list_id", "defect"),
        [
            pytest.param("", "no list client order id", id="none"),
            pytest.param("tb1-garbage", "is not ours", id="unparseable"),
            pytest.param(
                list_client_order_id(_OTHER, _LIST_BAR), "names ETHUSDT", id="other-symbol"
            ),
        ],
    )
    async def test_a_position_with_no_usable_list_id_is_skipped_and_the_save_succeeds(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, list_id: str, defect: str
    ) -> None:
        """The owner's R-B: skip that record, one CRITICAL, NEVER fail the save.

        MUTATION: fail the save instead.

        ``""`` stands for ``None`` here and is mapped back below, because the
        helper reads ``None`` as "derive our id". The neighbour proves the save
        wrote everything else; a failed save is reported as a failure of THIS
        test's contract rather than as an escaping crash.
        """
        settings = write_settings(tmp_path)

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(
                settings, client=FakeRootClient(), stream=FakeStream()
            ) as system:
                position = _open_position()
                position.order_list_id = list_id or None
                system.portfolio.positions[SYMBOL] = position
                system.portfolio.positions[_OTHER] = _open_position(_OTHER)
                writer = system.executor._persist_pending
                assert writer is not None
                try:
                    writer(())
                except Exception as exc:
                    pytest.fail(f"the save failed: {type(exc).__name__}: {exc}")

        after = store.load()
        assert after is not None
        assert after.positions == (_position_record(_OTHER),)
        lines = _unrecorded(caplog)
        assert len(lines) == 1
        assert lines[0].levelno == logging.CRITICAL
        assert vars(lines[0]).get("symbol") == SYMBOL
        assert defect in str(vars(lines[0]).get("defect"))

    async def test_the_skip_is_reported_once_per_symbol_per_process(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Every save serialises every position. MUTATION: log on every save."""
        settings = write_settings(tmp_path)

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(
                settings, client=FakeRootClient(), stream=FakeStream()
            ) as system:
                position = _open_position()
                position.order_list_id = None
                system.portfolio.positions[SYMBOL] = position
                writer = system.executor._persist_pending
                assert writer is not None
                writer(())
                writer(())

        assert len(_unrecorded(caplog)) == 1


# --------------------------------------------------------------------------
# P-3k's boot resolution (C32a)
# --------------------------------------------------------------------------
_TWO_PAIRS = ((SYMBOL, TIMEFRAME, True), (_OTHER, TIMEFRAME, True))
_QTY = D("0.02310000")
_NONE_EXECUTED = D("0")
_RESTORE_FILL = D("60100.12000000")
_RESTORE_TOTAL = D("1388.3127720000")
_W, _SL, _TP = OrderListLeg.WORKING, OrderListLeg.STOP_LOSS, OrderListLeg.TAKE_PROFIT
_LEG_TYPES = {_W: OrderType.LIMIT, _SL: OrderType.STOP_LOSS, _TP: OrderType.TAKE_PROFIT}


def _leg_id(symbol: str, leg: OrderListLeg) -> str:
    """The venue's order id for one of our legs -- a readable stand-in."""
    return f"{symbol}-{leg.value}"


def _our_list(symbol: str = SYMBOL, status: str = "EXECUTING") -> OrderList:
    """Our three-leg list for ``symbol`` at ``_LIST_BAR``, carrying our derived ids."""
    return OrderList(
        order_list_id="255471",
        symbol=symbol,
        list_client_order_id=list_client_order_id(symbol, _LIST_BAR),
        list_status_type="ALL_DONE" if status == "ALL_DONE" else "EXEC_STARTED",
        list_order_status=status,
        orders=tuple(
            OrderListEntry(
                symbol=symbol,
                order_id=_leg_id(symbol, leg),
                client_order_id=client_order_id(symbol, _LIST_BAR, leg),
            )
            for leg in (_W, _SL, _TP)
        ),
    )


def _leg(
    leg: OrderListLeg,
    status: OrderStatus,
    filled: Decimal = _NONE_EXECUTED,
    symbol: str = SYMBOL,
    quote: Decimal | None = None,
) -> Order:
    """One leg as a GET returns it; a filled working leg carries its economics.

    ``quote`` is a filled PROTECTIVE leg's venue quote total, for an exit.
    """
    priced = leg is _W and filled > 0
    return Order(
        order_id=_leg_id(symbol, leg),
        symbol=symbol,
        side=OrderSide.BUY if leg is _W else OrderSide.SELL,
        type=_LEG_TYPES[leg],
        status=status,
        quantity=_QTY,
        filled_quantity=filled,
        average_price=_RESTORE_FILL if priced else None,
        filled_quote_quantity=_RESTORE_TOTAL if priced else quote,
        client_order_id=client_order_id(symbol, _LIST_BAR, leg),
    )


#: A stop that filled while the bot was down: its venue total and its fee.
#: Realised = 1340.40000000 - 60100.12 x 0.02310000 - 1.34040000 = -49.253172.
_EXIT_TOTAL = D("1340.40000000")
_EXIT_FEE = D("1.34040000")
_EXIT_REALISED = D("-49.253172")
_EXIT_AT = datetime(2026, 9, 20, 11, 0, tzinfo=timezone.utc)


def _exit_trade(
    symbol: str = SYMBOL,
    *,
    at: datetime = _EXIT_AT,
    fee_asset: str = "USDT",
    quote: Decimal = _EXIT_TOTAL,
) -> Trade:
    """The one fill of a stop leg that filled while the bot was down."""
    return Trade(
        trade_id=f"{symbol}-t1",
        order_id=_leg_id(symbol, _SL),
        symbol=symbol,
        side=OrderSide.SELL,
        quantity=_QTY,
        price=D("58025.97402597"),
        quote_quantity=quote,
        fee=Fee(amount=_EXIT_FEE, asset=fee_asset),
        filled_at=at,
    )


def _stopped_legs(symbol: str = SYMBOL) -> list[Order]:
    """An ALL_DONE list whose stop filled in full while down, and its target expired."""
    return [
        _leg(_W, OrderStatus.FILLED, _QTY, symbol=symbol),
        _leg(_SL, OrderStatus.FILLED, _QTY, symbol=symbol, quote=_EXIT_TOTAL),
        _leg(_TP, OrderStatus.EXPIRED, symbol=symbol),
    ]


#: The legs of a live list whose entry filled: what ``Restore`` needs.
_LIVE_LEGS = [
    _leg(_W, OrderStatus.FILLED, _QTY),
    _leg(_SL, OrderStatus.NEW),
    _leg(_TP, OrderStatus.NEW),
]


def _record(symbol: str = SYMBOL) -> store.PositionRecord:
    return store.PositionRecord(
        kind="position",
        symbol=symbol,
        entry_bar_time=_LIST_BAR,
        generation=0,
        quantity=_QTY,
        entry_limit=D("60123.45000000"),
        stop_loss=D("58000.00000000"),
        take_profit=D("63000.00000000"),
        protective_quantity=None,
        entry_dust=D("0"),
        settlement="settled",
        settlement_attempts=0,
        pending_booking=None,
        sale_settlement_attempts=0,
        exited_quantity=D("0"),
        exited_net_quote=D("0"),
        booked_exit_order_ids=(),
        exited_cost=D("0"),
        pending_parts=(),
        entry_fees=None,
    )


class _ResolvingRootClient(FakeRootClient):
    """Answers the boot's leg GETs by venue order id, and can fail one of them."""

    def __init__(
        self, *, legs: list[Order], fail_order_id: str | None = None, **kwargs: Any
    ) -> None:
        super().__init__(**kwargs)
        self._legs = {order.order_id: order for order in legs}
        self._fail_order_id = fail_order_id
        #: `(order_id, timeout_s, attempts)` per GET, in order.
        self.leg_reads: list[tuple[str | None, float | None, int | None]] = []

    async def get_order(
        self,
        symbol: str,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> Order:
        self.leg_reads.append((order_id, timeout_s, attempts))
        self._journal.append(f"get_order:{order_id}")
        if order_id is not None and order_id == self._fail_order_id:
            raise ExchangeConnectionError("timed out")
        assert order_id is not None
        return self._legs[order_id]


def _cancelled_legs(symbol: str = SYMBOL) -> list[Order]:
    """An ALL_DONE list whose entry filled and whose protection was cancelled unexecuted."""
    return [
        _leg(_W, OrderStatus.FILLED, _QTY, symbol=symbol),
        _leg(_SL, OrderStatus.CANCELED, symbol=symbol),
        _leg(_TP, OrderStatus.CANCELED, symbol=symbol),
    ]


#: The account still holds the position's base, free: R3's RestoreAndClose.
_BASE_HELD = [
    Balance(asset="USDT", free=D("5000"), locked=D("0")),
    Balance(asset="BTC", free=_QTY, locked=D("0")),
]
#: The MARKET sell R3's CLOSE sends, and its one fill.
_SELL_ID = "SELL-1"
_SELL_TOTAL = D("1337.61000000")


class _RestoreCloseClient(_ResolvingRootClient):
    """Serves a restored RestoreAndClose position from boot through its sale.

    Boot reads the legs by venue order id. The executor's CLOSE then reads the
    protective legs by OUR client id (both cancelled, nothing executed),
    cancels an ALL_DONE list (`-2011`, which it treats as normal), sends one
    MARKET sell and settles its fill. ``calls`` counts every write.
    """

    def __init__(self) -> None:
        super().__init__(
            legs=_cancelled_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            balances=_BASE_HELD,
            my_trades=[
                Trade(
                    trade_id="sell-t1",
                    order_id=_SELL_ID,
                    symbol=SYMBOL,
                    side=OrderSide.SELL,
                    quantity=_QTY,
                    price=D("57905.19480519"),
                    quote_quantity=_SELL_TOTAL,
                    fee=Fee(amount=D("1.33761000"), asset="USDT"),
                    filled_at=NOW,
                )
            ],
        )
        self.calls: list[str] = []
        self._sell = Order(
            order_id=_SELL_ID,
            symbol=SYMBOL,
            side=OrderSide.SELL,
            type=OrderType.MARKET,
            status=OrderStatus.FILLED,
            quantity=_QTY,
            filled_quantity=_QTY,
            filled_quote_quantity=_SELL_TOTAL,
        )

    async def get_order(
        self,
        symbol: str,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> Order:
        if order_id is not None:
            return await super().get_order(
                symbol, order_id=order_id, timeout_s=timeout_s, attempts=attempts
            )
        self.calls.append("get_order")
        if (client_order_id or "").endswith("-CL"):
            return self._sell
        for leg in (_SL, _TP):
            if client_order_id == client_order_id_for(symbol, leg):
                return _leg(leg, OrderStatus.CANCELED, symbol=symbol)
        raise OrderNotFoundError("Order does not exist.")

    async def cancel_order_list(
        self,
        symbol: str,
        order_list_id: int,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        self.calls.append("cancel_order_list")
        raise OrderNotFoundError("Unknown order list sent.")

    async def create_order(self, request: OrderRequest) -> Order:
        self.calls.append("create_order")
        return self._sell


def _venue_error(*, code: int, message: str) -> BinanceAPIException:
    """A ``BinanceAPIException`` as the library raises it, without its constructor."""
    exc = BinanceAPIException.__new__(BinanceAPIException)
    exc.code = code
    exc.status_code = 400
    exc.message = message
    return exc


class _BesideCloseClient(_RestoreCloseClient):
    """`_RestoreCloseClient` with a pending close beside the position (C32b-3).

    A GET by the close's client id answers ``before`` -- ``None`` is the
    venue's ``OrderNotFoundError`` -- until this client's own ``create_order``
    runs, and the sell it sent after that. ``before_error`` instead raises the
    given venue payload THROUGH THE REAL MAPPER, as ``BinanceClient._call``
    does, so a test can use the payload the venue really sends. ``calls``
    counts every MARKET sell.
    """

    def __init__(
        self,
        *,
        before: Order | None,
        before_error: BinanceAPIException | None = None,
        legs: list[Order] | None = None,
        order_lists: list[OrderList] | None = None,
        balances: list[Balance] | None = None,
    ) -> None:
        super().__init__()
        self._before = before
        self._before_error = before_error
        self._sent = False
        if legs is not None:
            self._legs = {order.order_id: order for order in legs}
        if order_lists is not None:
            self._order_lists = order_lists
        if balances is not None:
            self._balances = balances

    async def get_order(
        self,
        symbol: str,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> Order:
        if order_id is None and (client_order_id or "").endswith("-CL") and not self._sent:
            self.calls.append("get_order")
            if self._before_error is not None:
                raise translate_binance_error(self._before_error)
            if self._before is None:
                raise OrderNotFoundError("Order does not exist.")
            return self._before
        return await super().get_order(
            symbol,
            order_id=order_id,
            client_order_id=client_order_id,
            timeout_s=timeout_s,
            attempts=attempts,
        )

    async def create_order(self, request: OrderRequest) -> Order:
        self._sent = True
        return await super().create_order(request)


#: The close's MARKET sell, FILLED while the bot was down, and what booking it
#: realises: 1337.61000000 - 60100.12 x 0.02310000 - 1.33761000 = -52.040382.
_SOLD_WHILE_DOWN = Order(
    order_id=_SELL_ID,
    symbol=SYMBOL,
    side=OrderSide.SELL,
    type=OrderType.MARKET,
    status=OrderStatus.FILLED,
    quantity=_QTY,
    filled_quantity=_QTY,
    filled_quote_quantity=_SELL_TOTAL,
)
_SELL_REALISED = D("-52.040382")
#: The pending close of `_record()`'s position: its seeds are the position's.
_CLOSE_BESIDE = store.PendingCloseRecord(
    kind="close", symbol=SYMBOL, entry_bar_time=_LIST_BAR, generation=0, quantity=_QTY
)


class _MeasuredListCancelClient(_RestoreCloseClient):
    """`_RestoreCloseClient` whose list cancel fails as the venue really failed it.

    MEASURED, Testnet, 2026-10-01T18:30Z (`M5l-161`): cancelling an ALL_DONE
    list answered code -2011, "Unknown order list sent.". The payload goes
    through the REAL ``translate_binance_error``, as ``BinanceClient._call``
    sends it, so a mapper that does not classify it fails here and not only in
    its own tests.
    """

    async def cancel_order_list(
        self,
        symbol: str,
        order_list_id: int,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        self.calls.append("cancel_order_list")
        raise translate_binance_error(_venue_error(code=-2011, message="Unknown order list sent."))


def client_order_id_for(symbol: str, leg: OrderListLeg) -> str:
    """Our client id for one leg of the list at ``_LIST_BAR``."""
    return client_order_id(symbol, _LIST_BAR, leg)


class TestTheBootResolvesRestoredRecords:
    """P-3k's boot resolution through the real root and the real store (C32a).

    TWO PAIRS throughout, so a symbol a mutation wrongly blocks or excludes does
    not also refuse the whole boot: each test then fails on its own assertion
    rather than on the gate's refusal.
    """

    async def test_a_disabled_pair_refuses_before_any_venue_call(self, tmp_path: Path) -> None:
        """R5. MUTATION: call it after the lock and the client."""
        settings = write_settings(tmp_path)  # BTCUSDT only
        store.save(store.PersistedState(positions=(_record(_OTHER),)))
        journal: list[str] = []
        client = FakeRootClient(journal=journal)

        with pytest.raises(ConfigError) as excinfo:
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the boot must not reach here

        assert _OTHER in str(excinfo.value)
        assert list_client_order_id(_OTHER, _LIST_BAR) in str(excinfo.value)
        assert _RELEASE in str(excinfo.value)  # C34: the message names the release tool
        assert journal == []

    async def test_a_restored_position_is_not_debited(self, tmp_path: Path) -> None:
        """I8. MUTATION: restore through `open_position`, which debits."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(legs=_LIVE_LEGS, order_lists=[_our_list()])

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            position = system.portfolio.positions[SYMBOL]
            assert position.protection is ProtectionState.UNKNOWN
            assert position.entry_fill_price == _RESTORE_FILL
            assert system.portfolio.free_quote == D("5000")

    async def test_d2_a_fee_block_the_file_holds_survives_the_boot_and_every_save(
        self, tmp_path: Path
    ) -> None:
        """M5o P172 step 3(e), R-OI (6): *"persisted across restarts until released by the
        operator"*. The block the file holds is restored into the portfolio, and a save through the
        root writes it back. MUTATION: the boot does not restore it (survey `m13`); a closure
        omits `fee_blocks` (`m14`)."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        block = store.FeeBlockRecord(symbol=SYMBOL, asset="BNB", entry_bar_time=_LIST_BAR)
        store.save(store.PersistedState(fee_blocks=(block,)))
        client = FakeRootClient(commission_takers={SYMBOL: D("0.00090000")})

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.portfolio.fee_blocks == {
                SYMBOL: FeeBlock(asset="BNB", entry_bar_time=_LIST_BAR)
            }
            assert not system.portfolio.is_fee_blocked(_OTHER)
            system.save_state()  # type: ignore[misc]

        after = store.load()
        assert after is not None
        assert after.fee_blocks == (block,)

    async def test_d1_a_restored_position_that_paid_in_bnb_blocks_its_symbol_and_saves_it(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A record whose entry carried a BNB fee restores its position AND blocks its symbol,
        with one CRITICAL, and the block is in the file after the next save. MUTATION: the boot's
        restore does not note the fee (survey `m7`)."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        record = _record().model_copy(
            update={"entry_fees": (store.FeeRecord(amount=D("0.00015000"), asset="BNB"),)}
        )
        store.save(store.PersistedState(positions=(record,)))
        client = _ResolvingRootClient(legs=_LIVE_LEGS, order_lists=[_our_list()])

        with caplog.at_level(logging.DEBUG, logger="trading_bot.core.portfolio"):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                assert SYMBOL in system.portfolio.positions
                assert system.portfolio.is_fee_blocked(SYMBOL)
                assert not system.portfolio.is_fee_blocked(_OTHER)
                system.save_state()  # type: ignore[misc]

        lines = [r for r in caplog.records if vars(r).get("event") == "fee_asset_blocked"]
        assert len(lines) == 1
        after = store.load()
        assert after is not None
        assert [(b.symbol, b.asset) for b in after.fee_blocks] == [(SYMBOL, "BNB")]

    async def test_a_restored_position_rederives_its_held_quantity_and_keeps_its_residue(
        self, tmp_path: Path
    ) -> None:
        """M5o P171 (H4 step 3(d), R-OI-1 (4)), H7: a restart with the residue and the protective
        quantity persisted. Held is memory-only: it is re-derived from the record's quantity, its
        base-asset fee and the symbol's lot step (0.001 here), and the residue is written back.

        0.0231 bought, a 0.00015 BTC fee: held `floor(0.02295, 0.001) = 0.022`; legs for 0.021,
        so the residue is 0.001. **The fee is large enough to move the floor** (0.0231 alone
        floors to 0.023), so a derivation that ignored it would read 0.023 here and fail.
        MUTATION: ignore the fee; do not set `portfolio.lot_steps` (held is then the unrounded
        0.02295); do not carry `entry_dust` into the record (survey `b5`).
        """
        protective = D("0.02100000")
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        record = _record().model_copy(
            update={
                "protective_quantity": protective,
                # STALE ON PURPOSE (0.002, where the derivation gives 0.001): the persisted figure
                # must LOSE to the re-derived one, which is what makes this test able to see a
                # derivation that does not write the residue. With the record carrying the very
                # value the derivation gives, `b12` (survey, commit B) could not be seen: M5o-358.
                "entry_dust": D("0.00200000"),
                "entry_fees": (store.FeeRecord(amount=D("0.00015000"), asset="BTC"),),
            }
        )
        store.save(store.PersistedState(positions=(record,)))
        legs = [
            _leg(_W, OrderStatus.FILLED, _QTY),
            _leg(_SL, OrderStatus.NEW).model_copy(update={"quantity": protective}),
            _leg(_TP, OrderStatus.NEW).model_copy(update={"quantity": protective}),
        ]
        client = _ResolvingRootClient(legs=legs, order_lists=[_our_list()])

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            position = system.portfolio.positions[SYMBOL]
            assert system.portfolio.lot_steps[SYMBOL] == D("0.001")
            assert position.entry_held == D("0.02200000")
            assert position.entry_dust == D("0.00100000")
            assert position.sellable_quantity == D("0.02200000")
            assert position.quantity == _QTY  # what was bought is untouched
            system.save_state()  # type: ignore[misc]

        after = store.load()
        assert after is not None
        assert after.positions[0].entry_dust == D("0.00100000")
        assert after.positions[0].protective_quantity == protective

    async def test_a_restored_position_carries_its_netted_protective_quantity(
        self, tmp_path: Path
    ) -> None:
        """M5o P170 (H4, R-OI (2)), G9: the legs rest for the netted quantity, the position comes
        back with it, and the next whole-file save writes it again.

        MUTATION: `_restored_position` omits it (survey `d9`); the position dump omits it.
        """
        netted = D("0.02300000")
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        record = _record().model_copy(update={"protective_quantity": netted})
        store.save(store.PersistedState(positions=(record,)))
        legs = [
            _leg(_W, OrderStatus.FILLED, _QTY),
            _leg(_SL, OrderStatus.NEW).model_copy(update={"quantity": netted}),
            _leg(_TP, OrderStatus.NEW).model_copy(update={"quantity": netted}),
        ]
        client = _ResolvingRootClient(legs=legs, order_lists=[_our_list()])

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            position = system.portfolio.positions[SYMBOL]
            assert position.protective_quantity == netted
            assert position.quantity == _QTY
            assert system.portfolio.blocked_symbols == {}
            system.save_state()  # type: ignore[misc]

        after = store.load()
        assert after is not None
        assert after.positions[0].protective_quantity == netted
        assert after.positions[0].quantity == _QTY

    async def test_a_restored_position_carries_the_entry_total_from_the_same_get(
        self, tmp_path: Path
    ) -> None:
        """P-3h, the owner's R2 and Q12: memory-only, set at boot from the entry GET.

        The working leg's `cummulativeQuoteQty` reaches `Position.entry_quote_total`
        beside the price, and is NOT in the record the store keeps. MUTATION:
        `_restored_position` stops passing it, or the store's record gains it.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(legs=_LIVE_LEGS, order_lists=[_our_list()])

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            position = system.portfolio.positions[SYMBOL]
            assert position.entry_quote_total == _RESTORE_TOTAL
            assert str(position.entry_quote_total) == "1388.3127720000"

        assert "entry_quote_total" not in store.PositionRecord.model_fields

    async def test_a_boot_booking_is_computed_from_the_entry_total_and_says_so(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """P-3h at boot: `exit total - entry total - fee`, and the line carries the total.

        The value equals the quotient route's (`_EXIT_REALISED`), so the EXPONENT
        is what tells them apart: the entry total's is -10, where
        `entry_fill_price x quantity` is -16. MUTATION: `book_restored_exit`
        ignores the total (exponent -16), the position is built without it, or
        the booking line omits it.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(
            legs=_stopped_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            my_trades=[_exit_trade()],
        )

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                ledger = system.portfolio.ledger
                assert ledger is not None
                assert ledger.realised_pnl == _EXIT_REALISED
                assert ledger.realised_pnl.as_tuple().exponent == -10

        lines = [
            r
            for r in caplog.records
            if r.name == _MODES_LOGGER and vars(r).get("event") == "boot_exit_booked"
        ]
        assert len(lines) == 1
        assert vars(lines[0]).get("entry_quote_total") == _RESTORE_TOTAL

    async def test_a_restored_symbol_is_not_blocked_by_its_own_live_list(
        self, tmp_path: Path
    ) -> None:
        """M5l-103. MUTATION: remove that exclusion from the live-list snapshot."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(legs=_LIVE_LEGS, order_lists=[_our_list()])

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert SYMBOL in system.portfolio.positions
            assert system.portfolio.blocked_symbols == {}

    async def test_a_restored_symbols_base_is_not_an_unmanaged_holding(
        self, tmp_path: Path
    ) -> None:
        """I5. MUTATION: remove that exclusion from the holdings snapshot.

        0.5 BTC at the fixture's ticker of 100 clears the 10 USDT minimum, so
        without the exclusion the snapshot would record it rather than skip it
        as dust.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(
            legs=_LIVE_LEGS,
            order_lists=[_our_list()],
            balances=[
                Balance(asset="USDT", free=D("5000"), locked=D("0")),
                Balance(asset="BTC", free=D("0.5"), locked=D("0")),
            ],
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert SYMBOL in system.portfolio.positions
            assert not system.portfolio.has_unmanaged_holding(SYMBOL)

    async def test_every_refusal_is_listed(self, tmp_path: Path) -> None:
        """MUTATION: raise on the first. Two records, and no list for either."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(), _record(_OTHER))))

        with pytest.raises(ConfigError) as excinfo:
            async with live_system(settings, client=FakeRootClient(), stream=FakeStream()):
                pass  # pragma: no cover - the boot must not reach here

        message = str(excinfo.value)
        assert "2 restored record(s)" in message
        assert f"{SYMBOL}, order list" in message
        assert f"{_OTHER}, order list" in message
        assert _RELEASE in message  # C34

    async def test_a_filled_exit_is_booked_at_boot_ledger_only(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """I7. MUTATION: the booking credits `free_quote`.

        **CHANGED AT M5l P82 (C32b-1), under the owner's ruled-overturn
        authority: P78's R4 and P77 S3 book a filled exit at boot**, which
        overturns C32a's interim refusal. The old test was
        `test_a_filled_exit_refuses_in_the_interim`, asserting
        ``"BookExit is handled from C32b" in str(excinfo.value)`` under
        ``pytest.raises(ConfigError)``. Its subject -- what boot does with an
        exit that filled while down -- stands.

        The balance was read after the sale, so ``free_quote`` already holds the
        proceeds; the booking is the ledger's alone.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(
            legs=_stopped_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            my_trades=[_exit_trade()],
        )

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                assert system.portfolio.free_quote == D("5000")
                assert SYMBOL not in system.portfolio.positions
                ledger = system.portfolio.ledger
                assert ledger is not None
                assert ledger.realised_pnl == _EXIT_REALISED

        lines = [
            r
            for r in caplog.records
            if r.name == _MODES_LOGGER and vars(r).get("event") == "boot_exit_booked"
        ]
        assert len(lines) == 1
        assert vars(lines[0]).get("leg") == "SL"
        assert vars(lines[0]).get("quote_total_source") == "venue"
        after = store.load()
        assert after is not None
        assert after.positions == ()

    async def test_b3_the_sub_step_dust_of_a_boot_booked_exit_reaches_the_store_once(
        self, tmp_path: Path
    ) -> None:
        """M5o P172 step 3(b), R-OI-2 (2), through the root: an exit that filled while down books at
        boot, and the base its entry fee left under the lot step is written to `dust_closes`.

        The record's entry paid 0.0000231 BTC on 0.0231, so held is floor(0.0230769) = 0.023 at this
        world's step of 0.001 and the sub-step is **0.0000769**. A later save through the driver's
        ledger writer must NOT write it a second time (the boot's own save already did, and the
        closures are seeded from it). MUTATION: drop `_closed_dust_records` from the boot's save
        (survey `j11`); drop the `held=` de-duplication from the closure (`j12`).
        """
        fee = store.FeeRecord(amount=D("0.00002310"), asset="BTC")
        record = _record().model_copy(update={"entry_fees": (fee,)})
        held = D("0.02300000")
        legs = [
            _leg(_W, OrderStatus.FILLED, _QTY),
            _leg(_SL, OrderStatus.FILLED, held, quote=_EXIT_TOTAL),
            _leg(_TP, OrderStatus.EXPIRED),
        ]
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(record,)))
        client = _ResolvingRootClient(
            legs=legs,
            order_lists=[_our_list(status="ALL_DONE")],
            my_trades=[_exit_trade().model_copy(update={"quantity": held})],
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert SYMBOL not in system.portfolio.positions
            assert [d.quantity for d in system.portfolio.closed_dust] == [D("0.00007690")]
            after_boot = store.load()
            assert after_boot is not None
            assert [(d.symbol, d.quantity, d.reason) for d in after_boot.dust_closes] == [
                (SYMBOL, D("0.00007690"), "entry_fee_sub_step")
            ]
            ledger = system.portfolio.ledger
            assert ledger is not None
            system.reconciler._persist_ledger(ledger)  # type: ignore[attr-defined]
            after_save = store.load()
            assert after_save is not None
            assert len(after_save.dust_closes) == 1

    async def test_disagreeing_totals_warn_once_and_book_the_venues(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Draft choice 3, overruled (`M5l-135`). MUTATION: omit the warning.

        The fills sum to one cent less than the venue's total: one
        `exit_quote_totals_disagree` line, `site=boot`, naming both, and the
        venue's figure is the one booked.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(
            legs=_stopped_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            my_trades=[_exit_trade(quote=D("1340.39000000"))],
        )

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                ledger = system.portfolio.ledger
                assert ledger is not None
                assert ledger.realised_pnl == _EXIT_REALISED  # the venue's total

        lines = [
            r
            for r in caplog.records
            if r.name == _MODES_LOGGER and vars(r).get("event") == "exit_quote_totals_disagree"
        ]
        assert len(lines) == 1
        assert vars(lines[0]).get("site") == "boot"
        assert vars(lines[0]).get("venue_quote_total") == _EXIT_TOTAL
        assert vars(lines[0]).get("fills_quote_total") == D("1340.39000000")

    async def test_a_filled_exit_is_booked_on_its_fill_day(self, tmp_path: Path) -> None:
        """R4. MUTATION: the booking takes `utc_now()` for its day.

        The fill is on 2026-09-20; any clock this suite runs under is later.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(
            legs=_stopped_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            my_trades=[_exit_trade()],
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            ledger = system.portfolio.ledger
            assert ledger is not None
            assert ledger.pnl_date == date(2026, 9, 20)

    async def test_bookings_are_applied_in_ascending_fill_time(self, tmp_path: Path) -> None:
        """I9. MUTATION: apply the bookings in reverse.

        The store lists the LATER fill first. Booked earliest first, the second
        booking's day is later and rolls the first into the history; booked
        the other way, the earlier fill lands in the later day's ledger and the
        history never sees it.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(), _record(_OTHER))))
        client = _ResolvingRootClient(
            legs=[*_stopped_legs(), *_stopped_legs(_OTHER)],
            order_lists=[_our_list(status="ALL_DONE"), _our_list(_OTHER, status="ALL_DONE")],
            my_trades=[
                _exit_trade(at=datetime(2026, 9, 21, 10, 0, tzinfo=timezone.utc)),
                _exit_trade(_OTHER, at=datetime(2026, 9, 20, 10, 0, tzinfo=timezone.utc)),
            ],
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            ledger = system.portfolio.ledger
            assert ledger is not None
            assert ledger.pnl_date == date(2026, 9, 21)
            assert ledger.realised_pnl == _EXIT_REALISED
            assert system.portfolio.daily_history == {
                date(2026, 9, 20): DaySummary(realised=_EXIT_REALISED, trades_count=1)
            }

    async def test_a_held_exit_keeps_its_record_with_no_position(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Q5(b), M5l-112. MUTATION: restore the held record as a Position.

        The fee is in BNB, which this ledger cannot subtract (R2): the exit is
        HELD. No Position -- its base is sold and its proceeds are in the
        seeded balance -- the symbol blocked, one CRITICAL, the record kept.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(
            legs=_stopped_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            my_trades=[_exit_trade(fee_asset="BNB")],
        )

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                assert SYMBOL not in system.portfolio.positions
                assert system.portfolio.is_blocked(SYMBOL)
                assert system.portfolio.ledger is None
                blocked = system.portfolio.blocked_symbols[SYMBOL]

        lines = [
            r
            for r in caplog.records
            if r.name == _MODES_LOGGER and vars(r).get("event") == "exit_settlement_held"
        ]
        assert len(lines) == 1
        assert lines[0].levelno == logging.CRITICAL
        assert vars(lines[0]).get("site") == "boot"
        assert _RELEASE in str(vars(lines[0]).get("resolution"))  # C34
        assert _RELEASE in blocked
        after = store.load()
        assert after is not None
        assert after.positions == (_record(),)

    async def test_a_held_record_rides_every_later_save(self, tmp_path: Path) -> None:
        """The kept-records carrier. MUTATION: a root save drops the held record."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(
            legs=_stopped_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            my_trades=[_exit_trade(fee_asset="BNB")],
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            writer = system.executor._persist_pending
            assert writer is not None
            writer(())

        after = store.load()
        assert after is not None
        assert after.positions == (_record(),)

    async def test_cancelled_protection_with_the_base_held_is_restored_and_says_so(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R3, Q4(b). MUTATION: restore without the CRITICAL.

        **CHANGED AT M5l P82 (C32b-2), under the owner's ruled-overturn
        authority: P78's R3 and Q4(b) restore and sell such a position**, which
        overturns C32a's interim refusal. The old test was
        `test_cancelled_protection_with_the_base_held_refuses_in_the_interim`,
        asserting ``"RestoreAndClose is handled from C32b" in
        str(excinfo.value)`` under ``pytest.raises(ConfigError)``. Its subject
        -- what boot does with protection gone and base held -- stands.

        Restored UNKNOWN with no debit, and one CRITICAL carrying M5l-125's
        operator rule.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(
            legs=_cancelled_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            balances=_BASE_HELD,
        )

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                position = system.portfolio.positions[SYMBOL]
                assert position.protection is ProtectionState.UNKNOWN
                assert system.portfolio.free_quote == D("5000")

        lines = [
            r
            for r in caplog.records
            if r.name == _MODES_LOGGER and vars(r).get("event") == "boot_position_unprotected"
        ]
        assert len(lines) == 1
        assert lines[0].levelno == logging.CRITICAL
        assert vars(lines[0]).get("base_free") == _QTY
        assert "release its record before restarting" in lines[0].getMessage()
        assert _RELEASE in lines[0].getMessage()  # C34: and it names the tool

    async def test_the_restored_position_is_sold_once_on_its_first_candle(
        self, tmp_path: Path
    ) -> None:
        """R3's synthetic CLOSE, through the executor's own path. MUTATION: never
        dispatch it.

        The list is ALL_DONE, so the cancel answers `-2011`, which that path
        treats as normal; the legs re-confirm cancelled, and exactly one MARKET
        sell goes out and books.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _RestoreCloseClient()

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            closers = [h for h in system.provider._handlers if isinstance(h, _BootCloser)]  # type: ignore[attr-defined]
            assert len(closers) == 1
            await closers[0](candle())

            assert client.calls.count("create_order") == 1
            assert SYMBOL not in system.portfolio.positions

    async def test_a6_a_crash_after_the_cancel_sells_what_is_held_not_what_was_bought(
        self, tmp_path: Path
    ) -> None:
        """M5o P172 step 3(a), fixture A6 of section 134: the process died AFTER the correction's
        cancel and BEFORE a placement landed, so the record's legs are CANCELED and unexecuted.

        The record's entry paid a base fee of 0.0000231 on 0.0231, so held is floor(0.0230769) =
        0.023 at this world's step of 0.001. The boot restores the position as cancelled
        protection with the base free (`RestoreAndClose`) and the first candle sells **0.023**, the
        held quantity, never the 0.0231 bought. Booked: gross 1334.00, fee 1.334, net 1332.666
        against the entry's 1388.312772, realised **-55.646772**. FABRICATED fee. MUTATION: restore
        with held unset (survey `i10`, the sale is 0.0231); compare the close record with the bought
        quantity (`i11`).
        """
        sold: list[Decimal] = []
        fee = store.FeeRecord(amount=D("0.00002310"), asset="BTC")
        record = _record().model_copy(update={"entry_fees": (fee,)})
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(record,)))
        client = _RestoreCloseClient()
        held = D("0.02300000")
        client._sell = client._sell.model_copy(
            update={
                "quantity": held,
                "filled_quantity": held,
                "filled_quote_quantity": D("1334.00000000"),
            }
        )
        client._my_trades = [
            Trade(
                trade_id="sell-t1",
                order_id=_SELL_ID,
                symbol=SYMBOL,
                side=OrderSide.SELL,
                quantity=held,
                price=D("58000"),
                quote_quantity=D("1334.00000000"),
                fee=Fee(amount=D("1.33400000"), asset="USDT"),
                filled_at=NOW,
            )
        ]
        original = client.create_order

        async def recording(request: OrderRequest) -> Order:
            sold.append(request.quantity)
            return await original(request)

        client.create_order = recording  # type: ignore[method-assign]

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            closers = [h for h in system.provider._handlers if isinstance(h, _BootCloser)]  # type: ignore[attr-defined]
            assert len(closers) == 1
            await closers[0](candle())

            assert sold == [held]
            assert SYMBOL not in system.portfolio.positions
            assert system.portfolio.ledger is not None
            assert system.portfolio.ledger.realised_pnl == D("-55.646772")

    async def test_r3_sells_once_when_the_venue_answers_the_measured_list_cancel(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A4 failed on the real venue (`M5l-161`); this is the same answer, mapped.

        The ALL_DONE list's cancel raises what the real mapper makes of the
        measured payload, ``-2011 "Unknown order list sent."``. R3's synthetic
        CLOSE must treat that as the benign teardown it is, re-confirm the
        legs, send exactly one MARKET sell and book it, with no
        ``close_cancel_failed``. MUTATION: remove the mapper's list row -- the
        cancel then fails, nothing is sold, and ``close_cancel_failed`` is
        logged.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _MeasuredListCancelClient()

        with caplog.at_level(logging.DEBUG, logger="trading_bot.execution.executor"):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                closers = [h for h in system.provider._handlers if isinstance(h, _BootCloser)]  # type: ignore[attr-defined]
                assert len(closers) == 1
                await closers[0](candle())

                failed = [
                    r
                    for r in caplog.records
                    if r.name == "trading_bot.execution.executor"
                    and vars(r).get("event") == "close_cancel_failed"
                ]
                assert failed == []
                assert client.calls.count("cancel_order_list") == 1
                assert client.calls.count("create_order") == 1
                assert SYMBOL not in system.portfolio.positions
                ledger = system.portfolio.ledger
                assert ledger is not None
                assert ledger.trades_count == 1

    async def test_a_read_failure_refuses_the_boot(self, tmp_path: Path) -> None:
        """Q6(a). MUTATION: drop the record whose leg could not be read."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(
            legs=_LIVE_LEGS, order_lists=[_our_list()], fail_order_id=_leg_id(SYMBOL, _SL)
        )

        with pytest.raises(ConfigError) as excinfo:
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the boot must not reach here

        message = str(excinfo.value)
        assert "could not be read" in message
        assert f"{SYMBOL}, order list {list_client_order_id(SYMBOL, _LIST_BAR)}" in message
        assert _RELEASE in message  # C34

    async def test_one_save_after_resolution_carries_the_restored_position(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """MUTATION: omit the save. Counted from the boot, so nothing else writes."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(legs=_LIVE_LEGS, order_lists=[_our_list()])
        saves: list[store.PersistedState] = []
        real_save = store.save

        def _counting_save(state: store.PersistedState, *args: object, **kwargs: object) -> None:
            saves.append(state)
            real_save(state, *args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr("trading_bot.persistence.store.save", _counting_save)
        async with live_system(settings, client=client, stream=FakeStream()):
            assert len(saves) == 1

        assert saves[0].positions == (_record(),)
        assert saves[0].pending == ()

    async def test_the_order_list_read_happens_once_and_the_gets_are_bounded(
        self, tmp_path: Path
    ) -> None:
        """MUTATION: read the order lists again for the snapshot."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(legs=_LIVE_LEGS, order_lists=[_our_list()])

        async with live_system(settings, client=client, stream=FakeStream()):
            assert client.order_list_calls == 1
            deadline = settings.config.risk.reconcile_deadline_s
            assert [read[1:] for read in client.leg_reads] == [(deadline, 1)] * 3

    async def test_a_pending_placement_on_a_live_list_is_restored_and_released(
        self, tmp_path: Path
    ) -> None:
        """Q3(a): Restore, a Position, and no pending record left.

        MUTATION: keep the pending record after its Restore. The boot's save
        would then hold a placement beside a position for one symbol, which the
        store refuses, so the boot is wrapped and its failure reported as this
        test's own.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(pending=(_STORED,)))
        client = _ResolvingRootClient(legs=_LIVE_LEGS, order_lists=[_our_list()])

        try:
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                assert SYMBOL in system.portfolio.positions
                assert system.executor._pending == {}
        except AssertionError:
            raise
        except Exception as exc:
            pytest.fail(f"the boot failed: {type(exc).__name__}: {exc}")

        after = store.load()
        assert after is not None
        assert after.pending == ()
        assert [record.symbol for record in after.positions] == [SYMBOL]

    async def test_a_position_beside_a_pending_close_is_classified_not_left_out(
        self, tmp_path: Path
    ) -> None:
        """P81 amendment 1's final design (C32b-3): classified with its close.

        **CHANGED AT M5l P82 (C32b-3), under the owner's ruled-overturn
        authority: P81 amendment 1's final design classifies the record beside
        a close, and P82 removes the interim exclusion.** The old test was
        `test_a_position_beside_a_pending_close_is_left_out`, asserting under a
        boot that must not fail that ``SYMBOL not in
        system.portfolio.positions``, ``list(system.executor._pending) ==
        [SYMBOL]``, ``after.positions == ()`` and ``after.pending ==
        (close,)``. Its subject -- a position record beside a pending close at
        boot -- stands. This venue carries no list for it, so the record is
        classified and refuses the boot (Q6(a)), and nothing on disk changes.
        MUTATION: restore the interim exclusion.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(pending=(_CLOSE_BESIDE,), positions=(_record(),)))

        with pytest.raises(ConfigError) as excinfo:
            async with live_system(
                settings,
                client=_BesideCloseClient(before=None, order_lists=[]),
                stream=FakeStream(),
            ):
                pass

        assert "no order list on the account carries this id" in str(excinfo.value)
        after = store.load()
        assert after is not None
        assert after.positions == (_record(),)
        assert after.pending == (_CLOSE_BESIDE,)

    async def test_a_close_whose_sell_filled_while_down_is_booked_once(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """FILLED beside a close: booked ledger-only, the close record removed.

        MUTATION: keep the close record. Site B would then hold a record for
        an exit the boot already booked.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(pending=(_CLOSE_BESIDE,), positions=(_record(),)))
        client = _BesideCloseClient(
            before=_SOLD_WHILE_DOWN,
            balances=[Balance(asset="USDT", free=D("5000"), locked=D("0"))],
        )

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                assert system.executor._pending == {}
                assert SYMBOL not in system.portfolio.positions
                assert system.portfolio.free_quote == D("5000")
                ledger = system.portfolio.ledger
                assert ledger is not None
                assert ledger.realised_pnl == _SELL_REALISED
                assert ledger.trades_count == 1

                await system.executor(candle())

                assert system.portfolio.ledger is not None
                assert system.portfolio.ledger.trades_count == 1

        assert client.calls.count("create_order") == 0
        booked = [
            r
            for r in caplog.records
            if r.name == _MODES_LOGGER and vars(r).get("event") == "boot_exit_booked"
        ]
        assert len(booked) == 1
        assert "leg" not in vars(booked[0])
        assert vars(booked[0]).get("close_client_order_id") == close_client_order_id(
            SYMBOL, _LIST_BAR
        )
        after = store.load()
        assert after is not None
        assert after.pending == ()
        assert after.positions == ()

    async def test_a_close_whose_sell_never_sold_is_sold_once(self, tmp_path: Path) -> None:
        """Absent beside a close, the legs cancelled and the base held:
        ``RestoreAndClose``, the close record dropped, and ONE MARKET sell.

        MUTATION: keep the close record.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(pending=(_CLOSE_BESIDE,), positions=(_record(),)))
        client = _BesideCloseClient(before=None)

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.executor._pending == {}
            assert system.portfolio.positions[SYMBOL].protection is ProtectionState.UNKNOWN
            on_disk = store.load()
            assert on_disk is not None
            assert on_disk.pending == ()

            closers = [h for h in system.provider._handlers if isinstance(h, _BootCloser)]  # type: ignore[attr-defined]
            assert len(closers) == 1
            await system.executor(candle())
            await closers[0](candle())

            assert client.calls.count("create_order") == 1
            assert SYMBOL not in system.portfolio.positions

    async def test_a_close_that_died_before_its_cancel_is_restored_and_left_to_site_b(
        self, tmp_path: Path
    ) -> None:
        """The list still live and no sell: ``Restore``, the close record KEPT.

        On the first candle Site B finds no sell, keeps the position UNKNOWN
        and releases the record, selling and booking nothing (P82's STEP 0(b)).
        MUTATION: drop the close record beside a ``Restore``.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(pending=(_CLOSE_BESIDE,), positions=(_record(),)))
        client = _BesideCloseClient(before=None, legs=_LIVE_LEGS, order_lists=[_our_list()])

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert list(system.executor._pending) == [SYMBOL]
            assert SYMBOL in system.portfolio.positions
            on_disk = store.load()
            assert on_disk is not None
            assert on_disk.pending == (_CLOSE_BESIDE,)

            await system.executor(candle())

            assert system.executor._pending == {}
            assert system.portfolio.positions[SYMBOL].protection is ProtectionState.UNKNOWN
            assert system.portfolio.ledger is None

        assert client.calls.count("create_order") == 0

    async def test_the_measured_absent_sell_payload_reads_as_absent_through_the_real_mapper(
        self, tmp_path: Path
    ) -> None:
        """The sell read's "absent" comes from the venue's payload, not a fake.

        MEASURED on Testnet, 2026-10-01 (`M5l-138`): a GET order by a
        fabricated `-CL` client id answers code -2013, "Order does not exist."
        Here that payload goes through ``translate_binance_error``, as
        ``BinanceClient._call`` sends it, so a mapper that does not classify
        it fails this test and not only the mapper's own. MUTATION: remove
        the `-2013` row, or catch less than ``OrderNotFoundError`` at the
        sell read.

        The boot is wrapped, and its failure reported as this test's own.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(pending=(_CLOSE_BESIDE,), positions=(_record(),)))
        client = _BesideCloseClient(
            before=None,
            before_error=_venue_error(code=-2013, message="Order does not exist."),
        )

        try:
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                assert system.portfolio.positions[SYMBOL].protection is ProtectionState.UNKNOWN
                assert system.executor._pending == {}
                closers = [h for h in system.provider._handlers if isinstance(h, _BootCloser)]  # type: ignore[attr-defined]
                assert len(closers) == 1
        except AssertionError:
            raise
        except Exception as exc:
            pytest.fail(f"the boot failed: {type(exc).__name__}: {exc}")

        after = store.load()
        assert after is not None
        assert after.pending == ()

    async def test_a_sell_read_failing_with_another_api_error_refuses_the_boot(
        self, tmp_path: Path
    ) -> None:
        """Only "no such order" is an answer; any other venue error is a failure.

        A -1021 (timestamp outside the receive window) is a generic
        ``ExchangeAPIError``, which says nothing about whether the sell exists.
        Reading it as absent would restore the position and SELL it beside a
        sell that may have filled. MUTATION: the sell read catches
        ``ExchangeAPIError`` rather than ``OrderNotFoundError``.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(pending=(_CLOSE_BESIDE,), positions=(_record(),)))
        client = _BesideCloseClient(
            before=None,
            before_error=_venue_error(
                code=-1021, message="Timestamp for this request is outside of the recvWindow."
            ),
        )

        with pytest.raises(ConfigError) as excinfo:
            async with live_system(settings, client=client, stream=FakeStream()):
                pass

        assert "its pending close's sell" in str(excinfo.value)
        assert "could not be read" in str(excinfo.value)
        after = store.load()
        assert after is not None
        assert after.positions == (_record(),)
        assert after.pending == (_CLOSE_BESIDE,)

    async def test_a_ledger_write_after_boot_does_not_resurrect_a_settled_placement(
        self, tmp_path: Path
    ) -> None:
        """M5l-128. MUTATION: seed the carrier from the state as read."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(pending=(_STORED,)))

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            assert system.executor._pending == {}  # dropped at boot as never placed
            ledger_writer = system.reconciler._persist_ledger
            assert ledger_writer is not None
            ledger_writer(Ledger(realised_pnl=D("-1.5"), pnl_date=date(2026, 9, 29)))

        after = store.load()
        assert after is not None
        assert after.pending == ()

    @pytest.mark.parametrize(
        ("legs", "event", "level"),
        [
            pytest.param(
                [
                    _leg(_W, OrderStatus.EXPIRED),
                    _leg(_SL, OrderStatus.EXPIRED),
                    _leg(_TP, OrderStatus.EXPIRED),
                ],
                "boot_position_dropped",
                logging.WARNING,
                id="expired",
            ),
            pytest.param(
                [
                    _leg(_W, OrderStatus.FILLED, _QTY),
                    _leg(_SL, OrderStatus.CANCELED),
                    _leg(_TP, OrderStatus.CANCELED),
                ],
                "boot_position_gone",
                logging.CRITICAL,
                id="gone",
            ),
        ],
    )
    async def test_a_dropped_record_leaves_the_store_with_its_line(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
        legs: list[Order],
        event: str,
        level: int,
    ) -> None:
        """DropExpired at WARNING, Gone at CRITICAL; either way the record leaves."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(legs=legs, order_lists=[_our_list(status="ALL_DONE")])

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                assert SYMBOL not in system.portfolio.positions

        lines = [
            r for r in caplog.records if r.name == _MODES_LOGGER and vars(r).get("event") == event
        ]
        assert len(lines) == 1
        assert lines[0].levelno == level
        after = store.load()
        assert after is not None
        assert after.positions == ()


# --------------------------------------------------------------------------
# M5o H2 (R-OG): the boot restores a SALE owed to the books, with no venue call
# --------------------------------------------------------------------------
def _owed_record(symbol: str = SYMBOL, *, total: str = "1337.61000000") -> store.PositionRecord:
    """A record that carries a PENDING BOOKING: the position was sold, its basis was unknown."""
    return _record(symbol).model_copy(
        update={
            "settlement": "pending_settlement",
            "settlement_attempts": 8,
            "pending_booking": store.PendingBookingRecord(
                order_id="SELL-9",
                quantity=_QTY,
                quote_total=D(total),
                total_source="fills",
                settlement=store.SaleSettlementRecord(
                    fee_amount=D("0.00000000"),
                    fee_asset="USDT",
                    filled_at=_LIST_BAR,
                    fill_count=2,
                ),
                order_created_at=None,
            ),
        }
    )


class TestTheBootRestoresASaleOwedToTheBooks:
    """F7 and F8: no classification, no read, no write -- and nothing dropped."""

    async def test_f7_a_record_with_a_pending_booking_is_restored_with_no_venue_call(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The classifier would read the cancelled list as `Gone` or sell the base a second time.

        The record is partitioned out before `reads_needed` and `classify`: the journal holds
        no `get_order`, the position restores untrusted and unbooked with its sale intact, the
        attempt count restarts (the persisted 8 belongs to the process that gave up), the
        balance is the venue's 5000 and equity does NOT count the sold position a second time.
        MUTATION: classify the record (a `Gone` drop or a second sell); restore it with its
        persisted attempts; omit `pending_booking_in_balance`; drop the booking on the way.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_owed_record(),)))
        journal: list[str] = []
        client = _ResolvingRootClient(legs=[], order_lists=[], journal=journal)

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                position = system.portfolio.positions[SYMBOL]
                booking = position.pending_booking
                assert booking is not None
                assert booking.order_id == "SELL-9"
                assert booking.quote_total == D("1337.61000000")
                assert booking.total_source == "fills"
                assert booking.fee == Fee(amount=D("0.00000000"), asset="USDT")
                assert booking.fill_count == 2
                assert position.protection is ProtectionState.UNKNOWN
                assert position.entry_settlement is EntrySettlementState.PENDING_SETTLEMENT
                assert position.entry_settlement_attempts == 0
                assert position.pending_booking_in_balance is True
                assert position.entry_fill_price is None
                assert position.order_list_id == list_client_order_id(SYMBOL, _LIST_BAR)
                assert system.portfolio.free_quote == D("5000")
                assert system.portfolio.equity({SYMBOL: D("60000"), _OTHER: D("3000")}) == D("5000")

        assert client.leg_reads == []
        assert not any(entry.startswith("get_order") for entry in journal)
        lines = [
            r
            for r in caplog.records
            if r.name == _MODES_LOGGER and vars(r).get("event") == "boot_booking_restored"
        ]
        assert len(lines) == 1
        assert lines[0].levelno == logging.WARNING
        assert vars(lines[0]).get("sale_order_id") == "SELL-9"

    async def test_f7_the_restored_sale_survives_the_boot_save_exactly(
        self, tmp_path: Path
    ) -> None:
        """The boot saves once; the booking comes back byte-equal and the attempts read zero.

        MUTATION: drop `pending_booking` from the record the boot rewrites (a restart that
        forgets a sale is a sale dropped from the books).
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        owed = _owed_record()
        store.save(store.PersistedState(positions=(owed,)))
        client = _ResolvingRootClient(legs=[], order_lists=[])

        async with live_system(settings, client=client, stream=FakeStream()):
            pass

        after = store.load()
        assert after is not None
        assert (
            len(after.positions) == 1
        )  # asserted before indexing: a wrong count is a failure, not a crash
        record = after.positions[0]
        assert record.pending_booking == owed.pending_booking
        assert record.settlement == "pending_settlement"
        assert record.settlement_attempts == 0

    async def test_an_unmeasured_sale_is_restored_unmeasured_and_survives_the_boot_save(
        self, tmp_path: Path
    ) -> None:
        """R-OG-1 (a): a sale whose own fills were never read comes back as exactly that.

        The record carries no settlement and no total; the boot restores it with its sale leg
        still unmeasured, its sale attempts back at zero (the persisted 4 belonged to the
        process that gave up), and writes it back unchanged. MUTATION: map an absent
        settlement to a zero fee; restore the persisted sale attempts.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        owed = _owed_record().model_copy(
            update={
                "sale_settlement_attempts": 4,
                "pending_booking": store.PendingBookingRecord(
                    order_id="SELL-9",
                    quantity=_QTY,
                    quote_total=None,
                    total_source=None,
                    settlement=None,
                    order_created_at=None,
                ),
            }
        )
        store.save(store.PersistedState(positions=(owed,)))
        client = _ResolvingRootClient(legs=[], order_lists=[])

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            position = system.portfolio.positions[SYMBOL]
            booking = position.pending_booking
            assert booking is not None
            assert booking.measured is False and booking.settlement is None
            assert booking.quote_total is None
            assert position.sale_settlement_attempts == 0

        after = store.load()
        assert after is not None
        assert len(after.positions) == 1
        record = after.positions[0]
        assert record.pending_booking == owed.pending_booking
        assert record.sale_settlement_attempts == 0

    async def test_f8_two_owed_sales_on_both_pairs_are_both_restored(self, tmp_path: Path) -> None:
        """Both pairs owe a booking: neither is classified, both restore, and each keeps its own sale.

        MUTATION: restore only the first record; share one booking between the two symbols.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(
            store.PersistedState(
                positions=(
                    _owed_record(SYMBOL, total="1337.61000000"),
                    _owed_record(_OTHER, total="88.80000000"),
                )
            )
        )
        client = _ResolvingRootClient(legs=[], order_lists=[])

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            first = system.portfolio.positions[SYMBOL].pending_booking
            second = system.portfolio.positions[_OTHER].pending_booking
            assert first is not None and second is not None
            assert first.quote_total == D("1337.61000000")
            assert second.quote_total == D("88.80000000")

        assert client.leg_reads == []

    async def test_an_owed_sale_beside_an_ordinary_record_leaves_the_ordinary_one_classified(
        self, tmp_path: Path
    ) -> None:
        """The partition is by the record's own booking: the other pair still goes through `classify`.

        ETHUSDT's ordinary record carries a live list and restores; BTCUSDT's owed sale is
        restored without a read. MUTATION: partition on the symbol, or skip classification
        whenever any record is owed.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_owed_record(), _record(_OTHER))))
        client = _ResolvingRootClient(
            legs=[
                _leg(_W, OrderStatus.FILLED, _QTY, symbol=_OTHER),
                _leg(_SL, OrderStatus.NEW, symbol=_OTHER),
                _leg(_TP, OrderStatus.NEW, symbol=_OTHER),
            ],
            order_lists=[_our_list(_OTHER)],
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.portfolio.positions[SYMBOL].pending_booking is not None
            ordinary = system.portfolio.positions[_OTHER]
            assert ordinary.pending_booking is None
            assert ordinary.pending_booking_in_balance is False
        # The ordinary record was READ (its three legs); the owed one never was.
        assert len(client.leg_reads) == 3
        assert all((order_id or "").startswith(_OTHER) for order_id, _t, _a in client.leg_reads)


# --------------------------------------------------------------------------
# M5o H2b (R-OG-1 b): the boot's listing of its own recent orders
# --------------------------------------------------------------------------
def _sale(
    order_id: str,
    client_id: str,
    *,
    symbol: str = SYMBOL,
    side: OrderSide = OrderSide.SELL,
    executed: Decimal = _QTY,
    created_at: datetime | None = None,
) -> Order:
    """An order the venue lists: by default a filled SELL with no creation time (any window)."""
    return Order(
        order_id=order_id,
        symbol=symbol,
        side=side,
        type=OrderType.MARKET,
        status=OrderStatus.FILLED if executed > 0 else OrderStatus.CANCELED,
        quantity=_QTY,
        filled_quantity=executed,
        filled_quote_quantity=D("1337.61000000") if executed > 0 else None,
        client_order_id=client_id,
        created_at=created_at,
    )


_OUR_CLOSE = close_client_order_id(SYMBOL, _LIST_BAR, generation=0)
_OUR_STOP = client_order_id(SYMBOL, _LIST_BAR, OrderListLeg.STOP_LOSS, generation=0)
_ORPHAN_LOGGER = "trading_bot.engine.modes"


def _scan_lines(caplog: pytest.LogCaptureFixture, event: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == _ORPHAN_LOGGER and vars(r).get("event") == event]


def _backdate_store(hours: float) -> datetime:
    """Move the file's `saved_at` back, as a bot that has been down that long would find it."""
    import json as _json

    path = store.DEFAULT_STORE_PATH
    payload = _json.loads(path.read_text(encoding="utf-8"))
    moved = datetime.fromisoformat(payload["saved_at"]) - timedelta(hours=hours)
    payload["saved_at"] = moved.isoformat()
    path.write_text(_json.dumps(payload), encoding="utf-8", newline="")
    return moved


class TestTheBootScansForOrphanSales:
    """G3, G4, G9: a filled SELL of ours that no record accounts for is found, recorded and held."""

    async def test_g3_an_orphan_sale_is_one_critical_one_record_and_reported_once(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A filled SELL with our close id and no record: CRITICAL once, persisted, blocks nothing.

        The next boot lists the same order again and reports NOTHING, because it is now in
        the file. MUTATION: skip the scan; record without the CRITICAL; skip the immediate
        save; forget `held_ids` (the second boot reports it again); block the symbol.
        """
        settings = write_settings(tmp_path)
        store.save(store.PersistedState())
        _backdate_store(1)
        listing = {SYMBOL: [_sale("5001", _OUR_CLOSE)]}

        with caplog.at_level(logging.DEBUG, logger=_ORPHAN_LOGGER):
            client = FakeRootClient(all_orders=listing)
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                assert system.portfolio.blocked_symbols == {}
                assert SYMBOL not in system.portfolio.positions

        found = _scan_lines(caplog, "boot_orphan_sale")
        assert len(found) == 1
        assert found[0].levelno == logging.CRITICAL
        fields = vars(found[0])
        assert fields.get("order_id") == "5001"
        assert fields.get("quantity") == _QTY
        assert fields.get("quote_total") == D("1337.61000000")
        after = store.load()
        assert after is not None
        assert [o.order_id for o in after.orphan_sales] == ["5001"]
        assert after.orphan_sales[0].client_order_id == _OUR_CLOSE
        assert after.orphan_sales[0].quote_total == D("1337.61000000")

        caplog.clear()
        with caplog.at_level(logging.DEBUG, logger=_ORPHAN_LOGGER):
            again = FakeRootClient(all_orders=listing)
            async with live_system(settings, client=again, stream=FakeStream()):
                pass
        assert _scan_lines(caplog, "boot_orphan_sale") == []
        reloaded = store.load()
        assert reloaded is not None
        assert [o.order_id for o in reloaded.orphan_sales] == ["5001"]

    async def test_g4_a_sale_without_our_ids_and_the_other_look_alikes_are_ignored(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """No CRITICAL and no record for a foreign SELL, `tb1-garbage`, a BUY, or an unexecuted one.

        `clear_testnet_holdings` is the named case: a sale made without our prefix stays
        outside the ledger by design. MUTATION: recognise by `startswith("tb1-")` (the garbage
        id is taken); drop the side test; drop the executed test.
        """
        settings = write_settings(tmp_path)
        store.save(store.PersistedState())
        _backdate_store(1)
        listing = {
            SYMBOL: [
                _sale("6001", "x-clear-holdings-1"),
                _sale("6002", "tb1-garbage"),
                _sale("6003", _OUR_CLOSE, side=OrderSide.BUY),
                _sale("6004", _OUR_CLOSE, executed=D("0")),
                _sale("6005", ""),
            ]
        }

        with caplog.at_level(logging.DEBUG, logger=_ORPHAN_LOGGER):
            client = FakeRootClient(all_orders=listing)
            async with live_system(settings, client=client, stream=FakeStream()):
                pass

        assert _scan_lines(caplog, "boot_orphan_sale") == []
        summary = _scan_lines(caplog, "boot_orphan_scan")
        assert len(summary) == 1 and vars(summary[0]).get("orders") == 5
        after = store.load()
        assert after is not None and after.orphan_sales == ()

    async def test_a_sale_a_record_accounts_for_is_not_an_orphan(self, tmp_path: Path) -> None:
        """A position record of the same symbol and entry bar, a pending booking with the order id,
        and an orphan already held each account for a sale.

        MUTATION: drop any one of the three keys from the accounting.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        held = store.OrphanSaleRecord(
            symbol=SYMBOL,
            order_id="7003",
            client_order_id=_OUR_CLOSE,
            quantity=_QTY,
            quote_total=None,
            order_time=_LIST_BAR,
            recorded_at=_LIST_BAR,
        )
        store.save(
            store.PersistedState(
                positions=(_owed_record(_OTHER),),
                orphan_sales=(held,),
            )
        )
        _backdate_store(1)
        other_close = close_client_order_id(_OTHER, _LIST_BAR, generation=0)
        listing = {
            # Same symbol and entry bar as the position record: the boot's resolution handles it.
            _OTHER: [_sale("7001", other_close, symbol=_OTHER)],
            # The owed position's own sale, by its order id (a different bar's close id).
            SYMBOL: [_sale("SELL-9", _OUR_STOP), _sale("7003", _OUR_CLOSE)],
        }

        client = _ResolvingRootClient(legs=[], order_lists=[], all_orders=listing)
        async with live_system(settings, client=client, stream=FakeStream()):
            pass

        after = store.load()
        assert after is not None
        assert [o.order_id for o in after.orphan_sales] == ["7003"]

    async def test_g9_a_failed_listing_refuses_the_boot_naming_the_pair_and_changes_nothing(
        self, tmp_path: Path
    ) -> None:
        """Q6(a)'s family: a window that cannot be read is the one error that cannot be undone.

        MUTATION: swallow the failure (the next save moves `saved_at` past the window); name no
        pair; write before refusing.
        """
        settings = write_settings(tmp_path)
        store.save(store.PersistedState())
        _backdate_store(1)
        before = store.DEFAULT_STORE_PATH.read_bytes()
        client = FakeRootClient(all_orders_error=ExchangeAPIError("Internal error"))

        with pytest.raises(ConfigError, match=SYMBOL) as caught:
            async with live_system(settings, client=client, stream=FakeStream()):
                pass

        assert "Refusing" in str(caught.value)
        assert store.DEFAULT_STORE_PATH.read_bytes() == before

    async def test_f2_a_full_page_is_continued_by_order_id_and_does_not_refuse(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R-OG-2 (c): 1,000 orders and then a second page. No refusal; an orphan on page two is found.

        **OVERTURNED BY R-OG-2 (c) (M5o P165), quoted.** This was
        `test_g9_a_full_page_refuses_the_boot`, which gave the boot a page of 1,000 foreign
        orders and asserted `pytest.raises(ConfigError, match="page limit")`. A full page is
        now continued, so the same input must NOT refuse; the refusals moved to F3, where
        PAGING fails. The second call carries the last id plus one and NO times; the page's
        last order was created after the window's end and is not read. MUTATION: refuse a full
        page again; continue with the window as well (the unmeasured combination); continue
        from the last id and not the last id plus one; read past the window's end.
        """
        settings = write_settings(tmp_path)
        store.save(store.PersistedState())
        _backdate_store(1)
        first = [_sale(str(8000 + n), f"x-{n}") for n in range(1000)]
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        second = [
            _sale("9000", "x-a"),
            _sale("9001", "x-b"),
            _sale("9002", "x-c"),
            _sale("9003", _OUR_CLOSE),
            _sale("9004", _OUR_STOP, created_at=later),
        ]
        client = FakeRootClient(all_orders={SYMBOL: [*first, *second]})

        with caplog.at_level(logging.DEBUG, logger=_ORPHAN_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass

        assert len(client.all_orders_calls) == 1
        assert client.all_orders_continuations == [(SYMBOL, "9000", 1000)]
        assert len(client.all_orders_log) == 2
        found = _scan_lines(caplog, "boot_orphan_sale")
        assert len(found) == 1
        assert vars(found[0]).get("order_id") == "9003"
        summary = _scan_lines(caplog, "boot_orphan_scan")
        assert len(summary) == 1
        assert vars(summary[0]).get("calls") == 2
        assert vars(summary[0]).get("pages") == 1
        assert (
            vars(summary[0]).get("orders") == 1004
        )  # 1,000 and 9000 to 9003; 9004 is past the end

    @staticmethod
    def _full_page(start: int) -> list[Order]:
        return [_sale(str(start + n), f"x-{start + n}") for n in range(1000)]

    async def test_f3a_a_failed_second_page_refuses_the_boot_and_changes_nothing(
        self, tmp_path: Path
    ) -> None:
        """R-OG-2 (c): paging FAILS when a call does, and then the boot refuses.

        MUTATION: swallow a failed continuation (the window is trusted at 1,000 orders).
        """
        settings = write_settings(tmp_path)
        store.save(store.PersistedState())
        _backdate_store(1)
        before = store.DEFAULT_STORE_PATH.read_bytes()
        client = FakeRootClient(
            all_orders={SYMBOL: [*self._full_page(8000), _sale("9000", "x")]},
            all_orders_error=ExchangeAPIError("Internal error"),
            all_orders_error_on_call=2,
        )

        with pytest.raises(ConfigError, match=r"page 2 failed") as caught:
            async with live_system(settings, client=client, stream=FakeStream()):
                pass

        assert SYMBOL in str(caught.value)
        assert store.DEFAULT_STORE_PATH.read_bytes() == before

    @pytest.mark.parametrize(
        ("name", "pages", "reason"),
        [
            ("stale", "stale", "did not advance"),
            ("descending", "descending", "does not ascend"),
            ("non_numeric", "non_numeric", "non-numeric"),
        ],
    )
    async def test_f3b_a_venue_that_misbehaves_while_paging_refuses_the_boot(
        self, tmp_path: Path, name: str, pages: str, reason: str
    ) -> None:
        """A continuation that does not advance, ids that descend, an id that is not a number.

        Each is a window whose completeness cannot be vouched for. MUTATION: drop the
        advance check (the same page is read for ever or trusted); drop the ascending check;
        drop the numeric check (the cursor is built from garbage).
        """
        settings = write_settings(tmp_path)
        store.save(store.PersistedState())
        _backdate_store(1)
        full = self._full_page(100)
        scripted = {
            "stale": [full, [_sale("500", "x-stale")]],
            "descending": [list(reversed(full))],
            "non_numeric": [[*full[:-1], _sale("not-a-number", "x-bad")]],
        }[pages]
        client = FakeRootClient(all_orders_pages=scripted)

        with pytest.raises(ConfigError, match=reason):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass

    async def test_f3c_a_window_that_never_ends_is_cut_off_at_the_page_cap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A venue that never returns a short page must not loop the boot for ever.

        The cap is lowered to 2 so three scripted pages of 1,000 orders reach it. MUTATION:
        remove the cap (the third call is made and the scripted list is exhausted).
        """
        monkeypatch.setattr("trading_bot.engine.modes._ORPHAN_SCAN_MAX_PAGES", 2)
        settings = write_settings(tmp_path)
        store.save(store.PersistedState())
        _backdate_store(1)
        client = FakeRootClient(
            all_orders_pages=[self._full_page(100), self._full_page(1100), self._full_page(2100)]
        )

        with pytest.raises(ConfigError, match="more than 2 pages"):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass

        assert len(client.all_orders_log) == 2

    async def test_f4_a_second_sale_against_a_recorded_booking_is_flagged_by_its_order_id(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R-OG-2 (d): a position's pending booking carries sale `7001`; a second sale `7002` has
        the same close id. `7001` is the record's by its id and `7002` is an orphan by its own.

        Until P165 a record of the same symbol and entry bar spoke for every sale of its ids,
        so `7002` was never flagged (`M5o-130`). MUTATION: account by (symbol, entry bar)
        again; let a booking claim its id without using the position's slot (the second sale
        then finds the slot free and is taken for the record's own).
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        owed = _owed_record()
        assert owed.pending_booking is not None
        owed = owed.model_copy(
            update={"pending_booking": owed.pending_booking.model_copy(update={"order_id": "7001"})}
        )
        store.save(store.PersistedState(positions=(owed,)))
        _backdate_store(1)
        listing = {SYMBOL: [_sale("7001", _OUR_CLOSE), _sale("7002", _OUR_CLOSE)]}

        with caplog.at_level(logging.DEBUG, logger=_ORPHAN_LOGGER):
            client = _ResolvingRootClient(legs=[], order_lists=[], all_orders=listing)
            async with live_system(settings, client=client, stream=FakeStream()):
                pass

        found = _scan_lines(caplog, "boot_orphan_sale")
        assert [vars(r).get("order_id") for r in found] == ["7002"]
        after = store.load()
        assert after is not None
        assert [o.order_id for o in after.orphan_sales] == ["7002"]

    async def test_f4b_each_derived_id_absorbs_one_sale_and_the_next_is_flagged(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A pending close record holds a slot for its close id and one for each protective leg.

        `7101` (the lower) takes the close slot and `7102` is flagged; `7103` takes the stop
        slot and `7104` is flagged. MUTATION: a slot absorbs every sale of its id (the old
        behaviour: nothing is flagged); absorb the HIGHEST id instead of the lowest.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        close = store.PendingCloseRecord(
            kind="close", symbol=SYMBOL, entry_bar_time=_LIST_BAR, generation=0, quantity=_QTY
        )
        store.save(store.PersistedState(pending=(close,)))
        _backdate_store(1)
        listing = {
            SYMBOL: [
                _sale("7104", _OUR_STOP),
                _sale("7102", _OUR_CLOSE),
                _sale("7101", _OUR_CLOSE),
                _sale("7103", _OUR_STOP),
            ]
        }

        with caplog.at_level(logging.DEBUG, logger=_ORPHAN_LOGGER):
            client = FakeRootClient(all_orders=listing)
            async with live_system(settings, client=client, stream=FakeStream()):
                pass

        found = _scan_lines(caplog, "boot_orphan_sale")
        assert sorted(str(vars(r).get("order_id")) for r in found) == ["7102", "7104"]

    async def test_g9_a_file_with_no_save_time_skips_the_scan_once_and_says_so(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Every file written before schema 5 has no window to read: no call, one INFO.

        MUTATION: scan from the epoch; refuse the boot; scan without saying so.
        """
        import json as _json

        settings = write_settings(tmp_path)
        store.save(store.PersistedState())
        path = store.DEFAULT_STORE_PATH
        payload = _json.loads(path.read_text(encoding="utf-8"))
        # ... and `dust_closes`, which arrived at schema 7 (M5o P167): a schema-4 file carrying it
        # is refused as corrupt, which is not the case this test is about.
        # ... and `fee_blocks`, which arrived at schema 12 (M5o P172).
        for key in ("saved_at", "orphan_sales", "dust_closes", "fee_blocks"):
            payload.pop(key)
        payload["schema"] = 4
        path.write_text(_json.dumps(payload), encoding="utf-8", newline="")

        with caplog.at_level(logging.DEBUG, logger=_ORPHAN_LOGGER):
            client = FakeRootClient()
            async with live_system(settings, client=client, stream=FakeStream()):
                pass

        assert client.all_orders_calls == []
        skipped = _scan_lines(caplog, "boot_orphan_scan_skipped")
        assert len(skipped) == 1 and skipped[0].levelno == logging.INFO

    async def test_g9_a_fifty_hour_gap_is_three_contiguous_windows_per_pair(
        self, tmp_path: Path
    ) -> None:
        """24 + 24 + 2 hours, per enabled pair, each bounded and none overlapping.

        MUTATION: one window for the whole gap (the venue refuses it); an off-by-one on the last
        window; a pair left out; the window ending before `now`.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState())
        saved = _backdate_store(50)
        client = FakeRootClient()

        async with live_system(settings, client=client, stream=FakeStream()):
            pass

        by_symbol: dict[str, list[tuple[datetime, datetime, int | None]]] = {}
        for symbol, start, end, limit in client.all_orders_calls:
            by_symbol.setdefault(symbol, []).append((start, end, limit))
        assert sorted(by_symbol) == sorted([SYMBOL, _OTHER])
        for windows in by_symbol.values():
            assert len(windows) == 3
            assert windows[0][0] == saved
            assert all(end - start <= timedelta(hours=24) for start, end, _limit in windows)
            assert all(a[1] == b[0] for a, b in itertools.pairwise(windows))
            assert all(limit == 1000 for _s, _e, limit in windows)
            assert windows[-1][1] - saved >= timedelta(hours=50)


class TestTwoRestartsBeforeABookingLands:
    """G5 and the M5o-097 condition: the restored-owed flag is re-derived at every boot."""

    async def test_g5_two_restarts_in_a_row_count_equity_and_the_credit_once(
        self, tmp_path: Path
    ) -> None:
        """After each restart the sale is restored untrusted and already in the balance; booking
        it after the SECOND accrues the ledger once and credits `free_quote` zero times.

        The flag is never persisted, so the second boot re-derives it from the first boot's
        file. MUTATION: persist the flag; leave it unset at the second boot (the booking then
        credits the proceeds a second time); carry the booking's attempts across.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_owed_record(),)))

        for boot in (1, 2):
            client = _ResolvingRootClient(legs=[], order_lists=[])
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                position = system.portfolio.positions[SYMBOL]
                assert position.pending_booking_in_balance is True, f"boot {boot}"
                assert position.protection is ProtectionState.UNKNOWN
                assert system.portfolio.free_quote == D("5000")
                assert system.portfolio.equity({SYMBOL: D("60000"), _OTHER: D("3000")}) == D("5000")
                if boot == 2:
                    position.entry_settlement = EntrySettlementState.SETTLED
                    position.entry_quote_total = D("1300.00000000")
                    position.entry_fill_price = D("56277.00000000")
                    before = system.portfolio.ledger
                    count = 0 if before is None else before.trades_count
                    system.portfolio.complete_pending_booking(
                        SYMBOL, now=datetime(2026, 8, 15, 12, 0, tzinfo=timezone.utc)
                    )
                    assert system.portfolio.free_quote == D("5000")
                    assert system.portfolio.ledger is not None
                    assert system.portfolio.ledger.trades_count == count + 1
                    assert system.portfolio.ledger.realised_pnl == D("37.61000000")


# --------------------------------------------------------------------------
# M5o H2c (R-OG-2 b): the scan watermark is written at least hourly
# --------------------------------------------------------------------------
_T0 = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)


class _FakeTime:
    """A clock and a sleep that moves it, so a loop that waits an hour runs in a moment."""

    def __init__(self, start: datetime, *, stop_at: datetime | None = None) -> None:
        self.now = start
        self.sleeps: list[float] = []
        self._stop_at = stop_at

    def clock(self) -> datetime:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)
        if self._stop_at is not None and self.now >= self._stop_at:
            raise asyncio.CancelledError


class TestTheScanWatermark:
    """F1: a quiet run writes the file hourly, so the next boot scans an hour and not the run."""

    async def test_f1_a_three_day_quiet_run_saves_every_hour(self) -> None:
        """72 simulated hours, no trade: a save per hour and no gap longer than an hour.

        MUTATION: sleep twice the interval; save only after a trade (no save at all here);
        let `last` move on a failure (see the retry test).
        """
        from trading_bot.engine.modes import _watermark_loop

        time = _FakeTime(_T0, stop_at=_T0 + timedelta(hours=72))
        saves: list[datetime] = []

        with pytest.raises(asyncio.CancelledError):
            await _watermark_loop(
                lambda: saves.append(time.now),
                clock=time.clock,
                sleep=time.sleep,
                interval_s=3600.0,
                last=_T0,
            )

        assert 71 <= len(saves) <= 73
        assert all(b - a <= timedelta(hours=1) for a, b in itertools.pairwise([_T0, *saves]))

    @pytest.mark.parametrize(
        "last_offset", [None, timedelta(hours=-5)], ids=["no_save_time", "old"]
    )
    async def test_a_file_already_an_interval_old_is_saved_before_any_wait(
        self, last_offset: timedelta | None
    ) -> None:
        """After a long gap (or with no `saved_at`) the FIRST turn saves at once.

        That is what advances the watermark after downtime. MUTATION: sleep an interval
        before the first save.
        """
        from trading_bot.engine.modes import _watermark_loop

        time = _FakeTime(_T0, stop_at=_T0 + timedelta(hours=2))
        order: list[str] = []

        async def sleep(seconds: float) -> None:
            order.append("sleep")
            await time.sleep(seconds)

        with pytest.raises(asyncio.CancelledError):
            await _watermark_loop(
                lambda: order.append("save"),
                clock=time.clock,
                sleep=sleep,
                interval_s=3600.0,
                last=None if last_offset is None else _T0 + last_offset,
            )

        assert order[:2] == ["save", "sleep"]

    async def test_a_failed_save_is_retried_after_a_minute_and_never_ends_the_loop(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A save that raises is a WARNING and a retry in 60 s; `last` does not move.

        Sleeps: the full interval, then the retry wait, then the full interval again (the
        successful save moved `last`). **THE SECOND ATTEMPT'S TIME IS ASSERTED, and it is the
        assertion that makes the next mutation visible** (`M5o-161`): a failure that moved
        `last` produces the SAME sleeps (3600, 60, 3600), because its retry is simply an
        interval late, so only WHEN each attempt ran tells it from the right loop. MUTATION:
        let the exception escape (the watermark task dies silently); move `last` on the failure
        (the retry slips from a minute to an hour and the file looks newer than it is).
        """
        from trading_bot.engine.modes import _watermark_loop

        time = _FakeTime(_T0, stop_at=_T0 + timedelta(hours=3))
        attempts: list[datetime] = []

        def save() -> None:
            attempts.append(time.now)
            if len(attempts) == 1:
                raise OSError("disk full")

        with (
            caplog.at_level(logging.WARNING, logger=_MODES_LOGGER),
            pytest.raises(asyncio.CancelledError),
        ):
            await _watermark_loop(
                save, clock=time.clock, sleep=time.sleep, interval_s=3600.0, last=_T0
            )

        assert time.sleeps[:3] == [3600.0, 60.0, 3600.0]
        assert len(attempts) >= 2
        assert attempts[0] == _T0 + timedelta(hours=1)  # the first, which fails
        assert attempts[1] == _T0 + timedelta(hours=1, minutes=1)  # the retry, a minute later
        failed = [
            r
            for r in caplog.records
            if r.name == _MODES_LOGGER and vars(r).get("event") == "watermark_save_failed"
        ]
        assert len(failed) == 1
        assert vars(failed[0]).get("error_type") == "OSError"

    async def test_f1_the_restart_after_a_quiet_run_scans_one_window_per_pair_and_without_the_writer_four(
        self, tmp_path: Path
    ) -> None:
        """The file as the writer leaves it, against the file as P164 left it, through the real store.

        Frozen time, the real `store.save` as the loop's save, two pairs. After 72 quiet
        hours the file is within an hour of the end and the scan is ONE window per pair (two
        calls, weight 40 DOCUMENTED); a file written once and left for 72 hours and five
        minutes is FOUR windows per pair (eight calls, weight 160). The watermark is what
        shortens it. MUTATION: write nothing in the loop (four windows both times).
        """
        from freezegun import freeze_time

        from trading_bot.engine.modes import _scan_orphan_sales, _watermark_loop

        pairs = (SYMBOL, _OTHER)
        with freeze_time(_T0, tick=False) as frozen:
            store.save(store.PersistedState())
            first = store.load()
            assert first is not None and first.saved_at is not None
            lazy = first  # the file as a run that never wrote again leaves it

            class _Sleeper:
                async def sleep(self, seconds: float) -> None:
                    frozen.tick(timedelta(seconds=seconds))
                    if utc_now() >= _T0 + timedelta(hours=72):
                        raise asyncio.CancelledError

            with pytest.raises(asyncio.CancelledError):
                await _watermark_loop(
                    lambda: store.save(store.PersistedState()),
                    clock=utc_now,
                    sleep=_Sleeper().sleep,
                    interval_s=3600.0,
                    last=first.saved_at,
                )
            written = store.load()
            assert written is not None and written.saved_at is not None
            assert utc_now() - written.saved_at <= timedelta(hours=1)

            frozen.tick(timedelta(minutes=5))
            now = utc_now()
            kept = FakeRootClient()
            await _scan_orphan_sales(kept, restored=written, symbols=pairs, now=now, deadline_s=3.0)
            lazy_client = FakeRootClient()
            await _scan_orphan_sales(
                lazy_client, restored=lazy, symbols=pairs, now=now, deadline_s=3.0
            )

        assert len(kept.all_orders_calls) == 2
        assert sorted({call[0] for call in kept.all_orders_calls}) == sorted(pairs)
        assert len(lazy_client.all_orders_calls) == 8
        for symbol in pairs:
            windows = [c for c in lazy_client.all_orders_calls if c[0] == symbol]
            assert len(windows) == 4
            assert all(end - start <= timedelta(hours=24) for _s, start, end, _l in windows)

    async def test_the_root_runs_the_writer_and_cancels_it_at_teardown(
        self, tmp_path: Path
    ) -> None:
        """`live_system` starts one watermark task and its saves keep what a trade would keep.

        A held orphan sale in the file survives `save_state`, `saved_at` moves, and the task is
        cancelled when the root exits. MUTATION: never create the task; never cancel it (a
        sleeping task outlives the root); `save_state` written from a thinner state than
        `_persist_pending`'s.
        """
        settings = write_settings(tmp_path)
        held = store.OrphanSaleRecord(
            symbol=SYMBOL,
            order_id="9100",
            client_order_id=_OUR_CLOSE,
            quantity=_QTY,
            quote_total=None,
            order_time=_LIST_BAR,
            recorded_at=_LIST_BAR,
        )
        store.save(store.PersistedState(orphan_sales=(held,)))
        stamped = store.load()
        assert stamped is not None and stamped.saved_at is not None

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            task = system.watermark
            assert task is not None and not task.done()
            assert task.get_name() == "scan-watermark"
            assert system.save_state is not None
            system.save_state()
            after = store.load()
            assert after is not None and after.saved_at is not None
            assert after.saved_at >= stamped.saved_at
            assert after.orphan_sales == (held,)

        assert task.cancelled()

    async def test_save_state_writes_the_executors_pending_set_and_does_not_thin_it(
        self, tmp_path: Path
    ) -> None:
        """`save_state` with a NON-EMPTY pending set keeps the record on disk (`M5o-156`, `M5o-160`).

        The root's other watermark test runs it with nothing pending, so a closure that wrote an
        empty set would pass it. Here the executor holds a restored close (Q13: no record
        beside it, so Site B resolves it on the first candle), `save_state` runs before any
        candle, and the file must still carry that close, while `saved_at` moves. MUTATION:
        write `()` for the pending set in `_save_state` (the close, the only handle on a sell
        that may have filled, is erased from disk by the hourly write).
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(pending=(_STORED_CLOSE,)))
        stamped = store.load()
        assert stamped is not None and stamped.saved_at is not None

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            assert [r.symbol for r in system.executor.pending_records()] == [SYMBOL]
            assert system.save_state is not None
            system.save_state()
            after = store.load()
            assert after is not None and after.saved_at is not None
            assert after.saved_at >= stamped.saved_at
            assert after.pending == (_STORED_CLOSE,)

    async def test_the_reconciler_is_wired_to_write_the_state_when_it_books_a_part(
        self, tmp_path: Path
    ) -> None:
        """M5o P166 (H5, C6): the driver's `persist_positions` reaches the real whole-state writer.

        A booked part books no realised figure, so it cannot go through `persist_ledger`; the
        root hands the driver a writer of the whole state. Calling it must write the store, with
        the executor's pending set carried. MUTATION: do not pass `persist_positions` (a part
        booked by the reconciler is lost to a restart).

        **ANNOTATED AT P167 (C9, R-OH-1 (1)): "A booked part books no realised figure, so it
        cannot go through `persist_ledger`" IS NO LONGER TRUE.** A part books its own realised
        figure now. The writer is still the whole-state writer, which reads the ledger live, and
        this test's subject is unchanged; `TestTheReconcilersPartReachesDisk` pins the same
        wiring end to end, and the survey's `m11` is killed by both.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(pending=(_STORED_CLOSE,)))
        stamped = store.load()
        assert stamped is not None and stamped.saved_at is not None

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            writer = system.reconciler._persist_positions
            assert writer is not None
            writer()
            after = store.load()
            assert after is not None and after.saved_at is not None
            assert after.saved_at >= stamped.saved_at
            assert after.pending == (_STORED_CLOSE,)

    async def test_a_sale_made_before_a_tools_save_is_still_found_by_the_next_boot(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R-OG-3 end to end: the bot dies after a sale, before persisting; the release tool saves.

        The file's watermark is two hours old; a filled SELL of ours was created thirty minutes
        after it and never reached the file; `release_position.py` removes another symbol's
        record and saves. On relaunch the sale is found as an orphan, because the tool carried
        the watermark through unchanged. MUTATION: the tool stamps `saved_at` (the window then
        starts after the sale and nobody ever finds it).
        """
        import sys
        from pathlib import Path as _Path

        sys.path.insert(0, str(_Path(__file__).resolve().parents[2] / "scripts"))
        import release_position

        settings = write_settings(tmp_path)
        store.save(store.PersistedState(positions=(_owed_record(_OTHER),)))
        watermark = _backdate_store(2)

        rc = release_position.main(
            ["--symbol", _OTHER], input_fn=lambda _prompt: _OTHER, clock=lambda: watermark
        )
        assert rc == 0
        carried = store.load()
        assert carried is not None
        assert carried.saved_at == watermark
        assert carried.positions == ()

        sale = _sale("5001", _OUR_CLOSE, created_at=watermark + timedelta(minutes=30))
        with caplog.at_level(logging.DEBUG, logger=_ORPHAN_LOGGER):
            client = FakeRootClient(all_orders={SYMBOL: [sale]})
            async with live_system(settings, client=client, stream=FakeStream()):
                pass

        found = _scan_lines(caplog, "boot_orphan_sale")
        assert len(found) == 1
        assert vars(found[0]).get("order_id") == "5001"
        after = store.load()
        assert after is not None
        assert [o.order_id for o in after.orphan_sales] == ["5001"]


class TestAPartExitedPositionCrossesTheRoot:
    """M5o P166 (H5, R-OH): the parts of a position survive the store, and the record stays the request."""

    @staticmethod
    def _sold_position() -> Position:
        position = Position(
            symbol=SYMBOL,
            side=PositionSide.LONG,
            quantity=D("0.01940000"),
            entry_price=D("60123.45"),
            entry_bar_time=_LIST_BAR,
            protection=ProtectionState.UNKNOWN,
            order_list_id=list_client_order_id(SYMBOL, _LIST_BAR, generation=0),
            stop_loss=D("58000"),
            take_profit=D("63000"),
            exited_quantity=D("0.00370000"),
            exited_net_quote=D("222.50000000"),
            booked_exit_order_ids=("7022204",),
            exited_cost=D("250.00000000"),
        )
        return position

    def test_the_record_keeps_the_whole_entry_as_its_quantity_and_the_parts_beside_it(self) -> None:
        """`quantity` is what was REQUESTED, so the classifier's comparisons are unchanged.

        MUTATION: write the position's current quantity (a restart then restores the remainder
        as the whole, and the parts are sold again); drop any one of the three fields.
        """
        from trading_bot.engine.modes import _to_position_record

        record = _to_position_record(self._sold_position())

        assert record.quantity == D("0.02310000")
        assert record.exited_quantity == D("0.00370000")
        assert record.exited_net_quote == D("222.50000000")
        assert record.booked_exit_order_ids == ("7022204",)
        # P167 (R-OH-1 (1)): the cost allocated to the parts crosses the root too, or a restart
        # would charge the remainder the whole entry cost. MUTATION: drop it from the mapping.
        assert record.exited_cost == D("250.00000000")

    def test_a_record_that_sold_a_part_restores_with_what_is_left_and_remembers_the_parts(
        self,
    ) -> None:
        """A `Restore` of a part-sold record: the current quantity is the record's less the parts.

        MUTATION: restore the record's quantity whole; forget the totals or the ids; restore
        the parts of a placement (which has sold nothing).
        """
        from trading_bot.engine.modes import _restored_position, _to_position_record
        from trading_bot.execution.restoration import Restore

        record = _to_position_record(self._sold_position())
        decision = Restore(
            record=record,
            order_list=_live_list_for(SYMBOL),
            entry_fill_price=None,
            entry_quote_total=None,
        )

        position = _restored_position(record, decision)

        assert position.quantity == D("0.01940000")
        assert position.exited_quantity == D("0.00370000")
        assert position.exited_net_quote == D("222.50000000")
        assert position.booked_exit_order_ids == ("7022204",)
        assert position.exited_cost == D("250.00000000")  # P167: the restore keeps it

    def test_an_owed_sale_beside_a_sold_part_restores_the_remainder_it_sold(self) -> None:
        """`_owed_position`: the booking's quantity is the remainder, so the position must be too.

        MUTATION: restore the record's whole quantity (the booking then refuses a sale of a
        different quantity than the position records).
        """
        from trading_bot.engine.modes import _owed_position, _to_position_record

        sold = self._sold_position()
        sold.pending_booking = PendingBooking(
            order_id="9100",
            quantity=D("0.01940000"),
            quote_total=D("1500.00000000"),
            total_source="venue",
        )
        record = _to_position_record(sold)

        position = _owed_position(record)

        assert position.quantity == D("0.01940000")
        assert position.pending_booking is not None
        assert position.pending_booking.quantity == position.quantity
        assert position.exited_net_quote == D("222.50000000")
        assert position.exited_cost == D("250.00000000")  # P167: an owed sale keeps it too


#: Chosen so what is LEFT of the record's `_QTY` (0.0231) is 0.0130, which sits on the fake's lot
#: step of 0.001: the end-to-end test then sells the remainder whole, with no tail to close as dust.
_PART = D("0.01010000")
_PART_QUOTE = D("580.25000000")
_PART_FEE = D("0.58025000")


def _partly_executed_legs(symbol: str = SYMBOL) -> list[Order]:
    """An ALL_DONE list whose stop leg EXPIRED having executed part of it, and whose target expired."""
    return [
        _leg(_W, OrderStatus.FILLED, _QTY, symbol=symbol),
        _leg(_SL, OrderStatus.EXPIRED, _PART, symbol=symbol, quote=_PART_QUOTE),
        _leg(_TP, OrderStatus.EXPIRED, symbol=symbol),
    ]


def _part_trade(symbol: str = SYMBOL, quantity: Decimal = _PART) -> Trade:
    return Trade(
        trade_id=f"{symbol}-p1",
        order_id=_leg_id(symbol, _SL),
        symbol=symbol,
        side=OrderSide.SELL,
        quantity=quantity,
        price=D("58025.00000000"),
        quote_quantity=_PART_QUOTE,
        fee=Fee(amount=_PART_FEE, asset="USDT"),
        filled_at=_EXIT_AT,
    )


def _balances_with_base(free: Decimal) -> list[Balance]:
    return [
        Balance(asset="USDT", free=D("5000"), locked=D("0")),
        Balance(asset="BTC", free=free, locked=D("0")),
    ]


class TestTheBootBooksAPartlyExecutedLeg:
    """M5o P166 (H5, R-OH, C7): U10's shape found by a boot. It refused the boot (Q11) until now."""

    async def test_the_executed_part_is_booked_ledger_only_and_the_rest_restored(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The balance was read after the fill, so the part credits nothing; the rest is held UNKNOWN.

        The position keeps `_QTY - _PART`, the parts beside it, and the persisted record keeps the
        whole entry as its quantity with the parts recorded. No realised figure is booked and no
        sale is sent at boot (the executor sells on the symbol's candles). MUTATION: credit
        `free_quote`; refuse the boot as before; restore the whole quantity; book a realised figure.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(
            legs=_partly_executed_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            balances=_balances_with_base(_QTY - _PART),
            my_trades=[_part_trade()],
        )

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                position = system.portfolio.positions[SYMBOL]
                assert position.quantity == _QTY - _PART
                assert position.exited_quantity == _PART
                assert position.exited_net_quote == _PART_QUOTE - _PART_FEE
                assert position.booked_exit_order_ids == (_leg_id(SYMBOL, _SL),)
                assert position.protection is ProtectionState.UNKNOWN
                assert system.portfolio.free_quote == D("5000")
                # **OVERTURNED BY R-OH-1 (1), quoted.** Old: `assert system.portfolio.ledger is
                # None`, because a part booked no realised figure. It books -27.341462 now,
                # on the fill's own UTC day (R4): 579.66975 net less 60100.12 x 0.0101 = 607.011212.
                ledger = system.portfolio.ledger
                assert ledger is not None
                assert ledger.realised_pnl == D("-27.34146200")
                assert ledger.pnl_date == date(2026, 9, 20)
                assert position.exited_cost == D("607.01121200")

        lines = [
            r
            for r in caplog.records
            if r.name == _MODES_LOGGER and vars(r).get("event") == "boot_part_booked"
        ]
        assert len(lines) == 1
        assert vars(lines[0]).get("quote_total_source") == "venue"
        assert vars(lines[0]).get("remaining_quantity") == _QTY - _PART
        after = store.load()
        assert after is not None
        assert after.positions[0].quantity == _QTY
        assert after.positions[0].exited_quantity == _PART
        assert after.positions[0].booked_exit_order_ids == (_leg_id(SYMBOL, _SL),)

    async def test_a_leg_whose_part_is_already_in_the_record_is_not_booked_twice(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A restart after the part was booked and persisted: `Restore`, no fetch, no second booking.

        MUTATION: book it again (the cash would be counted twice by a later credit, and
        `book_partial_exit` would refuse it as already booked and refuse the boot).
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        booked = _record().model_copy(
            update={
                "exited_quantity": _PART,
                "exited_net_quote": _PART_QUOTE - _PART_FEE,
                "booked_exit_order_ids": (_leg_id(SYMBOL, _SL),),
                "exited_cost": D("600.00000000"),
            }
        )
        store.save(store.PersistedState(positions=(booked,)))
        client = _ResolvingRootClient(
            legs=_partly_executed_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            balances=_balances_with_base(_QTY - _PART),
            my_trades=[_part_trade()],
        )

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                position = system.portfolio.positions[SYMBOL]
                assert position.quantity == _QTY - _PART
                assert position.exited_net_quote == _PART_QUOTE - _PART_FEE

        assert "get_my_trades" not in client._journal
        assert [r for r in caplog.records if vars(r).get("event") == "boot_part_booked"] == []

    async def test_fills_that_do_not_account_for_the_part_refuse_the_boot(
        self, tmp_path: Path
    ) -> None:
        """A part whose fills have not finished indexing is not booked on a guess.

        MUTATION: book the leg's executed quantity without checking the fills sum to it.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        before = store.DEFAULT_STORE_PATH.read_bytes()
        client = _ResolvingRootClient(
            legs=_partly_executed_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            balances=_balances_with_base(_QTY - _PART),
            my_trades=[_part_trade(quantity=D("0.00400000"))],
        )

        with pytest.raises(ConfigError, match="do not yet account"):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the boot refuses before the body runs

        assert store.DEFAULT_STORE_PATH.read_bytes() == before

    async def test_f6_the_restored_remainder_is_sold_on_the_symbols_first_candle_and_the_trade_books(
        self, tmp_path: Path
    ) -> None:
        """F6 end to end: boot books the part, the executor's first candle re-reads the legs and sells.

        The venue answers the boot's leg GETs by order id and the executor's by client id (both
        legs terminal, the stop having executed `_PART`), one MARKET sell fills the remainder, and
        the fills list carries both orders. The whole trade is booked once, by addition: the
        sale's net plus the part's net less the entry total the boot read. MUTATION: `_BootCloser`
        and the scan both sell (two sales); the scan never runs after a boot; the part is credited
        twice.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        remainder = _QTY - _PART
        sale_total = D("760.00000000")
        sale = Order(
            order_id="S1",
            symbol=SYMBOL,
            side=OrderSide.SELL,
            type=OrderType.MARKET,
            status=OrderStatus.FILLED,
            quantity=remainder,
            filled_quantity=remainder,
            filled_quote_quantity=sale_total,
        )
        sale_trade = Trade(
            trade_id="S1-t",
            order_id="S1",
            symbol=SYMBOL,
            side=OrderSide.SELL,
            quantity=remainder,
            price=D("58015.26717557"),
            quote_quantity=sale_total,
            fee=Fee(amount=D("0.76000000"), asset="USDT"),
            filled_at=_EXIT_AT,
        )

        class _PartClient(_ResolvingRootClient):
            def __init__(self, **kwargs: Any) -> None:
                super().__init__(**kwargs)
                self.sold: list[OrderRequest] = []

            async def get_order(  # type: ignore[override]
                self,
                symbol: str,
                *,
                order_id: str | None = None,
                client_order_id: str | None = None,
                timeout_s: float | None = None,
                attempts: int | None = None,
            ) -> Order:
                if order_id is not None:
                    return await super().get_order(
                        symbol, order_id=order_id, timeout_s=timeout_s, attempts=attempts
                    )
                for leg in (_SL, _TP):
                    if client_order_id == client_order_id_for(symbol, leg):
                        return next(
                            o for o in _partly_executed_legs() if o.order_id == _leg_id(symbol, leg)
                        )
                raise OrderNotFoundError("Order does not exist.")

            async def create_order(self, request: OrderRequest) -> Order:
                self._journal.append("create_order")
                self.sold.append(request)
                return sale

        client = _PartClient(
            legs=_partly_executed_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            balances=_balances_with_base(remainder),
            my_trades=[_part_trade(), sale_trade],
        )
        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert SYMBOL in system.portfolio.positions
            closers = [h for h in system.provider._handlers if isinstance(h, _BootCloser)]  # type: ignore[attr-defined]
            assert closers == []  # a part-exited restore is the scan's, not R3's synthetic CLOSE
            bar = candle().model_copy(update={"close": D("58000")})
            await system.executor(bar)

            assert len(client.sold) == 1
            assert client.sold[0].quantity == remainder
            assert SYMBOL not in system.portfolio.positions
            ledger = system.portfolio.ledger
            assert ledger is not None
            expected = (sale_total - D("0.76000000")) + (_PART_QUOTE - _PART_FEE) - _RESTORE_TOTAL
            # **OVERTURNED BY R-OH-1 (1), quoted.** Old: `assert ledger.realised_pnl == expected`,
            # the whole trade booked once at the sale. The part was booked AT BOOT on its fill's
            # own UTC day (R4, 2026-09-20), so that day rolled into the history when the sale
            # booked today: today's ledger holds the last exit's -22.06156, the part's -27.341462
            # sits in `daily_history`, and the two sum to the old whole-trade figure.
            part_realised = D("-27.34146200")
            assert ledger.realised_pnl == D("-22.06156000")
            assert system.portfolio.daily_history[date(2026, 9, 20)].realised == part_realised
            assert ledger.realised_pnl + part_realised == expected
            assert system.portfolio.free_quote == D("5000") + (sale_total - D("0.76000000"))

    async def test_a_base_short_of_the_remainder_refuses_the_boot(self, tmp_path: Path) -> None:
        """The operator sold the rest by hand while down: release the record, do not sell again.

        MUTATION: drop the base test (a sale of base the account no longer holds is attempted).
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(
            legs=_partly_executed_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            balances=_balances_with_base(D("0")),
            my_trades=[_part_trade()],
        )

        with pytest.raises(ConfigError, match="free"):
            async with live_system(settings, client=client, stream=FakeStream()):
                pass  # pragma: no cover - the boot refuses before the body runs


class TestADustCloseSurvivesARestart:
    """M5o P167 (R-OH-1 (5)): a remainder closed as dust is a quantity ON DISK, and reloads exact."""

    async def test_a_remainder_closed_as_dust_is_persisted_and_reloaded_with_its_quantity(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """FIXTURE D, end to end through the root, the store and the real executor.

        A record that sold 0.0221 of 0.0231 is restored (its legs cancelled, base 0.001 held); the
        executor's first candle at a price of 5000 finds the remainder worth 5 against a minimum
        notional of 10 and closes it as dust, sending nothing. The same save deletes the position
        and carries the dust, which `store.load` returns with its quantity as the exact string
        `0.00100000`. The realised figure is the exact remainder of the entry cost the part was
        not allocated, negated: -(1388.312772 - 1300) = -88.312772. MUTATION: do not wire
        `record_dust` in the root (the list stays empty and the position is simply gone); write the
        list before the position's deletion is persisted (a restart sees both); prune it.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        sold = _record().model_copy(
            update={
                "exited_quantity": D("0.02210000"),
                "exited_net_quote": D("1000.00000000"),
                "booked_exit_order_ids": ("S1",),
                "exited_cost": D("1300.00000000"),
            }
        )
        earlier = store.DustCloseRecord(
            symbol="ETHUSDT",
            entry_bar_time=_LIST_BAR,
            quantity=D("0.00000500"),
            reason="the remainder rounds to nothing on the lot step",
            realised=D("-0.40000000"),
            closed_at=_LIST_BAR,
        )
        store.save(store.PersistedState(positions=(sold,), dust_closes=(earlier,)))
        client = _ResolvingRootClient(
            legs=_cancelled_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            balances=_balances_with_base(D("0.00100000")),
        )

        with caplog.at_level(logging.DEBUG, logger="trading_bot.execution.executor"):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                assert system.portfolio.positions[SYMBOL].quantity == D("0.00100000")
                await system.executor(candle("5000"))
                assert SYMBOL not in system.portfolio.positions

        assert "create_order" not in client._journal  # no trade is invented
        after = store.load()
        assert after is not None
        assert after.positions == ()
        # The earlier close (another symbol, already on disk) rides the same save: the closure
        # seeds its list from the file and appends, never replaces.
        assert [d.symbol for d in after.dust_closes] == ["ETHUSDT", SYMBOL]
        assert after.dust_closes[0] == earlier
        dust = after.dust_closes[1]
        assert dust.symbol == SYMBOL
        assert dust.quantity == D("0.00100000")
        assert str(dust.quantity) == "0.00100000"
        assert "minimum notional" in dust.reason
        assert dust.realised == D("-88.3127720000")
        assert dust.closed_at.tzinfo is not None

    async def test_the_boots_own_save_carries_the_dust_closes_already_on_disk(
        self, tmp_path: Path
    ) -> None:
        """A boot that resolves a record saves once, and that save must not erase the dust list.

        The seed is a file with one dust close and one open position whose list still rests, so
        the boot restores it and writes the resolved state. MUTATION: drop `dust_closes` from the
        boot's `PersistedState(...)` (a restart erases the reconciliation record the owner ruled
        must be kept).
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        kept = store.DustCloseRecord(
            symbol="ETHUSDT",
            entry_bar_time=_LIST_BAR,
            quantity=D("0.00000500"),
            reason="the remainder rounds to nothing on the lot step",
            realised=D("-0.40000000"),
            closed_at=_LIST_BAR,
        )
        store.save(store.PersistedState(positions=(_record(),), dust_closes=(kept,)))
        client = _ResolvingRootClient(
            legs=[
                _leg(_W, OrderStatus.FILLED, _QTY),
                _leg(_SL, OrderStatus.NEW),
                _leg(_TP, OrderStatus.NEW),
            ],
            order_lists=[_our_list()],
            balances=_balances_with_base(_QTY),
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert SYMBOL in system.portfolio.positions
            boot_saved = store.load()

        assert boot_saved is not None
        assert boot_saved.dust_closes == (kept,)


def _held_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == _MODES_LOGGER and vars(r).get("event") == "boot_symbol_blocked"
    ]


class TestTheBootHoldsASymbolAndDoesNotRefuse:
    """M5o P167 (R-OH-1 (7)): two cases that REFUSED the boot at P166 now hold their symbol.

    The owner's ruling, verbatim: *"At boot, a part whose fee cannot be subtracted, or a
    part-sold record beside a pending close, holds that symbol (boot_symbol_blocked, CRITICAL) and
    does not refuse the boot."* In each case the symbol is blocked, the record is kept on disk
    UNCHANGED with no `Position`, one CRITICAL names it, the boot goes on, and the other enabled
    pair is not blocked.
    """

    async def test_a_part_whose_fee_is_in_another_asset_holds_the_symbol_and_books_nothing(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """FIXTURE E (a): the leg's fills carry a BNB commission, which this ledger cannot subtract.

        **OVERTURNED BY R-OH-1 (7), quoted.** `_settle_boot_part`'s docstring read *"EVERY
        FAILURE REFUSES THE BOOT, a fee the ledger cannot subtract included"*, and the boot raised
        `ConfigError`. Nothing is booked (the ledger and the balance are as seeded), nothing is
        restored, the record on disk is the one that was there, and the release tool's
        description of the record is untouched. MUTATION: refuse as before; book the part with the
        fee ignored; restore the position; drop the CRITICAL; block both pairs.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        original = _record()
        store.save(store.PersistedState(positions=(original,)))
        bnb = _part_trade().model_copy(update={"fee": Fee(amount=D("0.00050000"), asset="BNB")})
        client = _ResolvingRootClient(
            legs=_partly_executed_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            balances=_balances_with_base(_QTY - _PART),
            my_trades=[bnb],
        )

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                assert set(system.portfolio.blocked_symbols) == {SYMBOL}
                assert "fee" in system.portfolio.blocked_symbols[SYMBOL]
                assert "ETHUSDT" in system.pairs  # the other pair stays enabled and unblocked
                assert SYMBOL not in system.portfolio.positions
                assert system.portfolio.free_quote == D("5000")
                assert system.portfolio.ledger is None

        lines = _held_lines(caplog)
        assert len(lines) == 1
        assert lines[0].levelno == logging.CRITICAL
        assert vars(lines[0]).get("symbol") == SYMBOL
        assert vars(lines[0]).get("hold") == "part_fee_unsubtractable"
        assert vars(lines[0]).get("order_id") == _leg_id(SYMBOL, _SL)
        assert vars(lines[0]).get("executed_quantity") == _PART
        after = store.load()
        assert after is not None
        assert after.positions == (original,)

    async def test_a_part_sold_record_beside_a_pending_close_holds_the_symbol_without_reading(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """FIXTURE E (b): the record has sold a part and a close for the remainder sits beside it.

        **OVERTURNED BY R-OH-1 (7), quoted.** The classifier answered `RefuseBoot` ("does not
        match") and the boot raised. Now: held, the record AND the close kept on disk, and NOT ONE
        venue read spent on it (`leg_reads == []`: a held record is decided from the two records
        alone, so a failed read cannot refuse the boot). MUTATION: refuse as before; settle the
        close with the record (the close is dropped); read the venue first.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        sold = _record().model_copy(
            update={
                "exited_quantity": _PART,
                "exited_net_quote": _PART_QUOTE - _PART_FEE,
                "booked_exit_order_ids": (_leg_id(SYMBOL, _SL),),
                "exited_cost": D("600.00000000"),
            }
        )
        close = store.PendingCloseRecord(
            kind="close",
            symbol=SYMBOL,
            entry_bar_time=_LIST_BAR,
            generation=1,
            quantity=_QTY - _PART,
        )
        store.save(store.PersistedState(positions=(sold,), pending=(close,)))
        client = _ResolvingRootClient(
            legs=[],
            order_lists=[],
            balances=_balances_with_base(_QTY - _PART),
            order_lists_error=None,
        )

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                assert set(system.portfolio.blocked_symbols) == {SYMBOL}
                assert "pending close" in system.portfolio.blocked_symbols[SYMBOL]
                assert "ETHUSDT" in system.pairs
                assert SYMBOL not in system.portfolio.positions

        assert client.leg_reads == []
        assert not [entry for entry in client._journal if entry.startswith("get_order")]
        lines = _held_lines(caplog)
        assert len(lines) == 1
        assert lines[0].levelno == logging.CRITICAL
        assert vars(lines[0]).get("hold") == "part_sold_beside_pending_close"
        after = store.load()
        assert after is not None
        assert after.positions == (sold,)
        assert after.pending == (close,)

    async def test_a_held_record_rides_the_next_boot_and_is_still_held(
        self, tmp_path: Path
    ) -> None:
        """The hold is not forgotten by a restart: the record was kept, so the next boot meets it again.

        MUTATION: drop the held records from the boot's own save (the second boot finds nothing
        and the symbol is free to trade over an unresolved sale).
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        bnb = _part_trade().model_copy(update={"fee": Fee(amount=D("0.00050000"), asset="BNB")})
        store.save(store.PersistedState(positions=(_record(),)))

        for _ in range(2):
            client = _ResolvingRootClient(
                legs=_partly_executed_legs(),
                order_lists=[_our_list(status="ALL_DONE")],
                balances=_balances_with_base(_QTY - _PART),
                my_trades=[bnb],
            )
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                assert set(system.portfolio.blocked_symbols) == {SYMBOL}


_DUST_EXITED = D("0.02260000")
_DUST_LEFT = D("0.00050000")
_DUST_EXITED_COST = D("1358.26271200")


def _dust_record() -> store.PositionRecord:
    """FIXTURE H5c-5: sold `0.0226` of `0.0231` in parts, `0.0005` left, a hair under the step."""
    return _record().model_copy(
        update={
            "exited_quantity": _DUST_EXITED,
            "exited_net_quote": D("1360.00000000"),
            "booked_exit_order_ids": ("S1",),
            "exited_cost": _DUST_EXITED_COST,
        }
    )


class TestAPartSoldRemainderBelowTheLotStepClosesAsDustAtBoot:
    """M5o P168 (R-OH-2 (2)): *"books its executed parts, persists the remainder as dust and
    closes; it is never classified Gone (M5o-208)."*

    The legs are cancelled unexecuted and the account holds `0.0005` BTC against a step of
    `0.001`. The parts are already booked (the record carries their cost), so the close books the
    EXACT remainder of the entry cost: `-(1388.312772 - 1358.262712) = -30.05006`.
    """

    async def test_the_remainder_is_closed_booked_and_persisted_in_one_save(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """MUTATION: answer `Gone` (the position vanishes and nothing is booked); book no loss;
        persist no dust; leave the position open; write the dust in a second save."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_dust_record(),)))
        client = _ResolvingRootClient(
            legs=_cancelled_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            balances=_balances_with_base(_DUST_LEFT),
        )

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                assert SYMBOL not in system.portfolio.positions
                assert system.portfolio.blocked_symbols == {}
                ledger = system.portfolio.ledger
                assert ledger is not None
                assert ledger.realised_pnl == D("-30.05006000")
                assert ledger.trades_count == 1
                assert system.portfolio.free_quote == D("5000")
                assert system.executor.pending_records() == ()

        after = store.load()
        assert after is not None
        assert after.positions == ()
        assert len(after.dust_closes) == 1
        dust = after.dust_closes[0]
        assert dust.symbol == SYMBOL
        assert dust.quantity == _DUST_LEFT
        assert dust.realised == D("-30.05006000")
        assert dust.entry_bar_time == _LIST_BAR
        assert "0.001" in dust.reason
        assert after.ledger is not None
        assert after.ledger.realised_pnl == D("-30.05006000")
        lines = [
            r
            for r in caplog.records
            if r.name == _MODES_LOGGER and vars(r).get("event") == "boot_dust_closed"
        ]
        assert len(lines) == 1
        assert vars(lines[0]).get("dust_quantity") == _DUST_LEFT
        assert vars(lines[0]).get("realised") == D("-30.05006000")
        assert not [r for r in caplog.records if vars(r).get("event") == "boot_position_gone"]

    async def test_a_second_ledger_write_in_the_same_process_keeps_the_dust(
        self, tmp_path: Path
    ) -> None:
        """PIN H5c-7 (b): the boot's dust rides every later whole-state write.

        The root seeds its dust list from the boot's own save; a writer that carried the file as
        READ (before the boot's dust) would erase it. The ledger writer is driven directly, as the
        reconciler's booking would. MUTATION: seed the list from the file read before the boot.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_dust_record(),)))
        client = _ResolvingRootClient(
            legs=_cancelled_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            balances=_balances_with_base(_DUST_LEFT),
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.portfolio.ledger is not None
            writer = system.executor._persist_pending
            assert writer is not None
            writer(())
            mid = store.load()
            assert mid is not None
            assert len(mid.dust_closes) == 1

        final = store.load()
        assert final is not None
        assert len(final.dust_closes) == 1
        assert final.dust_closes[0].quantity == _DUST_LEFT

    async def test_a_cost_the_boot_cannot_read_holds_the_symbol_and_closes_nothing(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """No entry price on the working leg: held, record kept unchanged, no loss booked.

        MUTATION: close it anyway (a guess); refuse the boot; drop the record.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        original = _dust_record()
        store.save(store.PersistedState(positions=(original,)))
        unpriced = [
            leg.model_copy(update={"average_price": None, "filled_quote_quantity": None})
            if leg.order_id == _leg_id(SYMBOL, _W)
            else leg
            for leg in _cancelled_legs()
        ]
        client = _ResolvingRootClient(
            legs=unpriced,
            order_lists=[_our_list(status="ALL_DONE")],
            balances=_balances_with_base(_DUST_LEFT),
        )

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                assert set(system.portfolio.blocked_symbols) == {SYMBOL}
                assert SYMBOL not in system.portfolio.positions
                assert system.portfolio.ledger is None

        lines = _held_lines(caplog)
        assert len(lines) == 1
        assert lines[0].levelno == logging.CRITICAL
        assert vars(lines[0]).get("hold") == "dust_close_cost_unreadable"
        after = store.load()
        assert after is not None
        assert after.positions == (original,)
        assert after.dust_closes == ()


class TestAPartSoldRecordWhoseBaseIsWhollyGoneIsHeldAtBoot:
    """M5o P170 (R-OH-3): *"A part-sold record whose remainder base is zero at boot is held for
    the operator with one CRITICAL, not classified Gone."*

    The legs are cancelled unexecuted and the account holds NO BTC. The record has sold
    `0.0226` of `0.0231` in parts, so the remainder left by a route outside the bot (or a
    designed sale the record does not know of). FIXTURE H4-1.
    """

    async def test_the_symbol_is_held_the_record_kept_and_nothing_booked_or_dropped(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """MUTATION: answer `Gone` (the record is dropped and a loss is never mentioned); refuse
        the boot; apply the pending-close kind; drop the list id; do not keep the record."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        original = _dust_record()
        store.save(store.PersistedState(positions=(original,)))
        client = _ResolvingRootClient(
            legs=_cancelled_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            balances=_balances_with_base(D("0")),
        )

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                assert set(system.portfolio.blocked_symbols) == {SYMBOL}
                assert "ETHUSDT" in system.pairs
                assert SYMBOL not in system.portfolio.positions
                assert system.portfolio.ledger is None
                assert system.portfolio.free_quote == D("5000")

        lines = _held_lines(caplog)
        assert len(lines) == 1
        assert lines[0].levelno == logging.CRITICAL
        assert vars(lines[0]).get("symbol") == SYMBOL
        assert vars(lines[0]).get("hold") == "part_sold_base_gone"
        assert vars(lines[0]).get("list_client_order_id") == list_client_order_id(SYMBOL, _LIST_BAR)
        assert not [r for r in caplog.records if vars(r).get("event") == "boot_position_gone"]
        after = store.load()
        assert after is not None
        assert after.positions == (original,)
        assert after.dust_closes == ()


class TestTheBootReadsTheCommissionRates:
    """M5o P170 (H4, R-OI (1)): the EIGHTH boot refusal, and the read that precedes it.

    Fixtures F3 and F4 at the root. The read holds a rate and nothing multiplies by it yet.
    """

    async def test_every_enabled_symbol_is_read_once_under_the_settlement_bound(
        self, tmp_path: Path
    ) -> None:
        """MUTATION: build the book and never call `read_all`; do not start the refresh timer."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        client = FakeRootClient(commission_takers={SYMBOL: D("0.00090000")})
        deadline = settings.config.risk.reconcile_deadline_s

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            book = system.commission_rates
            assert book is not None
            assert book.rate_for(SYMBOL) == D("0.00090000")
            assert book.rate_for(_OTHER) == D("0")
            assert book.weight_spent == 40
            # **OVERTURNED BY R-OI-1 (2), quoted.** Old: `system.reconciler._commission_rates is
            # book` (the refresh hosted on the driver). New: the refresh is a TIMER TASK, running
            # while the system is up, and the driver holds no book.
            assert system.commission_refresh is not None
            assert not system.commission_refresh.done()
            assert system.commission_refresh.get_name() == "commission-refresh"
            assert not hasattr(system.reconciler, "_commission_rates")
            timer = system.commission_refresh

        assert timer.done()  # the root cancelled it at teardown
        assert client.commission_calls == [
            ("symbol", SYMBOL, deadline, 1),
            ("symbol", _OTHER, deadline, 1),
        ]

    async def test_the_risk_manager_reads_the_books_rate_for_its_affordability_allowance(
        self, tmp_path: Path
    ) -> None:
        """M5o P172 step 3(e), R-OI (7), at the root: the manager's rate source IS the commission
        book, so the allowance it holds back is the rate the executor sizes the legs with.

        MUTATION: build the manager with no rate source (survey `n6`)."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        client = FakeRootClient(commission_takers={SYMBOL: D("0.00090000")})

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            rate_source = system.risk._commission_rate  # type: ignore[attr-defined]
            assert rate_source is not None
            assert rate_source(SYMBOL) == D("0.00090000")
            assert system.commission_rates is not None
            assert rate_source == system.commission_rates.rate_for

    async def test_the_base_reconciliation_runs_on_a_timer_the_portfolio_can_wake(
        self, tmp_path: Path
    ) -> None:
        """M5o P172 step 3(e), R-OI (5), at the root: a read-only comparison of every enabled
        pair's BASE asset, on its own timer task, woken by the portfolio's exit listener.

        MUTATION: build it and never start the task (survey `k15`); never register the listener
        (`k16`); check the quote asset's balance too (`k17`); leave the task running at teardown
        (`k18`)."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        client = FakeRootClient(commission_takers={SYMBOL: D("0.00090000")})

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            reconciler = system.base_reconciler
            assert reconciler is not None
            assert reconciler._assets == ("BTC", "ETH")  # type: ignore[attr-defined]
            assert reconciler.request in system.portfolio.exit_listeners
            task = system.base_reconcile
            assert task is not None
            assert not task.done()
            assert task.get_name() == "base-reconcile"

        assert task.done()  # the root cancelled it at teardown

    async def test_the_refresh_loop_calls_the_book_once_per_interval_and_never_on_a_dispatch(
        self,
    ) -> None:
        """R-OI-1 (2): a timer, off every dispatch path. `sleep` is injected, so a day runs at once.

        MUTATION: refresh before the first sleep; never sleep (a hot loop); refresh on every
        candle instead.
        """
        slept: list[float] = []
        refreshed: list[int] = []

        class _Book:
            async def refresh_if_due(self) -> None:
                refreshed.append(len(slept))

        async def _sleep(seconds: float) -> None:
            slept.append(seconds)
            if len(slept) == 3:
                raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await _commission_refresh_loop(_Book(), sleep=_sleep, interval_s=3600.0)  # type: ignore[arg-type]

        assert slept == [3600.0, 3600.0, 3600.0]
        assert refreshed == [1, 2]  # one refresh after each sleep, none before the first

    async def test_the_refresh_loop_outlives_a_failing_book(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The book never raises; the loop's own `try` is the second line, and it is a loop that
        survives. MUTATION: drop the `try` (the loop, and the alarm with it, dies silently)."""
        slept: list[float] = []

        class _Boom:
            async def refresh_if_due(self) -> None:
                raise RuntimeError("the book exploded")

        async def _sleep(seconds: float) -> None:
            slept.append(seconds)
            if len(slept) == 3:
                raise asyncio.CancelledError

        with (
            caplog.at_level(logging.ERROR, logger=_MODES_LOGGER),
            pytest.raises(asyncio.CancelledError),
        ):
            await _commission_refresh_loop(_Boom(), sleep=_sleep, interval_s=60.0)  # type: ignore[arg-type]

        failed = [
            r
            for r in caplog.records
            if r.name == _MODES_LOGGER and vars(r).get("event") == "commission_refresh_loop_failed"
        ]
        assert len(failed) == 2
        assert vars(failed[0]).get("error_type") == "RuntimeError"

    async def test_a_failing_symbol_endpoint_boots_on_the_account_rate(
        self, tmp_path: Path
    ) -> None:
        """F3: the boot refuses only when NO source exists, and here the account's answers."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        client = FakeRootClient(
            commission_symbol_errors={SYMBOL: ExchangeConnectionError("down")},
            commission_account_taker=D("0.00100000"),
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            book = system.commission_rates
            assert book is not None
            assert book.rate_for(SYMBOL) == D("0.00100000")
            assert book.source_for(SYMBOL) is CommissionSource.ACCOUNT_ENDPOINT
            assert book.source_for(_OTHER) is CommissionSource.SYMBOL_ENDPOINT

    async def test_no_source_for_a_symbol_refuses_before_any_socket_and_changes_nothing(
        self, tmp_path: Path
    ) -> None:
        """F4: the eighth refusal. The client is closed, the stream never started, the file as it was.

        MUTATION: return from `read_all` instead of raising; read the rates after the restored
        state is written.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        original = _record()
        store.save(store.PersistedState(positions=(original,)))
        saved_before = store.load()
        client = FakeRootClient(
            commission_symbol_errors={_OTHER: ExchangeConnectionError("down")},
            commission_account_error=ExchangeConnectionError("account down"),
        )
        stream = FakeStream()

        with pytest.raises(CommissionRateUnavailableError, match=_OTHER):
            async with live_system(settings, client=client, stream=stream):
                pass

        assert stream.start_calls == 0
        assert client.close_calls == 1
        assert store.load() == saved_before


class TestTheTestnetCommissionOverride:
    """M5o P171 (the second prompt of that number; H7 preparation): fixtures O4 and O5, section 136.

    The key replaces the venue's commission read on Testnet so the netting paths of H4 run on a
    venue that charges nothing, and is refused under any other mode before anything is touched.
    """

    async def test_o4_testnet_boots_on_the_override_and_asks_the_venue_for_no_rate(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """O4: the book answers the configured rate for both pairs from `CONFIG_OVERRIDE`, the
        fake that would have answered ZERO is never asked, the manager's rate source is the book's
        and one WARNING carries the value.

        MUTATIONS: the book reads the venue (survey `a1`); no line (`a3`); the root builds the
        book with no override (`a8`).
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS, commission_override="0.001")
        client = FakeRootClient()

        with caplog.at_level(logging.INFO, logger="trading_bot.execution.commission"):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                book = system.commission_rates
                assert book is not None
                assert book.rate_for(SYMBOL) == D("0.001")
                assert book.rate_for(_OTHER) == D("0.001")
                assert book.source_for(SYMBOL) is CommissionSource.CONFIG_OVERRIDE
                assert system.risk._commission_rate(SYMBOL) == D("0.001")  # type: ignore[attr-defined]

        assert client.commission_calls == []
        lines = [
            r
            for r in caplog.records
            if r.name == "trading_bot.execution.commission"
            and vars(r).get("event") == "commission_rate_override"
        ]
        assert len(lines) == 1
        assert vars(lines[0]).get("rate") == D("0.001")

    async def test_o5_the_override_under_a_live_mode_is_refused_before_any_venue_call(
        self, tmp_path: Path
    ) -> None:
        """O5: `ConfigError` naming the key and the mode; nothing was built, read or closed.

        MUTATIONS: the refusal returns (survey `a4`); it runs after the venue's first reads
        (`a5`).
        """
        settings = write_settings(
            tmp_path, pairs=_TWO_PAIRS, mode="live", commission_override="0.001"
        )
        journal: list[str] = []
        client = FakeRootClient(journal=journal)
        stream = FakeStream()

        with pytest.raises(ConfigError, match=r"testnet_commission_rate_override.*'live'"):
            async with live_system(settings, client=client, stream=stream):
                pass  # pragma: no cover - the refusal precedes the body

        assert journal == []
        assert client.commission_calls == []
        assert client.close_calls == 0
        assert stream.start_calls == 0

    async def test_no_override_under_a_live_mode_is_not_this_refusals_business(
        self, tmp_path: Path
    ) -> None:
        """The refusal is the KEY's: a live mode with no override fails (or not) on its own terms,
        and this check must not be the reason. Testnet with no override boots as it always did."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        client = FakeRootClient()

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.commission_rates is not None
            assert system.commission_rates.override is None

        assert [call[0] for call in client.commission_calls] == ["symbol", "symbol"]


class TestACloseRecordBesideAHeldSymbolIsKept:
    """M5o P168 (R-OH-2 (3)): *"A close record beside a held symbol is kept while the symbol is
    held (M5o-211)."* FIXTURE H5c-6 is P167's fixture E (b)."""

    async def test_the_close_survives_the_symbols_first_candle_in_memory_and_on_disk(
        self, tmp_path: Path
    ) -> None:
        """Before: Site B found no position and RELEASED the close on the first candle.

        MUTATION: drop the skip (the record is released and the file loses it); skip every close
        (a close beside a symbol that is NOT held is never resolved); spend a venue read on it.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        sold = _record().model_copy(
            update={
                "exited_quantity": _PART,
                "exited_net_quote": _PART_QUOTE - _PART_FEE,
                "booked_exit_order_ids": (_leg_id(SYMBOL, _SL),),
                "exited_cost": D("600.00000000"),
            }
        )
        close = store.PendingCloseRecord(
            kind="close",
            symbol=SYMBOL,
            entry_bar_time=_LIST_BAR,
            generation=1,
            quantity=_QTY - _PART,
        )
        store.save(store.PersistedState(positions=(sold,), pending=(close,)))
        client = _ResolvingRootClient(
            legs=[],
            order_lists=[],
            balances=_balances_with_base(_QTY - _PART),
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert set(system.portfolio.blocked_symbols) == {SYMBOL}
            assert [r.symbol for r in system.executor.pending_records()] == [SYMBOL]
            reads_before = list(client._journal)
            await system.executor(candle())
            assert [r.symbol for r in system.executor.pending_records()] == [SYMBOL]
            assert list(client._journal) == reads_before  # not one venue call was spent on it

        after = store.load()
        assert after is not None
        assert after.pending == (close,)
        assert after.positions == (sold,)


class TestTheReconcilersPartReachesDisk:
    """M5o P167 (step 3 pin): the root's `persist_positions` wiring, the only carrier of a booked part.

    A part the reconciliation driver books reaches disk through ONE path: the `persist_positions`
    callable the root hands the driver. Drop that argument and the part is in memory only, and the
    file is stale until something else writes. So the test drives a real driver pass through the
    real root and reads the FILE.

    **ANNOTATED AT P167 (C9, `M5o-216`): THIS DOCSTRING SAID A RESTART THEN "books it a SECOND
    time", AND THAT IS WRONG.** The first pass's booking lived in memory and is lost with the
    process, so the second boot books the part ONCE, ledger-only, from the venue's own fills
    (`BookPart`): the restart is consistent, which is the second test below, and it holds only while
    the venue can still be read. The loss the wiring prevents is a stale file during the run and a
    dependence on that recovery, not a double booking. MEASURED by the survey's `m11`.
    """

    class _ReadsByClientIdToo(_ResolvingRootClient):
        """The driver's leg resolver asks by OUR client id; the boot asks by the venue's order id."""

        async def get_order(  # type: ignore[override]
            self,
            symbol: str,
            *,
            order_id: str | None = None,
            client_order_id: str | None = None,
            timeout_s: float | None = None,
            attempts: int | None = None,
        ) -> Order:
            if order_id is not None:
                return await super().get_order(
                    symbol, order_id=order_id, timeout_s=timeout_s, attempts=attempts
                )
            for leg in (_W, _SL, _TP):
                if client_order_id == client_order_id_for(symbol, leg):
                    return self._legs[_leg_id(symbol, leg)]
            raise OrderNotFoundError("Order does not exist.")

    @classmethod
    def _client(cls) -> _ResolvingRootClient:
        return cls._ReadsByClientIdToo(
            legs=[
                _leg(_W, OrderStatus.FILLED, _QTY),
                _leg(_SL, OrderStatus.NEW),
                _leg(_TP, OrderStatus.NEW),
            ],
            order_lists=[_our_list()],
            balances=_balances_with_base(_QTY),
            own_open_orders=[],
            my_trades=[_part_trade()],
        )

    async def test_a_part_the_reconciler_books_is_on_disk_when_the_pass_ends(
        self, tmp_path: Path
    ) -> None:
        """FIXTURE F (1). The stop leg expired having executed `_PART`; the driver books it.

        Read from the FILE, never from memory: `exited_quantity`, the allocated cost, the order id
        and the day's realised figure (-27.341462 = 579.66975 net less 60100.12 x 0.0101). The
        record keeps the whole entry as its quantity. MUTATION: build the `ReconciliationDriver`
        in `live_system` without `persist_positions=...` (the file still shows no part, and a
        restart would book it again); wire it to a no-op.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = self._client()

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.portfolio.positions[SYMBOL].exited_quantity == D("0")
            # The venue moves on while the bot runs: the stop leg expired, partly executed.
            client._legs = {order.order_id: order for order in _partly_executed_legs()}
            await system.reconciler(candle())
            assert system.portfolio.positions[SYMBOL].exited_quantity == _PART  # in memory

        on_disk = store.load()
        assert on_disk is not None
        record = on_disk.positions[0]
        assert record.quantity == _QTY
        assert record.exited_quantity == _PART
        assert record.exited_net_quote == _PART_QUOTE - _PART_FEE
        assert record.exited_cost == D("607.01121200")
        assert record.booked_exit_order_ids == (_leg_id(SYMBOL, _SL),)
        assert on_disk.ledger is not None
        assert on_disk.ledger.realised_pnl == D("-27.34146200")

    async def test_a_restart_after_the_pass_does_not_book_the_part_a_second_time(
        self, tmp_path: Path
    ) -> None:
        """The consequence of the pin holding: the second boot restores the booked part and books nothing.

        The record on disk names the leg's order among its booked ids, so the classifier answers
        `Restore` and not `BookPart`; the ledger holds the one figure.

        **ANNOTATED AT P167 (C9, `M5o-216`, MEASURED by the survey's `m11`): THIS TEST DOES NOT
        BITE ON THE WIRING, and its docstring said it did.** It read *"MUTATION: as above (the
        record is stale, the second boot books the part again, and the ledger doubles)"*. With the
        wiring dropped the file is stale, the second boot answers `BookPart` and books the part
        ONCE from the venue's fills, ledger-only, so the figure is the same and this test still
        passes (the survey's declared abstention held). It pins the RECOVERY and the consistency
        of a restart, not the wiring; the test above reads the file and is the pin.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = self._client()
        async with live_system(settings, client=client, stream=FakeStream()) as system:
            client._legs = {order.order_id: order for order in _partly_executed_legs()}
            await system.reconciler(candle())

        second = _ResolvingRootClient(
            legs=_partly_executed_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            balances=_balances_with_base(_QTY - _PART),
            my_trades=[_part_trade()],
        )
        async with live_system(settings, client=second, stream=FakeStream()) as again:
            position = again.portfolio.positions[SYMBOL]
            assert position.quantity == _QTY - _PART
            assert position.exited_quantity == _PART
            assert again.portfolio.ledger is not None
            assert again.portfolio.ledger.realised_pnl == D("-27.34146200")

    async def test_a_whole_exit_the_reconciler_books_keeps_the_dust_closes_already_on_disk(
        self, tmp_path: Path
    ) -> None:
        """The driver's EXIT booking writes through `_persist_ledger`, which must carry the dust list too.

        Added at P167 (C9) for the survey's `m19`, which found that closure's carry unpinned
        (section 113). A restored position with a dust close already on disk; the venue then
        reports the stop leg FILLED in full; one reconciler pass books the exit; the FILE is read:
        the dust close is still there, the position is gone and the ledger holds the exit's
        -49.253172. MUTATION: drop `dust_closes=tuple(dust_records)` from `_persist_ledger` (the
        list is erased by the first booked exit, and H4's reconciliation loses a record the owner
        ruled must be kept).
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        kept = store.DustCloseRecord(
            symbol="ETHUSDT",
            entry_bar_time=_LIST_BAR,
            quantity=D("0.00000500"),
            reason="the remainder rounds to nothing on the lot step",
            realised=D("-0.40000000"),
            closed_at=_LIST_BAR,
        )
        store.save(store.PersistedState(positions=(_record(),), dust_closes=(kept,)))
        client = TestTheReconcilersPartReachesDisk._ReadsByClientIdToo(
            legs=_LIVE_LEGS,
            order_lists=[_our_list()],
            balances=_balances_with_base(_QTY),
            own_open_orders=[],
            my_trades=[_exit_trade()],
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            client._legs = {order.order_id: order for order in _stopped_legs()}
            await system.reconciler(candle())
            assert SYMBOL not in system.portfolio.positions

        on_disk = store.load()
        assert on_disk is not None
        assert on_disk.dust_closes == (kept,)
        assert on_disk.positions == ()
        assert on_disk.ledger is not None
        assert on_disk.ledger.realised_pnl == _EXIT_REALISED


class TestAPartAndAnExitBookInFillTimeOrder:
    """M5o P167 (R-OH-1 (1), R4): the boot's one ascending pass merges parts WITH exits."""

    async def test_a_part_and_an_exit_are_booked_in_fill_time_order_across_days(
        self, tmp_path: Path
    ) -> None:
        """A part filled on 2026-09-20 and an exit filled on 2026-09-21, the part's symbol first in the store.

        Booked in fill order, the exit's later day rolls the part's figure into the history; booked
        with the exits first, the part would land in the 21st's ledger. `test_bookings_are_applied_in_
        ascending_fill_time` books two exits and cannot tell: the survey's `m20` found the sort
        pinned for exits and the MERGE with parts not (section 113). MUTATION: sort bookings before
        parts, each by time (`key=(isinstance(item[1], tuple), item[0])`); drop the parts from the
        pass.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(), _record(_OTHER))))
        part_at = datetime(2026, 9, 20, 10, 0, tzinfo=timezone.utc)
        exit_at = datetime(2026, 9, 21, 10, 0, tzinfo=timezone.utc)
        client = _ResolvingRootClient(
            legs=[*_partly_executed_legs(), *_stopped_legs(_OTHER)],
            order_lists=[_our_list(status="ALL_DONE"), _our_list(_OTHER, status="ALL_DONE")],
            balances=_balances_with_base(_QTY - _PART),
            my_trades=[
                _part_trade().model_copy(update={"filled_at": part_at}),
                _exit_trade(_OTHER, at=exit_at),
            ],
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            ledger = system.portfolio.ledger
            assert ledger is not None
            assert ledger.pnl_date == date(2026, 9, 21)
            assert ledger.realised_pnl == _EXIT_REALISED
            assert system.portfolio.daily_history == {
                date(2026, 9, 20): DaySummary(realised=D("-27.34146200"), trades_count=1)
            }


class TestARestartWithAPersistedEntryFee:
    """M5o P168 FIXTURE H3-7: the entry fee on the record reaches the booking the boot makes.

    The boot restores a position from the venue's order GET, which carries no fills, so the fee
    can come from the RECORD alone. A stop leg filled while the bot was down (`_stopped_legs`),
    and the boot books the exit ledger-only: with the record's `1.50000000` USDT entry fee the
    realised figure is `_EXIT_REALISED - 1.5`; with no recorded fee (a schema-8 record) it is
    `_EXIT_REALISED` and the line says the fee was unrecorded.
    """

    @staticmethod
    def _booked_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
        return [
            r
            for r in caplog.records
            if r.name == _MODES_LOGGER and vars(r).get("event") == "boot_exit_booked"
        ]

    async def test_a_quote_fee_on_the_record_is_netted_in_the_boot_booking(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """MUTATION: drop `entry_fees` from `_restored_position` (books gross); from
        `_to_position_record` (a position's fee is lost at its next save); net it twice."""
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        fee = store.FeeRecord(amount=D("1.50000000"), asset="USDT")
        store.save(
            store.PersistedState(positions=(_record().model_copy(update={"entry_fees": (fee,)}),))
        )
        client = _ResolvingRootClient(
            legs=_stopped_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            my_trades=[_exit_trade()],
        )

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                ledger = system.portfolio.ledger
                assert ledger is not None
                assert ledger.realised_pnl == _EXIT_REALISED - D("1.50000000")

        lines = self._booked_lines(caplog)
        assert len(lines) == 1
        assert vars(lines[0]).get("entry_fees") == "USDT=1.50000000"
        assert vars(lines[0]).get("entry_fee_quote") == D("1.50000000")
        assert "entry_fee_unrecorded" not in vars(lines[0])
        assert "net_pnl_unmeasured" not in vars(lines[0])

    async def test_a_record_with_no_fee_books_gross_and_the_line_says_so(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A schema-8 record has no `entry_fees`: gross, `_EXIT_REALISED`, and the line says so.

        MUTATION: read `None` as an empty tuple (the line would claim a recorded absence).
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(),)))
        client = _ResolvingRootClient(
            legs=_stopped_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            my_trades=[_exit_trade()],
        )

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                ledger = system.portfolio.ledger
                assert ledger is not None
                assert ledger.realised_pnl == _EXIT_REALISED

        lines = self._booked_lines(caplog)
        assert len(lines) == 1
        assert vars(lines[0]).get("entry_fee_unrecorded") is True
        assert "entry_fees" not in vars(lines[0])

    async def test_a_third_asset_fee_marks_the_boot_booking_unmeasured(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """BNB on the record: nothing is subtracted (R-OC) and the line marks the trade.

        MUTATION: subtract the BNB amount; omit the mark.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        bnb = store.FeeRecord(amount=D("0.00150000"), asset="BNB")
        store.save(
            store.PersistedState(positions=(_record().model_copy(update={"entry_fees": (bnb,)}),))
        )
        client = _ResolvingRootClient(
            legs=_stopped_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            my_trades=[_exit_trade()],
        )

        with caplog.at_level(logging.DEBUG, logger=_MODES_LOGGER):
            async with live_system(settings, client=client, stream=FakeStream()) as system:
                ledger = system.portfolio.ledger
                assert ledger is not None
                assert ledger.realised_pnl == _EXIT_REALISED

        lines = self._booked_lines(caplog)
        assert len(lines) == 1
        line = lines[0]
        assert vars(line).get("net_pnl_unmeasured") is True
        assert vars(line).get("unmeasured_fee_assets") == "BNB"
        assert vars(line).get("entry_fee_quote") == D("0")

    async def test_a_restored_position_that_stays_open_keeps_its_fee_through_the_next_save(
        self, tmp_path: Path
    ) -> None:
        """The fee must survive a second whole-state write, or a restart forgets it.

        A live list restores the position; the executor's pending writer then rewrites the file.
        MUTATION: drop `entry_fees` from `_to_position_record`.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        fee = store.FeeRecord(amount=D("1.50000000"), asset="USDT")
        store.save(
            store.PersistedState(positions=(_record().model_copy(update={"entry_fees": (fee,)}),))
        )
        client = _ResolvingRootClient(legs=_LIVE_LEGS, order_lists=[_our_list()])

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            assert system.portfolio.positions[SYMBOL].entry_fees == (
                Fee(amount=D("1.50000000"), asset="USDT"),
            )
            writer = system.executor._persist_pending
            assert writer is not None
            writer(())

        after = store.load()
        assert after is not None
        assert after.positions[0].entry_fees == (fee,)


class TestTwoPartsOnDifferentDaysBookInFillTimeOrder:
    """M5o P168 PIN H5c-7 (a): two PARTS, no exit, found at one boot, the later day's symbol FIRST.

    `TestAPartAndAnExitBookInFillTimeOrder` pins a part merged with an exit; the survey (section
    113, `m20`) named the part-with-part case unpinned. BTCUSDT's part filled `2026-09-20T10:00Z`,
    ETHUSDT's `2026-09-21T10:00Z`, each `-27.34146200` (579.66975 net less 60100.12 x 0.0101).
    """

    async def test_the_later_days_part_is_the_ledger_and_the_earlier_days_is_history(
        self, tmp_path: Path
    ) -> None:
        """Booked in fill order the 21st's part rolls the 20th's into history; booked in STORE order
        (ETHUSDT first) the ledger would hold `-54.68292400` and the history nothing.

        MUTATION: book the parts in store order (drop the sort); sort descending.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        store.save(store.PersistedState(positions=(_record(_OTHER), _record())))
        btc_at = datetime(2026, 9, 20, 10, 0, tzinfo=timezone.utc)
        eth_at = datetime(2026, 9, 21, 10, 0, tzinfo=timezone.utc)
        client = _ResolvingRootClient(
            legs=[*_partly_executed_legs(), *_partly_executed_legs(_OTHER)],
            order_lists=[_our_list(status="ALL_DONE"), _our_list(_OTHER, status="ALL_DONE")],
            balances=[
                *_balances_with_base(_QTY - _PART),
                Balance(asset="ETH", free=_QTY - _PART, locked=D("0")),
            ],
            my_trades=[
                _part_trade().model_copy(update={"filled_at": btc_at}),
                _part_trade(_OTHER).model_copy(update={"filled_at": eth_at}),
            ],
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            ledger = system.portfolio.ledger
            assert ledger is not None
            assert ledger.pnl_date == date(2026, 9, 21)
            assert ledger.realised_pnl == D("-27.34146200")
            assert ledger.trades_count == 1
            assert system.portfolio.daily_history == {
                date(2026, 9, 20): DaySummary(realised=D("-27.34146200"), trades_count=1)
            }


class TestADustCloseSurvivesALaterLedgerWriteInTheSameProcess:
    """M5o P168 PIN H5c-7 (b): the dust the EXECUTOR records, then the reconciler's ledger write."""

    async def test_the_ledger_closure_carries_the_dust_the_executor_recorded(
        self, tmp_path: Path
    ) -> None:
        """Both whole-state writers read the one dust list live, so neither erases the other's slice.

        The executor hands a dust close to the root (`record_dust`) and persists; the reconciler
        then books an exit on the OTHER symbol and writes through the ledger closure. The file
        must hold the dust close. MUTATION: `dust_closes=()` or the file-as-read in
        `_persist_ledger`; copy the list instead of reading it live.
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        closed_at = datetime(2026, 9, 22, 9, 0, tzinfo=timezone.utc)

        async with live_system(settings, client=FakeRootClient(), stream=FakeStream()) as system:
            record_dust = system.executor._record_dust
            assert record_dust is not None
            record_dust(
                DustClose(
                    symbol=SYMBOL,
                    entry_bar_time=_LIST_BAR,
                    quantity=D("0.00050000"),
                    reason="below the lot step",
                    realised=D("-30.05006000"),
                    closed_at=closed_at,
                )
            )
            pending_writer = system.executor._persist_pending
            assert pending_writer is not None
            pending_writer(())
            ledger_writer = system.reconciler._persist_ledger
            assert ledger_writer is not None
            ledger_writer(
                Ledger(realised_pnl=D("12.50000000"), pnl_date=date(2026, 9, 22), trades_count=1)
            )

        after = store.load()
        assert after is not None
        assert [d.symbol for d in after.dust_closes] == [SYMBOL]
        assert after.dust_closes[0].quantity == D("0.00050000")
        assert after.dust_closes[0].realised == D("-30.05006000")
        assert after.ledger == store.LedgerRecord(
            realised_pnl=D("12.50000000"), pnl_date=date(2026, 9, 22), trades_count=1
        )


class TestARestartCompletesAPendingPart:
    """M5o P168 (R-OH-2 (1)): FIXTURE H5c-4. A part sold while the cost was unknown survives a restart."""

    async def test_a_pending_part_in_the_record_completes_at_boot_when_the_cost_is_readable(
        self, tmp_path: Path
    ) -> None:
        """The record carries one pending part; the boot reads the entry's total and books it.

        The share is 1388.312772 x 0.0101 / 0.0231 = 607.011212, the net 579.66975, so the figure
        is -27.34146200, booked on the boot's own day; the file afterwards holds `exited_cost`
        607.011212 and nothing pending. MUTATION: do not complete at boot (the part stays pending
        for ever once the entry is no longer pending at the venue); complete BEFORE the
        ascending pass (the boot's day, the latest, rolls the ledger ahead of an earlier fill).
        """
        settings = write_settings(tmp_path, pairs=_TWO_PAIRS)
        pending = _record().model_copy(
            update={
                "exited_quantity": _PART,
                "exited_net_quote": _PART_QUOTE - _PART_FEE,
                "booked_exit_order_ids": (_leg_id(SYMBOL, _SL),),
                "pending_parts": (
                    store.PendingPartRecord(
                        order_id=_leg_id(SYMBOL, _SL),
                        quantity=_PART,
                        net_quote=_PART_QUOTE - _PART_FEE,
                    ),
                ),
            }
        )
        store.save(store.PersistedState(positions=(pending,)))
        client = _ResolvingRootClient(
            legs=_cancelled_legs(),
            order_lists=[_our_list(status="ALL_DONE")],
            balances=_balances_with_base(_QTY - _PART),
        )

        async with live_system(settings, client=client, stream=FakeStream()) as system:
            position = system.portfolio.positions[SYMBOL]
            assert position.pending_parts == ()
            assert position.exited_cost == D("607.01121200")
            assert system.portfolio.ledger is not None
            assert system.portfolio.ledger.realised_pnl == D("-27.34146200")

        on_disk = store.load()
        assert on_disk is not None
        assert on_disk.positions[0].pending_parts == ()
        assert on_disk.positions[0].exited_cost == D("607.01121200")

    async def test_a_pending_part_survives_a_restart_while_the_cost_is_unknown(
        self, tmp_path: Path
    ) -> None:
        """A save of a position holding a pending part carries it, and a boot restores it.

        The part is written by the root's own mapping (`_to_position_record`) and read back by
        the loader. MUTATION: drop `pending_parts` from the mapping, or from the restore.
        """
        from trading_bot.engine.modes import _restored_position, _to_position_record
        from trading_bot.execution.restoration import Restore

        position = Position(
            symbol=SYMBOL,
            side=PositionSide.LONG,
            quantity=D("0.01300000"),
            exited_quantity=D("0.01010000"),
            exited_net_quote=D("579.66975000"),
            booked_exit_order_ids=("7022204",),
            pending_parts=(
                PendingPart(
                    order_id="7022204", quantity=D("0.01010000"), net_quote=D("579.66975000")
                ),
            ),
            entry_price=D("60123.45"),
            entry_bar_time=_LIST_BAR,
            protection=ProtectionState.UNKNOWN,
            order_list_id=list_client_order_id(SYMBOL, _LIST_BAR, generation=0),
            stop_loss=D("58000"),
            take_profit=D("63000"),
        )
        record = _to_position_record(position)
        store.save(store.PersistedState(positions=(record,)))
        loaded = store.load()
        assert loaded is not None

        restored = _restored_position(
            loaded.positions[0],
            Restore(
                record=loaded.positions[0],
                order_list=_live_list_for(SYMBOL),
                entry_fill_price=None,
                entry_quote_total=None,
            ),
        )

        assert loaded.positions[0].pending_parts == record.pending_parts
        assert restored.pending_parts == position.pending_parts
        assert restored.quantity == D("0.01300000")
