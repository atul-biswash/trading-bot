"""M5o P172 step 3(b), R-OI-2 (2): the base an entry fee leaves under the lot step is dust on the
closed record. Fixtures B1 and B2 of ``docs/RUN_LEDGER.md`` section 134.

BTCUSDT: step ``0.00001``, bought ``0.0123`` for ``984.00`` at ``80000``, a base fee of ``0.000025``,
so ``0.012275`` is held by the account and ``0.01227`` is sellable: the difference, **0.000005**, is
the sub-step dust. Every fee is INVENTED (every captured commission is zero).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from trading_bot.core.enums import PositionSide, ProtectionState
from trading_bot.core.held import derive_held
from trading_bot.core.models import Fee, Position
from trading_bot.core.portfolio import ENTRY_FEE_SUB_STEP_REASON, Portfolio
from trading_bot.persistence import store as s

if TYPE_CHECKING:
    from pathlib import Path

D = Decimal
STEP = D("0.00001000")
BOUGHT = D("0.01230000")
BAR = datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc)
NOW = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)
FEE = D("0.00002500")
SUBSTEP = D("0.00000500")


def _position(*, fee: Decimal | None = FEE, asset: str = "BTC") -> Position:
    return Position(
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        quantity=BOUGHT,
        entry_price=D("80000.00"),
        entry_fill_price=D("80000.00"),
        entry_quote_total=D("984.00"),
        entry_fees=None if fee is None else (Fee(amount=fee, asset=asset),),
        entry_bar_time=BAR,
        protection=ProtectionState.UNKNOWN,
    )


def _portfolio() -> Portfolio:
    return Portfolio(free_quote=D("10000"), lot_steps={"BTCUSDT": STEP})


def _held_portfolio(**kwargs: object) -> tuple[Portfolio, Position]:
    portfolio = _portfolio()
    position = _position(**kwargs)  # type: ignore[arg-type]
    portfolio.restore_position(position)
    return portfolio, position


# --------------------------------------------------------------------------
# The derivation
# --------------------------------------------------------------------------
class TestTheSubstepIsDerivedWithHeld:
    def test_b1_the_floor_loses_a_sub_step_amount(self) -> None:
        """0.0123 - 0.000025 = 0.012275, floored to 0.01227: **0.000005** is under the step.

        MUTATION: derive no substep (survey `j1`); count the whole fee (`j2`).
        """
        figures = derive_held(
            executed=BOUGHT,
            fees=(Fee(amount=FEE, asset="BTC"),),
            base_asset="BTC",
            step=STEP,
            protective_quantity=None,
        )

        assert figures.held == D("0.01227000")
        assert figures.substep == SUBSTEP
        assert figures.substep < STEP

    def test_a_fee_that_lands_on_the_step_leaves_none(self) -> None:
        """0.0123 - 0.00003 = 0.01227 exactly on the step: nothing is dropped."""
        figures = derive_held(
            executed=BOUGHT,
            fees=(Fee(amount=D("0.00003000"), asset="BTC"),),
            base_asset="BTC",
            step=STEP,
            protective_quantity=None,
        )

        assert figures.substep == D("0")

    def test_no_base_fee_leaves_none_whatever_the_quantity(self) -> None:
        """A zero fee is not floored, so nothing is lost; a BNB fee takes no base at all."""
        for fees in (None, (Fee(amount=D("0"), asset="BTC"),), (Fee(amount=FEE, asset="BNB"),)):
            figures = derive_held(
                executed=D("0.01230400"),
                fees=fees,
                base_asset="BTC",
                step=STEP,
                protective_quantity=None,
            )
            assert figures.substep == D("0")

    def test_the_position_carries_it_and_record_held_writes_all_three(self) -> None:
        portfolio, position = _held_portfolio()

        assert position.entry_substep == SUBSTEP
        assert position.sellable_quantity == D("0.01227000")
        assert portfolio.closed_dust == []

    def test_record_held_defaults_the_substep_to_zero(self) -> None:
        position = _position(fee=None)

        position.record_held(D("0.0123"), D("0"))

        assert position.entry_substep == D("0")


# --------------------------------------------------------------------------
# The closes
# --------------------------------------------------------------------------
class TestAClosedPositionLeavesItsDust:
    def test_b1_a_whole_close_writes_one_dust_record(self) -> None:
        """MUTATION: `close_position` appends nothing (survey `j3`)."""
        portfolio, _position_held = _held_portfolio()

        portfolio.close_position(
            "BTCUSDT",
            exit_quote_total=D("990"),
            now=NOW,
            fee=Fee(amount=D("0.99"), asset="USDT"),
        )

        assert "BTCUSDT" not in portfolio.positions
        assert [
            (d.symbol, d.quantity, d.reason, d.realised, d.closed_at) for d in portfolio.closed_dust
        ] == [("BTCUSDT", SUBSTEP, ENTRY_FEE_SUB_STEP_REASON, D("0"), NOW)]
        assert portfolio.closed_dust[0].entry_bar_time == BAR

    def test_a_position_with_no_substep_writes_none(self) -> None:
        """The zero-rate identity: no base fee, no dust record. MUTATION: write a zero-quantity
        record (survey `j4`), which `DustClose` would refuse (`quantity > 0`)."""
        portfolio, _ = _held_portfolio(fee=None)

        portfolio.close_position(
            "BTCUSDT", exit_quote_total=D("990"), now=NOW, fee=Fee(amount=D("0"), asset="USDT")
        )

        assert portfolio.closed_dust == []

    def test_a_refused_close_leaves_no_dust_behind(self) -> None:
        """Written LAST, with the deletion: a booking that raises leaves the position and no record.

        MUTATION: write the dust before the fallible steps (survey `j5`).
        """
        portfolio, position = _held_portfolio()
        position.entry_fill_price = None
        position.entry_quote_total = None

        with pytest.raises(ValueError, match="cost basis"):
            portfolio.close_position(
                "BTCUSDT", exit_quote_total=D("990"), now=NOW, fee=Fee(amount=D("0"), asset="USDT")
            )

        assert "BTCUSDT" in portfolio.positions
        assert portfolio.closed_dust == []

    def test_a_dust_close_of_a_remainder_writes_the_substep_too(self) -> None:
        """The remainder's own dust is the executor's record; the entry's sub-step is the
        portfolio's, and both belong to the closed position. MUTATION: `close_dust` appends
        nothing (survey `j6`)."""
        portfolio, position = _held_portfolio()
        position.exited_quantity = D("0.01226000")
        position.quantity = D("0.00004000")
        position.exited_cost = D("980.80")
        position.exited_net_quote = D("990")
        position.booked_exit_order_ids = ("S1",)

        portfolio.close_dust("BTCUSDT", now=NOW)

        assert [d.quantity for d in portfolio.closed_dust] == [SUBSTEP]

    def test_a_restored_exit_booked_at_boot_writes_it_from_the_derived_held(self) -> None:
        """An exit that filled while the bot was down was never restored, so its held was never
        derived; the booking derives it. MUTATION: skip the derivation (survey `j7`)."""
        portfolio = _portfolio()
        position = _position()

        portfolio.book_restored_exit(
            position,
            exit_quote_total=D("990"),
            fee=Fee(amount=D("0.99"), asset="USDT"),
            filled_at=NOW,
        )

        assert [d.quantity for d in portfolio.closed_dust] == [SUBSTEP]

    def test_a_restored_pending_booking_writes_it_too(self) -> None:
        """The ledger-only completion of a sale owed at boot deletes the position as well.
        MUTATION: that branch appends nothing (survey `j8`)."""
        from trading_bot.core.enums import EntrySettlementState
        from trading_bot.core.models import PendingBooking, SaleSettlement

        portfolio, position = _held_portfolio()
        position.pending_booking = PendingBooking(
            order_id="777",
            quantity=position.sellable_quantity,
            quote_total=D("990"),
            total_source="venue",
            settlement=SaleSettlement(
                fee=Fee(amount=D("0.99"), asset="USDT"), filled_at=NOW, fill_count=1
            ),
        )
        position.pending_booking_in_balance = True
        assert position.entry_settlement is EntrySettlementState.SETTLED

        portfolio.complete_pending_booking("BTCUSDT", now=NOW)

        assert [d.quantity for d in portfolio.closed_dust] == [SUBSTEP]


# --------------------------------------------------------------------------
# The store
# --------------------------------------------------------------------------
def _dust_record(quantity: str = "0.00000500") -> s.DustCloseRecord:
    return s.DustCloseRecord(
        symbol="BTCUSDT",
        entry_bar_time=BAR,
        quantity=D(quantity),
        reason=ENTRY_FEE_SUB_STEP_REASON,
        realised=D("0"),
        closed_at=NOW,
    )


class TestTheDustSurvivesTheStore:
    def test_b2_a_sub_step_record_round_trips_with_its_reason(self, tmp_path: Path) -> None:
        """No new field and no new schema: the closed-dust record already has every column."""
        path = tmp_path / "state.json"

        s.save(s.PersistedState(dust_closes=(_dust_record(),)), path)
        loaded = s.load(path)

        assert loaded is not None
        assert loaded.dust_closes == (_dust_record(),)
        assert loaded.dust_closes[0].reason == ENTRY_FEE_SUB_STEP_REASON

    def test_b2_an_older_file_loads_with_its_dust_unchanged(self, tmp_path: Path) -> None:
        """A schema-10 file (written before `entry_dust`) carrying a dust close still loads.

        MUTATION: refuse the older version (survey `j9`).
        """
        path = tmp_path / "state.json"
        s.save(s.PersistedState(dust_closes=(_dust_record(),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["schema"] = 10
        payload.pop("fee_blocks")  # a schema-12 key (M5o P172, R-OI (6))
        path.write_text(json.dumps(payload), encoding="utf-8")

        loaded = s.load(path)

        assert loaded is not None
        assert loaded.dust_closes == (_dust_record(),)

    def test_b2_a_file_from_a_newer_build_is_refused(self, tmp_path: Path) -> None:
        """The loader refuses an unknown version rather than reading it. MUTATION: accept any
        version at or above the readable ones (survey `j10`)."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(dust_closes=(_dust_record(),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["schema"] = s.SCHEMA_VERSION + 1
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError):
            s.load(path)
