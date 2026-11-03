"""Tests for ``Portfolio.close_position``'s two ways of valuing an exit.

Hermetic: no network, no real time, no patching beyond one deliberate
monkeypatch that forces an accrual to raise.

Exact ``Decimal`` assertions throughout. A result that is merely *close* is a
bug here in the strictest sense available: the whole subject of this module is
a rounding residual of the order of ``1E-24``, and a tolerant assertion cannot
see one at all.

**Fixtures are local rather than imported from ``test_risk_manager.py``.**
That module already exports ``long_position`` and ``test_modes.py`` already
imports from it -- the one place in ``tests/`` where two modules are coupled
that way, and a documented hazard, since an import-time break in the source
module fails every importer with a traceback naming the wrong file. A second
such coupling is not added here.

**And its helper could not serve anyway.** ``long_position`` sets
``entry_fill_price`` equal to ``entry_price`` by default and says so; more to
the point, its callers use ``quantity="2"`` against round exit values, and
``220 / 2`` divides evenly. MEASURED: that shape cannot express the
division mutation at all -- both paths return ``20``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from freezegun import freeze_time
from pydantic import ValidationError

from trading_bot.core.enums import EntrySettlementState, OrderSide, PositionSide, ProtectionState
from trading_bot.core.exceptions import (
    ExchangeError,
    FeeAssetUnresolvableError,
    FeeFillsIncompleteError,
    FeeUnresolvableError,
    NonSellFillError,
    PositionNotHeldError,
    TradingBotError,
)
from trading_bot.core.models import (
    EntrySettlement,
    ExitSettlement,
    Fee,
    PendingBooking,
    Position,
    SaleSettlement,
    Trade,
)
from trading_bot.core.portfolio import Ledger, Portfolio, held_exit, settle_exit

D = Decimal
SYMBOL = "BTCUSDT"
NOW = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)
#: THE MEASURED FEE, not a stub: every SELL fill in the myTrades capture whose
#: SHA-256 is 111d1c15a3c5fff56148f172bfbcbec85baf5aabe2128f34fb622cafe5463970
#: carries commission "0.00000000" in USDT. Tests whose subject is not the fee
#: book with it; the fee's own tests use a fabricated non-zero amount.
USDT_ZERO_FEE = Fee(amount=D("0.00000000"), asset="USDT")

# --------------------------------------------------------------------------
# The awkward shape, MEASURED.
#
# `2450.12345678 / 0.02257` does not round-trip: multiplying the quotient back
# by the quantity returns `2450.123456780000000000000001`, a delta of `1E-24`.
# So this shape distinguishes the exact-total path from the division route on
# BOTH outputs -- the realised figure and the credit -- which is why it is the
# one used below.
#
# The entry price and the fill price are deliberately DIFFERENT, so a revert of
# `unrealized_pnl` to `entry_price` cannot pass either.
# --------------------------------------------------------------------------
AWKWARD_QTY = D("0.02257")
AWKWARD_ENTRY_REQUESTED = D("99000")
AWKWARD_ENTRY_FILL = D("100000")
AWKWARD_TOTAL = D("2450.12345678")
#: `total - entry_fill * quantity` = `2450.12345678 - 2257.00000`.
AWKWARD_PNL = D("193.12345678")


def _position(
    *,
    quantity: Decimal = AWKWARD_QTY,
    entry: Decimal = AWKWARD_ENTRY_REQUESTED,
    entry_fill: Decimal | None = AWKWARD_ENTRY_FILL,
    side: PositionSide = PositionSide.LONG,
) -> Position:
    """A position whose two entry prices differ, on the awkward quantity."""
    return Position(
        symbol=SYMBOL,
        side=side,
        quantity=quantity,
        entry_price=entry,
        entry_fill_price=entry_fill,
        entry_bar_time=NOW,
        protection=ProtectionState.UNKNOWN,
        opened_at=NOW,
        last_reconciled_at=NOW,
    )


class TestExactQuoteTotal:
    """The venue's own total, used as it arrived."""

    def test_the_exact_total_books_a_pnl_with_no_rounding_tail(self) -> None:
        """The point of the whole change.

        MUTATION: replace the ``exit_quote_total`` limb with the division
        route -- ``price = exit_quote_total / position.quantity`` followed by
        the legacy two lines. Both assertions below then read
        ``193.1234567800000000000000008`` and
        ``3450.123456780000000000000001``.
        """
        portfolio = Portfolio(free_quote=D("1000"), positions={SYMBOL: _position()})

        pnl = portfolio.close_position(
            SYMBOL, exit_quote_total=AWKWARD_TOTAL, now=NOW, fee=USDT_ZERO_FEE
        )

        assert pnl == AWKWARD_PNL
        # The credit is the venue's figure verbatim: no multiplication of ours.
        assert portfolio.free_quote == D("1000") + AWKWARD_TOTAL
        assert portfolio.realised_today(NOW) == AWKWARD_PNL
        assert SYMBOL not in portfolio.positions

    def test_the_credit_is_the_total_verbatim_even_with_a_fee(self) -> None:
        """``fee`` nets off both outputs and nothing else changes.

        MUTATION: credit ``exit_quote_total`` without subtracting ``fee``, or
        subtract it twice.
        """
        portfolio = Portfolio(free_quote=D("1000"), positions={SYMBOL: _position()})

        pnl = portfolio.close_position(
            SYMBOL, exit_quote_total=AWKWARD_TOTAL, now=NOW, fee=Fee(amount=D("0.5"), asset="USDT")
        )

        assert pnl == AWKWARD_PNL - D("0.5")
        assert portfolio.free_quote == D("1000") + AWKWARD_TOTAL - D("0.5")

    def test_a_short_is_the_mirror_of_a_long(self) -> None:
        """``_realised_from_total`` duplicates ``unrealized_pnl``'s side
        convention, so the SHORT limb is exercised rather than assumed.

        MUTATION: return ``gross - entry_cost`` for SHORT as well, or drop the
        SHORT branch so it falls through to ``Decimal(0)``.
        """
        portfolio = Portfolio(
            free_quote=D("1000"),
            positions={SYMBOL: _position(side=PositionSide.SHORT)},
        )

        pnl = portfolio.close_position(
            SYMBOL, exit_quote_total=AWKWARD_TOTAL, now=NOW, fee=USDT_ZERO_FEE
        )

        # entry_cost - gross, the exact negation of the long case.
        assert pnl == -AWKWARD_PNL

    def test_an_absent_entry_fill_price_refuses_rather_than_substituting(self) -> None:
        """The same fail-closed rule ``unrealized_pnl`` states, on the new path.

        MUTATION: fall back to ``position.entry_price`` when
        ``entry_fill_price`` is ``None``. That would book
        ``2450.12345678 - 99000 * 0.02257`` and write a permanent distortion.
        """
        portfolio = Portfolio(free_quote=D("1000"), positions={SYMBOL: _position(entry_fill=None)})

        with pytest.raises(ValueError, match="cost basis is unknown"):
            portfolio.close_position(
                SYMBOL, exit_quote_total=AWKWARD_TOTAL, now=NOW, fee=USDT_ZERO_FEE
            )

        # Nothing was written: the refusal precedes every commit step.
        assert SYMBOL in portfolio.positions
        assert portfolio.free_quote == D("1000")
        assert portfolio.ledger is None


