"""The remainder of a partly executed exit is sold, or called dust, or held (M5o P166 C5, R-OH (2) to (4)).

``OrderExecutor._complete_exit`` runs from the executor's candle handler, one attempt per bar of
the position's own symbol, for a position that has already booked an executed part
(``exited_quantity > 0``). These tests drive it through the real executor and the real ledger with
a scripted venue; nothing is patched.

The fixtures are the S4 shapes with their REAL quantities (order 7022204: BTCUSDT list 243279,
``0.00387000`` of ``0.02327000``; order 5431129: ``0.01041000`` of ``0.02233000``; order 1867449:
ETHUSDT ``0.0756`` of ``0.764``). Every FILL PRICE is INVENTED: the capture holds none for a leg
that expired short. Each test names the mutation it exists for.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from trading_bot.core.enums import (
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    ProtectionState,
)
from trading_bot.core.exceptions import ExchangeConnectionError
from trading_bot.core.models import (
    Candle,
    DustClose,
    Fee,
    Order,
    OrderRequest,
    Position,
    SymbolInfo,
    Trade,
)
from trading_bot.core.portfolio import Portfolio
from trading_bot.exchange.ids import close_client_order_id
from trading_bot.execution.dispatch_budget import CallBounds, DispatchBudget
from trading_bot.execution.executor import OrderExecutor, PendingClose
from trading_bot.execution.remainder import REMAINDER_ATTEMPT_LIMIT
from trading_bot.utils.helpers import utc_now

D = Decimal
SYMBOL = "BTCUSDT"
ENTRY_BAR = datetime(2026, 10, 26, 0, 23, 59, 999000, tzinfo=timezone.utc)
FIRST_BAR = datetime(2026, 10, 26, 0, 51, 0, tzinfo=timezone.utc)
_LOGGER = "trading_bot.execution.executor"
USDT = "USDT"


def _fee(amount: str) -> Fee:
    return Fee(amount=D(amount), asset=USDT)


def _bar(minutes: int, *, symbol: str = SYMBOL, close: str = "78350.50") -> Candle:
    close_time = FIRST_BAR + timedelta(minutes=minutes)
    return Candle(
        symbol=symbol,
        timeframe="1m",
        open_time=close_time - timedelta(minutes=1),
        close_time=close_time,
        open=D(close),
        high=D(close),
        low=D(close),
        close=D(close),
        volume=D("10"),
        is_closed=True,
    )


class ScriptedVenue:
    """The three reads and one write the remainder path makes, scripted and recorded.

    Legs answer by the suffix of the client id the code derives; sales answer from a queue, one
    per ``create_order``; trades answer by order id. Nothing here knows what the executor means
    to do, so a wrong call shows as a wrong call and not as a default.
    """

    def __init__(
        self,
        *,
        legs: dict[str, Order | Exception] | None = None,
        sales: list[Order | Exception] | None = None,
        trades: dict[str, list[Trade] | Exception] | None = None,
        by_client_id: dict[str, Order | Exception] | None = None,
    ) -> None:
        self._legs = legs or {}
        self._sales = list(sales or [])
        self._trades = trades or {}
        self._by_client_id = by_client_id or {}
        self.calls: list[str] = []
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
        self.calls.append("get_order")
        if client_order_id in self._by_client_id:
            answer = self._by_client_id[client_order_id]
        else:
            answer = self._legs[(client_order_id or "").rsplit("-", 1)[-1]]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def create_order(self, request: OrderRequest) -> Order:
        self.calls.append("create_order")
        self.sold.append(request)
        answer = self._sales.pop(0)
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
        self.calls.append("get_my_trades")
        answer = self._trades[order_id or ""]
        if isinstance(answer, Exception):
            raise answer
        return list(answer)


def _stop_leg(executed: str, *, order_id: str = "7022204", qty: str = "0.02327000") -> Order:
    """The stop leg's point-query answer: EXPIRED, having executed part of its quantity."""
    return Order(
        order_id=order_id,
        symbol=SYMBOL,
        side=OrderSide.SELL,
        type=OrderType.STOP_LOSS,
        status=OrderStatus.EXPIRED,
        quantity=D(qty),
        filled_quantity=D(executed),
    )


def _target_leg(*, qty: str = "0.02327000") -> Order:
    return Order(
        order_id="7022205",
        symbol=SYMBOL,
        side=OrderSide.SELL,
        type=OrderType.TAKE_PROFIT,
        status=OrderStatus.EXPIRED,
        quantity=D(qty),
        filled_quantity=D("0"),
    )


