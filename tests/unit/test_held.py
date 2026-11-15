"""M5o P171 (H4 step 3(d), R-OI-1 (4)): the held quantity and the residue.

Every figure is worked by hand on INVENTED fees (every commission any capture holds is zero,
``docs/RUN_LEDGER.md`` section 120): H1, H4, H5, H9 and H10 of section 132. BTCUSDT: step
``0.00001000``, bought ``0.01230000``, rate ``0.001`` so the protective quantity is ``0.01228000``.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from trading_bot.core.enums import EntrySettlementState, PositionSide, ProtectionState
from trading_bot.core.held import derive_held
from trading_bot.core.models import EntrySettlement, Fee, Position
from trading_bot.core.portfolio import Portfolio
from trading_bot.persistence import store as s

if TYPE_CHECKING:
    from pathlib import Path

D = Decimal
STEP = D("0.00001000")
BOUGHT = D("0.01230000")
P = D("0.01228000")
BAR = datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc)


def _btc(amount: str) -> Fee:
    return Fee(amount=D(amount), asset="BTC")


# --------------------------------------------------------------------------
# The pure derivation
# --------------------------------------------------------------------------
class TestTheDerivation:
    def test_h1_an_exact_base_fee_leaves_held_equal_to_the_protective_quantity(self) -> None:
        """0.0123 - 0.0000123 = 0.0122877, floored to 0.01228: equal to P, no residue.

        MUTATION: ignore the fee (held 0.0123); skip the floor (held 0.0122877).
        """
        figures = derive_held(
            executed=BOUGHT,
            fees=(_btc("0.00001230"),),
            base_asset="BTC",
            step=STEP,
            protective_quantity=P,
        )

        assert figures.held == D("0.01228000")
        assert figures.residue == D("0")
        assert figures.base_fee == D("0.00001230")

    def test_h4_a_smaller_fee_leaves_a_residue_of_one_lot(self) -> None:
        """0.0123 - 0.000005 = 0.012295, floored 0.01229; residue 0.01229 - 0.01228 = 0.00001."""
        figures = derive_held(
            executed=BOUGHT,
            fees=(_btc("0.00000500"),),
            base_asset="BTC",
            step=STEP,
            protective_quantity=P,
        )

        assert figures.held == D("0.01229000")
        assert figures.residue == D("0.00001000")

    def test_h5_a_fee_that_leaves_only_sub_step_base_beyond_the_legs_has_no_residue(self) -> None:
        """0.0123 - 0.000012 = 0.012288, floored 0.01228 = P: the 0.000008 is unsellable, and the
        residue is zero, because residue is measured after the floor."""
        figures = derive_held(
            executed=BOUGHT,
            fees=(_btc("0.00001200"),),
            base_asset="BTC",
            step=STEP,
            protective_quantity=P,
        )

        assert figures.held == D("0.01228000")
        assert figures.residue == D("0")

    def test_h9_a_zero_fee_holds_everything_that_was_bought(self) -> None:
        """The zero-rate identity: held is the quantity, whatever the legs rest for."""
        for protective in (None, BOUGHT):
            figures = derive_held(
                executed=BOUGHT,
                fees=(_btc("0.00000000"),),
                base_asset="BTC",
                step=STEP,
                protective_quantity=protective,
            )
            assert figures.held == BOUGHT
            assert figures.residue == D("0")

    def test_h10_a_bnb_fee_takes_nothing_from_the_base(self) -> None:
        """held equals executed; the legs rest for 0.01228, so the residue is 0.00002.

        MUTATION: let a fee of any asset subtract.
        """
        figures = derive_held(
            executed=BOUGHT,
            fees=(Fee(amount=D("0.00015000"), asset="BNB"),),
            base_asset="BTC",
            step=STEP,
            protective_quantity=P,
        )

        assert figures.held == BOUGHT
        assert figures.base_fee == D("0")
        assert figures.residue == D("0.00002000")

    def test_a_quote_asset_fee_takes_nothing_from_the_base_either(self) -> None:
        figures = derive_held(
            executed=BOUGHT,
            fees=(Fee(amount=D("0.98400000"), asset="USDT"),),
            base_asset="BTC",
            step=STEP,
            protective_quantity=None,
        )

        assert figures.held == BOUGHT

    def test_every_base_fill_fee_is_summed(self) -> None:
        figures = derive_held(
            executed=BOUGHT,
            fees=(_btc("0.00000500"), _btc("0.00000500")),
            base_asset="BTC",
            step=STEP,
            protective_quantity=None,
        )

        assert figures.base_fee == D("0.00001000")
        assert figures.held == D("0.01229000")

    def test_unrecorded_fees_subtract_nothing(self) -> None:
        """`None` is "never recorded": the position books gross, and held is the quantity."""
        figures = derive_held(
            executed=BOUGHT, fees=None, base_asset="BTC", step=STEP, protective_quantity=None
        )

        assert figures.held == BOUGHT

    def test_held_is_never_negative(self) -> None:
        """A fee larger than the entry clamps at zero. MUTATION: drop the `max(0, ...)` clamp."""
        figures = derive_held(
            executed=BOUGHT,
            fees=(_btc("0.02000000"),),
            base_asset="BTC",
            step=STEP,
            protective_quantity=None,
        )

        assert figures.held == D("0")

    def test_the_residue_is_never_negative_when_held_is_below_the_legs(self) -> None:
        """H2's derivation: held 0.01227 under P 0.01228 is a shortfall, not a negative residue.

        MUTATION: drop the `max(0, ...)` on the residue.
        """
        figures = derive_held(
            executed=BOUGHT,
            fees=(_btc("0.00002500"),),
            base_asset="BTC",
            step=STEP,
            protective_quantity=P,
        )

        assert figures.held == D("0.01227000")
        assert figures.residue == D("0")

    def test_a_step_of_zero_leaves_held_unrounded(self) -> None:
        figures = derive_held(
            executed=BOUGHT,
            fees=(_btc("0.0000123"),),
            base_asset="BTC",
            step=D("0"),
            protective_quantity=None,
        )

        assert figures.held == D("0.0122877")

    def test_a_non_positive_entry_is_refused(self) -> None:
        with pytest.raises(ValueError, match="positive quantity"):
            derive_held(
                executed=D("0"), fees=None, base_asset="BTC", step=STEP, protective_quantity=None
            )


# --------------------------------------------------------------------------
# The position and the portfolio
# --------------------------------------------------------------------------
def _position(
    *,
    fees: tuple[Fee, ...] | None = None,
    protective: Decimal | None = None,
    settlement: EntrySettlementState = EntrySettlementState.SETTLED,
    symbol: str = "BTCUSDT",
    **extra: Any,
) -> Position:
    return Position(
        symbol=symbol,
        side=PositionSide.LONG,
        quantity=BOUGHT,
        entry_price=D("80000.00"),
        entry_fees=fees,
        entry_settlement=settlement,
        entry_bar_time=BAR,
        protection=ProtectionState.UNKNOWN,
        protective_quantity=protective,
        **extra,
    )


def _portfolio() -> Portfolio:
    return Portfolio(free_quote=D("10000"), lot_steps={"BTCUSDT": STEP})


class TestThePosition:
    def test_a_position_that_was_never_derived_sells_its_quantity(self) -> None:
        """`entry_held` `None` is today's behaviour. MUTATION: return `0` when it is `None`."""
        position = _position()

        assert position.entry_held is None
        assert position.sellable_quantity == BOUGHT

    def test_the_sellable_quantity_is_held_less_what_was_sold(self) -> None:
        position = _position()
        position.record_held(D("0.01229000"), D("0.00001000"))
        position.exited_quantity = D("0.01000000")

        assert position.sellable_quantity == D("0.00229000")

    def test_record_held_writes_both_figures(self) -> None:
        position = _position()

        position.record_held(D("0.01229000"), D("0.00001000"))

        assert position.entry_held == D("0.01229000")
        assert position.entry_dust == D("0.00001000")


