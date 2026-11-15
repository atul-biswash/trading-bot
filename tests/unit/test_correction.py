"""M5o P171 commit D (R-OI-1 (6)): the settlement correction's pure half, and its wire.

The ruling: *"Held below protective: cancel the OCO and place a new one sized to held with the next
generation's client ids, up to 3 attempts in the same bar; if none succeeds, complete the exit by a
MARKET sell of held. Held above protective: the difference is persisted residue, and nothing is
placed for it."* Fixtures H2, H3, H4 and H5 of ``docs/RUN_LEDGER.md`` section 132, here without a
venue; the executor's half is in ``test_executor.py``.

**THE OCO WIRE IS UNMEASURED.** Every assertion about ``oco_request_to_params`` is against the
documented parameter set and the repository's own id scheme, never against a venue answer: no capture
holds an OCO placement. BTCUSDT: step ``0.00001``, tick ``0.01``, ``minQty 0.00001``, ``minNotional 5``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from trading_bot.core.enums import EntrySettlementState, PositionSide, ProtectionState
from trading_bot.core.exceptions import ClientFilterRejectedError, ClientOrderError
from trading_bot.core.models import Fee, OcoOrderListRequest, PendingBooking, Position, SymbolInfo
from trading_bot.exchange.ids import (
    OrderListLeg,
    client_order_id,
    list_client_order_id,
    parse_list_client_order_id,
)
from trading_bot.exchange.models import enforce_oco_filters, oco_request_to_params
from trading_bot.execution.correction import (
    CORRECTION_ATTEMPT_LIMIT,
    list_generation,
    needs_correction,
    plan_correction,
)

D = Decimal
SYMBOL = "BTCUSDT"
BAR = datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc)
PROTECTIVE = D("0.01228000")
HELD = D("0.01227000")
TARGET = D("84000.00")


def _info() -> SymbolInfo:
    return SymbolInfo(
        symbol=SYMBOL,
        base_asset="BTC",
        quote_asset="USDT",
        price_tick=D("0.01"),
        step_size=D("0.00001000"),
        min_qty=D("0.00001000"),
        min_notional=D("5"),
    )


def _position(
    *,
    held: Decimal | None = HELD,
    protective: Decimal | None = PROTECTIVE,
    take_profit: Decimal | None = TARGET,
    generation: int = 0,
    **overrides: object,
) -> Position:
    """A settled long bought at 0.0123 whose legs rest for ``protective`` and whose held is ``held``."""
    fields: dict[str, object] = {
        "symbol": SYMBOL,
        "side": PositionSide.LONG,
        "quantity": D("0.01230000"),
        "entry_price": D("80000.00"),
        "entry_fill_price": D("80000.00"),
        "entry_quote_total": D("984.00"),
        "entry_bar_time": BAR,
        "protection": ProtectionState.ACTIVE,
        "order_list_id": list_client_order_id(SYMBOL, BAR, generation=generation),
        "venue_order_list_id": 4242,
        "stop_loss": D("78000.00"),
        "take_profit": take_profit,
        "protective_quantity": protective,
    }
    fields.update(overrides)
    position = Position(**fields)  # type: ignore[arg-type]
    if held is not None:
        position.record_held(held, D("0"))
    return position


# --------------------------------------------------------------------------
# Which position needs it
# --------------------------------------------------------------------------
class TestWhenACorrectionIsNeeded:
    def test_held_below_the_protective_quantity_needs_it(self) -> None:
        """H2/H3's state: held 0.01227 under legs resting for 0.01228. MUTATION: `>` for `>=`."""
        assert needs_correction(_position()) is True

    @pytest.mark.parametrize(
        ("held", "label"),
        [
            (PROTECTIVE, "exactly-covered"),
            (D("0.01229000"), "above-so-the-difference-is-residue"),
        ],
    )
    def test_held_at_or_above_the_protective_quantity_places_nothing(
        self, held: Decimal, label: str
    ) -> None:
        """H1 and H4: *"the difference is persisted residue, and nothing is placed for it"*.

        MUTATION: correct whenever held differs from the protective quantity (survey `d5`).
        """
        assert needs_correction(_position(held=held)) is False, label

    @pytest.mark.parametrize(
        "overrides",
        [
            {"held": None},
            {"protective": None},
            {"entry_settlement": EntrySettlementState.PENDING_SETTLEMENT},
            {"exited_quantity": D("0.001")},
            {"settlement_hold": True},
            {"stop_loss": None, "take_profit": None},
            {"venue_order_list_id": None},
        ],
        ids=[
            "held-unknown",
            "no-netting",
            "entry-pending-settlement",
            "a-part-already-sold",
            "held-for-an-operator",
            "no-stop",
            "no-venue-list-id",
        ],
    )
    def test_every_state_the_correction_cannot_read_is_left_alone(
        self, overrides: dict[str, object]
    ) -> None:
        """Each gate on its own: a position outside the premise is never cancelled."""
        assert needs_correction(_position(**overrides)) is False  # type: ignore[arg-type]

    def test_a_position_owing_a_booking_is_left_alone(self) -> None:
        position = _position()
        position.pending_booking = PendingBooking(
            order_id="9",
            quantity=position.quantity,
            quote_total=None,
            total_source=None,
            fee=Fee(amount=D("0"), asset="USDT"),
            measured=False,
        )

        assert needs_correction(position) is False