def _sale(order_id: str, executed: str, total: str | None, *, status: str = "FILLED") -> Order:
    return Order(
        order_id=order_id,
        symbol=SYMBOL,
        side=OrderSide.SELL,
        type=OrderType.MARKET,
        status=OrderStatus(status),
        quantity=D(executed),
        filled_quantity=D(executed),
        filled_quote_quantity=None if total is None else D(total),
    )


def _trade(order_id: str, quantity: str, quote: str, fee: str, *, symbol: str = SYMBOL) -> Trade:
    return Trade(
        trade_id=f"t-{order_id}",
        order_id=order_id,
        symbol=symbol,
        side=OrderSide.SELL,
        quantity=D(quantity),
        price=D("78350.50"),
        quote_quantity=D(quote),
        fee=_fee(fee),
        filled_at=FIRST_BAR,
    )


def _info(
    *, step: str = "0.00001", min_qty: str = "0.00001", min_notional: str = "5"
) -> SymbolInfo:
    return SymbolInfo(
        symbol=SYMBOL,
        base_asset="BTC",
        quote_asset=USDT,
        price_tick=D("0.01"),
        step_size=D(step),
        min_qty=D(min_qty),
        min_notional=D(min_notional),
    )


def _held_after_a_part(
    *,
    symbol: str = SYMBOL,
    requested: str = "0.02327000",
    part: str = "0.00387000",
    part_order: str = "7022204",
    part_total: str = "303.40800000",
    part_fee: str = "0.30340800",
    entry_total: str = "1866.25679240",
    free: str = "1000",
) -> Portfolio:
    """A portfolio whose one position has ALREADY booked an executed part, through the real ledger."""
    position = Position(
        symbol=symbol,
        side=PositionSide.LONG,
        quantity=D(requested),
        entry_price=D("80200.12"),
        entry_fill_price=D("80200.12"),
        entry_quote_total=D(entry_total),
        entry_bar_time=ENTRY_BAR,
        protection=ProtectionState.UNKNOWN,
        order_list_id=f"tb1-{symbol}-1792974239999-0-L",
        venue_order_list_id=243279,
        stop_loss=D("78596.12"),
        take_profit=D("84000.00"),
    )
    portfolio = Portfolio(free_quote=D(free), positions={symbol: position})
    portfolio.book_partial_exit(
        symbol,
        order_id=part_order,
        quantity=D(part),
        quote_total=D(part_total),
        fee=_fee(part_fee),
        # TODAY, not the fixture's bar: the executor books the rest on `utc_now()`, and a part
        # booked on another UTC day would roll the ledger and split the trade across two days.
        now=utc_now(),
    )
    return portfolio


def _executor(
    venue: Any,
    portfolio: Portfolio,
    *,
    info: SymbolInfo | None = None,
    persisted: list[tuple[Any, ...]] | None = None,
    symbol: str = SYMBOL,
    record_dust: Callable[[DustClose], None] | None = None,
) -> OrderExecutor:
    async def no_sleep(_seconds: float) -> None:
        return None

    return OrderExecutor(
        client=venue,
        portfolio=portfolio,
        budget=DispatchBudget(deadline_s=9.0),
        settlement_bounds=CallBounds(timeout_s=3.0, attempts=1),
        persist_pending=None if persisted is None else persisted.append,
        record_dust=record_dust,
        sleep=no_sleep,
        symbol_infos={symbol: info} if info is not None else None,
    )


def _legs() -> dict[str, Order | Exception]:
    return {"SL": _stop_leg("0.00387000"), "TP": _target_leg()}


def _records(caplog: pytest.LogCaptureFixture, event: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == _LOGGER and vars(r).get("event") == event]


#: Order 7022204's remainder and the two figures its one-attempt sale books (INVENTED prices).
REST = D("0.01940000")
REST_TOTAL = "1519.99970000"
REST_FEE = "1.51999970"
#: 1519.99970000 - 1.51999970 + 303.10459200 - 1866.25679240: the whole trade to the last digit.
#: Under R-OH-1 (1) it is booked in TWO pieces, the part's -7.26987240 when the part is booked and
#: the last exit's -37.40262770 at the close, and the ledger's running figure is their sum.
REALISED_ONE_ATTEMPT = D("-44.67250010")


