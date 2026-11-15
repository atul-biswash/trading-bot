"""M5o P170 (H4, R-OI (2)): the netted protective quantity, from the calculation to the store.

Fixtures G1 to G4 and the store half of G9 of ``docs/RUN_LEDGER.md`` section 130. Every rate is
INVENTED: Testnet reports zero everywhere (section 120). BTCUSDT: step ``0.00001000``, tick
``0.01``, ``minQty 0.00001``, ``minNotional 5``, bought ``0.01230000``.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import ValidationError

from trading_bot.core.exceptions import ClientOrderError
from trading_bot.core.models import OtocoOrderListRequest, OtoOrderListRequest, SymbolInfo
from trading_bot.exchange.models import (
    enforce_oto_filters,
    enforce_otoco_filters,
    oto_request_to_params,
    otoco_request_to_params,
)
from trading_bot.execution.placement import netted_protective_quantity
from trading_bot.persistence import store as s

if TYPE_CHECKING:
    from pathlib import Path

D = Decimal
BAR = datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc)
STEP = D("0.00001000")
BOUGHT = D("0.01230000")
NETTED = D("0.01228000")


def _info(min_notional: str = "5") -> SymbolInfo:
    return SymbolInfo(
        symbol="BTCUSDT",
        base_asset="BTC",
        quote_asset="USDT",
        price_tick=D("0.01"),
        step_size=STEP,
        min_qty=D("0.00001000"),
        min_notional=D(min_notional),
    )


def _otoco(
    quantity: Decimal = BOUGHT,
    protective: Decimal | None = None,
    *,
    entry: str = "80000.00",
    stop: str = "78000.00",
    take: str = "84000.00",
) -> OtocoOrderListRequest:
    return OtocoOrderListRequest(
        symbol="BTCUSDT",
        quantity=quantity,
        entry_limit=D(entry),
        stop_price=D(stop),
        take_profit=D(take),
        entry_bar_time=BAR,
        protective_quantity=protective,
    )


def _oto(
    quantity: Decimal = BOUGHT,
    protective: Decimal | None = None,
    *,
    entry: str = "80000.00",
    stop: str = "78000.00",
    take: str = "84000.00",  # unused: an OTO has no take-profit; kept so both builders match
) -> OtoOrderListRequest:
    return OtoOrderListRequest(
        symbol="BTCUSDT",
        quantity=quantity,
        entry_limit=D(entry),
        stop_price=D(stop),
        entry_bar_time=BAR,
        protective_quantity=protective,
    )


# --------------------------------------------------------------------------
# The calculation
# --------------------------------------------------------------------------
class TestTheCalculation:
    def test_a_zero_rate_nets_nothing_and_says_so_with_none(self) -> None:
        """G1: identical to today. MUTATION: return the quantity itself instead of `None`."""
        assert netted_protective_quantity(BOUGHT, D("0"), STEP) is None

    def test_a_rate_of_a_tenth_of_a_percent_nets_to_0_01228(self) -> None:
        """G2: 0.01230000 x 0.999 = 0.0122877, floored to 0.00001 is exactly 0.01228000.

        MUTATION: return the quantity unchanged; round UP (0.01229000).
        """
        netted = netted_protective_quantity(BOUGHT, D("0.001"), STEP)

        assert netted == NETTED
        assert netted != BOUGHT
        assert netted != D("0.01229000")

    def test_it_floors_and_never_rounds_to_nearest(self) -> None:
        """0.0123 x 0.9999 = 0.01229877: nearest would give 0.01230, the floor is 0.01229."""
        assert netted_protective_quantity(BOUGHT, D("0.0001"), STEP) == D("0.01229000")

    def test_an_entry_of_one_lot_nets_to_nothing_and_is_refused(self) -> None:
        """One step at any positive rate floors to zero: no leg can rest for it."""
        with pytest.raises(ValueError, match="nets to nothing"):
            netted_protective_quantity(STEP, D("0.001"), STEP)

    @pytest.mark.parametrize("rate", [D("-0.001"), D("1"), D("1.5")])
    def test_a_rate_outside_zero_to_one_is_a_caller_bug(self, rate: Decimal) -> None:
        with pytest.raises(ValueError, match="0 <= rate < 1"):
            netted_protective_quantity(BOUGHT, rate, STEP)

    def test_a_non_positive_quantity_is_refused(self) -> None:
        with pytest.raises(ValueError, match="quantity must be > 0"):
            netted_protective_quantity(D("0"), D("0.001"), STEP)


# --------------------------------------------------------------------------
# The request types
# --------------------------------------------------------------------------
class TestTheRequestInvariant:
    @pytest.mark.parametrize("build", [_otoco, _oto])
    def test_none_is_the_whole_entry_and_equal_is_accepted(self, build: Any) -> None:
        assert build().protective_quantity is None
        assert build(protective=BOUGHT).protective_quantity == BOUGHT

    @pytest.mark.parametrize("build", [_otoco, _oto])
    def test_more_than_was_bought_is_refused(self, build: Any) -> None:
        """G4. MUTATION: allow up to twice the quantity."""
        with pytest.raises(ValidationError, match="exceeds quantity"):
            build(protective=BOUGHT + STEP)

    @pytest.mark.parametrize("build", [_otoco, _oto])
    def test_zero_is_refused(self, build: Any) -> None:
        with pytest.raises(ValidationError, match="protective_quantity must be > 0"):
            build(protective=D("0"))


# --------------------------------------------------------------------------
# The wire
# --------------------------------------------------------------------------
class TestTheWire:
    def test_an_otoco_rests_its_pending_legs_for_the_netted_quantity(self) -> None:
        """G2 at the mapper. MUTATION: `pendingQuantity` always the whole quantity."""
        params = otoco_request_to_params(_otoco(protective=NETTED))

        assert params["workingQuantity"] == "0.01230000"
        assert params["pendingQuantity"] == "0.01228000"

    def test_an_oto_rests_its_pending_leg_for_the_netted_quantity(self) -> None:
        params = oto_request_to_params(_oto(protective=NETTED))

        assert params["workingQuantity"] == "0.01230000"
        assert params["pendingQuantity"] == "0.01228000"

    @pytest.mark.parametrize(
        ("build", "mapper"), [(_otoco, otoco_request_to_params), (_oto, oto_request_to_params)]
    )
    def test_with_no_netting_the_two_quantities_are_identical_on_the_wire(
        self, build: Any, mapper: Any
    ) -> None:
        """G1: the wire is byte-for-byte what it was before the field existed."""
        params = mapper(build())

        assert params["pendingQuantity"] == params["workingQuantity"] == "0.01230000"


# --------------------------------------------------------------------------
# Enforcement
# --------------------------------------------------------------------------
class TestEnforcement:
    @pytest.mark.parametrize("enforce", [enforce_otoco_filters, enforce_oto_filters])
    def test_a_netted_quantity_on_the_step_passes_unchanged(self, enforce: Any) -> None:
        build = _otoco if enforce is enforce_otoco_filters else _oto

        sized = enforce(build(protective=NETTED), _info())

        assert sized.quantity == BOUGHT
        assert sized.protective_quantity == NETTED

    @pytest.mark.parametrize("enforce", [enforce_otoco_filters, enforce_oto_filters])
    def test_none_stays_none(self, enforce: Any) -> None:
        build = _otoco if enforce is enforce_otoco_filters else _oto

        assert enforce(build(), _info()).protective_quantity is None

    def test_an_off_step_protective_quantity_is_rounded_down(self) -> None:
        sized = enforce_otoco_filters(_otoco(protective=D("0.012285")), _info())

        assert sized.protective_quantity == NETTED

    @pytest.mark.parametrize("enforce", [enforce_otoco_filters, enforce_oto_filters])
    def test_the_stop_leg_is_checked_at_the_netted_quantity(self, enforce: Any) -> None:
        """G3. Bought 0.00006 at a stop of 90000: the whole notional is 5.40 and clears 5, but
        the netted 0.00005 gives 4.50 and does not. The WORKING leg would pass; the stop leg does
        not, and the venue evaluates the stop leg for its own quantity.

        MUTATION: check only the working quantity.
        """
        build = _otoco if enforce is enforce_otoco_filters else _oto
        request = build(
            quantity=D("0.00006000"),
            protective=D("0.00005000"),
            entry="95000.00",
            stop="90000.00",
            take="99000.00",
        )

        with pytest.raises(ClientOrderError, match="protective stop leg"):
            enforce(request, _info())

    @pytest.mark.parametrize("enforce", [enforce_otoco_filters, enforce_oto_filters])
    def test_the_whole_quantity_alone_would_have_passed_g3(self, enforce: Any) -> None:
        """The control arm of G3: the same entry with no netting is accepted."""
        build = _otoco if enforce is enforce_otoco_filters else _oto
        request = build(
            quantity=D("0.00006000"), entry="95000.00", stop="90000.00", take="99000.00"
        )

        assert enforce(request, _info()).quantity == D("0.00006000")

    def test_a_protective_quantity_that_rounds_to_zero_is_refused(self) -> None:
        with pytest.raises(ClientOrderError, match="rounds to zero"):
            enforce_otoco_filters(_otoco(protective=D("0.000005")), _info())


# --------------------------------------------------------------------------
# The store, schema 10
# --------------------------------------------------------------------------
def _pending(protective: Decimal | None) -> s.PendingRecord:
    """A placement on a DIFFERENT symbol from `_position`'s: one symbol cannot hold both."""
    return s.PendingRecord(
        symbol="ETHUSDT",
        entry_bar_time=BAR,
        generation=0,
        quantity=BOUGHT,
        entry_limit=D("80000.00"),
        stop_loss=D("78000.00"),
        take_profit=D("84000.00"),
        protective_quantity=protective,
    )