# --------------------------------------------------------------------------
# The generation
# --------------------------------------------------------------------------
class TestTheGenerationIsParsedFromTheListId:
    @pytest.mark.parametrize("generation", [0, 1, 2, 9])
    def test_it_reads_the_list_ids_own_generation(self, generation: int) -> None:
        """MUTATION: answer zero always (survey `d6`) -- the pre-P171 reading."""
        assert list_generation(_position(generation=generation)) == generation

    def test_a_position_with_no_list_id_reads_zero(self) -> None:
        assert list_generation(_position(order_list_id=None)) == 0

    def test_an_id_this_scheme_did_not_write_reads_zero(self) -> None:
        assert list_generation(_position(order_list_id="someone-elses-list")) == 0


# --------------------------------------------------------------------------
# What is sent
# --------------------------------------------------------------------------
class TestThePlan:
    def test_the_oco_rests_for_held_at_the_next_generation(self) -> None:
        """H2: quantity 0.01227, generation 1, both triggers carried. MUTATION: reuse generation 0
        (survey `d4`); size it to the old protective quantity (`d7`)."""
        plan = plan_correction(_position())

        assert plan.generation == 1
        assert plan.held == HELD
        assert plan.oco is not None
        assert plan.oco.quantity == HELD
        assert (plan.oco.stop_price, plan.oco.take_profit) == (D("78000.00"), D("84000.00"))
        assert plan.oco.generation == 1
        assert plan.new_list_id == list_client_order_id(SYMBOL, BAR, generation=1)

    def test_a_corrected_position_corrects_to_the_generation_after_its_own(self) -> None:
        """A list already re-placed once names generation 2 next: one scheme, never reused."""
        assert plan_correction(_position(generation=1)).generation == 2

    def test_a_stop_only_position_has_no_oco_to_place(self) -> None:
        """No take-profit, no OCO: the plan says so and the executor sells what is held."""
        plan = plan_correction(_position(take_profit=None))

        assert plan.oco is None
        assert plan.new_list_id is None
        assert plan.held == HELD

    def test_a_position_that_needs_nothing_is_refused_a_plan(self) -> None:
        with pytest.raises(ValueError, match="does not need"):
            plan_correction(_position(held=PROTECTIVE))

    def test_three_attempts_is_the_rulings_number(self) -> None:
        """MUTATION: any other count (survey `d2` makes it one)."""
        assert CORRECTION_ATTEMPT_LIMIT == 3


