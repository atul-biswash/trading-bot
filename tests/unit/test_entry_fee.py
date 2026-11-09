"""Tests for the entry fee in the ledger (M5o P168 H3, R-OE): fixtures H3-1 to H3-6 of RUN_LEDGER section 115.

Every figure is worked by hand on INVENTED prices and invented non-zero fees (every commission any
capture holds is zero), and section 115 committed them before the code. The entry is `0.03000000`
BTC for `2400.00000000` USDT with an entry fee of `2.40000000` USDT, so the entry cost the ledger
books against is `2402.40000000`. Under R-OE a QUOTE-asset fee is added to that cost and allocated
per part; a BASE-asset fee is recorded and changes no figure (H4 nets it into the quantity); a
THIRD-asset fee is recorded, changes none, and marks the trade UNMEASURED (R-OC).

Each test names the mutation it exists for.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from trading_bot.core.enums import EntrySettlementState, PositionSide, ProtectionState
from trading_bot.core.models import (
    EntrySettlement,
    Fee,
    PendingBooking,
    Position,
    SaleSettlement,
)
from trading_bot.core.portfolio import Portfolio

D = Decimal
SYMBOL = "BTCUSDT"
NOW = datetime(2026, 11, 9, 12, 0, 1, tzinfo=timezone.utc)
BAR = datetime(2026, 11, 9, 11, 59, 59, 999000, tzinfo=timezone.utc)

QTY = D("0.03000000")
ENTRY_TOTAL = D("2400.00000000")
ENTRY_FILL = D("80000.00000000")
QUOTE_FEE = Fee(amount=D("2.40000000"), asset="USDT")
EXIT_FEE = Fee(amount=D("2.45000000"), asset="USDT")


def _position(fees: tuple[Fee, ...] | None, *, symbol: str = SYMBOL) -> Position:
    return Position(
        symbol=symbol,
        side=PositionSide.LONG,
        quantity=QTY,
        entry_price=D("80000"),
        entry_fill_price=ENTRY_FILL,
        entry_quote_total=ENTRY_TOTAL,
        entry_fees=fees,
        entry_bar_time=BAR,
        protection=ProtectionState.ACTIVE,
        opened_at=BAR,
        last_reconciled_at=BAR,
    )


def _portfolio(position: Position) -> Portfolio:
    return Portfolio(free_quote=D("10000"), positions={position.symbol: position})


def _close(portfolio: Portfolio) -> Decimal:
    return portfolio.close_position(
        SYMBOL, exit_quote_total=D("2450.00000000"), now=NOW, fee=EXIT_FEE
    )


class TestAQuoteAssetEntryFeeIsNetted:
    def test_h3_1_a_whole_close_books_the_exit_fee_and_the_entry_fee(self) -> None:
        """FIXTURE H3-1. Realised = 2450 - 2.45 - 2400 - 2.40 = 45.15; without the fee 47.55.

        MUTATION: leave the fee out of `_entry_cost` (47.55); add it twice; subtract it from the
        exit instead (the figure is the same but the cost the parts allocate is not).
        """
        portfolio = _portfolio(_position((QUOTE_FEE,)))

        assert _close(portfolio) == D("45.15000000")
        assert portfolio.realised_today(NOW) == D("45.15000000")

    def test_a_position_whose_fees_were_never_recorded_books_gross(self) -> None:
        """`entry_fees is None` is an explicit absence, not a zero: 2450 - 2.45 - 2400 = 47.55.

        MUTATION: treat `None` as an error; treat it as a recorded zero and say so on the line.
        """
        assert _close(_portfolio(_position(None))) == D("47.55000000")

    def test_a_recorded_zero_fee_changes_nothing(self) -> None:
        """Every commission any capture holds is zero, recorded in its asset. MUTATION: refuse zero."""
        zero = (Fee(amount=D("0E-8"), asset="USDT"),)

        assert _close(_portfolio(_position(zero))) == D("47.55000000")

    def test_h3_2_a_fee_across_two_parts_and_a_remainder_sums_to_the_whole(self) -> None:
        """FIXTURE H3-2. Effective cost 2402.40: shares 800.80 and 560.56, remainder 1041.04.

        Part `0.01` sold 780, fee 0.78: 779.22 - 800.80 = **-21.58**. Part `0.007` sold 546, fee
        0.546: 545.454 - 560.56 = **-15.106**. Remainder `0.013` sold 1000.10, fee 1.0001:
        999.0999 - 1041.04 = **-41.9401**. Sum **-78.6261** = P167's fixture A (-76.2261) less 2.40
        to the digit. MUTATION: allocate the cost without the fee and subtract it at the end (the
        parts would not move); round the share down; drop the last exit's exact remainder.
        """
        portfolio = _portfolio(_position((QUOTE_FEE,)))

        first = portfolio.book_partial_exit(
            SYMBOL,
            order_id="P1",
            quantity=D("0.01000000"),
            quote_total=D("780"),
            fee=Fee(amount=D("0.78"), asset="USDT"),
            now=NOW,
        )
        second = portfolio.book_partial_exit(
            SYMBOL,
            order_id="P2",
            quantity=D("0.00700000"),
            quote_total=D("546"),
            fee=Fee(amount=D("0.546"), asset="USDT"),
            now=NOW,
        )
        last = portfolio.close_position(
            SYMBOL,
            exit_quote_total=D("1000.10"),
            now=NOW,
            fee=Fee(amount=D("1.0001"), asset="USDT"),
        )

        assert first.cost == D("800.80000000")
        assert first.realised == D("-21.58000000")
        assert second.cost == D("560.56000000")
        assert second.realised == D("-15.10600000")
        assert last == D("-41.94010000")
        assert first.realised + second.realised + last == D("-78.62610000")
        assert portfolio.realised_today(NOW) == D("-78.62610000")

    def test_h3_6_the_daily_loss_input_includes_the_entry_fee_after_the_first_part(self) -> None:
        """FIXTURE H3-6. After H3-2's first part `realised_today` is -21.58 (-20.78 without the fee).

        The daily-loss limit reads this figure, so a quote entry fee now counts toward it.
        MUTATION: book the entry fee at the close only.
        """
        with_fee = _portfolio(_position((QUOTE_FEE,)))
        without = _portfolio(_position(None))
        part = {
            "order_id": "P1",
            "quantity": D("0.01000000"),
            "quote_total": D("780"),
            "fee": Fee(amount=D("0.78"), asset="USDT"),
            "now": NOW,
        }

        with_fee.book_partial_exit(SYMBOL, **part)  # type: ignore[arg-type]
        without.book_partial_exit(SYMBOL, **part)  # type: ignore[arg-type]

        assert with_fee.realised_today(NOW) == D("-21.58000000")
        assert without.realised_today(NOW) == D("-20.78000000")

    def test_the_dust_close_includes_the_entry_fee_in_the_remainder(self) -> None:
        """Part `0.0299` of `0.03` sold; share 2402.40 x 0.0299 / 0.03 = 2394.392, the dust's cost
        2402.40 - 2394.392 = **8.008**, booked as a loss of -8.00800000.

        MUTATION: close the dust against the cost without the fee (2400 x 0.0299 / 0.03 = 2392, so
        the dust would be -8.00000000, short by the fee's share of the remainder).
        """
        portfolio = _portfolio(_position((QUOTE_FEE,)))
        part = portfolio.book_partial_exit(
            SYMBOL,
            order_id="P1",
            quantity=D("0.02990000"),
            quote_total=D("2395"),
            fee=Fee(amount=D("2.395"), asset="USDT"),
            now=NOW,
        )

        dust = portfolio.close_dust(SYMBOL, now=NOW)

        assert part.cost == D("2394.39200000")
        assert part.realised == D("-1.78700000")
        assert dust == D("-8.00800000")

    def test_a_restored_exit_includes_the_entry_fee(self) -> None:
        """`book_restored_exit` (the boot, ledger only) takes the same cost: 45.15. MUTATION: apply
        the fee in `close_position` only."""
        portfolio = Portfolio(free_quote=D("10000"))

        pnl = portfolio.book_restored_exit(
            _position((QUOTE_FEE,)),
            exit_quote_total=D("2450.00000000"),
            fee=EXIT_FEE,
            filled_at=NOW,
        )

        assert pnl == D("45.15000000")


class TestOnlyAQuoteAssetFeeMovesTheFigure:
    def test_h3_3_a_base_asset_fee_is_recorded_and_changes_nothing(self) -> None:
        """FIXTURE H3-3. 0.00003 BTC: realised stays 47.55 (H4 nets it into the quantity), so no
        double deduction. MUTATION: add the base amount to the quote cost (a number in the wrong
        denomination, which succeeds silently)."""
        base = (Fee(amount=D("0.00003000"), asset="BTC"),)
        portfolio = _portfolio(_position(base))

        assert _close(portfolio) == D("47.55000000")
        assert portfolio.unmeasured_entry_fee_assets(_position(base)) == ()

    def test_h3_4_a_third_asset_fee_is_recorded_changes_nothing_and_marks_the_trade(self) -> None:
        """FIXTURE H3-4. 0.0004 BNB: realised stays 47.55 and the trade is UNMEASURED (R-OC).

        MUTATION: subtract the BNB amount; mark nothing; mark the base asset too.
        """
        bnb = (Fee(amount=D("0.00040000"), asset="BNB"), Fee(amount=D("0.5"), asset="BTC"))
        portfolio = _portfolio(_position(bnb))

        assert portfolio.unmeasured_entry_fee_assets(_position(bnb)) == ("BNB",)
        assert _close(portfolio) == D("47.55000000")

    def test_a_symbol_that_does_not_end_in_the_quote_asset_marks_every_foreign_fee(self) -> None:
        """The base asset cannot be read off such a symbol, so BTC is not assumed to be it.

        MUTATION: treat the whole symbol as the base asset.
        """
        odd = _position((Fee(amount=D("1"), asset="BTC"),), symbol="BTCEUR")

        assert Portfolio(free_quote=D("1")).unmeasured_entry_fee_assets(odd) == ("BTC",)

    def test_unrecorded_fees_mark_nothing(self) -> None:
        """`None` is not a third-asset fee. MUTATION: mark an absence as unmeasured."""
        assert Portfolio(free_quote=D("1")).unmeasured_entry_fee_assets(_position(None)) == ()


class TestADeferredBookingAndTheDebitTrueUp:
    def test_h3_5_a_close_while_the_entry_is_pending_books_with_the_fee_when_it_settles(
        self,
    ) -> None:
        """FIXTURE H3-5. The entry was debited at an ESTIMATE of 2403.00 (0.03 at the limit 80100).

        The sale is recorded as a pending booking (2450, fee 2.45). The entry then settles at
        2400.00 with a USDT fee of 2.40: the true-up credits `2403.00 - (2400.00 + 2.40)` =
        **0.60**, and the booking completes at **45.15**. MUTATION: true up against the total
        alone (a credit of 3.00, leaving the fee uncounted in the balance); book the pending
        booking before the settlement carries the fee.
        """
        position = Position(
            symbol=SYMBOL,
            side=PositionSide.LONG,
            quantity=QTY,
            entry_price=D("80100"),
            entry_fill_price=None,
            entry_quote_total=None,
            entry_settlement=EntrySettlementState.PENDING_SETTLEMENT,
            entry_debit_estimate=D("2403.00000000"),
            entry_bar_time=BAR,
            protection=ProtectionState.UNKNOWN,
            opened_at=BAR,
            last_reconciled_at=BAR,
        )
        portfolio = Portfolio(free_quote=D("7597.00000000"), positions={SYMBOL: position})
        portfolio.record_pending_booking(
            SYMBOL,
            PendingBooking(
                order_id="SELL1",
                quantity=QTY,
                quote_total=D("2450.00000000"),
                total_source="venue",
                settlement=SaleSettlement(fee=EXIT_FEE, filled_at=NOW, fill_count=1),
            ),
        )

        portfolio.complete_entry_settlement(
            SYMBOL,
            EntrySettlement(
                order_id="BUY1",
                quantity=QTY,
                quote_quantity=ENTRY_TOTAL,
                price=ENTRY_FILL,
                fees=(QUOTE_FEE,),
                filled_at=BAR,
                fill_count=1,
            ),
        )

        assert portfolio.free_quote == D("7597.00000000") + D("0.60000000")
        assert portfolio.positions[SYMBOL].entry_fees == (QUOTE_FEE,)
        assert portfolio.complete_pending_booking(SYMBOL, now=NOW) == D("45.15000000")
        assert portfolio.free_quote == D("7597.60000000") + D("2450") - D("2.45")

    def test_a_base_asset_fee_does_not_move_the_debit_true_up(self) -> None:
        """Only the QUOTE-asset fee left the quote balance. MUTATION: credit back every fee."""
        position = Position(
            symbol=SYMBOL,
            side=PositionSide.LONG,
            quantity=QTY,
            entry_price=D("80100"),
            entry_fill_price=None,
            entry_quote_total=None,
            entry_settlement=EntrySettlementState.PENDING_SETTLEMENT,
            entry_debit_estimate=D("2403.00000000"),
            entry_bar_time=BAR,
            protection=ProtectionState.UNKNOWN,
            opened_at=BAR,
            last_reconciled_at=BAR,
        )
        portfolio = Portfolio(free_quote=D("7597.00000000"), positions={SYMBOL: position})

        portfolio.complete_entry_settlement(
            SYMBOL,
            EntrySettlement(
                order_id="BUY1",
                quantity=QTY,
                quote_quantity=ENTRY_TOTAL,
                price=ENTRY_FILL,
                fees=(Fee(amount=D("0.00003000"), asset="BTC"),),
                filled_at=BAR,
                fill_count=1,
            ),
        )

        assert portfolio.free_quote == D("7600.00000000")
