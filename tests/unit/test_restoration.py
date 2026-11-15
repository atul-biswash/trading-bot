"""The pure boot classifier, C31 of P-3k: one decision per record, and why.

Every test drives ``classify`` or ``reads_needed`` with the real record types --
the store's ``PositionRecord`` and the executor's ``PendingPlacement`` -- so the
``Requested`` protocol is exercised by what the boot will actually pass.

The quantity is ``0.02310000`` and the ``LOT_SIZE`` step ``0.00001000``, so the
three base bands -- below the step, from the step to below the quantity, and at
least the quantity -- are each wide enough to hold a fixture with room on both
sides. A partial fill is ``0.01000000``, strictly inside ``(0, quantity)``.
"""

from __future__ import annotations

import itertools
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from trading_bot.core.enums import OrderSide, OrderStatus, OrderType
from trading_bot.core.models import Balance, Order, OrderList, OrderListEntry, SymbolInfo
from trading_bot.exchange.ids import OrderListLeg, client_order_id, list_client_order_id
from trading_bot.execution import resolution, restoration
from trading_bot.execution.executor import PendingClose, PendingPlacement
from trading_bot.execution.restoration import (
    DECISION_TYPES,
    HOLD_PART_SOLD_BASE_GONE,
    HOLD_PART_SOLD_BESIDE_CLOSE,
    BookExit,
    BookPart,
    CloseDust,
    Decision,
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
from trading_bot.persistence.store import FeeRecord, PositionRecord

D = Decimal

SYMBOL = "BTCUSDT"
OTHER = "ETHUSDT"
BAR = datetime(2026, 9, 20, 10, 0, tzinfo=timezone.utc)
QTY = D("0.02310000")
STEP = D("0.00001000")
PART = D("0.01000000")
ZERO = D("0")
FILL = D("60100.12000000")
QUOTE = D("1388.3127720000")
W, SL, TP = OrderListLeg.WORKING, OrderListLeg.STOP_LOSS, OrderListLeg.TAKE_PROFIT

FILTERS = {
    symbol: SymbolInfo(
        symbol=symbol,
        base_asset=symbol.removesuffix("USDT"),
        quote_asset="USDT",
        price_tick=D("0.01"),
        step_size=STEP,
        min_qty=STEP,
        min_notional=D("5"),
    )
    for symbol in (SYMBOL, OTHER)
}

_TYPES = {W: OrderType.LIMIT, SL: OrderType.STOP_LOSS, TP: OrderType.TAKE_PROFIT}


def record(symbol: str = SYMBOL, *, take_profit: bool = True) -> PositionRecord:
    return PositionRecord(
        kind="position",
        symbol=symbol,
        entry_bar_time=BAR,
        generation=0,
        quantity=QTY,
        entry_limit=D("60123.45000000"),
        stop_loss=D("58000.00000000"),
        take_profit=D("63000.00000000") if take_profit else None,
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


def pending(symbol: str = SYMBOL, *, take_profit: bool = True) -> PendingPlacement:
    return PendingPlacement(
        symbol=symbol,
        entry_bar_time=BAR,
        generation=0,
        quantity=QTY,
        entry_limit=D("60123.45000000"),
        stop_loss=D("58000.00000000"),
        take_profit=D("63000.00000000") if take_profit else None,
    )


def venue_id(symbol: str, leg: OrderListLeg, list_tag: str = "") -> str:
    return f"{symbol}-{leg.value}{list_tag}"


def order_list(
    symbol: str = SYMBOL,
    status: str | None = "ALL_DONE",
    *,
    legs: tuple[OrderListLeg, ...] = (W, SL, TP),
    list_tag: str = "",
    client_ids: dict[OrderListLeg, str] | None = None,
) -> OrderList:
    """Our list for ``symbol``, carrying our derived list and leg ids."""
    ids = client_ids or {leg: client_order_id(symbol, BAR, leg) for leg in legs}
    return OrderList(
        order_list_id=f"4242{list_tag}",
        symbol=symbol,
        list_client_order_id=list_client_order_id(symbol, BAR),
        list_status_type="ALL_DONE" if status == "ALL_DONE" else "EXEC_STARTED",
        list_order_status=status,
        orders=tuple(
            OrderListEntry(
                symbol=symbol,
                order_id=venue_id(symbol, leg, list_tag),
                client_order_id=ids[leg],
            )
            for leg in legs
        ),
    )


def leg(
    which: OrderListLeg,
    status: OrderStatus,
    filled: Decimal = ZERO,
    *,
    symbol: str = SYMBOL,
    list_tag: str = "",
) -> Order:
    """One leg as ``get_order`` returns it. A FILLED working leg carries its price."""
    priced = which is W and filled > 0
    return Order(
        order_id=venue_id(symbol, which, list_tag),
        symbol=symbol,
        side=OrderSide.BUY if which is W else OrderSide.SELL,
        type=_TYPES[which],
        status=status,
        quantity=QTY,
        filled_quantity=filled,
        average_price=FILL if priced else None,
        filled_quote_quantity=QUOTE if priced else None,
        client_order_id=client_order_id(symbol, BAR, which),
    )


def base(free: Decimal, locked: Decimal = ZERO, asset: str = "BTC") -> list[Balance]:
    return [Balance(asset=asset, free=free, locked=locked)]


def one(decisions: tuple[Decision, ...]) -> Decision:
    """Length first, then the index -- a missing decision fails as an assertion."""
    assert len(decisions) == 1, decisions
    return decisions[0]


def decide(
    orders: list[Order],
    *,
    lists: list[OrderList] | None = None,
    balances: list[Balance] | None = None,
    subject: PositionRecord | None = None,
) -> Decision:
    """Classify one position record against one list of ours."""
    return one(
        classify(
            [subject or record()],
            [],
            [order_list()] if lists is None else lists,
            orders,
            balances or [],
            FILTERS,
        )
    )


_FILLED_W = leg(W, OrderStatus.FILLED, QTY)
_CANCELLED = [leg(SL, OrderStatus.CANCELED), leg(TP, OrderStatus.CANCELED)]


class TestDecisions:
    """One test per decision the table names."""

    def test_a_live_list_with_a_filled_entry_restores_with_the_legs_economics(self) -> None:
        """R2: the fill price and quote total are the working leg's, never the request's."""
        decision = decide(
            [_FILLED_W, leg(SL, OrderStatus.NEW), leg(TP, OrderStatus.PENDING_NEW)],
            lists=[order_list(status="EXECUTING")],
        )

        assert isinstance(decision, Restore)
        assert decision.entry_fill_price == FILL
        assert decision.entry_quote_total == QUOTE
        assert decision.order_list.order_list_id == "4242"

    def test_a_stop_that_filled_while_down_is_booked(self) -> None:
        decision = decide(
            [_FILLED_W, leg(SL, OrderStatus.FILLED, QTY), leg(TP, OrderStatus.EXPIRED)]
        )

        assert isinstance(decision, BookExit)
        assert decision.leg is SL
        assert decision.order_id == venue_id(SYMBOL, SL)
        assert decision.entry_fill_price == FILL

    def test_a_take_profit_that_filled_while_down_is_booked(self) -> None:
        """The other leg CANCELED rather than EXPIRED is admitted too."""
        decision = decide(
            [_FILLED_W, leg(SL, OrderStatus.CANCELED), leg(TP, OrderStatus.FILLED, QTY)]
        )

        assert isinstance(decision, BookExit)
        assert decision.leg is TP
        assert decision.order_id == venue_id(SYMBOL, TP)

    def test_cancelled_protection_with_the_base_free_restores_and_closes(self) -> None:
        """R3 and Q4(b): free base at least the quantity."""
        decision = decide([_FILLED_W, *_CANCELLED], balances=base(QTY))

        assert isinstance(decision, RestoreAndClose)
        assert decision.base_free == QTY
        assert decision.entry_fill_price == FILL

    def test_cancelled_protection_with_no_base_is_gone(self) -> None:
        """An asset the balances do not list holds zero."""
        decision = decide([_FILLED_W, *_CANCELLED], balances=[])

        assert isinstance(decision, Gone)

    def test_an_expired_entry_drops(self) -> None:
        decision = decide(
            [
                leg(W, OrderStatus.EXPIRED),
                leg(SL, OrderStatus.EXPIRED),
                leg(TP, OrderStatus.EXPIRED),
            ]
        )

        assert isinstance(decision, DropExpired)


class TestTheBaseBands:
    """Below the step is gone; from the step to below the quantity refuses."""

    def test_the_gone_boundary_base_exactly_at_the_step_refuses(self) -> None:
        """At the step is held: not gone, and not enough to sell."""
        decision = decide([_FILLED_W, *_CANCELLED], balances=base(STEP))

        assert isinstance(decision, RefuseBoot)
        assert "below the quantity" in decision.reason

    def test_base_held_below_the_quantity_refuses(self) -> None:
        """Q4(b) and Q11. MUTATION: RestoreAndClose when base < quantity."""
        decision = decide([_FILLED_W, *_CANCELLED], balances=base(PART))

        assert isinstance(decision, RefuseBoot)
        assert "below the quantity" in decision.reason

    def test_base_that_is_locked_is_neither_gone_nor_sold(self) -> None:
        """M5l-122: gone reads the TOTAL, the sell reads what is FREE."""
        decision = decide([_FILLED_W, *_CANCELLED], balances=base(D("0"), locked=QTY))

        assert isinstance(decision, RefuseBoot)
        assert "free 0" in decision.reason


class TestRefusals:
    """One test per refusal reason, each asserting the reason names its shape."""

    def test_no_list_carrying_our_id_refuses(self) -> None:
        """Q6(a)."""
        decision = decide([], lists=[])

        assert isinstance(decision, RefuseBoot)
        assert "no order list" in decision.reason

    def test_several_lists_carrying_our_id_refuse(self) -> None:
        """MUTATION: pick the first. The first list is a clean live one, so a
        classifier that picked it would Restore rather than refuse."""
        lists = [order_list(status="EXECUTING"), order_list(list_tag="b")]
        orders = [
            _FILLED_W,
            leg(SL, OrderStatus.NEW),
            leg(TP, OrderStatus.NEW),
            leg(W, OrderStatus.EXPIRED, list_tag="b"),
            leg(SL, OrderStatus.EXPIRED, list_tag="b"),
            leg(TP, OrderStatus.EXPIRED, list_tag="b"),
        ]

        decision = decide(orders, lists=lists)

        assert isinstance(decision, RefuseBoot)
        assert "2 order lists" in decision.reason

    def test_a_partly_executed_protective_leg_refuses(self) -> None:
        """Q11. MUTATION: BookExit accepts a partly executed leg."""
        decision = decide(
            [_FILLED_W, leg(SL, OrderStatus.PARTIALLY_FILLED, PART), leg(TP, OrderStatus.EXPIRED)]
        )

        assert isinstance(decision, RefuseBoot)
        assert "partly executed" in decision.reason

    def test_an_expired_entry_that_executed_refuses(self) -> None:
        """Q11. MUTATION: DropExpired accepts working EXPIRED with executed > 0."""
        decision = decide(
            [
                leg(W, OrderStatus.EXPIRED, PART),
                leg(SL, OrderStatus.EXPIRED),
                leg(TP, OrderStatus.EXPIRED),
            ]
        )

        assert isinstance(decision, RefuseBoot)
        assert "partly executed" in decision.reason

    def test_a_live_list_whose_entry_is_not_filled_refuses(self) -> None:
        decision = decide(
            [leg(W, OrderStatus.NEW), leg(SL, OrderStatus.PENDING_NEW), leg(TP, OrderStatus.NEW)],
            lists=[order_list(status="EXECUTING")],
        )

        assert isinstance(decision, RefuseBoot)
        assert "working leg is not FILLED" in decision.reason

    def test_a_combination_the_table_does_not_name_refuses(self) -> None:
        """Both protective legs FILLED: not one exit, and not cancelled."""
        decision = decide(
            [_FILLED_W, leg(SL, OrderStatus.FILLED, QTY), leg(TP, OrderStatus.FILLED, QTY)]
        )

        assert isinstance(decision, RefuseBoot)
        assert "no decision covers this shape" in decision.reason

    def test_legs_other_than_ours_refuse(self) -> None:
        foreign = {W: client_order_id(SYMBOL, BAR, W), SL: "someone-else", TP: "another"}

        decision = decide([], lists=[order_list(client_ids=foreign)])

        assert isinstance(decision, RefuseBoot)
        assert "holds legs" in decision.reason

    def test_a_leg_that_was_not_read_refuses(self) -> None:
        decision = decide([_FILLED_W, leg(SL, OrderStatus.FILLED, QTY)])

        assert isinstance(decision, RefuseBoot)
        assert "was not read" in decision.reason

    def test_the_reason_names_the_symbol_our_list_id_and_the_shape(self) -> None:
        decision = decide(
            [_FILLED_W, leg(SL, OrderStatus.FILLED, QTY), leg(TP, OrderStatus.FILLED, QTY)]
        )

        assert isinstance(decision, RefuseBoot)
        assert SYMBOL in decision.reason
        assert list_client_order_id(SYMBOL, BAR) in decision.reason
        assert "SL FILLED 0.02310000/0.02310000" in decision.reason


class TestPendingPlacements:
    """Q3(a): the same table, except that no match means it never placed."""

    def test_a_pending_placement_no_list_carries_never_placed(self) -> None:
        """MUTATION: omit a decision for one record -- this one."""
        decisions = classify([], [pending()], [], [], [], FILTERS)

        decision = one(decisions)
        assert isinstance(decision, DropNotPlaced)

    def test_a_pending_placement_on_a_live_list_restores(self) -> None:
        decisions = classify(
            [],
            [pending()],
            [order_list(status="EXECUTING")],
            [_FILLED_W, leg(SL, OrderStatus.NEW), leg(TP, OrderStatus.NEW)],
            [],
            FILTERS,
        )

        assert isinstance(one(decisions), Restore)

    def test_m5l_104_an_entry_that_filled_and_exited_while_down_is_booked(self) -> None:
        """M5l-104: a TERMINAL list is not proof the FOK expired. MUTATION: treat
        a terminal list whose working leg FILLED as DropExpired."""
        decisions = classify(
            [],
            [pending()],
            [order_list()],
            [_FILLED_W, leg(SL, OrderStatus.FILLED, QTY), leg(TP, OrderStatus.EXPIRED)],
            [],
            FILTERS,
        )

        decision = one(decisions)
        assert isinstance(decision, BookExit)
        assert decision.leg is SL

    def test_a_pending_placement_whose_fok_expired_drops(self) -> None:
        decisions = classify(
            [],
            [pending()],
            [order_list()],
            [
                leg(W, OrderStatus.EXPIRED),
                leg(SL, OrderStatus.EXPIRED),
                leg(TP, OrderStatus.EXPIRED),
            ],
            [],
            FILTERS,
        )

        assert isinstance(one(decisions), DropExpired)


class TestRefuseDisabled:
    def test_every_record_off_the_enabled_pairs_is_refused_in_order(self) -> None:
        """R5. MUTATION: ignore a record. Two are disabled, so skipping either
        one -- the first or the last -- changes the answer."""
        eth, sol, btc = record(OTHER), record("SOLUSDT"), record()

        refusals = refuse_disabled([eth, btc, sol], {SYMBOL})

        assert [r.record for r in refusals] == [eth, sol]
        assert all("not enabled" in r.reason for r in refusals)
        assert list_client_order_id(OTHER, BAR) in refusals[0].reason


class TestReadsNeeded:
    def test_every_leg_of_each_single_match_is_read_by_venue_id(self) -> None:
        """Q10(b): by orderId, one GET per leg, each once, in input order."""
        plan = reads_needed(
            [record()],
            [pending(OTHER, take_profit=False)],
            [order_list(), order_list(OTHER, legs=(W, SL))],
        )

        assert plan.order_ids == (
            venue_id(SYMBOL, W),
            venue_id(SYMBOL, SL),
            venue_id(SYMBOL, TP),
            venue_id(OTHER, W),
            venue_id(OTHER, SL),
        )
        assert plan.refusals == ()

    def test_the_refusals_decidable_without_a_read_are_returned(self) -> None:
        """No match and several matches refuse; a pending with no match does not."""
        missing, doubled = record(), record(OTHER)

        plan = reads_needed(
            [missing, doubled],
            [pending("SOLUSDT")],
            [order_list(OTHER), order_list(OTHER, list_tag="b")],
        )

        assert plan.order_ids == ()
        assert [r.record for r in plan.refusals] == [missing, doubled]


class TestExactlyOneDecision:
    def test_every_input_gets_exactly_one_decision_in_input_order(self) -> None:
        """Records first, then pending placements, each object exactly once.

        MUTATION: omit a decision for one record. DECLARED: this pins count and
        identity, not which decision -- the tests above pin that.
        """
        records = [record(), record(OTHER), record("SOLUSDT")]
        pendings = [pending("XRPUSDT"), pending("ADAUSDT")]
        lists = [order_list(), order_list("ADAUSDT", status="EXECUTING")]
        orders = [
            _FILLED_W,
            leg(SL, OrderStatus.FILLED, QTY),
            leg(TP, OrderStatus.EXPIRED),
            leg(W, OrderStatus.FILLED, QTY, symbol="ADAUSDT"),
            leg(SL, OrderStatus.NEW, symbol="ADAUSDT"),
            leg(TP, OrderStatus.NEW, symbol="ADAUSDT"),
        ]

        decisions = classify(records, pendings, lists, orders, [], FILTERS)

        assert len(decisions) == len(records) + len(pendings)
        assert all(
            d.record is expected
            for d, expected in zip(decisions, [*records, *pendings], strict=True)
        )

    def test_one_decision_for_every_leg_state_the_venue_can_report(self) -> None:
        """A sweep: list status by each leg's (status, executed), 4 x 6^3 = 864
        shapes, and every one yields exactly one decision naming its record."""
        states = [
            (OrderStatus.NEW, D("0")),
            (OrderStatus.FILLED, QTY),
            (OrderStatus.CANCELED, D("0")),
            (OrderStatus.EXPIRED, D("0")),
            (OrderStatus.PARTIALLY_FILLED, PART),
            (OrderStatus.EXPIRED, PART),
        ]
        shapes = 0
        for status, w, s, t in itertools.product(
            ("EXECUTING", "ALL_DONE", "REJECT", None), states, states, states
        ):
            subject = record()
            orders = [leg(W, *w), leg(SL, *s), leg(TP, *t)]

            decisions = classify(
                [subject], [], [order_list(status=status)], orders, base(QTY), FILTERS
            )

            assert len(decisions) == 1
            assert decisions[0].record is subject
            shapes += 1
        assert shapes == 864


SELL_ID = "SELL-1"
SELL_TOTAL = D("1337.61000000")


def close(quantity: Decimal = QTY) -> PendingClose:
    """A pending close of the record's position: its seeds are the position's."""
    return PendingClose(symbol=SYMBOL, entry_bar_time=BAR, generation=0, quantity=quantity)


def sell(status: OrderStatus, filled: Decimal = ZERO) -> Order:
    """The close's MARKET sell as a GET by its client id returns it."""
    return Order(
        order_id=SELL_ID,
        symbol=SYMBOL,
        side=OrderSide.SELL,
        type=OrderType.MARKET,
        status=status,
        quantity=QTY,
        filled_quantity=filled,
        filled_quote_quantity=SELL_TOTAL if filled == QTY else None,
        client_order_id=close_sell_id(close()),
    )


def beside(
    orders: list[Order],
    the_sell: Order | None,
    *,
    lists: list[OrderList] | None = None,
    balances: list[Balance] | None = None,
    the_close: PendingClose | None = None,
    read: bool = True,
) -> Decision:
    """Classify the record beside a pending close whose sell was read as ``the_sell``."""
    pending_close = the_close or close()
    return one(
        classify(
            [record()],
            [],
            [order_list()] if lists is None else lists,
            orders,
            balances or [],
            FILTERS,
            closes=[pending_close],
            sells={close_sell_id(pending_close): the_sell} if read else {},
        )
    )


class TestACloseBeside:
    """P81 amendment 1's final design (C32b-3): the close's sell decides."""

    def test_legs_cancelled_and_the_sell_filled_books_the_sell(self) -> None:
        """The bot's own close filled while down: a ``BookExit`` of the sell, no leg."""
        decision = beside([_FILLED_W, *_CANCELLED], sell(OrderStatus.FILLED, QTY))

        assert isinstance(decision, BookExit)
        assert decision.leg is None
        assert decision.order_id == SELL_ID
        assert decision.entry_fill_price == FILL
        assert decision.entry_quote_total == QUOTE

    def test_legs_cancelled_and_no_sell_restores_and_closes(self) -> None:
        decision = beside([_FILLED_W, *_CANCELLED], None, balances=base(QTY))

        assert isinstance(decision, RestoreAndClose)
        assert decision.base_free == QTY

    def test_legs_cancelled_and_a_sell_that_sold_nothing_restores_and_closes(self) -> None:
        decision = beside([_FILLED_W, *_CANCELLED], sell(OrderStatus.EXPIRED), balances=base(QTY))

        assert isinstance(decision, RestoreAndClose)

    def test_a_close_that_died_before_its_cancel_restores(self) -> None:
        """The list still live and no sell: ``Restore``; the close record is Site B's."""
        decision = beside(
            [_FILLED_W, leg(SL, OrderStatus.NEW), leg(TP, OrderStatus.NEW)],
            None,
            lists=[order_list(status="EXECUTING")],
        )

        assert isinstance(decision, Restore)
        assert decision.entry_fill_price == FILL

    def test_legs_cancelled_no_sell_and_the_base_gone_refuses_rather_than_gone(self) -> None:
        """Without the close this is ``Gone``; beside one, it is not a named shape."""
        decision = beside([_FILLED_W, *_CANCELLED], None, balances=base(ZERO))

        assert isinstance(decision, RefuseBoot)
        assert "no longer held" in decision.reason

    def test_every_other_shape_refuses(self) -> None:
        """A live list with a sell, a partly filled sell, a sell not read, a close
        that does not match its record, and a stop that filled beside a close."""
        live = [order_list(status="EXECUTING")]
        resting = [_FILLED_W, leg(SL, OrderStatus.NEW), leg(TP, OrderStatus.NEW)]
        stopped = [_FILLED_W, leg(SL, OrderStatus.FILLED, QTY), leg(TP, OrderStatus.EXPIRED)]
        cases = [
            beside(resting, sell(OrderStatus.FILLED, QTY), lists=live, balances=base(QTY)),
            beside([_FILLED_W, *_CANCELLED], sell(OrderStatus.EXPIRED, PART), balances=base(QTY)),
            beside([_FILLED_W, *_CANCELLED], None, balances=base(QTY), read=False),
            beside([_FILLED_W, *_CANCELLED], None, balances=base(QTY), the_close=close(PART)),
            beside(stopped, None, balances=base(QTY)),
        ]

        reasons = [decision.reason for decision in cases if isinstance(decision, RefuseBoot)]
        assert len(reasons) == 5
        assert "was not read" in reasons[2]
        assert "does not match" in reasons[3]

    def test_the_sell_is_read_only_for_a_close_beside_a_record(self) -> None:
        """One ``(symbol, client id)`` per close beside a record; a lone close is Site B's."""
        lone = PendingClose(symbol=OTHER, entry_bar_time=BAR, generation=0, quantity=QTY)

        plan = reads_needed([record()], [], [order_list()], [close(), lone])

        assert plan.sell_reads == ((SYMBOL, close_sell_id(close())),)


class TestAPartlyExecutedLegFoundAtBoot:
    """M5o P166 (H5, R-OH): U10's shape found by a boot, with the part booked or not yet booked.

    The legs are `EXPIRED` having executed `PART` of `QTY`, as the S4 stop legs did. The remainder
    is `QTY - PART` (0.01310000).
    """

    REMAINDER = QTY - PART

    def _legs(self, *, status: OrderStatus = OrderStatus.EXPIRED) -> list[Order]:
        return [_FILLED_W, leg(SL, status, PART), leg(TP, OrderStatus.EXPIRED)]

    def test_a_terminal_unbooked_partial_leg_is_a_book_part_when_the_base_covers_the_rest(
        self,
    ) -> None:
        """MUTATION: refuse as before (Q11); read the leg's executed quantity as the position's."""
        decision = decide(self._legs(), balances=base(self.REMAINDER))

        assert isinstance(decision, BookPart)
        assert decision.leg is SL
        assert decision.order_id == venue_id(SYMBOL, SL)
        assert decision.executed == PART
        assert decision.base_free == self.REMAINDER
        assert decision.entry_fill_price == FILL
        assert decision.writes_to_venue is False

    def test_a_canceled_partial_leg_is_admitted_too(self) -> None:
        """MUTATION: admit EXPIRED only."""
        decision = decide(self._legs(status=OrderStatus.CANCELED), balances=base(self.REMAINDER))

        assert isinstance(decision, BookPart)

    def test_the_base_must_cover_the_remainder_and_not_the_whole_quantity(self) -> None:
        """Exactly the remainder is enough; a hair under refuses. MUTATION: require `QTY`, or nothing."""
        enough = decide(self._legs(), balances=base(self.REMAINDER))
        short = decide(self._legs(), balances=base(self.REMAINDER - D("0.00000001")))

        assert isinstance(enough, BookPart)
        assert isinstance(short, RefuseBoot)
        assert "below the" in short.reason

    def test_a_booked_leg_restores_with_what_is_left_and_books_nothing_twice(self) -> None:
        """The record already carries the part: `Restore`, base-checked against `quantity - exited`.

        MUTATION: book it again (a `BookPart`); require the whole quantity.
        """
        subject = record().model_copy(
            update={
                "exited_quantity": PART,
                "exited_net_quote": D("100"),
                "booked_exit_order_ids": (venue_id(SYMBOL, SL),),
                "exited_cost": D("100"),
            }
        )

        decision = decide(self._legs(), balances=base(self.REMAINDER), subject=subject)
        short = decide(self._legs(), balances=base(self.REMAINDER / 2), subject=subject)

        assert isinstance(decision, Restore)
        assert isinstance(short, RefuseBoot)

    @pytest.mark.parametrize(
        "orders",
        [
            [_FILLED_W, leg(SL, OrderStatus.PARTIALLY_FILLED, PART), leg(TP, OrderStatus.EXPIRED)],
            [_FILLED_W, leg(SL, OrderStatus.EXPIRED, PART), leg(TP, OrderStatus.EXPIRED, PART)],
            [_FILLED_W, leg(SL, OrderStatus.EXPIRED, PART), leg(TP, OrderStatus.NEW)],
            [_FILLED_W, leg(SL, OrderStatus.EXPIRED, PART), leg(TP, OrderStatus.FILLED, QTY)],
        ],
        ids=["still-live", "both-partial", "sibling-live", "sibling-filled"],
    )
    def test_every_other_partial_shape_still_refuses(self, orders: list[Order]) -> None:
        """H5's HALT at boot: a leg that may execute more, two partial legs, a working sibling.

        MUTATION: drop the terminal test, the one-leg test or the sibling test.
        """
        decision = decide(orders, balances=base(QTY))

        assert isinstance(decision, RefuseBoot)

    def test_cancelled_protection_beside_a_part_already_sold_restores_and_does_not_sell_at_boot(
        self,
    ) -> None:
        """Site A's own partial sale, then a crash: the legs are CANCELED and the record has sold a part.

        The base needed is what is LEFT, and the answer is `Restore` (the executor's candle scan
        sells the remainder), not `RestoreAndClose` (whose synthetic CLOSE would be refused as
        `close_exit_in_progress`). MUTATION: require the whole quantity; keep `RestoreAndClose`.
        """
        subject = record().model_copy(
            update={
                "exited_quantity": PART,
                "exited_net_quote": D("100"),
                "booked_exit_order_ids": ("S1",),
                "exited_cost": D("100"),
            }
        )

        decision = decide([_FILLED_W, *_CANCELLED], balances=base(self.REMAINDER), subject=subject)

        assert isinstance(decision, Restore)

    def test_a_record_that_sold_a_part_beside_a_pending_close_holds_its_symbol(self) -> None:
        """A remainder sale was in flight when the bot died: its quantity no longer matches the record's.

        **OVERTURNED BY R-OH-1 (7), quoted.** Old name `..._beside_a_pending_close_refuses`;
        it asserted `isinstance(decision, RefuseBoot)` and `"does not match" in decision.reason`,
        and its docstring read *"Fail closed, and the release tool is the way out"*. The owner's
        ruling: *"a part-sold record beside a pending close, holds that symbol
        (boot_symbol_blocked, CRITICAL) and does not refuse the boot."* The decision is now
        `HoldSymbol`, it names the symbol, the parts sold and the close, and it is made WITHOUT
        reading the venue (the sell is passed as unread: `sells={}`, which a refusal would have
        answered "was not read").

        MUTATION: compare against the quantity less the parts and let it through; decide after
        matching the list (the unread sell then refuses); return `RefuseBoot`.
        """
        subject = record().model_copy(
            update={
                "exited_quantity": PART,
                "exited_net_quote": D("100"),
                "booked_exit_order_ids": ("S1",),
                "exited_cost": D("100"),
            }
        )
        in_flight = PendingClose(
            symbol=SYMBOL, entry_bar_time=BAR, generation=1, quantity=self.REMAINDER
        )

        decision = one(
            classify(
                [subject],
                [],
                [order_list()],
                [_FILLED_W, *_CANCELLED],
                base(self.REMAINDER),
                FILTERS,
                closes=[in_flight],
                sells={},
            )
        )

        assert type(decision) is HoldSymbol
        assert decision.record == subject
        assert SYMBOL in decision.reason
        assert str(PART) in decision.reason
        assert "pending close" in decision.reason

    def test_a_part_sold_record_beside_a_close_costs_no_venue_read(self) -> None:
        """`reads_needed` skips it: no leg GET, no sell GET, and nothing it could refuse over.

        A record WITHOUT parts beside the same close is read as before (its sell and its legs),
        which is the contrast. MUTATION: drop the skip (the held record spends reads, and a
        failed read would refuse the boot the ruling says must not be refused).
        """
        sold = record().model_copy(
            update={
                "exited_quantity": PART,
                "exited_net_quote": D("100"),
                "booked_exit_order_ids": ("S1",),
                "exited_cost": D("100"),
            }
        )
        close = PendingClose(symbol=SYMBOL, entry_bar_time=BAR, generation=1, quantity=QTY - PART)

        held = reads_needed([sold], [], [order_list()], [close])
        read = reads_needed([record()], [], [order_list()], [close])

        assert held.order_ids == ()
        assert held.sell_reads == ()
        assert held.refusals == ()
        assert len(read.order_ids) == 3
        assert read.sell_reads == ((SYMBOL, close_sell_id(close)),)

    def test_a_part_sold_record_with_no_close_beside_it_is_not_held(self) -> None:
        """The hold is for the close beside it, not for a part sold: without one it restores.

        MUTATION: hold every part-sold record.
        """
        sold = record().model_copy(
            update={
                "exited_quantity": PART,
                "exited_net_quote": D("100"),
                "booked_exit_order_ids": ("S1",),
                "exited_cost": D("100"),
            }
        )

        decision = decide([_FILLED_W, *_CANCELLED], balances=base(self.REMAINDER), subject=sold)

        assert isinstance(decision, Restore)


class TestAPartSoldRecordWhoseRemainderIsDust:
    """M5o P168 (R-OH-2 (2)): sold in parts, remainder below the lot step, legs cancelled.

    The record has sold `QTY - DUST_LEFT` and the account holds `DUST_LEFT` of base, a hair
    under the step (`0.00001000`). It is `CloseDust` and never `Gone` (M5o-208).
    """

    DUST_LEFT = D("0.00000500")

    def _sold(self) -> PositionRecord:
        return record().model_copy(
            update={
                "exited_quantity": QTY - self.DUST_LEFT,
                "exited_net_quote": D("1358"),
                "booked_exit_order_ids": ("S1",),
                "exited_cost": D("1358.26271200"),
            }
        )

    def test_a_sub_step_remainder_is_close_dust_and_never_gone(self) -> None:
        """MUTATION: answer `Gone` (the old rule); close without the cost; carry no reason."""
        decision = decide(
            [_FILLED_W, *_CANCELLED], balances=base(self.DUST_LEFT), subject=self._sold()
        )

        assert type(decision) is CloseDust
        assert decision.dust == self.DUST_LEFT
        assert decision.entry_fill_price == FILL
        assert decision.entry_quote_total == QUOTE
        assert decision.writes_to_venue is False
        assert str(STEP) in decision.reason
        assert "BTC" in decision.reason

    def test_a_record_that_sold_nothing_with_the_same_base_stays_gone(self) -> None:
        """Dust is what is left of an exit; a position that sold nothing is not dust.

        MUTATION: drop the `exited > 0` condition.
        """
        decision = decide([_FILLED_W, *_CANCELLED], balances=base(self.DUST_LEFT))

        assert type(decision) is Gone

    def test_a_part_sold_record_whose_base_is_wholly_gone_is_held_not_gone(self) -> None:
        """Nothing is held to be dust, and who sold the rest is not searched for (R6).

        **OVERTURNED BY R-OH-3 (M5o P170), quoted.** The ruling: *"A part-sold record whose
        remainder base is zero at boot is held for the operator with one CRITICAL, not
        classified Gone."* Old assertion: `assert type(decision) is Gone` (the test was named
        `..._stays_gone`). New: a `HoldSymbol` of kind `part_sold_base_gone`, carrying the
        record, the list and a reason that names the symbol and the quantity sold in parts. The
        subject is unchanged: a part-sold record, no base.

        MUTATION: drop the `total > 0` condition (a `CloseDust` of nothing); answer `Gone`
        again; hold with the pending-close kind.
        """
        subject = self._sold()
        decision = decide([_FILLED_W, *_CANCELLED], balances=[], subject=subject)

        assert type(decision) is HoldSymbol
        assert decision.kind == HOLD_PART_SOLD_BASE_GONE
        assert decision.kind != HOLD_PART_SOLD_BESIDE_CLOSE
        assert decision.record == subject
        assert decision.list_client_order_id == list_client_order_id(SYMBOL, BAR)
        assert decision.writes_to_venue is False
        assert SYMBOL in decision.reason
        assert str(QTY - self.DUST_LEFT) in decision.reason

    def test_a_zero_balance_row_is_held_exactly_as_an_absent_one_is(self) -> None:
        """The venue lists an asset it holds none of with a zero row: the same answer.

        MUTATION: read only an ABSENT balance as no base (a zero row would fall to `Gone`).
        """
        decision = decide([_FILLED_W, *_CANCELLED], balances=base(ZERO), subject=self._sold())

        assert type(decision) is HoldSymbol
        assert decision.kind == HOLD_PART_SOLD_BASE_GONE

    def test_a_record_that_sold_nothing_with_no_base_is_still_gone(self) -> None:
        """The hold is for a record that SOLD A PART: with nothing sold there is nothing to hold.

        MUTATION: drop the `exited > 0` condition (hold every record whose base is gone).
        """
        decision = decide([_FILLED_W, *_CANCELLED], balances=[])

        assert type(decision) is Gone

    def test_a_base_exactly_at_the_step_is_not_dust(self) -> None:
        """The boundary is strict: `total < step`. At the step the remainder can be sold.

        MUTATION: `<=`.
        """
        decision = decide([_FILLED_W, *_CANCELLED], balances=base(STEP), subject=self._sold())

        assert type(decision) is Restore


class TestARecordWithANettedProtectiveQuantity:
    """M5o P170 (H4, R-OI (2)): the working leg rests for what was bought, the protective legs for
    what they were REQUESTED for. G8 of ``docs/RUN_LEDGER.md`` section 130."""

    NETTED = D("0.02300000")

    def _record(self) -> PositionRecord:
        return record().model_copy(update={"protective_quantity": self.NETTED})

    def _netted(self, leg_order: Order) -> Order:
        return leg_order.model_copy(update={"quantity": self.NETTED})

    def _live(self, *, protective: Decimal) -> list[Order]:
        return [
            _FILLED_W,
            leg(SL, OrderStatus.NEW).model_copy(update={"quantity": protective}),
            leg(TP, OrderStatus.PENDING_NEW).model_copy(update={"quantity": protective}),
        ]

    def test_legs_resting_for_the_netted_quantity_restore(self) -> None:
        """MUTATION: compare every leg with `record.quantity` (the netted legs would refuse)."""
        decision = decide(
            self._live(protective=self.NETTED),
            lists=[order_list(status="EXECUTING")],
            subject=self._record(),
        )

        assert type(decision) is Restore

    def test_legs_resting_for_the_whole_quantity_against_a_netted_record_refuse(self) -> None:
        """An OVERSIZED leg is never accepted as protection (R-OI (3)). The reason names both
        quantities so an operator can tell which side is wrong."""
        decision = decide(
            self._live(protective=QTY),
            lists=[order_list(status="EXECUTING")],
            subject=self._record(),
        )

        assert type(decision) is RefuseBoot
        assert str(self.NETTED) in decision.reason
        assert "protective" in decision.reason

    def test_a_record_with_no_netting_still_requires_legs_for_the_whole_quantity(self) -> None:
        """G1: the comparison is what it was. Netted legs against an un-netted record refuse."""
        whole = decide(
            self._live(protective=QTY), lists=[order_list(status="EXECUTING")], subject=record()
        )
        netted = decide(
            self._live(protective=self.NETTED),
            lists=[order_list(status="EXECUTING")],
            subject=record(),
        )

        assert type(whole) is Restore
        assert type(netted) is RefuseBoot

    def test_the_working_leg_is_still_compared_with_the_whole_quantity(self) -> None:
        """MUTATION: compare the working leg with the netted quantity too."""
        short_working = _FILLED_W.model_copy(update={"quantity": self.NETTED})
        legs = [short_working, *self._live(protective=self.NETTED)[1:]]

        decision = decide(legs, lists=[order_list(status="EXECUTING")], subject=self._record())

        assert type(decision) is RefuseBoot


class TestARecordWhoseEntryPaidABaseFee:
    """M5o P171 commit C (R-OI-1 (4)): *"restoration's fills and base needed use held less sold"*.

    Bought 0.02310000 with a base commission of 0.00002310 leaves 0.02307690, floored to the
    0.00001 step at HELD = 0.02307000. A leg that filled all of that exited the whole position,
    and the base a record still needs is held less sold.
    """

    FEE = D("0.00002310")
    HELD = D("0.02307000")

    def _record(self, asset: str = "BTC", **update: object) -> PositionRecord:
        fees = (FeeRecord(amount=self.FEE, asset=asset),)
        return record().model_copy(update={"entry_fees": fees, **update})

    def test_a_protective_leg_that_filled_what_was_held_is_the_whole_exit(self) -> None:
        """MUTATION: compare the leg's executed quantity with `record.quantity` (survey `c10`).

        The stop filled 0.02307 (all the account held); it would read as a partial exit of a
        position bought at 0.0231 and refuse.
        """
        decision = decide(
            [_FILLED_W, leg(SL, OrderStatus.FILLED, self.HELD), leg(TP, OrderStatus.EXPIRED)],
            subject=self._record(),
        )

        assert isinstance(decision, BookExit)
        assert decision.leg is SL

    def test_the_same_leg_against_a_record_with_no_fees_is_not_a_whole_exit(self) -> None:
        """The control: no recorded fees, held is `quantity`, and 0.02307 is a part."""
        decision = decide(
            [_FILLED_W, leg(SL, OrderStatus.FILLED, self.HELD), leg(TP, OrderStatus.EXPIRED)],
            balances=base(QTY - self.HELD),
        )

        assert not isinstance(decision, BookExit)

    def test_a_fee_in_another_asset_does_not_change_held(self) -> None:
        """Only a BASE fee subtracts: a BNB commission leaves held at the executed quantity.

        MUTATION: subtract every fee whatever its asset (survey `c11`).
        """
        decision = decide(
            [_FILLED_W, leg(SL, OrderStatus.FILLED, QTY), leg(TP, OrderStatus.EXPIRED)],
            subject=self._record(asset="BNB"),
        )

        assert isinstance(decision, BookExit)

    def test_cancelled_protection_needs_the_held_base_and_not_the_bought(self) -> None:
        """Free base equal to HELD restores and closes; the same base against no fees does not.

        MUTATION: require `record.quantity` of base (survey `c12`).
        """
        paid = decide([_FILLED_W, *_CANCELLED], balances=base(self.HELD), subject=self._record())
        unpaid = decide([_FILLED_W, *_CANCELLED], balances=base(self.HELD))

        assert isinstance(paid, RestoreAndClose)
        assert paid.base_free == self.HELD
        assert not isinstance(unpaid, RestoreAndClose)

    def test_a_partly_executed_leg_leaves_held_less_the_part_to_sell(self) -> None:
        """The remainder a partial leg leaves is `held - part`, and the base must cover THAT.

        Part 0.01 of held 0.02307 leaves 0.01307; bought less part would be 0.01310, which the
        account does not hold. MUTATION: measure the remainder from `record.quantity`
        (survey `c14b`): the same base then refuses as "below the" remainder.
        """
        remainder = self.HELD - PART
        decision = decide(
            [_FILLED_W, leg(SL, OrderStatus.EXPIRED, PART), leg(TP, OrderStatus.EXPIRED)],
            balances=base(remainder),
            subject=self._record(),
        )

        assert isinstance(decision, BookPart)
        assert decision.base_free == remainder

    def test_a_close_beside_the_record_must_have_sold_held(self) -> None:
        """The close record's quantity is compared with HELD; the bought quantity is a mismatch.

        MUTATION: compare with `record.quantity` (survey `c13`).
        """
        subject = self._record()
        matching = one(
            classify(
                [subject],
                [],
                [order_list()],
                [_FILLED_W, *_CANCELLED],
                base(self.HELD),
                FILTERS,
                closes=[close(self.HELD)],
                sells={close_sell_id(close(self.HELD)): None},
            )
        )
        mismatched = one(
            classify(
                [subject],
                [],
                [order_list()],
                [_FILLED_W, *_CANCELLED],
                base(self.HELD),
                FILTERS,
                closes=[close(QTY)],
                sells={close_sell_id(close(QTY)): None},
            )
        )

        assert isinstance(matching, RestoreAndClose)
        assert isinstance(mismatched, RefuseBoot)
        assert "does not match" in mismatched.reason


class TestTheWriteFlag:
    def test_only_restore_and_close_writes_to_the_venue(self) -> None:
        assert [t for t in DECISION_TYPES if t.writes_to_venue] == [RestoreAndClose]
        # **OVERTURNED BY M5o P166 (H5), quoted.** Old: `len(DECISION_TYPES) == 7`. `BookPart` is
        # the eighth decision, and it implies no venue write (the sale is the executor's).
        # **OVERTURNED AGAIN BY M5o P167 (R-OH-1 (7)), quoted.** Old: `== 8`. `HoldSymbol` is the
        # ninth, and it implies no venue write either: it is decided without the venue.
        # **OVERTURNED AGAIN BY M5o P168 (R-OH-2 (2)), quoted.** Old: `== 9`. `CloseDust` is the
        # tenth, and it implies no venue write: the remainder is below the lot step and is not sold.
        assert len(DECISION_TYPES) == 10


def test_the_live_statuses_agree_with_resolution() -> None:
    """One criterion for "live" in two modules: the classifier's must not drift
    from ``resolve_placement``'s."""
    assert restoration._LIVE_STATUSES == resolution._LIVE_STATUSES