class TestThePortfolioDerivesHeld:
    def test_opening_a_position_derives_held_and_the_residue(self) -> None:
        """H4 at dispatch. MUTATION: do not derive at `open_position`."""
        portfolio = _portfolio()
        position = _position(fees=(_btc("0.00000500"),), protective=P)

        portfolio.open_position(position, cost=D("984"))

        assert position.entry_held == D("0.01229000")
        assert position.entry_dust == D("0.00001000")
        assert position.sellable_quantity == D("0.01229000")
        assert position.quantity == BOUGHT  # what was bought is untouched

    def test_a_zero_fee_position_sells_what_it_bought(self) -> None:
        """H9: identical to today at every SELL site, here through the property."""
        portfolio = _portfolio()
        position = _position(fees=(_btc("0.00000000"),))

        portfolio.open_position(position, cost=D("984"))

        assert position.sellable_quantity == position.quantity
        assert position.entry_dust == D("0")

    def test_a_position_pending_settlement_is_not_derived(self) -> None:
        """Held is unknown until the entry's fills are read (R-OI-1 (5))."""
        portfolio = _portfolio()
        position = _position(settlement=EntrySettlementState.PENDING_SETTLEMENT)

        portfolio.open_position(position, cost=D("984"))

        assert position.entry_held is None
        assert position.sellable_quantity == BOUGHT

    def test_settling_a_pending_entry_derives_held(self) -> None:
        """MUTATION: do not derive in `complete_entry_settlement`."""
        portfolio = _portfolio()
        position = _position(settlement=EntrySettlementState.PENDING_SETTLEMENT, protective=P)
        portfolio.open_position(position, cost=D("984"))
        settlement = EntrySettlement(
            order_id="1",
            quantity=BOUGHT,
            quote_quantity=D("984"),
            price=D("80000"),
            fees=(_btc("0.00000500"),),
            filled_at=BAR,
            fill_count=1,
        )

        portfolio.complete_entry_settlement("BTCUSDT", settlement)

        assert position.entry_held == D("0.01229000")
        assert position.entry_dust == D("0.00001000")

    def test_restoring_a_position_derives_held_from_its_persisted_fees(self) -> None:
        """H7: held is memory-only and is re-derived from the persisted quantity and fees."""
        portfolio = _portfolio()
        position = _position(fees=(_btc("0.00000500"),), protective=P)

        portfolio.restore_position(position)

        assert position.entry_held == D("0.01229000")
        assert position.entry_dust == D("0.00001000")

    def test_a_part_sold_position_derives_held_over_what_was_bought(self) -> None:
        """held is of the WHOLE entry (quantity + exited), and the parts come off after."""
        portfolio = _portfolio()
        position = _position(fees=(_btc("0.00000500"),), protective=P)
        position.quantity = D("0.00230000")
        position.exited_quantity = D("0.01000000")
        position.exited_net_quote = D("780")
        position.exited_cost = D("780")
        position.booked_exit_order_ids = ("S1",)

        portfolio.restore_position(position)

        assert position.entry_held == D("0.01229000")
        assert position.sellable_quantity == D("0.00229000")

    def test_a_symbol_that_is_not_quoted_in_the_portfolios_asset_is_left_underived(self) -> None:
        portfolio = _portfolio()
        position = _position(fees=(_btc("0.00000500"),), symbol="BTCEUR")

        portfolio.restore_position(position)

        assert position.entry_held is None

    def test_the_residue_survives_to_the_record_the_portfolio_writes(self) -> None:
        """What is derived here is what the root converts and persists (the conversion is
        tested at the root); the position carries the figure the record will."""
        portfolio = _portfolio()
        position = _position(fees=(_btc("0.00000500"),), protective=P)

        portfolio.open_position(position, cost=D("984"))

        assert portfolio.positions["BTCUSDT"].entry_dust == D("0.00001000")

    def test_the_lot_step_is_what_floors_held(self) -> None:
        """MUTATION: ignore `lot_steps`. With no step the held figure is exact, unrounded."""
        position = _position(fees=(_btc("0.00000500"),))
        unrounded = Portfolio(free_quote=D("10000"))

        unrounded.restore_position(position)

        assert position.entry_held == D("0.01229500")


