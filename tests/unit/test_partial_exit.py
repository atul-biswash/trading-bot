"""Tests for the partial-exit ledger operation (M5o P166 C4, R-OH (1) and (3)).

``Portfolio.book_partial_exit`` books ONE executed part of an exit and leaves the rest held;
``Portfolio.close_dust`` closes what is left when it cannot be sold. The cost basis is
ACCUMULATED (charter section 16, reading 4): the whole entry cost stays on the position, the
parts' net proceeds are summed by addition, and the realised figure is booked once, at the
last exit, so no quotient reaches the ledger.

Hermetic and exact: ``Decimal`` assertions on the venue's own exponents, because a result that
is merely close is a bug in a ledger that must match an exchange statement. The S4 case is
order 7022204 (BTCUSDT list 243279, ``0.00387000`` of ``0.02327000`` executed): its quantities
and its entry limit are the record's, and its fill prices are INVENTED, because the capture
holds no fill price for a leg that expired short.

Each test names the mutation it exists for.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from trading_bot.core.enums import PositionSide, ProtectionState
from trading_bot.core.exceptions import FeeUnresolvableError, PositionNotHeldError
from trading_bot.core.models import Fee, PendingBooking, Position, SaleSettlement
from trading_bot.core.portfolio import Portfolio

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
#: 1519.99970000 - 1.51999970 + (303.40800000 - 0.30340800) - 1866.25679240.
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


def _book_part(portfolio: Portfolio, **overrides: object) -> Decimal:
    arguments: dict[str, object] = {
        "order_id": "7022204",
        "quantity": PART,
        "quote_total": PART_TOTAL,
        "fee": PART_FEE,
    }
    arguments.update(overrides)
    return portfolio.book_partial_exit(SYMBOL, **arguments)  # type: ignore[arg-type]


class TestBookingAPart:
    def test_a_part_credits_its_net_proceeds_reduces_the_quantity_and_books_no_realised(
        self,
    ) -> None:
        """Every effect of the one operation, on the S4 shape.

        MUTATION: skip the credit; credit the gross total; reduce the quantity by anything
        but the part; accrue realised P&L here (the realised figure waits for the last exit);
        leave `protection` alone.
        """
        portfolio = _portfolio()

        net = _book_part(portfolio)

        position = portfolio.positions[SYMBOL]
        assert net == D("303.10459200")
        assert portfolio.free_quote == D("1000") + D("303.10459200")
        assert position.quantity == REST
        assert position.exited_quantity == PART
        assert position.exited_net_quote == D("303.10459200")
        assert position.booked_exit_order_ids == ("7022204",)
        assert position.protection is ProtectionState.UNKNOWN
        assert portfolio.realised_today(NOW) == D("0")
        # The whole entry cost is untouched: the basis is ACCUMULATED, never allocated.
        assert position.entry_quote_total == ENTRY_TOTAL

    def test_the_boots_ledger_only_part_credits_nothing_and_writes_the_rest(self) -> None:
        """`credit=False`: `free_quote` was seeded after the fill, so crediting would double it.

        MUTATION: ignore the flag (the part is counted twice, as `M5l-108` names for a whole
        exit); skip the position writes when not crediting.
        """
        portfolio = _portfolio()

        net = _book_part(portfolio, credit=False)

        position = portfolio.positions[SYMBOL]
        assert net == D("303.10459200")
        assert portfolio.free_quote == D("1000")
        assert position.quantity == REST
        assert position.exited_net_quote == D("303.10459200")
        assert position.booked_exit_order_ids == ("7022204",)

    def test_a_second_part_accumulates_by_addition(self) -> None:
        """Two parts: quantities fall by each, proceeds and ids accumulate.

        MUTATION: replace the accumulation with an assignment (the first part is forgotten).
        """
        portfolio = _portfolio()
        _book_part(portfolio)

        second = _book_part(
            portfolio,
            order_id="9001",
            quantity=D("0.00500000"),
            quote_total=D("400.00000000"),
            fee=Fee(amount=D("0.40000000"), asset="USDT"),
        )

        position = portfolio.positions[SYMBOL]
        assert second == D("399.60000000")
        assert position.quantity == D("0.01440000")
        assert position.exited_quantity == D("0.00887000")
        assert position.exited_net_quote == D("702.70459200")
        assert position.booked_exit_order_ids == ("7022204", "9001")
        assert portfolio.free_quote == D("1000") + D("702.70459200")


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
        ],
        ids=[
            "fee-in-another-asset",
            "order-already-booked",
            "zero-part",
            "the-whole-position",
            "more-than-held",
            "total-not-above-the-fee",
        ],
    )
    def test_a_refused_part_writes_nothing(
        self, overrides: dict[str, object], error: type[Exception]
    ) -> None:
        """Each refusal raises BEFORE any write, so nothing is half applied.

        MUTATION: drop any one guard (the matching row then books); or credit before the
        guards run (the ledger moves on a refusal).
        """
        position = _position()
        position.booked_exit_order_ids = ("already",)
        portfolio = _portfolio(position)
        before = (portfolio.free_quote, position.quantity, position.exited_net_quote)

        with pytest.raises(error):
            _book_part(portfolio, **overrides)

        assert (portfolio.free_quote, position.quantity, position.exited_net_quote) == before
        assert position.booked_exit_order_ids == ("already",)
        assert position.protection is ProtectionState.ACTIVE

    def test_a_symbol_not_held_and_a_short_are_refused(self) -> None:
        """MUTATION: drop the held guard (an AttributeError instead); drop the long-only guard."""
        with pytest.raises(PositionNotHeldError):
            Portfolio(free_quote=D("1")).book_partial_exit(
                SYMBOL, order_id="1", quantity=PART, quote_total=PART_TOTAL, fee=PART_FEE
            )
        short = _portfolio(_position(side=PositionSide.SHORT))
        with pytest.raises(ValueError, match="not long"):
            _book_part(short)


class TestTheLastExitCarriesTheParts:
    def test_close_position_books_the_realised_figure_of_the_whole_trade_once(self) -> None:
        """A part then the remainder: the realised figure is the sum, to the last digit.

        The credit at the close is the FINAL sale's alone, because the part's cash was
        credited when it was booked. MUTATION: omit `exited_net_quote` from
        `_realised_from_total` (the part's proceeds vanish from the trade); credit the parts
        again at the close.
        """
        portfolio = _portfolio()
        _book_part(portfolio)

        pnl = portfolio.close_position(SYMBOL, exit_quote_total=REST_TOTAL, now=NOW, fee=REST_FEE)

        assert pnl == REALISED
        assert str(pnl) == "-44.67250010"
        assert portfolio.free_quote == D("1000") + D("303.10459200") + D("1518.47970030")
        assert portfolio.realised_today(NOW) == REALISED
        assert SYMBOL not in portfolio.positions

    def test_the_fallback_entry_term_spans_the_remainder_and_the_parts(self) -> None:
        """With no `entry_quote_total` the entry cost is the fill price x what was BOUGHT.

        MUTATION: multiply by the remaining quantity only (the part's cost is dropped).
        """
        position = _position(entry_total=None, entry_fill=D("80200.12"))
        portfolio = _portfolio(position)
        _book_part(portfolio)

        pnl = portfolio.close_position(SYMBOL, exit_quote_total=REST_TOTAL, now=NOW, fee=REST_FEE)

        assert pnl == (REST_TOTAL - REST_FEE.amount + D("303.10459200") - D("80200.12") * QTY)

    def test_the_unit_price_limb_refuses_a_position_that_has_exited_in_parts(self) -> None:
        """`exit_price` prices the whole current quantity at one price and has no term for the parts.

        MUTATION: drop the guard (the parts' proceeds are silently dropped from realised).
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

        MUTATION: apply the parts in `close_position` only, not in `_realised_from_total`.
        """
        position = _position()
        position.record_partial_exit(order_id="7022204", quantity=PART, net_quote=D("303.10459200"))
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

        assert pnl == REALISED
        assert owed.free_quote == D("1000")  # in balance already: ledger only

        restored = Portfolio(free_quote=D("1000"))
        gone = _position()
        gone.record_partial_exit(order_id="7022204", quantity=PART, net_quote=D("303.10459200"))
        assert (
            restored.book_restored_exit(
                gone, exit_quote_total=REST_TOTAL, fee=REST_FEE, filled_at=NOW
            )
            == REALISED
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

    def test_dust_closes_with_the_parts_net_less_the_whole_entry_and_credits_nothing(self) -> None:
        """No trade is invented: realised is `exited_net_quote - entry total`.

        MUTATION: credit anything; omit `exited_net_quote`; leave the position held.
        """
        portfolio = self._after_a_part()
        free = portfolio.free_quote

        pnl = portfolio.close_dust(SYMBOL, now=NOW)

        assert pnl == D("303.10459200") - ENTRY_TOTAL
        assert str(pnl) == "-1563.15220040"
        assert portfolio.free_quote == free
        assert portfolio.realised_today(NOW) == pnl
        assert SYMBOL not in portfolio.positions

    def test_a_position_that_sold_nothing_is_not_dust(self) -> None:
        """MUTATION: drop the `exited_quantity` guard (any small position could be written off)."""
        portfolio = _portfolio()

        with pytest.raises(ValueError, match="sold nothing"):
            portfolio.close_dust(SYMBOL, now=NOW)

        assert SYMBOL in portfolio.positions

    def test_dust_with_an_unknown_cost_basis_is_refused_and_the_position_stays(self) -> None:
        """MUTATION: close without the basis (the dust is written off against an unknown entry)."""
        portfolio = self._after_a_part(entry_fill=None, entry_total=None)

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