class TestPricePathIsUnchanged:
    """The legacy limb, preserved exactly.

    The strongest evidence for this is not in this file: the eight
    ``close_position`` tests in ``test_risk_manager.py`` are UNTOUCHED by this
    commit and still pass. These add local coverage of the same claim.
    """

    def test_the_price_path_still_computes_what_it_always_did(self) -> None:
        """MUTATION: rewrite the price limb as ``total - entry_fill * quantity``
        with ``total = quantity * exit_price``. Decimal distributivity fails, so
        that is a different expression and not merely a different spelling.
        """
        portfolio = Portfolio(
            free_quote=D("1000"),
            positions={SYMBOL: _position(quantity=D("2"), entry=D("100"), entry_fill=D("100"))},
        )

        pnl = portfolio.close_position(SYMBOL, exit_price=D("110"), now=NOW, fee=USDT_ZERO_FEE)

        assert pnl == D("20")  # (110 - 100) * 2
        assert portfolio.free_quote == D("1220")  # 1000 + 2 * 110
        assert portfolio.realised_today(NOW) == D("20")
        assert SYMBOL not in portfolio.positions

    def test_both_paths_agree_when_the_division_is_exact(self) -> None:
        """THE ANTI-DRIFT INSTRUMENT for the duplicated side convention.

        ``_realised_from_total`` restates ``unrealized_pnl``'s LONG/SHORT
        signs because it cannot call it. Where the division IS exact the two
        paths must agree exactly, so a change to either convention alone shows
        up here.

        The shape is chosen so ``220 / 2`` divides evenly -- this test is
        deliberately the one case that CANNOT distinguish the two
        implementations numerically, which is precisely what makes disagreement
        meaningful.

        MUTATION: flip the LONG and SHORT branches of
        ``_realised_from_total``.
        """

        def _fresh() -> Portfolio:
            return Portfolio(
                free_quote=D("1000"),
                positions={SYMBOL: _position(quantity=D("2"), entry=D("100"), entry_fill=D("100"))},
            )

        by_price = _fresh()
        by_total = _fresh()

        pnl_price = by_price.close_position(SYMBOL, exit_price=D("110"), now=NOW, fee=USDT_ZERO_FEE)
        pnl_total = by_total.close_position(
            SYMBOL, exit_quote_total=D("220"), now=NOW, fee=USDT_ZERO_FEE
        )

        assert pnl_price == pnl_total
        assert by_price.free_quote == by_total.free_quote
        assert by_price.ledger == by_total.ledger


class TestIllegalCombinations:
    """Refused, never resolved -- and refused before the absent-symbol return."""

    def test_both_given_is_refused(self) -> None:
        """MUTATION: prefer ``exit_quote_total`` and ignore ``exit_price``.
        That resolves silently and lets a caller believe the other was used.
        """
        portfolio = Portfolio(free_quote=D("1000"), positions={SYMBOL: _position()})

        with pytest.raises(ValueError, match="never both"):
            portfolio.close_position(
                SYMBOL,
                exit_price=D("110"),
                exit_quote_total=AWKWARD_TOTAL,
                now=NOW,
                fee=USDT_ZERO_FEE,
            )

        assert SYMBOL in portfolio.positions
        assert portfolio.free_quote == D("1000")
        assert portfolio.ledger is None

    def test_neither_given_is_refused(self) -> None:
        """MUTATION: default ``exit_price`` to zero, or to the entry price.
        Either invents a number nobody supplied.
        """
        portfolio = Portfolio(free_quote=D("1000"), positions={SYMBOL: _position()})

        with pytest.raises(ValueError, match="neither was given"):
            portfolio.close_position(SYMBOL, now=NOW, fee=USDT_ZERO_FEE)

        assert SYMBOL in portfolio.positions
        assert portfolio.free_quote == D("1000")
        assert portfolio.ledger is None

    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [
            ({"exit_price": D("110"), "exit_quote_total": D("220")}, "never both"),
            ({}, "neither was given"),
        ],
        ids=["both_given", "neither_given"],
    )
    def test_an_illegal_call_is_refused_even_for_a_symbol_not_held(
        self, kwargs: dict[str, Decimal], match: str
    ) -> None:
        """THE ORDERING CLAIM: the guards precede the absent-symbol return.

        An illegal call is a programming error whether or not the symbol is
        held. Checking after the early return would hide it on exactly the
        calls that hold no position -- silent on the very path a bug is most
        likely to take.

        MUTATION: move either guard below ``self.positions.get(symbol)``. Both
        rows then return ``Decimal(0)`` instead of raising.
        """
        portfolio = Portfolio(free_quote=D("1000"))  # holds nothing

        with pytest.raises(ValueError, match=match):
            portfolio.close_position(SYMBOL, now=NOW, fee=USDT_ZERO_FEE, **kwargs)


