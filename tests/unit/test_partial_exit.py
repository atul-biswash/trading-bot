"""Tests for the partial-exit ledger operation (M5o P166 C4, rewritten at P167 C3 for R-OH-1 (1)).

``Portfolio.book_partial_exit`` books ONE executed part of an exit, REALISES its figure against its
share of the entry cost, and leaves the rest held; ``Portfolio.close_dust`` closes what is left
when it cannot be sold. **The cost basis is ALLOCATED per part** (charter section 17, R-OH-1 (1)):
a part's share is ``entry cost x part quantity / quantity bought`` quantised UP to ``1E-8``, and
the LAST exit takes the exact remainder, so the parts and the last sum to the whole trade to the
last digit. P166 built the opposite (accumulation); every assertion this file changed under that
ruling is marked ``OVERTURNED`` with the old assertion quoted.

Hermetic and exact: ``Decimal`` assertions on the venue's own exponents, because a result that is
merely close is a bug in a ledger that must match an exchange statement. The S4 case is order
7022204 (BTCUSDT list 243279, ``0.00387000`` of ``0.02327000`` executed): its quantities and its
entry limit are the record's, and its fill prices are INVENTED, because the capture holds no fill
price for a leg that expired short. Fixtures A to D are section 110 of ``docs/RUN_LEDGER.md``,
worked by hand BEFORE this file existed.

Each test names the mutation it exists for.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal

import pytest

from trading_bot.core.enums import EntrySettlementState, PositionSide, ProtectionState
from trading_bot.core.exceptions import FeeUnresolvableError, PositionNotHeldError
from trading_bot.core.models import (
    EntrySettlement,
    Fee,
    PendingBooking,
    PendingPart,
    Position,
    SaleSettlement,
)
from trading_bot.core.portfolio import PartialExitBooking, Portfolio

D = Decimal
SYMBOL = "BTCUSDT"
NOW = datetime(2026, 10, 26, 0, 51, 1, tzinfo=timezone.utc)
BAR = datetime(2026, 10, 26, 0, 23, 59, 999000, tzinfo=timezone.utc)

#: Order 7022204's quantities (docs/NEXT_MILESTONE.md U10, the sixth Testnet case).
QTY = D("0.02327000")
PART = D("0.00387000")
REST = D("0.01940000")
#: The entry's own quote total: 0.02327 x the requested limit 80200.12, at the venue's exponent.
ENTRY_TOTAL = D("1866.25679240")
ENTRY_FILL = D("80200.12")
#: INVENTED fill figures for the two sales (the capture holds none for the expired leg).
PART_TOTAL = D("303.40800000")
PART_FEE = Fee(amount=D("0.30340800"), asset="USDT")
REST_TOTAL = D("1519.99970000")
REST_FEE = Fee(amount=D("1.51999970"), asset="USDT")
PART_NET = D("303.10459200")
#: 1866.2567924 x 0.00387 / 0.02327, which happens to divide exactly at 1E-8.
PART_COST = D("310.37446440")
#: The part's own realised figure and the last exit's, worked by hand: 303.104592 - 310.3744644
#: and 1519.9997 - 1.5199997 - (1866.2567924 - 310.3744644).
PART_REALISED = D("-7.26987240")
LAST_REALISED = D("-37.40262770")
#: Their sum, and P166's accumulated figure for the same trade: unchanged to the last digit.
REALISED = D("-44.67250010")


def _position(
    *,
    quantity: Decimal = QTY,
    entry_fill: Decimal | None = ENTRY_FILL,
    entry_total: Decimal | None = ENTRY_TOTAL,
    side: PositionSide = PositionSide.LONG,
) -> Position:
    return Position(
        symbol=SYMBOL,
        side=side,
        quantity=quantity,
        entry_price=D("80200.12"),
        entry_fill_price=entry_fill,
        entry_quote_total=entry_total,
        entry_bar_time=BAR,
        protection=ProtectionState.ACTIVE,
        opened_at=BAR,
        last_reconciled_at=BAR,
    )


def _portfolio(position: Position | None = None, *, free: str = "1000") -> Portfolio:
    return Portfolio(free_quote=D(free), positions={SYMBOL: position or _position()})


def _book_part(portfolio: Portfolio, **overrides: object) -> PartialExitBooking:
    arguments: dict[str, object] = {
        "order_id": "7022204",
        "quantity": PART,
        "quote_total": PART_TOTAL,
        "fee": PART_FEE,
        "now": NOW,
    }
    arguments.update(overrides)
    return portfolio.book_partial_exit(SYMBOL, **arguments)  # type: ignore[arg-type]


def _hand_position(quantity: str, total: str, *, fill: str) -> Position:
    """A position bought for ``total`` at ``fill``, as fixtures A, B and D are worked by hand."""
    return _position(quantity=D(quantity), entry_fill=D(fill), entry_total=D(total))


def _hand_part(
    portfolio: Portfolio, order_id: str, quantity: str, total: str, fee: str
) -> PartialExitBooking:
    return _book_part(
        portfolio,
        order_id=order_id,
        quantity=D(quantity),
        quote_total=D(total),
        fee=Fee(amount=D(fee), asset="USDT"),
    )


class TestBookingAPart:
    def test_a_part_credits_its_net_realises_its_figure_and_reduces_the_quantity(self) -> None:
        """Every effect of the one operation, on the S4 shape.

        **OVERTURNED BY R-OH-1 (1), quoted.** Old: `test_a_part_credits_its_net_proceeds_
        reduces_the_quantity_and_books_no_realised` asserted `portfolio.realised_today(NOW) ==
        D("0")` and returned `net` bare. The part now realises `net - share`.

        MUTATION: skip the credit; credit the gross total; reduce the quantity by anything
        but the part; book no realised figure (P166's accumulation); realise the net without
        the cost share; leave `protection` alone.
        """
        portfolio = _portfolio()

        booking = _book_part(portfolio)

        position = portfolio.positions[SYMBOL]
        assert booking == PartialExitBooking(net=PART_NET, cost=PART_COST, realised=PART_REALISED)
        assert portfolio.free_quote == D("1000") + PART_NET
        assert position.quantity == REST
        assert position.exited_quantity == PART
        assert position.exited_net_quote == PART_NET
        assert position.exited_cost == PART_COST
        assert position.booked_exit_order_ids == ("7022204",)
        assert position.protection is ProtectionState.UNKNOWN
        assert portfolio.realised_today(NOW) == PART_REALISED
        assert portfolio.ledger is not None and portfolio.ledger.trades_count == 1
        # The entry's own total is untouched: the share is recorded beside it, never subtracted.
        assert position.entry_quote_total == ENTRY_TOTAL

    def test_the_boots_ledger_only_part_credits_nothing_and_writes_the_rest(self) -> None:
        """`credit=False`: `free_quote` was seeded after the fill, so crediting would double it.

        The realised figure is booked either way: the day's loss is a fact whether or not the
        cash was already in the balance. MUTATION: ignore the flag (the part is counted twice, as
        `M5l-108` names for a whole exit); skip the position or ledger writes when not crediting.
        """
        portfolio = _portfolio()

        booking = _book_part(portfolio, credit=False)

        position = portfolio.positions[SYMBOL]
        assert booking.net == PART_NET
        assert portfolio.free_quote == D("1000")
        assert position.quantity == REST
        assert position.exited_net_quote == PART_NET
        assert position.exited_cost == PART_COST
        assert position.booked_exit_order_ids == ("7022204",)
        assert portfolio.realised_today(NOW) == PART_REALISED

    def test_a_second_part_accumulates_by_addition(self) -> None:
        """Two parts: quantities fall by each; proceeds, cost and ids accumulate; each realises its own.

        The second share is of the quantity BOUGHT (0.02327), not of what was left: 1866.2567924 x
        0.005 / 0.02327 = 401.0006. MUTATION: replace the accumulation with an assignment (the
        first part is forgotten); divide by the remaining quantity (the second share is too large).
        """
        portfolio = _portfolio()
        _book_part(portfolio)

        second = _hand_part(portfolio, "9001", "0.00500000", "400.00000000", "0.40000000")

        position = portfolio.positions[SYMBOL]
        assert second == PartialExitBooking(
            net=D("399.60000000"), cost=D("401.00060000"), realised=D("-1.40060000")
        )
        assert position.quantity == D("0.01440000")
        assert position.exited_quantity == D("0.00887000")
        assert position.exited_net_quote == D("702.70459200")
        assert position.exited_cost == D("711.37506440")
        assert position.booked_exit_order_ids == ("7022204", "9001")
        assert portfolio.free_quote == D("1000") + D("702.70459200")
        assert portfolio.realised_today(NOW) == PART_REALISED + D("-1.40060000")

    def test_the_share_is_rounded_up_and_the_last_exit_gives_it_back(self) -> None:
        """FIXTURE B: a share that does not divide. Entry 1000 for 0.03, three equal parts of 0.01.

        Each share is 333.333... quantised UP to 333.33333334; the last takes the exact remainder
        1000 - 666.66666668 = 333.33333332. Realised: -3.66333334, +6.32666666, +1.33166668, which
        sum to +3.99500000, the whole trade (1005 - 1.005 - 1000). MUTATION: round DOWN or half-up
        (the first two shares are 333.33333333 and the sum is still exact, but the part realises a
        figure one quantum too generous); let the last exit take a quotient (the sum drifts).
        """
        portfolio = _portfolio(_hand_position("0.03000000", "1000.00000000", fill="33333.33333333"))

        first = _hand_part(portfolio, "A", "0.01000000", "330.00000000", "0.33000000")
        second = _hand_part(portfolio, "B", "0.01000000", "340.00000000", "0.34000000")
        last = portfolio.close_position(
            SYMBOL,
            exit_quote_total=D("335.00000000"),
            now=NOW,
            fee=Fee(amount=D("0.33500000"), asset="USDT"),
        )

        assert first.cost == D("333.33333334")
        assert second.cost == D("333.33333334")
        assert first.realised == D("-3.66333334")
        assert second.realised == D("6.32666666")
        assert last == D("1.33166668")
        assert first.realised + second.realised + last == D("3.99500000")
        assert portfolio.realised_today(NOW) == D("3.99500000")

    def test_two_parts_and_a_remainder_sum_to_the_whole_trade(self) -> None:
        """FIXTURE A: entry 0.03 for 2400, parts of 0.01 and 0.007, the remainder 0.013.

        Shares 800 and 560 divide exactly, so the remainder takes 2400 - 1360 = 1040. Realised
        -20.78, -14.546 and -40.9001; sum -76.2261, and the whole trade is
        (780 + 546 + 1000.1) - (0.78 + 0.546 + 1.0001) - 2400 = -76.2261.
        MUTATION: charge the remainder the whole entry cost (the parts' cost is counted twice).
        """
        portfolio = _portfolio(_hand_position("0.03000000", "2400.00000000", fill="80000"))

        first = _hand_part(portfolio, "A1", "0.01000000", "780.00000000", "0.78000000")
        second = _hand_part(portfolio, "A2", "0.00700000", "546.00000000", "0.54600000")
        last = portfolio.close_position(
            SYMBOL,
            exit_quote_total=D("1000.10000000"),
            now=NOW,
            fee=Fee(amount=D("1.00010000"), asset="USDT"),
        )

        assert (first.cost, second.cost) == (D("800.00000000"), D("560.00000000"))
        assert (first.realised, second.realised, last) == (
            D("-20.78000000"),
            D("-14.54600000"),
            D("-40.90010000"),
        )
        assert first.realised + second.realised + last == D("-76.22610000")

    def test_the_daily_loss_input_includes_a_part_before_the_remainder_sells(self) -> None:
        """FIXTURE C: `realised_today` after part one, before part two, before the remainder.

        R-OH-1 (1)'s reason, verbatim: *"so the daily-loss limit never sees a realised loss later
        than it occurred"*. Under P166's accumulation all three reads were 0 until the close.
        MUTATION: book no realised figure for a part; book it at the close only.
        """
        portfolio = _portfolio(_hand_position("0.03000000", "2400.00000000", fill="80000"))
        assert portfolio.realised_today(NOW) == D("0")

        _hand_part(portfolio, "A1", "0.01000000", "780.00000000", "0.78000000")
        after_one = portfolio.realised_today(NOW)
        _hand_part(portfolio, "A2", "0.00700000", "546.00000000", "0.54600000")
        after_two = portfolio.realised_today(NOW)
        portfolio.close_position(
            SYMBOL,
            exit_quote_total=D("1000.10000000"),
            now=NOW,
            fee=Fee(amount=D("1.00010000"), asset="USDT"),
        )

        assert after_one == D("-20.78000000")
        assert after_two == D("-35.32600000")
        assert portfolio.realised_today(NOW) == D("-76.22610000")

    def test_a_share_never_exceeds_the_cost_the_parts_have_not_been_given(self) -> None:
        """The clamp: a cost of one quantum split in thirds gives the first part all of it.

        Entry 1E-8 for 3 units, parts of 1 and 1: each share is ceil(3.3E-9) = 1E-8, but only
        1E-8 exists, so the second part is given 0 and the last exit's remainder is 0 and not
        negative. MUTATION: drop the `min(..., left)`.
        """
        portfolio = _portfolio(_hand_position("3", "0.00000001", fill="0.00000000333333333"))

        first = _hand_part(portfolio, "A", "1", "5.00000000", "0.00000000")
        second = _hand_part(portfolio, "B", "1", "5.00000000", "0.00000000")

        assert first.cost == D("0.00000001")
        assert second.cost == D("0")
        assert portfolio.positions[SYMBOL].exited_cost == D("0.00000001")


class TestRefusalsLeaveTheLedgerUntouched:
    @pytest.mark.parametrize(
        ("overrides", "error"),
        [
            ({"fee": Fee(amount=D("0.001"), asset="BNB")}, FeeUnresolvableError),
            ({"order_id": "already"}, ValueError),
            ({"quantity": D("0")}, ValueError),
            ({"quantity": QTY}, ValueError),
            ({"quantity": D("0.03")}, ValueError),
            ({"quote_total": D("0.30340800")}, ValueError),
            ({"now": datetime(2026, 10, 26, 0, 51, 1)}, ValueError),
        ],
        ids=[
            "fee-in-another-asset",
            "order-already-booked",
            "zero-part",
            "the-whole-position",
            "more-than-held",
            "total-not-above-the-fee",
            "a-naive-time",
        ],
    )
    def test_a_refused_part_writes_nothing(
        self, overrides: dict[str, object], error: type[Exception]
    ) -> None:
        """Each refusal raises BEFORE any write, so nothing is half applied, the ledger included.

        MUTATION: drop any one guard (the matching row then books); or credit or accrue before
        the guards run (the ledger moves on a refusal).
        """
        position = _position()
        position.booked_exit_order_ids = ("already",)
        portfolio = _portfolio(position)
        before = (
            portfolio.free_quote,
            position.quantity,
            position.exited_net_quote,
            position.exited_cost,
        )

        with pytest.raises(error):
            _book_part(portfolio, **overrides)

        assert (
            portfolio.free_quote,
            position.quantity,
            position.exited_net_quote,
            position.exited_cost,
        ) == before
        assert portfolio.ledger is None
        assert position.booked_exit_order_ids == ("already",)
        assert position.protection is ProtectionState.ACTIVE

    def test_a_part_with_an_unknown_cost_basis_is_booked_pending_and_not_refused(self) -> None:
        """R-OH-2 (1): the cash and the quantity are booked, the realised figure waits.

        **OVERTURNED BY R-OH-2 (1), quoted.** P167's `test_a_part_with_an_unknown_cost_basis_is_
        refused_and_not_booked_as_cash` raised `ValueError, match="cost basis"` and asserted
        `free_quote == 1000`, `quantity == QTY`, no booked order id and `ledger is None`. The
        owner's ruling: *"A part whose entry cost is unknown becomes a pending part-booking
        carrying the leg's fills."* Now the balance rises by the net, the quantity falls by the
        part, the order is recorded and the figure is NOT booked.

        MUTATION: refuse as before; book a realised figure of the whole net (a part with no cost
        realised as pure profit); leave the quantity (the remainder is then sold twice).
        """
        position = _position(entry_fill=None, entry_total=None)
        portfolio = _portfolio(position)

        booking = _book_part(portfolio)

        assert booking.pending
        assert (booking.net, booking.cost, booking.realised) == (PART_NET, None, None)
        assert portfolio.free_quote == D("1000") + PART_NET
        assert position.quantity == REST
        assert position.exited_quantity == PART
        assert position.exited_net_quote == PART_NET
        assert position.exited_cost == D("0")
        assert position.booked_exit_order_ids == ("7022204",)
        assert position.pending_parts == (
            PendingPart(order_id="7022204", quantity=PART, net_quote=PART_NET),
        )
        assert position.protection is ProtectionState.UNKNOWN
        assert portfolio.ledger is None
        assert portfolio.realised_today(NOW) == D("0")

    def test_a_symbol_not_held_and_a_short_are_refused(self) -> None:
        """MUTATION: drop the held guard (an AttributeError instead); drop the long-only guard."""
        with pytest.raises(PositionNotHeldError):
            Portfolio(free_quote=D("1")).book_partial_exit(
                SYMBOL,
                order_id="1",
                quantity=PART,
                quote_total=PART_TOTAL,
                fee=PART_FEE,
                now=NOW,
            )
        short = _portfolio(_position(side=PositionSide.SHORT))
        with pytest.raises(ValueError, match="not long"):
            _book_part(short)


def _pending_entry_position() -> Position:
    """FIXTURE H5c-1's position: 0.03 BTC bought, the entry's fills unread, so the cost unknown."""
    return Position(
        symbol=SYMBOL,
        side=PositionSide.LONG,
        quantity=D("0.03000000"),
        entry_price=D("80000"),
        entry_settlement=EntrySettlementState.PENDING_SETTLEMENT,
        entry_bar_time=BAR,
        protection=ProtectionState.ACTIVE,
        opened_at=BAR,
        last_reconciled_at=BAR,
    )


def _entry_settles(portfolio: Portfolio) -> None:
    """The entry's fills read: 0.03 for 2400, a zero commission in each asset (invented shape)."""
    portfolio.complete_entry_settlement(
        SYMBOL,
        EntrySettlement(
            order_id="E1",
            quantity=D("0.03000000"),
            quote_quantity=D("2400.00000000"),
            price=D("80000.00000000"),
            fees=(Fee(amount=D("0E-8"), asset="BTC"), Fee(amount=D("0E-8"), asset="USDT")),
            filled_at=NOW,
            fill_count=1,
        ),
    )


class TestAPartSoldWithNoCostIsPendingUntilTheEntrySettles:
    """R-OH-2 (1), M5o P168: FIXTURES H5c-1 and H5c-2 of section 115, worked by hand."""

    def test_the_entry_settling_completes_the_pending_part(self) -> None:
        """H5c-2. A 0.01 part (net 779.22) sold while the cost was unknown; the entry then settles.

        `complete_entry_settlement` must accept a settlement of the quantity BOUGHT (0.03) though
        the position now holds 0.02; the part then books share 2400 x 0.01 / 0.03 = 800, realised
        -20.78, on the day of completion. MUTATION: compare the settlement with `quantity` (the
        settlement is refused and the part waits for ever); complete nothing; drop the part from
        the list without costing it.
        """
        portfolio = _portfolio(_pending_entry_position())
        _hand_part(portfolio, "A1", "0.01000000", "780.00000000", "0.78000000")
        position = portfolio.positions[SYMBOL]
        assert portfolio.realised_today(NOW) == D("0")

        _entry_settles(portfolio)
        done = portfolio.complete_pending_parts(SYMBOL, now=NOW)

        assert done == (
            PartialExitBooking(
                net=D("779.22000000"), cost=D("800.00000000"), realised=D("-20.78000000")
            ),
        )
        assert position.pending_parts == ()
        assert position.exited_cost == D("800.00000000")
        assert position.quantity == D("0.02000000")
        assert portfolio.realised_today(NOW) == D("-20.78000000")

    def test_the_whole_trade_books_exactly_through_a_pending_part_and_a_pending_booking(
        self,
    ) -> None:
        """H5c-1. The part, then the remainder's sale recorded as a pending booking, then the entry.

        Part 0.01 for 780 (fee 0.78): the balance rises by 779.22 and nothing is realised.
        Remainder 0.02 for 1600 (fee 1.6): a pending booking (R-OG). The entry settles at 2400:
        the part books -20.78, the pending booking -1.6, the balance rises by 1598.4, and the trade
        is -22.38 = (780 + 1600) - (0.78 + 1.6) - 2400. MUTATION: complete the booking before the
        part (the booking then takes the whole 2400 as its cost: -800 + ...); drop the parts from
        `complete_pending_booking`.
        """
        portfolio = _portfolio(_pending_entry_position())
        _hand_part(portfolio, "A1", "0.01000000", "780.00000000", "0.78000000")
        assert portfolio.free_quote == D("1779.22000000")
        portfolio.record_pending_booking(
            SYMBOL,
            PendingBooking(
                order_id="S1",
                quantity=D("0.02000000"),
                quote_total=D("1600.00000000"),
                total_source="venue",
                settlement=SaleSettlement(
                    fee=Fee(amount=D("1.60000000"), asset="USDT"), filled_at=NOW, fill_count=1
                ),
            ),
        )
        assert portfolio.realised_today(NOW) == D("0")

        _entry_settles(portfolio)
        realised = portfolio.complete_pending_booking(SYMBOL, now=NOW)

        assert realised == D("-1.60000000")
        assert portfolio.realised_today(NOW) == D("-22.38000000")
        assert portfolio.free_quote == D("1779.22000000") + D("1598.40000000")
        assert SYMBOL not in portfolio.positions

    def test_a_close_completes_the_pending_parts_first(self) -> None:
        """A caller that settled the entry and closed without completing the parts books them anyway.

        MUTATION: drop `_complete_parts` from `close_position` (the last exit then takes the
        WHOLE entry cost: -1.6 - 800 = -801.6, and the part's share is never booked).
        """
        portfolio = _portfolio(_pending_entry_position())
        _hand_part(portfolio, "A1", "0.01000000", "780.00000000", "0.78000000")
        _entry_settles(portfolio)

        last = portfolio.close_position(
            SYMBOL,
            exit_quote_total=D("1600.00000000"),
            now=NOW,
            fee=Fee(amount=D("1.60000000"), asset="USDT"),
        )

        assert last == D("-1.60000000")
        assert portfolio.realised_today(NOW) == D("-22.38000000")

    def test_pending_parts_complete_in_the_order_they_were_sold(self) -> None:
        """Two pending parts, 0.01 then 0.007: shares 800 and 560, realised -20.78 and -14.546.

        MUTATION: complete in reverse (the clamp does not bind here, so only the figures show it
        for a share that does not divide; this fixture's divide exactly and the ORDER is shown by
        the pending list emptying oldest first).
        """
        portfolio = _portfolio(_pending_entry_position())
        _hand_part(portfolio, "A1", "0.01000000", "780.00000000", "0.78000000")
        _hand_part(portfolio, "A2", "0.00700000", "546.00000000", "0.54600000")
        _entry_settles(portfolio)

        done = portfolio.complete_pending_parts(SYMBOL, now=NOW)

        assert [(d.cost, d.realised) for d in done] == [
            (D("800.00000000"), D("-20.78000000")),
            (D("560.00000000"), D("-14.54600000")),
        ]
        assert portfolio.positions[SYMBOL].exited_cost == D("1360.00000000")
        assert portfolio.realised_today(NOW) == D("-35.32600000")

    def test_pending_parts_are_refused_while_the_cost_is_unknown_and_nothing_is_written(
        self,
    ) -> None:
        """No cost, no figure: the completion raises BEFORE any write, a dust close is refused too.

        MUTATION: complete with a cost of zero (every part realised as pure profit).
        """
        portfolio = _portfolio(_pending_entry_position())
        _hand_part(portfolio, "A1", "0.01000000", "780.00000000", "0.78000000")
        position = portfolio.positions[SYMBOL]

        with pytest.raises(ValueError, match="cost basis"):
            portfolio.complete_pending_parts(SYMBOL, now=NOW)
        with pytest.raises(ValueError, match="cost basis"):
            portfolio.close_dust(SYMBOL, now=NOW)
        with pytest.raises(PositionNotHeldError):
            portfolio.complete_pending_parts("ETHUSDT", now=NOW)

        assert len(position.pending_parts) == 1
        assert position.exited_cost == D("0")
        assert portfolio.ledger is None


class TestTheLastExitCarriesTheParts:
    def test_close_position_books_the_remainders_share_and_the_trade_sums(self) -> None:
        """A part then the remainder: the last exit realises its own share, and the sum is the trade.

        **OVERTURNED BY R-OH-1 (1), quoted.** Old: `pnl == REALISED` (-44.67250010) at the close,
        the whole trade booked once. Now the close books -37.40262770 and the part booked
        -7.26987240 when it happened; they sum to the same -44.67250010. The credit at the close
        is the FINAL sale's alone. MUTATION: charge the whole entry cost at the close; add
        `exited_net_quote` back in (the part's proceeds are counted twice); credit the parts
        again at the close.
        """
        portfolio = _portfolio()
        _book_part(portfolio)

        pnl = portfolio.close_position(SYMBOL, exit_quote_total=REST_TOTAL, now=NOW, fee=REST_FEE)

        assert pnl == LAST_REALISED
        assert str(pnl) == "-37.40262770"
        assert portfolio.free_quote == D("1000") + PART_NET + D("1518.47970030")
        assert portfolio.realised_today(NOW) == REALISED
        assert str(portfolio.realised_today(NOW)) == "-44.67250010"
        assert SYMBOL not in portfolio.positions

    def test_the_fallback_entry_term_spans_the_remainder_and_the_parts(self) -> None:
        """With no `entry_quote_total` the entry cost is the fill price x what was BOUGHT.

        The share and the last exit's remainder both use that cost, so the trade still sums to
        `final - fee + net - 80200.12 x 0.02327`. MUTATION: multiply by the remaining quantity
        only (the part's cost is dropped).
        """
        position = _position(entry_total=None, entry_fill=D("80200.12"))
        portfolio = _portfolio(position)
        part = _book_part(portfolio)

        pnl = portfolio.close_position(SYMBOL, exit_quote_total=REST_TOTAL, now=NOW, fee=REST_FEE)

        assert part.cost == (D("80200.12") * QTY * PART / QTY).quantize(
            D("1E-8"), rounding=ROUND_CEILING
        )
        assert part.realised + pnl == (
            REST_TOTAL - REST_FEE.amount + PART_NET - D("80200.12") * QTY
        )

    def test_the_unit_price_limb_refuses_a_position_that_has_exited_in_parts(self) -> None:
        """`exit_price` prices the whole current quantity at one price and has no term for the parts.

        MUTATION: drop the guard (the parts' cost is silently dropped from realised).
        """
        portfolio = _portfolio()
        _book_part(portfolio)
        before = portfolio.free_quote

        with pytest.raises(ValueError, match="already sold"):
            portfolio.close_position(SYMBOL, exit_price=D("78000"), now=NOW, fee=REST_FEE)

        assert portfolio.free_quote == before
        assert SYMBOL in portfolio.positions

    def test_the_ledger_only_booking_paths_carry_the_parts_too(self) -> None:
        """`complete_pending_booking` (restored, in balance) and `book_restored_exit` agree.

        Each takes the exact remainder of the entry cost, -37.40262770, with the part's share on
        the position. MUTATION: apply the parts in `close_position` only, not in
        `_realised_from_total`.
        """
        position = _position()
        position.record_partial_exit(
            order_id="7022204", quantity=PART, net_quote=PART_NET, cost=PART_COST
        )
        booking = PendingBooking(
            order_id="9100",
            quantity=REST,
            quote_total=REST_TOTAL,
            total_source="venue",
            settlement=SaleSettlement(fee=REST_FEE, filled_at=NOW, fill_count=1),
        )
        position.pending_booking = booking
        position.pending_booking_in_balance = True
        owed = _portfolio(position)

        pnl = owed.complete_pending_booking(SYMBOL, now=NOW)

        assert pnl == LAST_REALISED
        assert owed.free_quote == D("1000")  # in balance already: ledger only

        restored = Portfolio(free_quote=D("1000"))
        gone = _position()
        gone.record_partial_exit(
            order_id="7022204", quantity=PART, net_quote=PART_NET, cost=PART_COST
        )
        assert (
            restored.book_restored_exit(
                gone, exit_quote_total=REST_TOTAL, fee=REST_FEE, filled_at=NOW
            )
            == LAST_REALISED
        )


_LATCH_MARKS = {SYMBOL: D("78000")}


class TestTheEntryLatchHoldsWhileTheRemainderIsUnsoldAndClearsAfter:
    """R-OH step (d): `committed_risk_unknown` holds for a part-exited position, then clears.

    The risk manager refuses every entry while committed risk has an uncomputable position, and a
    position is uncomputable while its protection is untrusted. Booking a part writes `UNKNOWN`
    (the legs are terminal and nothing rests for the remainder); the latch therefore holds until
    the position leaves the portfolio, by the final sale or by the dust close. MUTATION: leave
    `protection` alone in `record_partial_exit` (the latch would not hold: a trusted position with
    a stop that no longer rests); fail to delete on the close (the latch would never clear).
    """

    def _trusted(self) -> Portfolio:
        position = _position()
        position.protection = ProtectionState.ACTIVE
        position.stop_loss = D("78596.12")  # a resting stop, so committed risk is computable
        return Portfolio(free_quote=D("1000"), positions={SYMBOL: position})

    def test_the_latch_is_off_before_a_part_holds_after_it_and_clears_on_the_final_sale(
        self,
    ) -> None:
        portfolio = self._trusted()
        assert portfolio.committed_risk(_LATCH_MARKS)[1] == 0

        _book_part(portfolio)
        assert portfolio.committed_risk(_LATCH_MARKS)[1] == 1  # the latch: entries refused

        portfolio.close_position(SYMBOL, exit_quote_total=REST_TOTAL, now=NOW, fee=REST_FEE)
        assert portfolio.committed_risk(_LATCH_MARKS)[1] == 0  # cleared

    def test_the_latch_clears_on_the_dust_close_too(self) -> None:
        portfolio = self._trusted()
        _book_part(portfolio, quantity=D("0.02325000"))
        assert portfolio.committed_risk(_LATCH_MARKS)[1] == 1

        portfolio.close_dust(SYMBOL, now=NOW)

        assert portfolio.committed_risk(_LATCH_MARKS)[1] == 0


class TestDust:
    def _after_a_part(self, **kwargs: object) -> Portfolio:
        position = _position(**kwargs)  # type: ignore[arg-type]
        portfolio = _portfolio(position)
        _book_part(portfolio)
        return portfolio

    def test_dust_closes_with_the_remainders_share_of_the_entry_cost_and_credits_nothing(
        self,
    ) -> None:
        """No trade is invented: realised is the exact remainder of the entry cost, negated.

        **OVERTURNED BY R-OH-1 (1), quoted.** Old: `pnl == D("303.10459200") - ENTRY_TOTAL`
        (-1563.15220040), the parts' proceeds netted at the close. The part booked its own
        -7.26987240 when it happened, so the dust close books -(1866.2567924 - 310.3744644) =
        -1555.88232800, and the two sum to the same -1563.1522004. MUTATION: credit anything;
        charge the whole entry cost; leave the position held.
        """
        portfolio = self._after_a_part()
        free = portfolio.free_quote

        pnl = portfolio.close_dust(SYMBOL, now=NOW)

        assert pnl == D("-1555.88232800")
        assert portfolio.free_quote == free
        assert portfolio.realised_today(NOW) == PART_REALISED + pnl
        assert PART_REALISED + pnl == D("-1563.15220040")
        assert SYMBOL not in portfolio.positions

    def test_a_dust_close_after_a_part_realises_each_in_turn(self) -> None:
        """FIXTURE D: entry 0.03 for 2400; a part of 0.029995 sold for 2399.6 (fee 2.3996), dust 0.000005.

        The share is 2400 x 0.029995 / 0.03 = 2399.6 exactly, so the part realises -2.3996; the
        dust close takes the exact remainder 0.4 and realises -0.4; the sum is -2.7996.
        MUTATION: close the dust against the whole entry cost (-2400 + ...).
        """
        portfolio = _portfolio(_hand_position("0.03000000", "2400.00000000", fill="80000"))

        part = _hand_part(portfolio, "D1", "0.02999500", "2399.60000000", "2.39960000")
        dust = portfolio.close_dust(SYMBOL, now=NOW)

        assert part.cost == D("2399.60000000")
        assert part.realised == D("-2.39960000")
        assert dust == D("-0.40000000")
        assert part.realised + dust == D("-2.79960000")
        assert portfolio.realised_today(NOW) == D("-2.79960000")

    def test_a_position_that_sold_nothing_is_not_dust(self) -> None:
        """MUTATION: drop the `exited_quantity` guard (any small position could be written off)."""
        portfolio = _portfolio()

        with pytest.raises(ValueError, match="sold nothing"):
            portfolio.close_dust(SYMBOL, now=NOW)

        assert SYMBOL in portfolio.positions

    def test_dust_with_an_unknown_cost_basis_is_refused_and_the_position_stays(self) -> None:
        """A position whose basis was lost AFTER a part (a restored record, say) cannot be closed.

        The part is written directly because `book_partial_exit` now refuses to book one without
        the basis. MUTATION: close without the basis (the dust is written off against an unknown
        entry).
        """
        position = _position(entry_fill=None, entry_total=None)
        position.record_partial_exit(
            order_id="7022204", quantity=PART, net_quote=PART_NET, cost=PART_COST
        )
        portfolio = _portfolio(position)

        with pytest.raises(ValueError, match="cost basis"):
            portfolio.close_dust(SYMBOL, now=NOW)

        assert SYMBOL in portfolio.positions
        assert portfolio.realised_today(NOW) == D("0")

    def test_dust_refuses_a_naive_time_and_a_symbol_not_held(self) -> None:
        """MUTATION: drop either guard."""
        portfolio = self._after_a_part()
        with pytest.raises(ValueError, match="timezone-aware"):
            portfolio.close_dust(SYMBOL, now=datetime(2026, 10, 26, 1, 0))
        with pytest.raises(PositionNotHeldError):
            portfolio.close_dust("ETHUSDT", now=NOW)
        assert SYMBOL in portfolio.positions
