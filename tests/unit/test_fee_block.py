"""M5o P172 step 3(e), R-OI (6): the first third-asset commission blocks new entries on its symbol.

Fixtures D1 to D4 of ``docs/RUN_LEDGER.md`` section 134. The ruling: *"The authority on fee mode is
the settled fill's fee asset: the first third-asset fee blocks new entries on that symbol with one
CRITICAL until the owner resolves the account setting."* BTCUSDT bought 0.0123, a BNB commission of
0.00015 (INVENTED: every captured commission is zero). The trade's own net P&L is marked UNMEASURED
by `unmeasured_entry_fee_assets` and is tested in the portfolio's own suite.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from trading_bot.core.enums import EntrySettlementState, PositionSide, ProtectionState
from trading_bot.core.models import EntrySettlement, Fee, FeeBlock, Position
from trading_bot.core.portfolio import Portfolio
from trading_bot.persistence import store as s

if TYPE_CHECKING:
    from pathlib import Path

D = Decimal
BAR = datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc)
_LOGGER = "trading_bot.core.portfolio"
BNB = Fee(amount=D("0.00015000"), asset="BNB")


def _position(
    symbol: str = "BTCUSDT",
    *,
    fees: tuple[Fee, ...] | None = (BNB,),
    settlement: EntrySettlementState = EntrySettlementState.SETTLED,
) -> Position:
    return Position(
        symbol=symbol,
        side=PositionSide.LONG,
        quantity=D("0.0123"),
        entry_price=D("80000"),
        entry_fill_price=D("80000"),
        entry_quote_total=D("984"),
        entry_fees=fees,
        entry_settlement=settlement,
        entry_bar_time=BAR,
        protection=ProtectionState.UNKNOWN,
    )


def _portfolio() -> Portfolio:
    return Portfolio(
        free_quote=D("10000"), lot_steps={"BTCUSDT": D("0.00001"), "ETHUSDT": D("0.0001")}
    )


def _criticals(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == _LOGGER and vars(r).get("event") == "fee_asset_blocked"
    ]


class TestTheFirstThirdAssetFeeBlocksItsSymbol:
    def test_d1_a_bnb_fee_on_an_entry_blocks_the_symbol_with_one_critical(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """MUTATION: block nothing (survey `m1`); log at WARNING (`m2`); log on every settlement (`m3`)."""
        portfolio = _portfolio()

        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            portfolio.open_position(_position(), cost=D("984"))

        assert portfolio.is_fee_blocked("BTCUSDT")
        assert portfolio.fee_blocks["BTCUSDT"] == FeeBlock(asset="BNB", entry_bar_time=BAR)
        lines = _criticals(caplog)
        assert len(lines) == 1
        assert lines[0].levelno == logging.CRITICAL
        assert vars(lines[0]).get("fee_assets") == "BNB"
        assert "release_position.py --release-fee-block BTCUSDT" in str(vars(lines[0])["release"])

    def test_a_second_fill_in_the_same_asset_says_nothing_more(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        portfolio = _portfolio()
        portfolio.open_position(_position(), cost=D("984"))
        caplog.clear()

        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            portfolio.close_position(
                "BTCUSDT",
                exit_quote_total=D("990"),
                now=BAR,
                fee=Fee(amount=D("0.99"), asset="USDT"),
            )
            portfolio.open_position(_position(), cost=D("984"))

        assert _criticals(caplog) == []
        assert portfolio.is_fee_blocked("BTCUSDT")

    @pytest.mark.parametrize(
        "fees",
        [
            (Fee(amount=D("0.00002500"), asset="BTC"),),
            (Fee(amount=D("0.98"), asset="USDT"),),
            (),
            None,
        ],
        ids=["base-asset", "quote-asset", "none-charged", "never-recorded"],
    )
    def test_a_base_or_quote_fee_or_none_blocks_nothing(
        self, fees: tuple[Fee, ...] | None, caplog: pytest.LogCaptureFixture
    ) -> None:
        """MUTATION: a base-asset fee blocks too (survey `m4`)."""
        portfolio = _portfolio()

        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            portfolio.open_position(_position(fees=fees), cost=D("984"))

        assert portfolio.fee_blocks == {}
        assert _criticals(caplog) == []

    def test_d3_the_other_pair_is_unaffected(self) -> None:
        """MUTATION: key the block on nothing, so every symbol is blocked (survey `m5`)."""
        portfolio = _portfolio()
        portfolio.open_position(_position(), cost=D("984"))

        assert portfolio.is_fee_blocked("BTCUSDT")
        assert not portfolio.is_fee_blocked("ETHUSDT")

    def test_an_entry_that_settles_late_with_a_bnb_fee_blocks_too(self) -> None:
        """Held is unknown until the fills are read; the block is learned at that moment.

        MUTATION: note the fee only at open (survey `m6`)."""
        portfolio = _portfolio()
        pending = _position(fees=None, settlement=EntrySettlementState.PENDING_SETTLEMENT)
        portfolio.open_position(pending, cost=D("984"))
        assert portfolio.fee_blocks == {}

        portfolio.complete_entry_settlement(
            "BTCUSDT",
            EntrySettlement(
                order_id="1",
                quantity=D("0.0123"),
                quote_quantity=D("984"),
                price=D("80000"),
                fees=(BNB,),
                filled_at=BAR,
                fill_count=1,
            ),
        )

        assert portfolio.is_fee_blocked("BTCUSDT")

    def test_a_restored_position_whose_record_carries_the_fee_blocks_its_symbol(self) -> None:
        """The fee is on the persisted record, so a boot that restores it learns the block even
        where the block's own record is missing. MUTATION: restore without noting (survey `m7`)."""
        portfolio = _portfolio()

        portfolio.restore_position(_position())

        assert portfolio.is_fee_blocked("BTCUSDT")

    def test_a_block_restored_from_the_store_makes_a_restored_position_say_nothing(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One CRITICAL per block, not one per boot."""
        portfolio = _portfolio()
        portfolio.fee_blocks = {"BTCUSDT": FeeBlock(asset="BNB", entry_bar_time=BAR)}

        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            portfolio.restore_position(_position())

        assert _criticals(caplog) == []

    def test_d4_a_close_is_still_booked_on_a_blocked_symbol(self) -> None:
        """The block gates ENTRIES only: the position it was learned from closes and books."""
        portfolio = _portfolio()
        portfolio.open_position(_position(), cost=D("984"))

        portfolio.close_position(
            "BTCUSDT",
            exit_quote_total=D("990"),
            now=BAR,
            fee=Fee(amount=D("0.99"), asset="USDT"),
        )

        assert "BTCUSDT" not in portfolio.positions
        assert portfolio.is_fee_blocked("BTCUSDT")


# --------------------------------------------------------------------------
# The store, schema 12
# --------------------------------------------------------------------------
def _block(symbol: str = "BTCUSDT") -> s.FeeBlockRecord:
    return s.FeeBlockRecord(symbol=symbol, asset="BNB", entry_bar_time=BAR)


class TestSchemaTwelve:
    def test_d2_a_block_survives_the_store(self, tmp_path: Path) -> None:
        """MUTATION: omit the key from the dump (survey `m8`)."""
        path = tmp_path / "state.json"

        s.save(s.PersistedState(fee_blocks=(_block(),)), path)
        loaded = s.load(path)

        assert loaded is not None
        assert loaded.schema_version == 12
        assert loaded.fee_blocks == (_block(),)
        assert json.loads(path.read_text(encoding="utf-8"))["fee_blocks"] == [
            {"asset": "BNB", "entry_bar_time": BAR.isoformat(), "symbol": "BTCUSDT"}
        ]

    def test_a_version_eleven_file_loads_with_no_blocks(self, tmp_path: Path) -> None:
        """MUTATION: refuse the older version (survey `m9`)."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["schema"] = 11
        payload.pop("fee_blocks")
        path.write_text(json.dumps(payload), encoding="utf-8")

        loaded = s.load(path)

        assert loaded is not None
        assert loaded.fee_blocks == ()

    def test_a_version_eleven_file_carrying_the_key_is_corrupt(self, tmp_path: Path) -> None:
        """No build writes that shape. MUTATION: stop refusing it (survey `m10`)."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(fee_blocks=(_block(),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["schema"] = 11
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="arrived at schema 12"):
            s.load(path)

    def test_a_block_with_no_asset_is_refused(self) -> None:
        with pytest.raises(ValueError, match="asset"):
            s.FeeBlockRecord(symbol="BTCUSDT", asset="", entry_bar_time=BAR)