# --------------------------------------------------------------------------
# Schema 11
# --------------------------------------------------------------------------
def _record(entry_dust: str = "0.00001000") -> s.PositionRecord:
    return s.PositionRecord(
        kind="position",
        symbol="BTCUSDT",
        entry_bar_time=BAR,
        generation=0,
        quantity=BOUGHT,
        entry_limit=D("80000.00"),
        stop_loss=D("78000.00"),
        take_profit=D("84000.00"),
        protective_quantity=P,
        entry_dust=D(entry_dust),
        settlement="settled",
        settlement_attempts=0,
        pending_booking=None,
        sale_settlement_attempts=0,
        exited_quantity=D("0"),
        exited_net_quote=D("0"),
        booked_exit_order_ids=(),
        exited_cost=D("0"),
        pending_parts=(),
        entry_fees=(s.FeeRecord(amount=D("0.00000500"), asset="BTC"),),
    )


class TestSchemaEleven:
    def test_the_residue_round_trips_exactly(self, tmp_path: Path) -> None:
        """MUTATION: write `0` for it in the dump (survey `b5`)."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_record(),)), path)

        loaded = s.load(path)

        assert loaded is not None
        # **OVERTURNED BY M5o P172 (R-OI (6)), quoted.** Old: `loaded.schema_version == 11`.
        assert loaded.schema_version == 12
        assert loaded.positions[0].entry_dust == D("0.00001000")
        assert json.loads(path.read_text(encoding="utf-8"))["positions"][0]["entry_dust"] == (
            "0.00001000"
        )

    def test_a_version_ten_file_loads_with_no_residue(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_record(),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["schema"] = 10
        payload.pop("fee_blocks")  # a schema-12 key (M5o P172, R-OI (6))
        for entry in payload["positions"]:
            entry.pop("entry_dust")
        path.write_text(json.dumps(payload), encoding="utf-8")

        loaded = s.load(path)

        assert loaded is not None
        assert loaded.positions[0].entry_dust == D("0")

    def test_a_version_ten_record_carrying_the_key_is_corrupt(self, tmp_path: Path) -> None:
        """No build writes that shape. MUTATION: stop refusing it (survey `b6`)."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_record(),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["schema"] = 10
        payload.pop("fee_blocks")  # a schema-12 key (M5o P172, R-OI (6))
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="arrived at schema 11"):
            s.load(path)

    def test_a_current_record_that_lost_the_key_is_corrupt(self, tmp_path: Path) -> None:
        """Required, not defaulted: a truncated record must not read as "no residue"."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_record(),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["positions"][0].pop("entry_dust")
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="entry_dust"):
            s.load(path)

    def test_a_negative_residue_is_refused(self) -> None:
        with pytest.raises(ValueError, match="entry_dust"):
            _record("-0.00001000")