def _position(protective: Decimal | None) -> s.PositionRecord:
    return s.PositionRecord(
        kind="position",
        symbol="BTCUSDT",
        entry_bar_time=BAR,
        generation=0,
        quantity=BOUGHT,
        entry_limit=D("80000.00"),
        stop_loss=D("78000.00"),
        take_profit=D("84000.00"),
        protective_quantity=protective,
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


def _as_version(path: Path, version: int, *, drop_key: bool, extra_key: bool = False) -> None:
    """Rewrite the saved file as an older (or newer) schema, optionally without or with the key."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["schema"] = version
    if version <= 11:
        # Schema 12 (M5o P172, R-OI (6)) added the file's `fee_blocks`; no older build wrote it.
        payload.pop("fee_blocks", None)
    for entry in (*payload["pending"], *payload["positions"]):
        if version <= 10:
            # Schema 11 (M5o P171) added `entry_dust`; no schema-10 or older build wrote it.
            entry.pop("entry_dust", None)
        if drop_key:
            entry.pop("protective_quantity", None)
        if extra_key:
            entry["protective_quantity"] = "0.01228000"
    path.write_text(json.dumps(payload), encoding="utf-8")


class TestSchemaTen:
    def test_both_records_round_trip_the_netted_quantity(self, tmp_path: Path) -> None:
        """G9. MUTATION: omit the key from the position dump."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position(NETTED),), pending=(_pending(NETTED),)), path)

        loaded = s.load(path)

        assert loaded is not None
        # **OVERTURNED BY M5o P171 (R-OI-1 (1)), quoted.** Old: `loaded.schema_version == 10`.
        # **OVERTURNED AGAIN BY M5o P172 (R-OI (6)), quoted.** Old: `== 11`.
        assert loaded.schema_version == 12
        assert loaded.positions[0].protective_quantity == NETTED
        assert loaded.pending[0].protective_quantity == NETTED  # type: ignore[union-attr]

    def test_none_round_trips_as_null(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position(None),), pending=(_pending(None),)), path)

        payload = json.loads(path.read_text(encoding="utf-8"))
        loaded = s.load(path)

        assert payload["positions"][0]["protective_quantity"] is None
        assert payload["pending"][0]["protective_quantity"] is None
        assert loaded is not None
        assert loaded.positions[0].protective_quantity is None

    def test_a_version_nine_file_loads_with_the_whole_quantity(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position(None),), pending=(_pending(None),)), path)
        _as_version(path, 9, drop_key=True)

        loaded = s.load(path)

        assert loaded is not None
        assert loaded.positions[0].protective_quantity is None
        assert loaded.pending[0].protective_quantity is None  # type: ignore[union-attr]

    def test_a_version_nine_position_carrying_the_key_is_corrupt(self, tmp_path: Path) -> None:
        """No build writes that shape. MUTATION: stop refusing it."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position(None),)), path)
        _as_version(path, 9, drop_key=False, extra_key=True)

        with pytest.raises(s.StoreCorruptError, match="arrived at schema 10"):
            s.load(path)

    def test_a_version_nine_placement_carrying_the_key_is_corrupt(self, tmp_path: Path) -> None:
        path = tmp_path / "state.json"
        s.save(s.PersistedState(pending=(_pending(None),)), path)
        _as_version(path, 9, drop_key=False, extra_key=True)

        with pytest.raises(s.StoreCorruptError, match="arrived at schema 10"):
            s.load(path)

    @pytest.mark.parametrize("which", ["positions", "pending"])
    def test_a_version_ten_record_that_lost_the_key_is_corrupt(
        self, tmp_path: Path, which: str
    ) -> None:
        """Required, not defaulted: a truncated record must not read as "the whole quantity"."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position(None),), pending=(_pending(None),)), path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload[which][0].pop("protective_quantity")
        path.write_text(json.dumps(payload), encoding="utf-8")

        with pytest.raises(s.StoreCorruptError, match="protective_quantity"):
            s.load(path)

    def test_version_thirteen_is_refused(self, tmp_path: Path) -> None:
        """**OVERTURNED BY M5o P171 (R-OI-1 (1)), quoted.** Old: version eleven, `match="schema 11"`
        (and the test was named `..._version_eleven_...`); schema 11 is current now.
        **OVERTURNED AGAIN BY M5o P172 (R-OI (6)), quoted.** Old: version twelve, `match="schema
        12"` and `..._version_twelve_...`; schema 12 is current now."""
        path = tmp_path / "state.json"
        s.save(s.PersistedState(positions=(_position(None),)), path)
        _as_version(path, 13, drop_key=False)

        with pytest.raises(s.StoreCorruptError, match="schema 13"):
            s.load(path)