class TestTheOcoRequest:
    def _request(self, **overrides: object) -> OcoOrderListRequest:
        fields: dict[str, object] = {
            "symbol": SYMBOL,
            "quantity": HELD,
            "stop_price": D("78000.00"),
            "take_profit": D("84000.00"),
            "entry_bar_time": BAR,
            "generation": 1,
        }
        fields.update(overrides)
        return OcoOrderListRequest(**fields)  # type: ignore[arg-type]

    def test_generation_zero_is_refused(self) -> None:
        """The entry's own list holds generation 0; a re-place under it would collide."""
        with pytest.raises(ValidationError, match="greater than or equal to 1"):
            self._request(generation=0)

    @pytest.mark.parametrize(
        "overrides",
        [
            {"quantity": D("0")},
            {"stop_price": D("0")},
            {"take_profit": D("78000.00")},
            {"take_profit": D("77000.00")},
            {"entry_bar_time": datetime(2026, 11, 12, 10, 0)},
        ],
        ids=["no-quantity", "no-stop", "target-equals-stop", "target-below-stop", "naive-time"],
    )
    def test_an_incoherent_request_does_not_construct(self, overrides: dict[str, object]) -> None:
        with pytest.raises(ValidationError):
            self._request(**overrides)

    def test_it_is_frozen(self) -> None:
        with pytest.raises(ValidationError):
            self._request().quantity = D("1")  # type: ignore[misc]

    def test_a_float_never_crosses_the_money_guard(self) -> None:
        with pytest.raises(ValidationError):
            self._request(quantity=0.01227)


class TestTheMapper:
    """UNMEASURED: the documented ``POST /api/v3/orderList/oco`` set, and our own ids."""

    def test_the_ten_keys_and_their_values(self) -> None:
        """MUTATION: swap the legs' prices (survey `d8`); drop a client id (`d9`)."""
        params = oco_request_to_params(
            OcoOrderListRequest(
                symbol=SYMBOL,
                quantity=HELD,
                stop_price=D("78000.00"),
                take_profit=D("84000.00"),
                entry_bar_time=BAR,
                generation=1,
            )
        )

        assert params == {
            "symbol": SYMBOL,
            "listClientOrderId": list_client_order_id(SYMBOL, BAR, generation=1),
            "side": "SELL",
            "quantity": "0.01227000",
            "aboveType": "TAKE_PROFIT",
            "aboveStopPrice": "84000.00",
            "aboveClientOrderId": client_order_id(
                SYMBOL, BAR, OrderListLeg.TAKE_PROFIT, generation=1
            ),
            "belowType": "STOP_LOSS",
            "belowStopPrice": "78000.00",
            "belowClientOrderId": client_order_id(
                SYMBOL, BAR, OrderListLeg.STOP_LOSS, generation=1
            ),
        }

    def test_the_ids_are_ours_at_the_requested_generation(self) -> None:
        """The legs keep their own names at the next generation: one scheme names every order."""
        params = oco_request_to_params(
            OcoOrderListRequest(
                symbol=SYMBOL,
                quantity=HELD,
                stop_price=D("78000.00"),
                take_profit=D("84000.00"),
                entry_bar_time=BAR,
                generation=2,
            )
        )

        parsed = parse_list_client_order_id(str(params["listClientOrderId"]))
        assert parsed is not None and parsed.generation == 2
        assert str(params["aboveClientOrderId"]).endswith("-2-TP")
        assert str(params["belowClientOrderId"]).endswith("-2-SL")


class TestTheFilters:
    def _request(self, **overrides: object) -> OcoOrderListRequest:
        fields: dict[str, object] = {
            "symbol": SYMBOL,
            "quantity": HELD,
            "stop_price": D("78000.00"),
            "take_profit": D("84000.00"),
            "entry_bar_time": BAR,
            "generation": 1,
        }
        fields.update(overrides)
        return OcoOrderListRequest(**fields)  # type: ignore[arg-type]

    def test_a_conforming_request_is_returned_sized(self) -> None:
        assert enforce_oco_filters(self._request(), _info()).quantity == HELD

    def test_an_off_step_quantity_is_rounded_down_never_up(self) -> None:
        sized = enforce_oco_filters(self._request(quantity=D("0.012279")), _info())

        assert sized.quantity == D("0.01227")

    def test_an_off_tick_trigger_is_rejected_not_rounded(self) -> None:
        with pytest.raises(ClientFilterRejectedError):
            enforce_oco_filters(self._request(stop_price=D("78000.005")), _info())

    def test_a_quantity_under_the_minimum_notional_at_the_stop_is_refused(self) -> None:
        with pytest.raises(ClientOrderError, match="min_notional"):
            enforce_oco_filters(self._request(quantity=D("0.00006")), _info())