class TestOrderingSurvivesOnTheNewPath:
    """C12's discipline, re-checked through ``exit_quote_total``."""

    def test_a_raising_accrual_leaves_the_position_present_to_be_retried(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The deletion is LAST, so a failed accrual is retryable.

        ``reconcile_open_positions`` iterates ``open_positions``, so a symbol
        removed from ``positions`` is never visited again. With the deletion
        last the same failure leaves the position present and the next pass can
        try again.

        MUTATION: move ``del self.positions[symbol]`` above
        ``record_realised_pnl``. The first assertion then fails.
        """
        portfolio = Portfolio(free_quote=D("1000"), positions={SYMBOL: _position()})

        def _boom(self: Portfolio, amount: Decimal, *, now: datetime) -> None:
            self.ledger = Ledger(realised_pnl=Decimal("Infinity"), pnl_date=now.date())

        monkeypatch.setattr(Portfolio, "record_realised_pnl", _boom)

        with pytest.raises(ValidationError):
            portfolio.close_position(
                SYMBOL, exit_quote_total=AWKWARD_TOTAL, now=NOW, fee=USDT_ZERO_FEE
            )

        # THE POINT: the position survives, so a later pass can retry.
        assert SYMBOL in portfolio.positions
        assert portfolio.ledger is None  # ABSENT, not zero: nothing was booked
        # The credit DID land -- the accepted residual, documented on the
        # method rather than silently tolerated.
        assert portfolio.free_quote == D("1000") + AWKWARD_TOTAL

    def test_a_naive_now_is_rejected_before_anything_is_written(self) -> None:
        """MUTATION: move ``_require_aware`` below ``self.free_quote =
        proceeds``. The balance assertion then fails.
        """
        portfolio = Portfolio(free_quote=D("1000"), positions={SYMBOL: _position()})

        with pytest.raises(ValueError, match="timezone-aware"):
            portfolio.close_position(
                SYMBOL,
                exit_quote_total=AWKWARD_TOTAL,
                now=NOW.replace(tzinfo=None),
                fee=USDT_ZERO_FEE,
            )

        assert SYMBOL in portfolio.positions
        assert portfolio.free_quote == D("1000")
        assert portfolio.ledger is None


# --------------------------------------------------------------------------
# The fee commit: a required Fee, and the ledger's settlement of an exit
# --------------------------------------------------------------------------
def _fill(
    trade_id: str,
    quantity: str,
    quote: str,
    *,
    order_id: str = "3189811",
    fee: Fee = USDT_ZERO_FEE,
    side: OrderSide = OrderSide.SELL,
) -> Trade:
    return Trade(
        trade_id=trade_id,
        order_id=order_id,
        symbol=SYMBOL,
        side=side,
        quantity=D(quantity),
        price=D("76577.74000000"),
        quote_quantity=D(quote),
        fee=fee,
        filled_at=datetime(2026, 9, 17, 9, 48, 2, 916000, tzinfo=timezone.utc),
    )


#: ORDER 3189811's TWO FILLS, VERBATIM from the myTrades capture whose SHA-256 is
#: 111d1c15a3c5fff56148f172bfbcbec85baf5aabe2128f34fb622cafe5463970. Their
#: quoteQty sums to 1772.00890360, which is the venue's own total on that
#: order's close_booked line in the log capture whose SHA-256 is
#: 0e6b673e16671152a4e08ca6cc8390e7b72ea8b75c3e7303fa0c16b4e04d223e.
FILLS_3189811 = (
    _fill("997264", "0.01945000", "1489.43704300"),
    _fill("997265", "0.00369000", "282.57186060"),
)


def test_settle_exit_aggregates_one_orders_fills() -> None:
    """Summed, never divided: fee, quote total, quantity, count and time.

    MUTATION: take the first fill, or book `Decimal(0)` for the fee. Every
    captured fee is zero, so the fee is pinned by its EXPONENT: a sum over
    `0.00000000` is `0E-8`, and `Decimal(0)` has exponent 0.
    """
    settlement = settle_exit(
        FILLS_3189811, order_id="3189811", quote_asset="USDT", executed_quantity=D("0.02314000")
    )

    assert settlement.quote_quantity == D("1772.00890360")
    assert settlement.quantity == D("0.02314000")
    assert settlement.fee.amount.as_tuple().exponent == -8
    assert settlement.fee.asset == "USDT"
    assert settlement.fill_count == 2
    assert settlement.filled_at == FILLS_3189811[1].filled_at


#: THE LATEST TIME IS NEITHER FIRST NOR LAST IN LIST ORDER, and that is the
#: whole design: taking the first fill, the last fill or the earliest time
#: each picks a different one of the other two.
_T0 = datetime(2026, 9, 17, 9, 48, 2, 916000, tzinfo=timezone.utc)
_SPREAD_FILLS = (
    _fill("1", "0.01000000", "765.77740000").model_copy(
        update={"filled_at": _T0 + timedelta(seconds=1)}
    ),
    _fill("2", "0.00900000", "689.19966000").model_copy(
        update={"filled_at": _T0 + timedelta(seconds=5)}
    ),
    _fill("3", "0.00414000", "317.03184360").model_copy(
        update={"filled_at": _T0 + timedelta(seconds=3)}
    ),
)


def test_settle_exit_takes_the_latest_fill_time_not_the_first_or_last() -> None:
    """`filled_at` is the LATEST fill's time. MUTATION: `fills[0]`, `fills[-1]` or `min`.

    **FABRICATED, BECAUSE NO REAL ORDER CAN EXPRESS IT.** MEASURED against the
    myTrades capture whose SHA-256 is
    111d1c15a3c5fff56148f172bfbcbec85baf5aabe2128f34fb622cafe5463970: 0 of its 8
    multi-fill SELL orders carry distinct fill times -- every one, 2 to 23
    fills, shares a single matching-engine timestamp. So
    `test_settle_exit_aggregates_one_orders_fills` above, which uses order
    3189811 verbatim, ABSTAINS on this mutation: its two fills share
    09:48:02.916 and every choice returns the same instant. This fixture moves
    the times apart and puts the latest in the MIDDLE of the list.
    """
    settlement = settle_exit(
        _SPREAD_FILLS, order_id="3189811", quote_asset="USDT", executed_quantity=D("0.02314000")
    )

    assert settlement.filled_at == _T0 + timedelta(seconds=5)


_BNB = Fee(amount=D("0.00001000"), asset="BNB")

#: FABRICATED rows: no captured SELL fill carries a non-USDT fee, so every
#: refusal below is constructed; the 128 BTC-denominated BUY fills in the
#: capture never reach an exit booking.
_SETTLE_REFUSALS = [
    ((), FeeFillsIncompleteError),
    ((_fill("1", "0.02314000", "1772.00890360", order_id="999"),), FeeFillsIncompleteError),
    (FILLS_3189811[:1], FeeFillsIncompleteError),
    ((_fill("1", "0.02314000", "1772.00890360", fee=_BNB),), FeeAssetUnresolvableError),
    (
        (FILLS_3189811[0], _fill("997265", "0.00369000", "282.57186060", fee=_BNB)),
        FeeAssetUnresolvableError,
    ),
    ((_fill("1", "0.02314000", "1772.00890360", side=OrderSide.BUY),), NonSellFillError),
]


@pytest.mark.parametrize(
    ("trades", "expected"),
    _SETTLE_REFUSALS,
    ids=["no_fills", "another_order", "incomplete", "foreign_asset", "mixed_assets", "a_buy"],
)
def test_settle_exit_refuses_rather_than_guesses(
    trades: tuple[Trade, ...], expected: type[Exception]
) -> None:
    """Waiting can cure the first three and not the last three -- so the TYPE is pinned exactly.

    MUTATION: raise the base class for everything, or accept a partial list.
    M5i-115: an unmet `pytest.raises` raises `Failed`, not `AssertionError`.

    **The last three were `FeeUnresolvableError` exactly until R2**, which
    gave each terminal refusal its own subclass so a hold names its cause
    from the TYPE. `pytest.raises(FeeUnresolvableError)` is the ancestry
    half and `type(...) is expected` the exact half, in one place.
    """
    with pytest.raises(FeeUnresolvableError) as excinfo:
        settle_exit(
            trades, order_id="3189811", quote_asset="USDT", executed_quantity=D("0.02314000")
        )

    assert type(excinfo.value) is expected


def test_held_exit_sums_each_asset_for_that_order_only() -> None:
    """R2: the hold's fees are summed PER ASSET, over THIS order's fills only.

    FABRICATED fees: no captured SELL fill carries a non-USDT fee. Order
    3189811 pays BNB on two fills and USDT on a third; a fourth fill, of
    ANOTHER order, pays BNB too. MUTATION: drop the `order_id` filter -- the
    other order's BNB then lands in the sum -- or combine assets.
    """
    usdt = Fee(amount=D("0.10000000"), asset="USDT")
    trades = (
        _fill("1", "0.01000000", "765.77740000", fee=_BNB),
        _fill("2", "0.01000000", "765.77740000", fee=Fee(amount=D("0.00002000"), asset="BNB")),
        _fill("3", "0.00314000", "240.45410360", fee=usdt),
        _fill("4", "0.01000000", "765.77740000", order_id="999", fee=_BNB),
    )
    with pytest.raises(FeeAssetUnresolvableError) as excinfo:
        settle_exit(
            trades, order_id="3189811", quote_asset="USDT", executed_quantity=D("0.02314000")
        )

    held = held_exit(trades, order_id="3189811", error=excinfo.value)

    assert held.fees == (Fee(amount=D("0.00003000"), asset="BNB"), usdt)
    assert held.order_id == "3189811"
    assert held.cause == "foreign_fee_asset"
    assert held.reason == str(excinfo.value)


def test_a_held_position_still_counts_uncomputable() -> None:
    """A HELD position frees NO risk: it stays counted, and it stays in equity.

    Starts ACTIVE with a stop, so its committed risk is COMPUTABLE before the
    hold -- the one start from which losing it is observable. MUTATION: skip a
    held position in `committed_risk` or in `equity`.
    """
    position = _position().model_copy(
        update={"protection": ProtectionState.ACTIVE, "stop_loss": D("98000")}
    )
    portfolio = Portfolio(free_quote=D("1000"), positions={SYMBOL: position})
    marks = {SYMBOL: D("100000")}
    assert portfolio.committed_risk(marks) == (D("-45.14"), 0)

    position.hold_settlement()

    assert portfolio.committed_risk(marks) == (D("0"), 1)
    assert portfolio.equity(marks) == D("1000") + AWKWARD_QTY * D("100000")


def test_close_position_refuses_a_fee_in_another_asset() -> None:
    """R-c: no converter. Refused BEFORE anything is written, held or not.

    FABRICATED fee in BTC. MUTATION: drop the guard, or place it after the
    absent-symbol return -- the unheld call below then returns `Decimal(0)`.
    """
    portfolio = Portfolio(free_quote=D("1000"), positions={SYMBOL: _position()})
    btc_fee = Fee(amount=D("0.00000100"), asset="BTC")

    with pytest.raises(FeeUnresolvableError, match="fee in USDT"):
        portfolio.close_position(SYMBOL, exit_quote_total=AWKWARD_TOTAL, now=NOW, fee=btc_fee)
    with pytest.raises(FeeUnresolvableError, match="fee in USDT"):
        portfolio.close_position("ETHUSDT", exit_quote_total=AWKWARD_TOTAL, now=NOW, fee=btc_fee)

    assert SYMBOL in portfolio.positions
    assert portfolio.free_quote == D("1000")
    assert portfolio.ledger is None


# --------------------------------------------------------------------------
# Boot restoration's primitives -- the owner's R1, R4; I6, I7, I8
# --------------------------------------------------------------------------
#: A fill made while the bot was down, two days before the frozen "now" below.
FILL_AT = datetime(2026, 7, 25, 9, 0, tzinfo=timezone.utc)


class TestRestorePosition:
    """A restored position enters the book as UNKNOWN and costs nothing."""

    def test_a_restored_position_costs_no_debit(self) -> None:
        """I8: the seeded balance already reflects the entry (``M5l-108``).

        MUTATION: debit ``quantity x entry_price`` as ``open_position`` would.

        **The balance must exceed that debit, 2234.43 here**, or the mutation
        is caught by ``free_quote``'s ``ge=0`` guard as a ``ValidationError``
        rather than by this assertion as a wrong value (``M5l-117``).
        """
        portfolio = Portfolio(free_quote=D("10000"))

        portfolio.restore_position(_position())

        assert portfolio.free_quote == D("10000")
        assert SYMBOL in portfolio.positions

    def test_a_restored_position_enters_unknown_whatever_it_carried(self) -> None:
        """I6. The fixture carries ACTIVE, so the write is observable.

        MUTATION: set ``ProtectionState.ACTIVE`` instead of ``UNKNOWN``.
        """
        position = _position()
        position.protection = ProtectionState.ACTIVE
        portfolio = Portfolio(free_quote=D("10000"))

        portfolio.restore_position(position)

        assert portfolio.positions[SYMBOL].protection is ProtectionState.UNKNOWN

    def test_a_restore_onto_a_held_symbol_is_refused(self) -> None:
        """A restore would otherwise overwrite a held position silently."""
        held = _position()
        portfolio = Portfolio(free_quote=D("1000"), positions={SYMBOL: held})

        with pytest.raises(ValueError, match="already held"):
            portfolio.restore_position(_position())

        assert portfolio.positions[SYMBOL] is held
        assert portfolio.free_quote == D("1000")


class TestBookRestoredExit:
    """An exit that filled while the bot was down: the ledger only, on the fill's day."""

    def test_a_restored_exit_leaves_free_quote_untouched(self) -> None:
        """I7: the seeded balance already holds the proceeds (``M5l-108``).

        MUTATION: credit ``exit_quote_total - fee`` as ``close_position`` would.
        """
        portfolio = Portfolio(free_quote=D("1000"))

        pnl = portfolio.book_restored_exit(
            _position(), exit_quote_total=AWKWARD_TOTAL, fee=USDT_ZERO_FEE, filled_at=FILL_AT
        )

        assert pnl == AWKWARD_PNL
        assert portfolio.free_quote == D("1000")
        assert portfolio.realised_today(FILL_AT) == AWKWARD_PNL

    @freeze_time("2026-07-27 09:00:00")
    def test_a_restored_exit_books_to_the_fills_utc_day(self) -> None:
        """R4: the fill's day, not the day the bot came back.

        MUTATION: book with ``now=datetime.now(timezone.utc)``. The clock is
        frozen two days after the fill, so that books to the wrong day.
        """
        portfolio = Portfolio(free_quote=D("1000"))

        portfolio.book_restored_exit(
            _position(), exit_quote_total=AWKWARD_TOTAL, fee=USDT_ZERO_FEE, filled_at=FILL_AT
        )

        assert portfolio.ledger is not None
        assert portfolio.ledger.pnl_date == FILL_AT.date()

    def test_the_realised_figure_equals_the_close_paths(self) -> None:
        """Parity with ``close_position`` for the same inputs, fee included.

        MUTATION: compute the entry term again here with a rounding change
        rather than through ``_realised_from_total``. The entry fill below has
        nine decimal places, so its cost does not survive rounding to eight.
        """
        long_entry = D("100000.123456789")
        fee = Fee(amount=D("0.00123000"), asset="USDT")
        closing = Portfolio(
            free_quote=D("1000"), positions={SYMBOL: _position(entry_fill=long_entry)}
        )
        restoring = Portfolio(free_quote=D("1000"))

        closed = closing.close_position(SYMBOL, exit_quote_total=AWKWARD_TOTAL, now=NOW, fee=fee)
        restored = restoring.book_restored_exit(
            _position(entry_fill=long_entry), exit_quote_total=AWKWARD_TOTAL, fee=fee, filled_at=NOW
        )

        assert restored == closed
        assert closing.ledger is not None
        assert restoring.ledger is not None
        assert restoring.ledger.realised_pnl == closing.ledger.realised_pnl

    def test_a_held_symbol_is_refused(self) -> None:
        """A position still in the book would be booked and still counted."""
        portfolio = Portfolio(free_quote=D("1000"), positions={SYMBOL: _position()})

        with pytest.raises(ValueError, match="is held"):
            portfolio.book_restored_exit(
                _position(), exit_quote_total=AWKWARD_TOTAL, fee=USDT_ZERO_FEE, filled_at=FILL_AT
            )

        assert portfolio.ledger is None

    def test_a_fee_outside_the_quote_asset_is_refused(self) -> None:
        """The money rule, as ``close_position`` enforces it."""
        portfolio = Portfolio(free_quote=D("1000"))

        with pytest.raises(FeeUnresolvableError, match="fee in USDT"):
            portfolio.book_restored_exit(
                _position(),
                exit_quote_total=AWKWARD_TOTAL,
                fee=Fee(amount=D("0.00000100"), asset="BTC"),
                filled_at=FILL_AT,
            )

        assert portfolio.ledger is None

    def test_a_naive_fill_time_is_refused(self) -> None:
        """A naive time would be read as local and move the booked day."""
        portfolio = Portfolio(free_quote=D("1000"))

        with pytest.raises(ValueError, match="filled_at"):
            portfolio.book_restored_exit(
                _position(),
                exit_quote_total=AWKWARD_TOTAL,
                fee=USDT_ZERO_FEE,
                filled_at=FILL_AT.replace(tzinfo=None),
            )

        assert portfolio.ledger is None


# --------------------------------------------------------------------------
# P-3h (M5l P93): the entry's own quote total, so realised carries the venue's exponent
# --------------------------------------------------------------------------
#: **ORDER 316324's EIGHT FILLS, MEASURED** -- `(price, quantity, quote quantity)` from
#: the `myTrades` capture whose SHA-256 is
#: `111d1c15a3c5fff56148f172bfbcbec85baf5aabe2128f34fb622cafe5463970`. It is
#: the entry that opened the position whose exit, order 327933, booked
#: `realised=5.201974900000000000000000` -- exponent -24 -- on 2026-09-10
#: (`M5l-209`). Eight prices, so `average_price` is a 28-digit quotient.
ENTRY_316324_FILLS = [
    ("78212.01000000", "0.01205000", "942.45472050"),
    ("78212.02000000", "0.00332000", "259.66390640"),
    ("78212.03000000", "0.00051000", "39.88813530"),
    ("78212.13000000", "0.00026000", "20.33515380"),
    ("78212.17000000", "0.00026000", "20.33516420"),
    ("78212.53000000", "0.00100000", "78.21253000"),
    ("78213.64000000", "0.00026000", "20.33554640"),
    ("78214.00000000", "0.00553000", "432.52342000"),
]
ENTRY_316324_QTY = D("0.02319000")
ENTRY_316324_TOTAL = D("1813.74857660")
#: Order 327933's quote total, the exit of that position, from the log capture
#: whose SHA-256 is
#: `3f7f551cf5c20d62e38cbe789a297f1db0d1871a99388d88e3f3f0f6db797528`.
EXIT_327933_TOTAL = D("1818.95055150")
EXIT_327933_REALISED = D("5.20197490")
#: What the quotient route logged: the same VALUE, exponent -24.
EXIT_327933_REALISED_VIA_QUOTIENT = D("5.201974900000000000000000")


def _entry_316324(*, with_total: bool, side: PositionSide = PositionSide.LONG) -> Position:
    """The position that entry opened: price = the quotient `to_order` computes."""
    return Position(
        symbol=SYMBOL,
        side=side,
        quantity=ENTRY_316324_QTY,
        entry_price=D("78214.00"),
        entry_fill_price=ENTRY_316324_TOTAL / ENTRY_316324_QTY,
        entry_quote_total=ENTRY_316324_TOTAL if with_total else None,
        entry_bar_time=NOW,
        protection=ProtectionState.UNKNOWN,
        opened_at=NOW,
        last_reconciled_at=NOW,
    )


class TestEntryQuoteTotal:
    """Both terms of realised are the venue's totals when the position carries one."""

    def test_the_fixture_is_the_measured_entry(self) -> None:
        """Eight distinct price levels, summing to the measured total and quantity.

        Without this the tests below could be passing on an invented number.
        """
        assert len({price for price, _qty, _quote in ENTRY_316324_FILLS}) == 8
        assert sum((D(qty) for _p, qty, _q in ENTRY_316324_FILLS), D(0)) == ENTRY_316324_QTY
        assert sum((D(quote) for _p, _q, quote in ENTRY_316324_FILLS), D(0)) == ENTRY_316324_TOTAL
        # The quotient is the 28-digit number that put exponent -24 on the ledger.
        assert (ENTRY_316324_TOTAL / ENTRY_316324_QTY).as_tuple().exponent == -23

    def test_a_multi_price_entry_books_at_exponent_minus_8_from_its_total(self) -> None:
        """THE FIX: `exit total - entry total`, both the venue's, exponent -8.

        MUTATIONS: ignore the total and take the quotient (the exponent test
        fails: it is -24), or subtract the total from the wrong side.
        """
        portfolio = Portfolio(
            free_quote=D("10000"), positions={SYMBOL: _entry_316324(with_total=True)}
        )

        pnl = portfolio.close_position(
            SYMBOL, exit_quote_total=EXIT_327933_TOTAL, now=NOW, fee=USDT_ZERO_FEE
        )

        assert pnl == EXIT_327933_REALISED
        assert pnl.as_tuple().exponent == -8
        assert portfolio.ledger is not None
        assert portfolio.ledger.realised_pnl == EXIT_327933_REALISED
        assert portfolio.ledger.realised_pnl.as_tuple().exponent == -8

    def test_without_the_total_the_same_entry_books_the_quotients_exponent(self) -> None:
        """THE FALLBACK, unchanged: the same VALUE at exponent -24, as the capture logged.

        MUTATION: the fallback is not taken (the position then books from no
        entry term at all and this fails).
        """
        portfolio = Portfolio(
            free_quote=D("10000"), positions={SYMBOL: _entry_316324(with_total=False)}
        )

        pnl = portfolio.close_position(
            SYMBOL, exit_quote_total=EXIT_327933_TOTAL, now=NOW, fee=USDT_ZERO_FEE
        )

        assert pnl == EXIT_327933_REALISED_VIA_QUOTIENT
        assert pnl.as_tuple().exponent == -24
        assert pnl == EXIT_327933_REALISED  # equal in VALUE: the defect is the exponent only

    def test_the_exit_fee_is_subtracted_once_from_the_total_based_figure(self) -> None:
        """R-a: net of the EXIT fee, gross of the entry's. MUTATION: subtract it twice, or not at all."""
        portfolio = Portfolio(
            free_quote=D("10000"), positions={SYMBOL: _entry_316324(with_total=True)}
        )
        fee = Fee(amount=D("0.37000000"), asset="USDT")

        pnl = portfolio.close_position(SYMBOL, exit_quote_total=EXIT_327933_TOTAL, now=NOW, fee=fee)

        assert pnl == EXIT_327933_REALISED - D("0.37000000")
        assert pnl.as_tuple().exponent == -8

    def test_a_short_books_the_entry_total_less_the_exit_total(self) -> None:
        """The side convention, with a total: a short's P&L is entry minus exit.

        MUTATION: flip the SHORT branch. FABRICATED: no short has ever been opened.
        """
        position = _entry_316324(with_total=True, side=PositionSide.SHORT)
        portfolio = Portfolio(free_quote=D("10000"), positions={SYMBOL: position})

        pnl = portfolio.close_position(
            SYMBOL, exit_quote_total=EXIT_327933_TOTAL, now=NOW, fee=USDT_ZERO_FEE
        )

        assert pnl == -EXIT_327933_REALISED

    def test_a_restored_exit_books_from_the_entry_total_too(self) -> None:
        """`book_restored_exit` shares `_realised_from_total`, so boot gets the fix too.

        MUTATION: ignore the total there.
        """
        portfolio = Portfolio(free_quote=D("1000"))

        pnl = portfolio.book_restored_exit(
            _entry_316324(with_total=True),
            exit_quote_total=EXIT_327933_TOTAL,
            fee=USDT_ZERO_FEE,
            filled_at=NOW,
        )

        assert pnl == EXIT_327933_REALISED
        assert pnl.as_tuple().exponent == -8

    def test_a_total_with_no_fill_price_is_still_refused(self) -> None:
        """The cost-basis check runs BEFORE the total is read.

        `classify_bookability`'s cost-basis fact already refuses a position
        with no `entry_fill_price`, and `unrealized_pnl` raises on it; the
        total does not make it bookable. MUTATION: read the total first.
        """
        position = _entry_316324(with_total=True).model_copy(update={"entry_fill_price": None})
        portfolio = Portfolio(free_quote=D("10000"), positions={SYMBOL: position})

        with pytest.raises(ValueError, match="no entry_fill_price"):
            portfolio.close_position(
                SYMBOL, exit_quote_total=EXIT_327933_TOTAL, now=NOW, fee=USDT_ZERO_FEE
            )

        assert SYMBOL in portfolio.positions
        assert portfolio.ledger is None


# --------------------------------------------------------------------------
# P-3e (M5l P94): a symbol the ledger does not hold raises; it never reports a booking
# --------------------------------------------------------------------------
class TestAnAbsentSymbolIsNeverBooked:
    """`close_position` used to return `Decimal(0)` here, which a caller read as a booking."""

    @pytest.mark.parametrize(
        "kwargs",
        [{"exit_price": D("110")}, {"exit_quote_total": D("220")}],
        ids=["by_price", "by_total"],
    )
    def test_an_absent_symbol_raises_a_typed_error_and_writes_nothing(
        self, kwargs: dict[str, Decimal]
    ) -> None:
        """Both exit limbs. Everything is compared by identity or value afterwards.

        MUTATION: restore the `return Decimal(0)`. A held symbol alongside
        proves the raise is about the NAMED symbol, not about an empty book.
        """
        held = _position()
        portfolio = Portfolio(free_quote=D("1000"), positions={"ETHUSDT": held})
        ledger_before = portfolio.ledger

        with pytest.raises(PositionNotHeldError, match="BTCUSDT"):
            portfolio.close_position(SYMBOL, now=NOW, fee=USDT_ZERO_FEE, **kwargs)

        assert portfolio.free_quote == D("1000")
        assert portfolio.ledger is ledger_before
        assert portfolio.ledger is None
        assert portfolio.positions == {"ETHUSDT": held}

    def test_the_error_is_a_trading_bot_error_and_not_an_exchange_error(self) -> None:
        """Typed so a caller can tell it from a venue failure. MUTATION: derive it from ExchangeError."""
        assert issubclass(PositionNotHeldError, TradingBotError)
        assert not issubclass(PositionNotHeldError, ExchangeError)


# --------------------------------------------------------------------------
# M5o H1: a late entry settlement gives the cost basis and trues up the debit.
# --------------------------------------------------------------------------
_ESTIMATE = D("1602.0000000000")
_PENDING_QTY = D("0.02000000")
_PENDING_QUOTE = D("1600.00000000")


def _pending_position(
    *, estimate: Decimal | None = _ESTIMATE, quantity: Decimal = _PENDING_QTY
) -> Position:
    """An entry that filled and whose fills could not be read: no price, no total, pending."""
    return Position(
        symbol=SYMBOL,
        side=PositionSide.LONG,
        quantity=quantity,
        entry_price=D("80100.00"),
        entry_fill_price=None,
        entry_quote_total=None,
        entry_settlement=EntrySettlementState.PENDING_SETTLEMENT,
        entry_settlement_attempts=3,
        entry_debit_estimate=estimate,
        entry_bar_time=NOW,
        protection=ProtectionState.UNKNOWN,
        opened_at=NOW,
    )


def _entry_settlement(
    *, quote: Decimal = _PENDING_QUOTE, quantity: Decimal = _PENDING_QTY
) -> EntrySettlement:
    return EntrySettlement(
        order_id="1001",
        quantity=quantity,
        quote_quantity=quote,
        price=quote / quantity,
        fees=(Fee(amount=D("0E-8"), asset="BTC"),),
        filled_at=NOW,
        fill_count=1,
    )


class TestCompleteEntrySettlement:
    """`Portfolio.complete_entry_settlement`, the one writer of PENDING_SETTLEMENT -> SETTLED."""

    def test_it_sets_the_cost_basis_and_credits_back_the_over_debit(self) -> None:
        """The position was debited the REQUESTED limit (80100.00 x 0.02 = 1602); 1600 left.

        EXACT: 8398.00 + 1602.0000000000 - 1600.00000000 = 8400. MUTATION: skip the
        credit (free_quote stays 8398.00); credit the whole estimate; credit the
        total instead of the difference.
        """
        position = _pending_position()
        portfolio = Portfolio(free_quote=D("8398.00"), positions={SYMBOL: position})

        portfolio.complete_entry_settlement(SYMBOL, _entry_settlement())

        assert portfolio.free_quote == D("8400.00")
        assert position.entry_quote_total == D("1600.00000000")
        assert position.entry_fill_price == D("80000")
        assert position.entry_settlement is EntrySettlementState.SETTLED
        assert position.entry_debit_estimate is None

    def test_a_restored_position_corrects_nothing(self) -> None:
        """No estimate means the boot seeded free_quote from the venue: nothing left to true up.

        MUTATION: credit `quantity x entry_price - total` whatever the estimate says.
        """
        position = _pending_position(estimate=None)
        portfolio = Portfolio(free_quote=D("8400.00"), positions={SYMBOL: position})

        portfolio.complete_entry_settlement(SYMBOL, _entry_settlement())

        assert portfolio.free_quote == D("8400.00")
        assert position.entry_settlement is EntrySettlementState.SETTLED

    def test_a_symbol_not_held_is_refused_and_nothing_is_written(self) -> None:
        portfolio = Portfolio(free_quote=D("100"), positions={"ETHUSDT": _pending_position()})

        with pytest.raises(PositionNotHeldError, match="BTCUSDT"):
            portfolio.complete_entry_settlement(SYMBOL, _entry_settlement())

        assert portfolio.free_quote == D("100")

    def test_a_position_that_is_not_pending_is_refused(self) -> None:
        """A settled position must not have its cost basis overwritten by a later read.

        MUTATION: drop the state check.
        """
        position = _position()
        portfolio = Portfolio(free_quote=D("100"), positions={SYMBOL: position})

        with pytest.raises(ValueError, match="is not pending settlement"):
            portfolio.complete_entry_settlement(SYMBOL, _entry_settlement())

        assert portfolio.free_quote == D("100")
        assert position.entry_fill_price == AWKWARD_ENTRY_FILL

    def test_a_settlement_of_another_quantity_is_refused_before_any_write(self) -> None:
        """A fill of a different size than the position records is an anomaly, not a cost basis.

        MUTATION: drop the quantity check. The pending position and the balance
        are asserted unchanged, which is what separates refusing from half-writing.
        """
        position = _pending_position()
        portfolio = Portfolio(free_quote=D("8398.00"), positions={SYMBOL: position})

        with pytest.raises(ValueError, match="against a position of"):
            portfolio.complete_entry_settlement(
                SYMBOL, _entry_settlement(quantity=D("0.01500000"), quote=D("1200.00000000"))
            )

        assert portfolio.free_quote == D("8398.00")
        assert position.entry_settlement is EntrySettlementState.PENDING_SETTLEMENT
        assert position.entry_fill_price is None

    def test_a_failed_credit_leaves_the_position_pending(self) -> None:
        """THE FALLIBLE STEP FIRST: a total above the estimate debits more, and free_quote is ge=0.

        0.5 + 1602 - 1604 < 0 raises on the assignment; the position must still be
        pending with no cost basis, so the next pass retries. MUTATION: write the
        position's fields before the balance.
        """
        position = _pending_position()
        portfolio = Portfolio(free_quote=D("0.5"), positions={SYMBOL: position})

        with pytest.raises(ValidationError):
            portfolio.complete_entry_settlement(SYMBOL, _entry_settlement(quote=D("1604.00000000")))

        assert position.entry_settlement is EntrySettlementState.PENDING_SETTLEMENT
        assert position.entry_fill_price is None
        assert position.entry_debit_estimate == D("1602.0000000000")
        assert portfolio.free_quote == D("0.5")


# --------------------------------------------------------------------------
# M5o H2 (R-OG): a sale that happened and cannot be booked until the basis exists.
# --------------------------------------------------------------------------
_SALE_TOTAL = D("1700.00000000")
_SALE_FEE = Fee(amount=D("1.70000000"), asset="USDT")


def _booking(
    *, quantity: Decimal = _PENDING_QTY, fee: Fee = _SALE_FEE, total: Decimal = _SALE_TOTAL
) -> PendingBooking:
    """The sale of ``_pending_position``'s 0.02 BTC, as the venue reported it: MEASURED."""
    return PendingBooking(
        order_id="2002",
        quantity=quantity,
        quote_total=total,
        total_source="venue",
        settlement=SaleSettlement(fee=fee, filled_at=NOW, fill_count=1),
    )


def _unmeasured_booking(
    *, quantity: Decimal = _PENDING_QTY, total: Decimal | None = _SALE_TOTAL
) -> PendingBooking:
    """The same sale with its own fills UNREAD (R-OG-1 (a)); the venue's total, if it gave one."""
    return PendingBooking(
        order_id="2002",
        quantity=quantity,
        quote_total=total,
        total_source=None if total is None else "venue",
    )


def _sale_exit_settlement(
    *, order_id: str = "2002", quantity: Decimal = _PENDING_QTY, quote: Decimal = _SALE_TOTAL
) -> ExitSettlement:
    """What reading the sale's fills returns: the fee, the fills' sum, the time, the count."""
    return ExitSettlement(
        order_id=order_id,
        fee=_SALE_FEE,
        quote_quantity=quote,
        quantity=quantity,
        filled_at=NOW,
        fill_count=1,
    )


class TestPendingBooking:
    """`Portfolio.record_pending_booking` and `complete_pending_booking`."""

    def test_a_recorded_sale_stays_counted_and_goes_untrusted(self) -> None:
        """The position stays, the balance does not move, protection reads UNKNOWN.

        MUTATION: delete the position on record (equity then understates by its value),
        credit the proceeds on record, or leave protection as it was (a trusted position
        whose legs are cancelled).
        """
        position = _pending_position()
        position.protection = ProtectionState.ACTIVE
        portfolio = Portfolio(free_quote=D("8398.00"), positions={SYMBOL: position})

        portfolio.record_pending_booking(SYMBOL, _booking())

        assert portfolio.positions[SYMBOL] is position
        assert position.pending_booking == _booking()
        assert position.protection is ProtectionState.UNKNOWN
        assert portfolio.free_quote == D("8398.00")

    def test_a_symbol_not_held_is_refused(self) -> None:
        portfolio = Portfolio(free_quote=D("100"), positions={"ETHUSDT": _pending_position()})

        with pytest.raises(PositionNotHeldError, match="BTCUSDT"):
            portfolio.record_pending_booking(SYMBOL, _booking())

    def test_a_second_booking_is_refused_and_the_first_stands(self) -> None:
        """MUTATION: drop the already-pending check -- the second sale overwrites the first."""
        position = _pending_position()
        portfolio = Portfolio(free_quote=D("100"), positions={SYMBOL: position})
        portfolio.record_pending_booking(SYMBOL, _booking())

        with pytest.raises(ValueError, match="already carries a pending booking"):
            portfolio.record_pending_booking(SYMBOL, _booking(total=D("1.00000000")))

        assert position.pending_booking == _booking()

    def test_a_sale_of_another_quantity_is_refused_before_any_write(self) -> None:
        """A partial sale cannot be expressed: nothing is recorded and protection is untouched.

        MUTATION: drop the quantity check. Protection is asserted unchanged, which is what
        separates refusing from half-writing.
        """
        position = _pending_position()
        position.protection = ProtectionState.ACTIVE
        portfolio = Portfolio(free_quote=D("100"), positions={SYMBOL: position})

        with pytest.raises(ValueError, match="a partial sale cannot be recorded"):
            portfolio.record_pending_booking(SYMBOL, _booking(quantity=D("0.01500000")))

        assert position.pending_booking is None
        assert position.protection is ProtectionState.ACTIVE

    def test_the_booking_books_what_a_booking_at_the_time_of_the_sale_would_have(self) -> None:
        """Same venue figures, same arithmetic, later: the realised figure and the credit are
        exactly what ``close_position`` returns for an identical position that was never
        pending.

        EXACT: 1700 - 1600 - 1.70 = 98.30, and 8400.00 + (1700 - 1.70) = 10098.30.
        MUTATION: book through a path of its own that omits the fee, or credits the total.
        """
        position = _pending_position()
        portfolio = Portfolio(free_quote=D("8398.00"), positions={SYMBOL: position})
        portfolio.record_pending_booking(SYMBOL, _booking())
        portfolio.complete_entry_settlement(SYMBOL, _entry_settlement())

        realised = portfolio.complete_pending_booking(SYMBOL, now=NOW)

        # The reference never carried a booking and had no debit estimate to true up, so
        # it starts from the 8400.00 the first portfolio reaches after its own true-up.
        reference = Portfolio(
            free_quote=D("8400.00"), positions={SYMBOL: _pending_position(estimate=None)}
        )
        reference.complete_entry_settlement(SYMBOL, _entry_settlement())
        expected = reference.close_position(
            SYMBOL, exit_quote_total=_SALE_TOTAL, now=NOW, fee=_SALE_FEE
        )
        assert realised == expected == D("98.30")
        assert portfolio.free_quote == D("10098.30")
        assert SYMBOL not in portfolio.positions

    def test_booking_while_the_basis_is_unknown_is_refused_and_writes_nothing(self) -> None:
        """The refusal is ``close_position``'s own enforcer, which runs before its first write.

        MUTATION: move the realised-figure computation in ``close_position`` after the
        credit -- the balance moves before the refusal. The position, its booking and
        the balance are asserted unchanged.
        """
        position = _pending_position()
        portfolio = Portfolio(free_quote=D("8398.00"), positions={SYMBOL: position})
        portfolio.record_pending_booking(SYMBOL, _booking())

        with pytest.raises(ValueError, match="cost basis is unknown"):
            portfolio.complete_pending_booking(SYMBOL, now=NOW)

        assert portfolio.positions[SYMBOL] is position
        assert position.pending_booking == _booking()
        assert portfolio.free_quote == D("8398.00")

    def test_a_position_with_no_booking_is_refused(self) -> None:
        """MUTATION: drop the booking check -- a position never sold is closed at ``None``."""
        portfolio = Portfolio(free_quote=D("100"), positions={SYMBOL: _position()})

        with pytest.raises(ValueError, match="carries no pending booking"):
            portfolio.complete_pending_booking(SYMBOL, now=NOW)

        assert SYMBOL in portfolio.positions

    def test_a_symbol_not_held_cannot_be_completed(self) -> None:
        portfolio = Portfolio(free_quote=D("100"), positions={"ETHUSDT": _pending_position()})

        with pytest.raises(PositionNotHeldError, match="BTCUSDT"):
            portfolio.complete_pending_booking(SYMBOL, now=NOW)


class TestTheSaleLeg:
    """R-OG-1 (a): a recorded sale may be UNMEASURED, and books only when BOTH legs are."""

    def test_reading_the_sales_fills_gives_it_the_fee_and_keeps_the_venues_total(self) -> None:
        """The venue's total stays the booked figure; the fee, time and count arrive.

        MUTATION: take the fills' sum when the venue gave a total (the venue's wins when it
        exists); or leave `settlement` unset.
        """
        position = _pending_position()
        portfolio = Portfolio(free_quote=D("8398.00"), positions={SYMBOL: position})
        portfolio.record_pending_booking(SYMBOL, _unmeasured_booking())

        portfolio.complete_sale_settlement(SYMBOL, _sale_exit_settlement(quote=D("1699.99000000")))

        booking = position.pending_booking
        assert booking is not None and booking.measured
        assert booking.figures() == (_SALE_TOTAL, "venue")
        assert booking.fee == _SALE_FEE and booking.fill_count == 1 and booking.filled_at == NOW
        assert portfolio.free_quote == D("8398.00")  # nothing credited by a measurement

    def test_a_sale_the_venue_never_priced_takes_its_fills_sum_as_the_total(self) -> None:
        """MUTATION: keep `None` for the total, or label the fills' sum `"venue"`."""
        position = _pending_position()
        portfolio = Portfolio(free_quote=D("8398.00"), positions={SYMBOL: position})
        portfolio.record_pending_booking(SYMBOL, _unmeasured_booking(total=None))

        portfolio.complete_sale_settlement(SYMBOL, _sale_exit_settlement(quote=D("1699.99000000")))

        booking = position.pending_booking
        assert booking is not None
        assert booking.figures() == (D("1699.99000000"), "fills")

    @pytest.mark.parametrize(
        ("settlement", "message"),
        [
            (_sale_exit_settlement(order_id="9999"), "is for sale 2002, not 9999"),
            (_sale_exit_settlement(quantity=D("0.01500000")), "against a booking of"),
        ],
        ids=["another-order", "another-quantity"],
    )
    def test_a_settlement_that_is_not_this_sale_is_refused_and_writes_nothing(
        self, settlement: ExitSettlement, message: str
    ) -> None:
        """MUTATION: drop either check. The booking is asserted unchanged."""
        position = _pending_position()
        portfolio = Portfolio(free_quote=D("8398.00"), positions={SYMBOL: position})
        portfolio.record_pending_booking(SYMBOL, _unmeasured_booking())

        with pytest.raises(ValueError, match=message):
            portfolio.complete_sale_settlement(SYMBOL, settlement)

        assert position.pending_booking == _unmeasured_booking()

    def test_a_sale_already_measured_is_not_measured_twice(self) -> None:
        """MUTATION: drop the already-measured check (a second read would overwrite the first)."""
        position = _pending_position()
        portfolio = Portfolio(free_quote=D("8398.00"), positions={SYMBOL: position})
        portfolio.record_pending_booking(SYMBOL, _booking())

        with pytest.raises(ValueError, match="already measured"):
            portfolio.complete_sale_settlement(SYMBOL, _sale_exit_settlement())

        assert position.pending_booking == _booking()

    def test_a_symbol_not_held_or_with_no_booking_cannot_be_measured(self) -> None:
        portfolio = Portfolio(
            free_quote=D("100"), positions={"ETHUSDT": _pending_position(), SYMBOL: _position()}
        )

        with pytest.raises(ValueError, match="carries no pending booking"):
            portfolio.complete_sale_settlement(SYMBOL, _sale_exit_settlement())
        with pytest.raises(PositionNotHeldError, match="SOLUSDT"):
            portfolio.complete_sale_settlement("SOLUSDT", _sale_exit_settlement())

    def test_the_trade_books_once_after_both_legs_and_not_before(self) -> None:
        """THE RULING: *"the trade is booked only when both legs are measured."*

        The basis is cured first and the sale is still unmeasured: refused, nothing written.
        Then the sale is measured and the same call books 98.30 and credits the proceeds once.
        MUTATION: book an unmeasured sale at the venue's total with a zero fee.
        """
        position = _pending_position()
        portfolio = Portfolio(free_quote=D("8398.00"), positions={SYMBOL: position})
        portfolio.record_pending_booking(SYMBOL, _unmeasured_booking())
        portfolio.complete_entry_settlement(SYMBOL, _entry_settlement())

        with pytest.raises(ValueError, match="not measured yet"):
            portfolio.complete_pending_booking(SYMBOL, now=NOW)
        assert SYMBOL in portfolio.positions and portfolio.ledger is None
        assert portfolio.free_quote == D("8400.00")  # only the entry's debit true-up moved it

        portfolio.complete_sale_settlement(SYMBOL, _sale_exit_settlement())
        realised = portfolio.complete_pending_booking(SYMBOL, now=NOW)

        assert realised == D("98.30")
        assert portfolio.free_quote == D("10098.30")
        assert portfolio.ledger is not None and portfolio.ledger.trades_count == 1
        assert SYMBOL not in portfolio.positions

    def test_a_restored_sale_books_ledger_only_once_both_legs_are_measured(self) -> None:
        """The restart case: the proceeds are already in the seeded balance.

        MUTATION: skip the measured check on the ledger-only path.
        """
        portfolio, position = _restored_owed_portfolio()
        position.pending_booking = _unmeasured_booking()
        portfolio.complete_entry_settlement(SYMBOL, _entry_settlement())

        with pytest.raises(ValueError, match="not measured yet"):
            portfolio.complete_pending_booking(SYMBOL, now=NOW)
        assert portfolio.ledger is None and SYMBOL in portfolio.positions

        portfolio.complete_sale_settlement(SYMBOL, _sale_exit_settlement())
        assert portfolio.complete_pending_booking(SYMBOL, now=NOW) == D("98.30")
        assert portfolio.free_quote == D("10000.00")


def _restored_owed_portfolio() -> tuple[Portfolio, Position]:
    """A position RESTORED at boot with its sale owed: the balance was seeded after the sale.

    ``free_quote`` is 10000.00 and ALREADY includes the sale's proceeds; the entry settles
    to 1600.00000000, so the sale (1700.00, fee 1.70) books 98.30 net.
    """
    position = _pending_position(estimate=None)
    position.pending_booking = _booking()
    position.pending_booking_in_balance = True
    return Portfolio(free_quote=D("10000.00"), positions={SYMBOL: position}), position


class TestARestoredPendingBooking:
    """R-OG at boot: the proceeds are already in the seeded balance, so the booking is LEDGER-ONLY."""

    def test_equity_does_not_count_the_sold_position_twice_but_still_needs_its_mark(self) -> None:
        """10000.00 and nothing more: the position is sold, its proceeds are in the balance.

        MUTATION: drop the skip (equity 10000 + 0.02 x 80000 = 11600, the money counted twice:
        sizes too large and a daily-loss threshold too generous); or skip the mark check
        (a position nobody can price slips past the contract).
        """
        portfolio, _ = _restored_owed_portfolio()

        assert portfolio.equity({SYMBOL: D("80000")}) == D("10000.00")
        with pytest.raises(ValueError, match="no mark price"):
            portfolio.equity({})

    def test_equity_still_counts_a_sale_made_by_this_process(self) -> None:
        """The flag is the restored case only: a sale this process made is not in the balance yet.

        MUTATION: skip the position whenever it carries a booking (equity then understates by
        its value for as long as the booking waits).
        """
        position = _pending_position(estimate=None)
        position.pending_booking = _booking()
        portfolio = Portfolio(free_quote=D("8398.00"), positions={SYMBOL: position})

        assert position.pending_booking_in_balance is False
        assert portfolio.equity({SYMBOL: D("80000")}) == D("8398.00") + _PENDING_QTY * D("80000")

    def test_the_restored_booking_accrues_the_ledger_and_never_touches_the_balance(self) -> None:
        """98.30 realised, the position gone, and ``free_quote`` exactly where the boot seeded it.

        MUTATION: complete through ``close_position`` (the balance becomes 11698.30: the sale
        credited twice); accrue before the cost-basis check; omit the fee.
        """
        portfolio, _ = _restored_owed_portfolio()
        portfolio.complete_entry_settlement(SYMBOL, _entry_settlement())

        realised = portfolio.complete_pending_booking(SYMBOL, now=NOW)

        assert realised == D("98.30")
        assert portfolio.free_quote == D("10000.00")
        assert portfolio.ledger is not None and portfolio.ledger.realised_pnl == D("98.30")
        assert SYMBOL not in portfolio.positions

    def test_a_restored_booking_with_no_basis_is_refused_and_writes_nothing(self) -> None:
        """The refusal runs before the accrual and the deletion. MUTATION: delete first."""
        portfolio, position = _restored_owed_portfolio()

        with pytest.raises(ValueError, match="cost basis is unknown"):
            portfolio.complete_pending_booking(SYMBOL, now=NOW)

        assert portfolio.positions[SYMBOL] is position
        assert portfolio.ledger is None
        assert portfolio.free_quote == D("10000.00")

    def test_a_restored_booking_in_another_asset_is_refused_before_any_write(self) -> None:
        """There is no converter: a BNB fee is refused, as ``close_position`` refuses it.

        MUTATION: drop the fee-asset check on the ledger-only path.
        """
        portfolio, position = _restored_owed_portfolio()
        position.pending_booking = _booking(fee=Fee(amount=D("0.00100000"), asset="BNB"))
        portfolio.complete_entry_settlement(SYMBOL, _entry_settlement())

        with pytest.raises(FeeUnresolvableError, match="no converter"):
            portfolio.complete_pending_booking(SYMBOL, now=NOW)

        assert portfolio.positions[SYMBOL] is position
        assert portfolio.ledger is None

    def test_a_restored_booking_with_a_naive_time_is_refused_before_any_write(self) -> None:
        """MUTATION: drop the awareness check on the ledger-only path."""
        portfolio, position = _restored_owed_portfolio()
        portfolio.complete_entry_settlement(SYMBOL, _entry_settlement())

        with pytest.raises(ValueError, match="timezone"):
            portfolio.complete_pending_booking(SYMBOL, now=NOW.replace(tzinfo=None))

        assert portfolio.positions[SYMBOL] is position
        assert portfolio.ledger is None