class TestTheRemainderIsSoldInOneAttempt:
    async def test_f1_the_s4_shape_of_order_7022204_is_closed_by_one_sale_and_booked_exactly(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """F1 / F9: the part is booked, the legs re-read, the remainder sold once, the trade booked.

        Calls in order: the two leg reads (the legs must plan SELL), the sale, one settlement. The
        request is a MARKET SELL of the remainder under the attempt-1 client id. Realised is the
        whole trade by addition, with the part's cash already credited and only the final sale's
        credited at the close. MUTATION: skip the leg re-read (a live leg could be sold against);
        sell the whole original quantity; credit the parts again at the close; leave the position.
        """
        portfolio = _held_after_a_part()
        venue = ScriptedVenue(
            legs=_legs(),
            sales=[_sale("S1", "0.01940000", REST_TOTAL)],
            trades={"S1": [_trade("S1", "0.01940000", REST_TOTAL, REST_FEE)]},
        )
        executor = _executor(venue, portfolio, info=_info())

        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            await executor(_bar(0))

        assert venue.calls == ["get_order", "get_order", "create_order", "get_my_trades"]
        request = venue.sold[0]
        assert (request.side, request.type, request.quantity) == (
            OrderSide.SELL,
            OrderType.MARKET,
            REST,
        )
        assert request.client_order_id == close_client_order_id(SYMBOL, ENTRY_BAR, generation=1)
        assert SYMBOL not in portfolio.positions
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == REALISED_ONE_ATTEMPT
        assert portfolio.free_quote == D("1000") + D("303.10459200") + D("1518.47970030")
        assert executor.pending_records() == ()
        assert _records(caplog, "close_booked")
        assert _records(caplog, "remainder_unsold_held") == []

    @pytest.mark.parametrize(
        ("symbol", "requested", "part", "rest", "limit", "entry_total"),
        [
            ("ETHUSDT", "0.764", "0.0756", "0.6884", "2508.41", "1916.40524"),
            ("BTCUSDT", "0.02233000", "0.01041000", "0.01192000", "83833.77", "1872.01"),
            ("BTCUSDT", "0.02327000", "0.00387000", "0.01940000", "80200.12", "1866.25679240"),
        ],
        ids=["order-1867449", "order-5431129", "order-7022204"],
    )
    async def test_f9_each_s4_shape_closes_with_a_realised_figure_equal_to_the_sum_of_its_bookings(
        self,
        symbol: str,
        requested: str,
        part: str,
        rest: str,
        limit: str,
        entry_total: str,
    ) -> None:
        """The three recorded partial expiries, with their real quantities, end closed and exact.

        INVENTED fill prices (the part at 0.97 x the limit, the rest at 0.98 x), the entry total
        the product of the quantity and the limit as given. The realised figure is asserted
        against the sum of the bookings the test itself makes, not against a literal.
        MUTATION: drop the parts' net proceeds from the realised figure.
        """
        part_total = D(part) * D(limit) * D("0.97")
        rest_total = D(rest) * D(limit) * D("0.98")
        part_fee, rest_fee = part_total / 1000, rest_total / 1000
        part_total, rest_total = (
            part_total.quantize(D("0.00000001")),
            rest_total.quantize(D("0.00000001")),
        )
        part_fee, rest_fee = part_fee.quantize(D("0.00000001")), rest_fee.quantize(D("0.00000001"))
        portfolio = _held_after_a_part(
            symbol=symbol,
            requested=requested,
            part=part,
            part_total=str(part_total),
            part_fee=str(part_fee),
            entry_total=entry_total,
            free="5000",
        )
        leg_stop = _stop_leg(part, qty=requested).model_copy(update={"symbol": symbol})
        leg_target = _target_leg(qty=requested).model_copy(update={"symbol": symbol})
        venue = ScriptedVenue(
            legs={"SL": leg_stop, "TP": leg_target},
            sales=[_sale("S1", rest, str(rest_total))],
            trades={"S1": [_trade("S1", rest, str(rest_total), str(rest_fee), symbol=symbol)]},
        )
        executor = _executor(venue, portfolio, symbol=symbol)

        await executor(_bar(0, symbol=symbol))

        assert symbol not in portfolio.positions
        assert portfolio.ledger is not None
        expected = (rest_total - rest_fee) + (part_total - part_fee) - D(entry_total)
        assert portfolio.ledger.realised_pnl == expected


class TestTheStopFillSumsEndToEnd:
    """M5o P172 step 3(a), fixture A3 of ``docs/RUN_LEDGER.md`` section 134: H4(b), through the ledger.

    Bought 0.0123 for 984.00, a base fee of 0.000005 so held is floor(0.012295) = 0.01229 and the
    protective legs rest for 0.01228. The stop fills 0.01228 at 78000: gross 957.84, fee 0.95784
    (FABRICATED, 0.1 percent), net 956.88216. The part's share of the cost is
    984 x 0.01228 / 0.0123 = 982.4, so it realises **-25.51784**; what is left, 0.01229 - 0.01228 =
    0.00001, is worth 0.78 against a minimum notional of 5, so it closes as dust and books the
    exact remainder of the cost, **-1.6**. The trade is **-27.11784**.
    """

    async def test_a3_the_part_then_the_dust_book_the_hand_worked_sum(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """MUTATION: plan the remainder from `position.quantity` (survey `i6`, 0.00002 is still dust
        and the dust's quantity is wrong); compare completeness with the bought quantity (`i7`)."""
        portfolio = _held_after_a_part(
            requested="0.01230000",
            part="0.01228000",
            part_order="777",
            part_total="957.84000000",
            part_fee="0.95784000",
            entry_total="984.00000000",
        )
        position = portfolio.positions[SYMBOL]
        position.record_held(D("0.01229000"), D("0"))
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("-25.51784")
        assert position.sellable_quantity == D("0.00001")
        venue = ScriptedVenue(legs=_legs(), sales=[])
        executor = _executor(venue, portfolio, info=_info())

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            await executor(_bar(0))

        assert venue.calls == []
        assert SYMBOL not in portfolio.positions
        assert portfolio.ledger.realised_pnl == D("-27.11784")
        dust = _records(caplog, "close_dust_booked")
        assert len(dust) == 1
        assert vars(dust[0]).get("dust_quantity") == D("0.00001")
        assert vars(dust[0]).get("realised") == D("-1.6")


class TestTheRemainderIsWhatTheAccountHolds:
    """M5o P171 commit C (R-OI-1 (4)): *"remainder sale and dust close use held less sold"*.

    Order 7022204's shape with a base commission: bought 0.02327000, the entry's fee took 0.00001
    of base, so the account holds 0.02326000. After the booked part of 0.00387000 the account
    holds 0.01939000, not the 0.01940000 the old figure (`quantity`) names.
    """

    HELD = D("0.02326000")
    REMAINDER_HELD = D("0.01939000")

    def _portfolio(self, **kwargs: str) -> Portfolio:
        portfolio = _held_after_a_part(**kwargs)
        portfolio.positions[SYMBOL].record_held(self.HELD, D("0"))
        return portfolio

    async def test_the_remainder_sale_asks_for_held_less_sold_and_not_bought_less_sold(
        self,
    ) -> None:
        """MUTATION: plan the remainder from `position.quantity` (survey `c15`) -> 0.01940000."""
        portfolio = self._portfolio()
        venue = ScriptedVenue(
            legs=_legs(),
            sales=[_sale("S1", "0.01939000", REST_TOTAL)],
            trades={"S1": [_trade("S1", "0.01939000", REST_TOTAL, REST_FEE)]},
        )
        executor = _executor(venue, portfolio, info=_info())

        await executor(_bar(0))

        assert [request.quantity for request in venue.sold] == [self.REMAINDER_HELD]

    async def test_the_dust_close_records_the_held_remainder(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Held 0.02326 less the part 0.02325 is 0.00001: that is the dust, not 0.00002.

        MUTATION: record `position.quantity` as the dust (survey `c16`).
        """
        portfolio = self._portfolio(
            part="0.02325000", part_total="1820.00000000", part_fee="1.82000000"
        )
        venue = ScriptedVenue(legs=_legs(), sales=[])
        executor = _executor(venue, portfolio, info=_info())

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            await executor(_bar(0))

        assert venue.calls == []
        dust = _records(caplog, "close_dust_booked")
        assert len(dust) == 1
        assert vars(dust[0]).get("dust_quantity") == D("0.00001000")


class TestTheLegsAreReportedAtWhatTheyWerePlacedFor:
    async def test_a_part_larger_than_the_remainder_is_still_a_booked_partial_and_the_rest_is_sold(
        self,
    ) -> None:
        """0.0200 of 0.02327 executed leaves 0.00327: the leg's executed part exceeds what is left.

        Compared with the REMAINDER the executed 0.0200 would read as a full fill (`>=`) and plan
        ALREADY_CLOSED, so nothing would be sold; compared with what the leg was placed for it is a
        booked partial, and the remainder is sold. Orders 5431129 and 7022204 both executed under
        half, so no recorded case could tell. MUTATION: report `position.quantity` as the
        requested quantity (the remainder is never sold).
        """
        portfolio = _held_after_a_part(
            part="0.02000000", part_total="1560.00000000", part_fee="1.56000000"
        )
        venue = ScriptedVenue(
            legs={"SL": _stop_leg("0.02000000"), "TP": _target_leg()},
            sales=[_sale("S1", "0.00327000", "255.06000000")],
            trades={"S1": [_trade("S1", "0.00327000", "255.06000000", "0.25506000")]},
        )
        executor = _executor(venue, portfolio, info=_info())

        await executor(_bar(0))

        assert venue.sold[0].quantity == D("0.00327000")
        assert SYMBOL not in portfolio.positions


class TestSeveralAttempts:
    async def test_f2_a_remainder_sold_over_two_partial_attempts_is_three_bookings(self) -> None:
        """The leg's part, attempt 1's part (partial), attempt 2's completion: three bookings.

        Attempt 1 sells 0.0100 of 0.0194 (a partial: the position is kept, its part booked),
        attempt 2 sells the 0.0094 left and closes. The legs are re-read on the FIRST attempt
        only. MUTATION: re-read the legs every attempt (extra `get_order` calls); count only
        failed attempts; drop the part's proceeds from the final figure.
        """
        portfolio = _held_after_a_part()
        venue = ScriptedVenue(
            legs=_legs(),
            sales=[
                _sale("S1", "0.01000000", "783.00000000"),
                _sale("S2", "0.00940000", "736.00000000"),
            ],
            trades={
                "S1": [_trade("S1", "0.01000000", "783.00000000", "0.78300000")],
                "S2": [_trade("S2", "0.00940000", "736.00000000", "0.73600000")],
            },
        )
        executor = _executor(venue, portfolio, info=_info())

        await executor(_bar(0))
        position = portfolio.positions[SYMBOL]
        assert position.quantity == D("0.00940000")
        assert position.remainder_attempts == 1
        assert position.booked_exit_order_ids == ("7022204", "S1")
        assert position.exited_net_quote == D("303.10459200") + D("782.21700000")

        await executor(_bar(1))

        assert venue.calls == [
            "get_order",
            "get_order",
            "create_order",
            "get_my_trades",
            "create_order",
            "get_my_trades",
        ]
        assert [r.client_order_id for r in venue.sold] == [
            close_client_order_id(SYMBOL, ENTRY_BAR, generation=1),
            close_client_order_id(SYMBOL, ENTRY_BAR, generation=2),
        ]
        assert SYMBOL not in portfolio.positions
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("-45.67120040")

    async def test_there_is_one_attempt_per_bar_of_the_symbol_and_other_symbols_bars_do_not_count(
        self,
    ) -> None:
        """A candle of another symbol, and a second look at the same bar's symbol, send nothing extra.

        MUTATION: scan every position on every candle (the ETH bar would sell the BTC remainder).
        """
        portfolio = _held_after_a_part()
        venue = ScriptedVenue(
            legs=_legs(),
            sales=[_sale("S1", "0.01940000", REST_TOTAL)],
            trades={"S1": [_trade("S1", "0.01940000", REST_TOTAL, REST_FEE)]},
        )
        executor = _executor(venue, portfolio, info=_info())

        await executor(_bar(0, symbol="ETHUSDT", close="2500"))
        assert venue.calls == []
        assert SYMBOL in portfolio.positions

        await executor(_bar(0))
        assert venue.calls.count("create_order") == 1

    async def test_f8_both_pairs_at_once_are_completed_independently(self) -> None:
        """BTC and ETH both partly executed: each is sold on its own symbol's bar.

        One symbol's failure must not touch the other. MUTATION: share the attempt count or the
        hold between symbols.
        """
        eth = _held_after_a_part(
            symbol="ETHUSDT",
            requested="0.764",
            part="0.0756",
            part_total="185.00000000",
            part_fee="0.18500000",
            entry_total="1916.40524000",
            free="1000",
        )
        btc = _held_after_a_part()
        both = Portfolio(
            free_quote=D("2000"),
            positions={SYMBOL: btc.positions[SYMBOL], "ETHUSDT": eth.positions["ETHUSDT"]},
        )
        venue = ScriptedVenue(
            legs={
                "SL": _stop_leg("0.00387000"),
                "TP": _target_leg(),
            },
            sales=[
                _sale("B1", "0.01940000", REST_TOTAL),
                _sale("E1", "0.6884", "1700.00000000"),
            ],
            trades={
                "B1": [_trade("B1", "0.01940000", REST_TOTAL, REST_FEE)],
                "E1": [_trade("E1", "0.6884", "1700.00000000", "1.70000000", symbol="ETHUSDT")],
            },
        )
        # The ETH legs answer by the same suffixes and are terminal-partial with ETH's order ids.
        executor = _executor(venue, both)

        await executor(_bar(0))
        assert SYMBOL not in both.positions
        assert "ETHUSDT" in both.positions

        eth_leg = _stop_leg("0.0756", order_id="7022204", qty="0.764")
        venue._legs = {"SL": eth_leg, "TP": _target_leg(qty="0.764")}
        await executor(_bar(1, symbol="ETHUSDT", close="2500"))
        assert "ETHUSDT" not in both.positions


class TestFailingClosed:
    async def test_f3_every_attempt_failing_holds_the_position_once_with_the_part_already_booked(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R-OH (4): five sales that execute nothing, then ONE `CRITICAL`, a hold, and no sixth sale.

        The executed part stays booked throughout (the ledger is exactly as after the part), the
        scan skips the held position (one line, not one per bar), and the bound is a count of
        ATTEMPTS. MUTATION: count only successes; hold at the sixth attempt instead of the
        fifth; never hold (a sixth sale); say the CRITICAL every bar.
        """
        portfolio = _held_after_a_part()
        unfilled = [
            _sale(f"U{n}", "0", None, status="EXPIRED") for n in range(REMAINDER_ATTEMPT_LIMIT)
        ]
        # `_sale` builds quantity from `executed`; an EXPIRED sale of the remainder:
        unfilled = [o.model_copy(update={"quantity": REST}) for o in unfilled]
        venue = ScriptedVenue(legs=_legs(), sales=unfilled)
        executor = _executor(venue, portfolio, info=_info())

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            for minute in range(REMAINDER_ATTEMPT_LIMIT + 3):
                await executor(_bar(minute))

        position = portfolio.positions[SYMBOL]
        assert venue.calls.count("create_order") == REMAINDER_ATTEMPT_LIMIT
        assert position.settlement_hold is True
        assert position.remainder_attempts == REMAINDER_ATTEMPT_LIMIT
        assert position.quantity == REST  # the part is out; nothing else moved
        assert position.exited_net_quote == D("303.10459200")
        held = _records(caplog, "remainder_unsold_held")
        assert len(held) == 1
        assert held[0].levelno == logging.CRITICAL
        assert vars(held[0]).get("remaining_quantity") == REST
        # **OVERTURNED BY R-OH-1 (1), quoted.** Old: `assert portfolio.ledger is None`, because
        # the part booked no realised figure until the last exit. The part's own -7.26987240
        # (303.104592 - the 310.3744644 share of the entry cost) is in the ledger from the
        # moment it was booked, and nothing else has moved it.
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("-7.26987240")
        assert len(_records(caplog, "remainder_sale_unfilled")) == REMAINDER_ATTEMPT_LIMIT

    async def test_an_unknown_outcome_keeps_its_record_and_is_never_resent_blind(self) -> None:
        """A timed-out sale: the record is kept under its attempt's id, and the same bar sends no second.

        The NEXT bar resolves it by query (`_resolve_close`) and books what the venue says, here
        a complete fill of the remainder. MUTATION: release the record on an unknown outcome;
        re-send on the same bar; resolve with the wrong generation's id.
        """
        portfolio = _held_after_a_part()
        sale_id = close_client_order_id(SYMBOL, ENTRY_BAR, generation=1)
        venue = ScriptedVenue(
            legs=_legs(),
            sales=[ExchangeConnectionError("timed out")],
            trades={"S9": [_trade("S9", "0.01940000", REST_TOTAL, REST_FEE)]},
            by_client_id={sale_id: _sale("S9", "0.01940000", REST_TOTAL)},
        )
        executor = _executor(venue, portfolio, info=_info())

        await executor(_bar(0))
        assert venue.calls == ["get_order", "get_order", "create_order"]
        record = executor.pending_records()[0]
        assert isinstance(record, PendingClose)
        assert record.generation == 1
        assert portfolio.positions[SYMBOL].remainder_attempts == 1

        await executor(_bar(1))

        assert venue.calls.count("create_order") == 1
        assert SYMBOL not in portfolio.positions
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == REALISED_ONE_ATTEMPT
        assert executor.pending_records() == ()

    async def test_a_sale_already_in_flight_is_not_competed_with(self) -> None:
        """A record for the symbol means a sale is being resolved: the scan sends nothing.

        MUTATION: drop the `_pending` guard in `_complete_exits`.
        """
        portfolio = _held_after_a_part()
        venue = ScriptedVenue(legs=_legs(), sales=[])
        executor = _executor(venue, portfolio, info=_info())
        executor._pending[SYMBOL] = PendingClose(
            symbol=SYMBOL, entry_bar_time=ENTRY_BAR, generation=1, quantity=REST
        )
        await executor._complete_exits(_bar(0), started_at=datetime.now(timezone.utc))

        assert venue.calls == []


class TestNeverSellingAgainstALiveLeg:
    @pytest.mark.parametrize(
        "leg",
        [
            _stop_leg("0.00387000").model_copy(update={"status": OrderStatus.PARTIALLY_FILLED}),
            _stop_leg("0.00387000", order_id="OTHER"),
        ],
        ids=["still-live", "not-booked"],
    )
    async def test_a_partial_leg_that_is_live_or_not_booked_blocks_the_sale_and_costs_no_attempt(
        self, leg: Order, caplog: pytest.LogCaptureFixture
    ) -> None:
        """H5's HALT: only a TERMINAL leg whose part is BOOKED lets the remainder be sold.

        Both rows halt: a booked leg still working may execute more, and a terminal leg whose id
        is not among the booked ones is an unmeasured partial. Nothing is sent and the attempt is
        not spent. MUTATION: drop the terminal test; drop the booked test in `plan_close`.
        """
        portfolio = _held_after_a_part()
        venue = ScriptedVenue(legs={"SL": leg, "TP": _target_leg()}, sales=[])
        executor = _executor(venue, portfolio, info=_info())

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            await executor(_bar(0))

        assert "create_order" not in venue.calls
        assert portfolio.positions[SYMBOL].remainder_attempts == 0
        waiting = _records(caplog, "remainder_sale_waiting")
        assert len(waiting) == 1
        assert vars(waiting[0]).get("decision") == "halt"


class TestDust:
    async def test_f4_a_remainder_below_the_minimum_notional_closes_as_dust_with_no_trade(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R-OH (3): 0.00002 BTC at 78350.50 is 1.57, below a minimum notional of 5.

        Nothing is sent and nothing is credited; realised is the parts' net less the whole entry,
        and the `close_dust_booked` line carries the dust. MUTATION: send the sale anyway; credit
        the dust's value; leave the position; drop the dust from the line.
        """
        portfolio = _held_after_a_part(
            part="0.02325000", part_total="1820.00000000", part_fee="1.82000000"
        )
        venue = ScriptedVenue(legs=_legs(), sales=[])
        executor = _executor(venue, portfolio, info=_info())
        free = portfolio.free_quote

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            await executor(_bar(0))

        assert venue.calls == []
        assert SYMBOL not in portfolio.positions
        assert portfolio.free_quote == free
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("1818.18000000") - D("1866.25679240")
        dust = _records(caplog, "close_dust_booked")
        assert len(dust) == 1
        assert vars(dust[0]).get("dust_quantity") == D("0.00002000")
        assert "minimum notional" in str(vars(dust[0]).get("reason"))

    async def test_the_dust_close_is_handed_to_the_writer_with_every_figure(self) -> None:
        """R-OH-1 (5): the dust is a quantity the root can persist, not only a log line.

        The F4 fixture: 0.02325 of 0.02327 sold as a part for 1820 (fee 1.82), leaving 0.00002
        below the minimum notional. The part's share is 1866.2567924 x 0.02325 / 0.02327 =
        1864.65279 exactly, so the part realised -46.47279 and the dust close takes the exact
        remainder: -(1866.2567924 - 1864.65279) = -1.6040024. They sum to the old whole-trade
        figure -48.0767924. MUTATION: do not call the writer; call it with the wrong quantity
        (the position's, not the dust: here the same, so the fixture also holds the reason and the
        realised figure); call it before the close (a record for a close that then failed).
        """
        portfolio = _held_after_a_part(
            part="0.02325000", part_total="1820.00000000", part_fee="1.82000000"
        )
        venue = ScriptedVenue(legs=_legs(), sales=[])
        written: list[DustClose] = []
        executor = _executor(venue, portfolio, info=_info(), record_dust=written.append)

        await executor(_bar(0))

        assert len(written) == 1
        dust = written[0]
        assert (dust.symbol, dust.entry_bar_time) == (SYMBOL, ENTRY_BAR)
        assert dust.quantity == D("0.00002000")
        assert "minimum notional" in dust.reason
        assert dust.realised == D("-1.60400240")
        assert dust.closed_at.tzinfo is not None
        assert SYMBOL not in portfolio.positions
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == D("-48.07679240")

    async def test_a_dust_writer_that_raises_costs_a_critical_and_not_the_close(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The ledger is already right and the position already gone, so the close stands.

        The CRITICAL carries every figure, so an operator can enter the dust by hand. MUTATION:
        let the exception escape (the candle handler would log a failure and the persist would
        not run); swallow it silently.
        """

        def broken(_dust: DustClose) -> None:
            raise OSError("disk full")

        portfolio = _held_after_a_part(
            part="0.02325000", part_total="1820.00000000", part_fee="1.82000000"
        )
        venue = ScriptedVenue(legs=_legs(), sales=[])
        executor = _executor(venue, portfolio, info=_info(), record_dust=broken)

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            await executor(_bar(0))

        assert SYMBOL not in portfolio.positions
        failed = _records(caplog, "close_dust_record_failed")
        assert len(failed) == 1
        assert failed[0].levelno == logging.CRITICAL
        assert vars(failed[0]).get("dust_quantity") == D("0.00002000")
        assert vars(failed[0]).get("realised") == D("-1.60400240")
        assert vars(failed[0]).get("error_type") == "OSError"
        assert len(_records(caplog, "close_dust_booked")) == 1

    async def test_a_remainder_below_the_lot_step_is_dust_too(self) -> None:
        """A step of 0.001 leaves nothing of 0.0005. MUTATION: drop the step test."""
        portfolio = _held_after_a_part(
            part="0.02277000", part_total="1800.00000000", part_fee="1.80000000"
        )
        venue = ScriptedVenue(legs=_legs(), sales=[])
        executor = _executor(venue, portfolio, info=_info(step="0.001", min_qty="0.001"))

        await executor(_bar(0))

        assert venue.calls == []
        assert SYMBOL not in portfolio.positions

    async def test_a_tail_under_the_step_is_sold_for_the_rounded_part_and_closed_as_dust_next_bar(
        self,
    ) -> None:
        """0.0194 + a 0.000004 tail: the first bar sells 0.01940 (partial of the position), the next closes the tail.

        MUTATION: send the unrounded quantity (the venue refuses it); skip the tail's dust close.
        """
        portfolio = _held_after_a_part(
            requested="0.023274", part="0.00387000"
        )  # remainder 0.019404
        venue = ScriptedVenue(
            legs={"SL": _stop_leg("0.00387000", qty="0.023274"), "TP": _target_leg(qty="0.023274")},
            sales=[_sale("S1", "0.01940000", REST_TOTAL)],
            trades={"S1": [_trade("S1", "0.01940000", REST_TOTAL, REST_FEE)]},
        )
        executor = _executor(venue, portfolio, info=_info())

        await executor(_bar(0))
        assert venue.sold[0].quantity == D("0.01940")
        assert portfolio.positions[SYMBOL].quantity == D("0.000004")

        await executor(_bar(1))

        assert venue.calls.count("create_order") == 1
        assert SYMBOL not in portfolio.positions
        assert portfolio.ledger is not None


class TestADustFailureIsHeld:
    async def test_dust_with_an_unknown_cost_basis_holds_the_position_once(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """No entry basis, so the dust cannot be closed against it: HELD at CRITICAL, said once.

        MUTATION: close it anyway; retry every bar.
        """
        portfolio = _held_after_a_part(
            part="0.02325000", part_total="1820.00000000", part_fee="1.82000000"
        )
        position = portfolio.positions[SYMBOL]
        position.entry_fill_price = None
        position.entry_quote_total = None
        venue = ScriptedVenue(legs=_legs(), sales=[])
        executor = _executor(venue, portfolio, info=_info())

        with caplog.at_level(logging.WARNING, logger=_LOGGER):
            await executor(_bar(0))
            await executor(_bar(1))

        assert SYMBOL in portfolio.positions
        assert position.settlement_hold is True
        failed = _records(caplog, "close_dust_failed")
        assert len(failed) == 1
        assert failed[0].levelno == logging.CRITICAL
