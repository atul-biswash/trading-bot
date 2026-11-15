"""Tests for domain models."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

from trading_bot.core.enums import (
    EntrySettlementState,
    OrderSide,
    PositionSide,
    ProtectionState,
    SignalAction,
)
from trading_bot.core.models import (
    Balance,
    Fee,
    OtocoOrderListRequest,
    OtoOrderListRequest,
    PendingBooking,
    Position,
    ProtectiveLevels,
    SaleSettlement,
    Signal,
    Ticker,
    Trade,
)

#: A fixed bar close, so `entry_bar_time` is deterministic across a run.
BAR_TIME = datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc)


def test_balance_total() -> None:
    bal = Balance(asset="USDT", free=Decimal("100"), locked=Decimal("25"))
    assert bal.total == Decimal("125")


def test_ticker_mid() -> None:
    t = Ticker(
        symbol="BTCUSDT",
        bid=Decimal("100"),
        ask=Decimal("102"),
        last=Decimal("101"),
        timestamp=datetime.now(timezone.utc),
    )
    assert t.mid == Decimal("101")


def test_ticker_is_frozen() -> None:
    t = Ticker(
        symbol="BTCUSDT",
        bid=Decimal("100"),
        ask=Decimal("102"),
        last=Decimal("101"),
        timestamp=datetime.now(timezone.utc),
    )
    with pytest.raises(ValidationError):
        t.bid = Decimal("200")  # type: ignore[misc]


def test_position_unrealized_pnl_long() -> None:
    """MUTATION: compute against `entry_price` instead of `entry_fill_price`.

    The two prices DIFFER on purpose. Under the old field the answers would be
    20 and -20; against the fill they are 24 and -16, so a revert fails here
    rather than passing on a fixture where the two happened to agree.
    """
    pos = Position(
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        quantity=Decimal("2"),
        entry_price=Decimal("100"),  # requested
        entry_fill_price=Decimal("98"),  # what it actually cost
        entry_bar_time=BAR_TIME,
        protection=ProtectionState.UNKNOWN,
    )
    assert pos.unrealized_pnl(Decimal("110")) == Decimal("24")
    assert pos.unrealized_pnl(Decimal("90")) == Decimal("-16")


def test_position_unrealized_pnl_short() -> None:
    """MUTATION: as above, on the short branch, which is a separate return."""
    pos = Position(
        symbol="BTCUSDT",
        side=PositionSide.SHORT,
        quantity=Decimal("2"),
        entry_price=Decimal("100"),
        entry_fill_price=Decimal("102"),
        entry_bar_time=BAR_TIME,
        protection=ProtectionState.UNKNOWN,
    )
    assert pos.unrealized_pnl(Decimal("90")) == Decimal("24")


def test_unrealized_pnl_raises_without_a_fill_price() -> None:
    """FAIL CLOSED. MUTATION: fall back to `entry_price` when the fill is None.

    That mutation always produces a number, and the number is wrong by a
    MEASURED amount -- so it would pass every test that only checks a value.
    Only asserting the RAISE catches it.

    The message must name the cost basis rather than the field, because the
    operator reading it needs to know what cannot be computed, not which
    attribute is null.
    """
    pos = Position(
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        quantity=Decimal("2"),
        entry_price=Decimal("100"),
        entry_bar_time=BAR_TIME,
        protection=ProtectionState.UNKNOWN,
    )

    assert pos.entry_fill_price is None  # the default, and the ordinary case
    with pytest.raises(ValueError, match="cost basis is unknown"):
        pos.unrealized_pnl(Decimal("110"))


def test_a_position_still_constructs_without_the_fill_price() -> None:
    """MUTATION: make `entry_fill_price` required.

    157 construction sites in `tests/` and six in `src/` pass no fill price.
    The default is what keeps this commit behaviour-free, and a required field
    would turn it into the largest fixture edit in the project's history.
    """
    pos = Position(
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        quantity=Decimal("2"),
        entry_price=Decimal("100"),
        entry_bar_time=BAR_TIME,
        protection=ProtectionState.UNKNOWN,
    )

    assert pos.entry_fill_price is None
    assert pos.entry_price == Decimal("100")  # untouched, still the request


def test_protective_levels_still_validate_against_the_requested_entry() -> None:
    """MUTATION: point `ProtectiveLevels._check_sides` at a fill price.

    `ProtectiveLevels` is a SEPARATE type with its own `entry_price` and no
    fill price at all, so the substitution is not even expressible today --
    this pins that it stays that way. The levels were DERIVED from the
    request, so a stop correctly below the requested limit must not fail
    validation merely because the entry filled lower than it.
    """
    levels = ProtectiveLevels(
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        entry_price=Decimal("100"),
        stop_loss=Decimal("99"),  # below the REQUEST, above a 98 fill
        take_profit=Decimal("110"),
        stop_distance=Decimal("1"),
        basis="test",
    )

    assert levels.entry_price == Decimal("100")
    assert not hasattr(levels, "entry_fill_price")


def test_record_partial_reconciliation_writes_the_verdict_and_not_the_stamp() -> None:
    """The state `record_reconciliation`'s ordering exists to prefer, produced
    deliberately rather than only by an interrupted write.

    Note what this pins and what it does not: the ORDERING remains unprovable,
    since swapping the two assignments inside `record_reconciliation` is still
    unobservable. What is observable -- and is what this asserts -- is the
    state that ordering was chosen to favour.
    """
    pos = Position(
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        quantity=Decimal("2"),
        entry_price=Decimal("100"),
        entry_bar_time=BAR_TIME,
        protection=ProtectionState.UNKNOWN,
    )

    pos.record_partial_reconciliation(protection=ProtectionState.DIVERGED)

    assert pos.protection is ProtectionState.DIVERGED
    assert pos.last_reconciled_at is None


def test_record_partial_reconciliation_does_not_clear_an_existing_stamp() -> None:
    """It withholds a stamp; it does not retract one. A position reconciled at
    a known instant and later found partially unresolvable keeps the instant it
    was last understood at -- which is what makes it sort ahead of positions
    read since, rather than resetting it to a state it never had."""
    at = datetime(2026, 7, 25, 12, 5, tzinfo=timezone.utc)
    pos = Position(
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        quantity=Decimal("2"),
        entry_price=Decimal("100"),
        entry_bar_time=BAR_TIME,
        protection=ProtectionState.ACTIVE,
    )
    pos.record_reconciliation(protection=ProtectionState.ACTIVE, at=at)

    pos.record_partial_reconciliation(protection=ProtectionState.UNKNOWN)

    assert pos.protection is ProtectionState.UNKNOWN
    assert pos.last_reconciled_at == at


def test_hold_settlement_marks_protection_unknown_then_records_the_hold() -> None:
    """R2, PIN-5: the hold writes UNKNOWN AND the mark, and leaves the stamp alone.

    Starts ACTIVE and unheld, so each write is observable -- a fixture already
    UNKNOWN could not tell the protection write from its absence. MUTATION:
    delete the protection write, or the mark. The ORDER of the two writes is
    unprovable, like `record_reconciliation`'s, and is not claimed.
    """
    at = datetime(2026, 7, 25, 12, 5, tzinfo=timezone.utc)
    pos = Position(
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        quantity=Decimal("2"),
        entry_price=Decimal("100"),
        entry_bar_time=BAR_TIME,
        protection=ProtectionState.ACTIVE,
        last_reconciled_at=at,
    )
    assert pos.settlement_hold is False  # true of every position at birth

    pos.hold_settlement()

    assert pos.protection is ProtectionState.UNKNOWN
    assert pos.settlement_hold is True
    assert pos.last_reconciled_at == at


def test_record_failed_settlement_counts_from_zero_and_returns_the_new_count() -> None:
    """P-3b: memory-only, zero at birth, one write per call, never negative.

    MUTATION: return the OLD count, or start above zero. The count is compared
    with `SETTLEMENT_RETRY_LIMIT` by the caller, never here.
    """
    pos = Position(
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        quantity=Decimal("2"),
        entry_price=Decimal("100"),
        entry_bar_time=BAR_TIME,
        protection=ProtectionState.UNKNOWN,
    )
    assert pos.failed_settlement_passes == 0  # true of every position at birth

    assert [pos.record_failed_settlement() for _ in range(3)] == [1, 2, 3]
    assert pos.failed_settlement_passes == 3
    assert pos.settlement_hold is False  # counting does not hold; the caller decides

    with pytest.raises(ValidationError):
        pos.failed_settlement_passes = -1


# --------------------------------------------------------------------------
# Money fields refuse to be built from binary floats
# --------------------------------------------------------------------------
def test_money_rejects_a_float() -> None:
    """The precision the data layer preserves must not be undone downstream.

    Without the guard pydantic coerces this silently and the signal carries a
    price that merely looks correct.
    """
    with pytest.raises(ValidationError, match="must not be built from a float"):
        Signal(symbol="BTCUSDT", action=SignalAction.BUY, price=65050.1)


def test_money_rejects_a_numpy_float() -> None:
    """``np.float64`` is a ``float`` subclass -- and is what ``iloc`` returns."""
    numpy = pytest.importorskip("numpy")

    with pytest.raises(ValidationError, match="must not be built from a float"):
        Balance(asset="USDT", free=numpy.float64(1.5), locked=Decimal(0))


def test_money_accepts_decimals_strings_and_ints() -> None:
    """All three convert exactly, so none of them can lose precision."""
    assert Balance(asset="USDT", free=Decimal("1.50"), locked=0).free == Decimal("1.50")
    assert Balance(asset="USDT", free="1.50", locked=0).free == Decimal("1.50")
    assert str(Balance(asset="USDT", free="1.50", locked=0).free) == "1.50"  # exponent kept


def test_money_guard_covers_optional_fields_too() -> None:
    with pytest.raises(ValidationError, match="must not be built from a float"):
        Position(
            symbol="BTCUSDT",
            side=PositionSide.LONG,
            quantity=Decimal("1"),
            entry_price=Decimal("100"),
            entry_bar_time=BAR_TIME,
            protection=ProtectionState.UNKNOWN,
            stop_loss=98.5,
        )


# --------------------------------------------------------------------------
# The guard survives mutation, not just construction
# --------------------------------------------------------------------------
def _open_position() -> Position:
    return Position(
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        quantity=Decimal("1"),
        entry_price=Decimal("100"),
        entry_bar_time=BAR_TIME,
        protection=ProtectionState.UNKNOWN,
    )


class TestCompletenessQuantity:
    """M5o P172 step 3(a), R-OI-1 (5): the figure a sale must reach to be COMPLETE."""

    def test_it_is_the_sellable_quantity_for_a_position_that_forced_no_close(self) -> None:
        """Equal to `sellable_quantity` at every ordinary position. MUTATION: answer `quantity`
        always (survey `i5`)."""
        position = _open_position()
        position.record_held(Decimal("0.99"), Decimal("0"))

        assert position.completeness_quantity == position.sellable_quantity == Decimal("0.99")

    def test_a_forced_close_with_held_unknown_stands_in_for_it(self) -> None:
        """Held unknown and a sale sent for 0.4: complete means 0.4, not the bought 1. MUTATION:
        ignore the intent (survey `i6`) -- the sale then reads PARTIAL and stalls."""
        position = _open_position()
        position.record_sale_intent(Decimal("0.4"))

        assert position.entry_held is None
        assert position.completeness_quantity == Decimal("0.4")
        assert position.sellable_quantity == Decimal("1")

    def test_once_held_is_known_the_intent_is_spent(self) -> None:
        """`record_held` clears it, and the figure is held again. MUTATION: leave the intent
        standing after held is derived (survey `i7`)."""
        position = _open_position()
        position.record_sale_intent(Decimal("0.4"))

        position.record_held(Decimal("0.99"), Decimal("0"))

        assert position.sale_intent is None
        assert position.completeness_quantity == Decimal("0.99")


def test_protection_has_no_default_and_a_site_that_forgets_it_cannot_construct() -> None:
    """The tempting default is ``ABSENT_BY_DESIGN``, and it is the wrong one: it
    asserts "no protection is expected here", which switches the divergence
    detector off for that position. A construction site that forgot the field
    would produce a position the reconciler had been told to ignore, and the
    instruction would have come from nobody. So there is no default, and
    forgetting it fails loudly at construction instead.
    """
    with pytest.raises(ValidationError, match="protection"):
        Position(
            symbol="BTCUSDT",
            side=PositionSide.LONG,
            quantity=Decimal("1"),
            entry_price=Decimal("100"),
            entry_bar_time=BAR_TIME,
        )


def test_entry_bar_time_and_opened_at_are_independent() -> None:
    """They answer different questions and neither replaces the other.
    ``opened_at`` is wall-clock and does not survive a restart; ``entry_bar_time``
    is the bar close the entry was decided on, and is what seeds a derivable
    client order ID -- which is precisely why it cannot be wall-clock.
    """
    later = datetime(2026, 7, 25, 13, 30, tzinfo=timezone.utc)
    pos = Position(
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        quantity=Decimal("1"),
        entry_price=Decimal("100"),
        entry_bar_time=BAR_TIME,
        protection=ProtectionState.ABSENT_BY_DESIGN,
        opened_at=later,
    )
    assert pos.entry_bar_time == BAR_TIME
    assert pos.opened_at == later
    # The order-list identity and the reconciliation stamp start unknown.
    assert pos.order_list_id is None
    assert pos.last_reconciled_at is None


def test_protection_state_ships_only_the_members_that_have_writers() -> None:
    """Members arrive with their writers. An unwritten member is a plausible
    value sitting in the one field whose wrong value is *silent*: it does not
    fail, it switches off the detector that would have noticed.

    **INVERTED at M5e, not deleted, so the change of mind stays visible.** It
    read ``{ABSENT_BY_DESIGN, UNKNOWN}`` from M5a until
    ``execution.reconciliation.classify_protection`` landed, and it FAILED on
    the commit that added the other three -- which is the test working, not
    breaking. What it pins is unchanged: that every member has a writer. Only
    the set of writers grew.

    Kept as a literal here rather than derived from the classifier: that would
    import an outer layer's test helpers into the domain's own tests, and the
    one place `tests/` already couples two modules is recorded as a hazard. The
    derived form of this claim lives beside the classifier, in
    ``test_reconciliation.py``, where it costs no coupling.
    """
    assert set(ProtectionState) == {
        ProtectionState.ABSENT_BY_DESIGN,
        ProtectionState.UNKNOWN,
        ProtectionState.ACTIVE,
        ProtectionState.PENDING,
        ProtectionState.DIVERGED,
    }


def test_money_guard_survives_assignment_on_position() -> None:
    """``Position`` is the one mutable money model, so construction-time
    validation alone would leave the guard open exactly where it is written to.

    Pydantic validates at construction only unless ``validate_assignment`` is
    set; without it this assignment succeeds and stores a binary ``float`` in a
    ``Money`` field.
    """
    position = _open_position()

    with pytest.raises(ValidationError, match="must not be built from a float"):
        position.stop_loss = 98.5  # type: ignore[assignment]

    assert position.stop_loss is None  # the rejected write left no trace


#: Every ``Money`` field on ``Position``. Enumerated rather than sampled: the
#: guard is only as good as its least-covered field, and a future field added
#: without a test would be exactly the gap that goes unnoticed.
_POSITION_MONEY_FIELDS = [
    "quantity",
    "entry_price",
    "entry_fill_price",
    "entry_quote_total",
    "entry_debit_estimate",
    # M5o P166 (H5, R-OH): the parts of a position already sold, and what they brought in.
    "exited_quantity",
    "exited_net_quote",
    # M5o P167 (H5b, R-OH-1 (1)): the entry cost allocated to those parts.
    "exited_cost",
    # M5o P170 (H4, R-OI (2)): what the protective legs were requested for when it is netted.
    "protective_quantity",
    # M5o P171 (H4 step 3(d), R-OI-1 (4)): what the account held of the entry, and the residue.
    "entry_held",
    "entry_dust",
    # M5o P172 (step 3(b), R-OI-2 (2)): the base the lot step left behind when the fee was taken.
    "entry_substep",
    # M5o P172 (step 3(a), R-OI-1 (5)): the quantity a forced close with held unknown was sent for.
    "sale_intent",
    "stop_loss",
    "take_profit",
    "trailing_stop",
    "highest_price",
    "lowest_price",
]


def test_money_field_list_is_complete() -> None:
    """Fails if a ``Money`` field is added to ``Position`` without being covered.

    Derived from the model rather than hand-maintained, so the parametrised
    tests below cannot silently fall behind the type they guard.
    """
    declared = {
        name for name, field in Position.model_fields.items() if "Decimal" in str(field.annotation)
    }
    assert set(_POSITION_MONEY_FIELDS) == declared


def test_a_position_is_settled_with_no_attempts_and_no_estimate_by_default() -> None:
    """M5o H1: every construction site that never ran a settlement is unchanged.

    The default direction is the expensive one in principle (a wrongly SETTLED
    position is today's NO_COST_BASIS), accepted because it is confined to sites
    that bypass settlement. MUTATION: default to PENDING_SETTLEMENT, which would
    make the reconciler retry a settlement for every fixture.
    """
    position = _open_position()

    assert position.entry_settlement is EntrySettlementState.SETTLED
    assert position.entry_settlement_attempts == 0
    assert position.entry_debit_estimate is None


def test_a_position_has_sold_nothing_by_default() -> None:
    """M5o P166 (H5): the parts of a position are zero, empty and unattempted at birth.

    MUTATION: default `exited_quantity` or `exited_net_quote` to anything but zero (every
    fixture would read as part-sold), or `booked_exit_order_ids` to a non-empty tuple.
    """
    position = _open_position()

    assert position.exited_quantity == 0
    assert position.exited_net_quote == 0
    assert position.exited_cost == 0
    assert position.booked_exit_order_ids == ()
    assert position.remainder_attempts == 0


def test_record_partial_exit_takes_the_part_out_of_the_position() -> None:
    """One method, six writes: quantity falls, the totals, the cost and the id accumulate, protection untrusted.

    MUTATION: write the quantity before the others and leave one out (each assertion below
    names one write); skip `protection`; accumulate by assignment. (ANNOTATED AT M5o P167: it
    said five writes and took no `cost`; the new argument is `exited_cost`'s write, R-OH-1 (1).)
    """
    position = _open_position()
    whole = position.quantity
    position.protection = ProtectionState.ACTIVE

    position.record_partial_exit(
        order_id="A", quantity=Decimal("0.5"), net_quote=Decimal("40"), cost=Decimal("45")
    )
    position.record_partial_exit(
        order_id="B", quantity=Decimal("0.25"), net_quote=Decimal("21"), cost=Decimal("22.5")
    )

    assert position.quantity == whole - Decimal("0.75")
    assert position.exited_quantity == Decimal("0.75")
    assert position.exited_net_quote == Decimal("61")
    assert position.exited_cost == Decimal("67.5")
    assert position.booked_exit_order_ids == ("A", "B")
    assert position.protection is ProtectionState.UNKNOWN


def test_a_remainder_attempt_is_counted_one_at_a_time_and_cannot_go_negative() -> None:
    """MUTATION: increment by two; drop `ge=0` (an assignment of -1 would be accepted)."""
    position = _open_position()

    assert position.record_remainder_attempt() == 1
    assert position.record_remainder_attempt() == 2
    assert position.remainder_attempts == 2
    with pytest.raises(ValidationError):
        position.remainder_attempts = -1


def test_the_attempt_count_cannot_go_negative() -> None:
    """`ge=0` holds under assignment as well as construction (`validate_assignment`)."""
    position = _open_position()

    with pytest.raises(ValidationError):
        position.entry_settlement_attempts = -1


@pytest.mark.parametrize("field", _POSITION_MONEY_FIELDS)
def test_money_guard_covers_every_money_field_against_float(field: str) -> None:
    """The trailing-stop bookkeeping fields are the realistic leak path -- they
    are advanced from NumPy-derived market data on every bar -- but the guard is
    asserted on all seven, including the two set at entry."""
    position = _open_position()

    with pytest.raises(ValidationError, match="must not be built from a float"):
        setattr(position, field, 108.9)


@pytest.mark.parametrize("field", _POSITION_MONEY_FIELDS)
def test_money_guard_covers_every_money_field_against_numpy_float(field: str) -> None:
    """``np.float64`` is what ``DataFrame.iloc`` returns -- the leak path in
    practice, and a ``float`` subclass, so the same guard catches it. Asserted
    per field rather than on one sample, because ``numpy`` is how the value
    actually arrives."""
    numpy = pytest.importorskip("numpy")
    position = _open_position()

    with pytest.raises(ValidationError, match="must not be built from a float"):
        setattr(position, field, numpy.float64(108.9))


def test_valid_decimal_assignment_still_works_exactly() -> None:
    """The guard must not cost precision on the writes that are legitimate."""
    position = _open_position()

    position.trailing_stop = Decimal("108.90")
    position.highest_price = Decimal("110")

    assert position.trailing_stop == Decimal("108.90")
    assert str(position.trailing_stop) == "108.90"  # exponent preserved
    assert position.highest_price == Decimal("110")


def test_clearing_a_level_to_none_is_still_allowed() -> None:
    """``update_trailing_stop`` legitimately returns ``None`` while the trail is
    inactive, and ``advance_trailing_stop`` assigns it straight through."""
    position = _open_position()
    position.trailing_stop = Decimal("108.90")

    position.trailing_stop = None

    assert position.trailing_stop is None


# --------------------------------------------------------------------------
# Signal.metadata carries plain scalars only
# --------------------------------------------------------------------------
def _signal(**metadata: object) -> Signal:
    return Signal(symbol="BTCUSDT", action=SignalAction.BUY, metadata=metadata)


@pytest.mark.parametrize(
    ("label", "value"),
    [
        ("str", "sma_crossover"),
        ("int", 20),
        ("float", 1.5),
        ("bool", True),
        ("none", None),
    ],
)
def test_metadata_accepts_plain_scalars(label: str, value: object) -> None:
    """``bool`` is admitted deliberately: ``type(True) is int`` is False, so it
    had to be listed explicitly rather than arriving via ``int``."""
    assert _signal(**{label: value}).metadata[label] == value


def test_metadata_rejects_numpy_float() -> None:
    """The realistic leak: ``Series.iloc`` yields ``np.float64``, and it is a
    ``float`` subclass, so an ``isinstance`` check would let it through. Exact
    type matching is what stops it -- without ``core/`` importing numpy."""
    numpy = pytest.importorskip("numpy")

    with pytest.raises(ValidationError, match="must be a plain int/float/str/bool"):
        _signal(rsi=numpy.float64(71.5))


def test_metadata_rejects_numpy_int() -> None:
    numpy = pytest.importorskip("numpy")

    with pytest.raises(ValidationError, match="must be a plain int/float/str/bool"):
        _signal(period=numpy.int64(14))


def test_numpy_float_would_otherwise_pass_an_isinstance_check() -> None:
    """Pins the reason the guard cannot reuse ``_reject_float``'s mechanism.

    ``_reject_float`` rejects the whole float family, so ``isinstance`` is right
    there. Here ``float`` is allowed and ``np.float64`` is not, and no
    ``isinstance`` test separates them -- if this assertion ever flips, the
    metadata guard could be simplified.
    """
    numpy = pytest.importorskip("numpy")

    assert isinstance(numpy.float64(1.5), float)  # the trap
    assert type(numpy.float64(1.5)) is not float  # the way out


@pytest.mark.parametrize(
    ("label", "value"),
    [
        ("nested_dict", {"a": 1}),
        ("nested_list", [1, 2]),
        ("decimal", Decimal("1.5")),
        ("tuple", (1, 2)),
    ],
)
def test_metadata_rejects_containers_and_decimals(label: str, value: object) -> None:
    """These serialise through ``json.dumps(default=str)`` to a repr rather than
    failing, which is the same silent-corruption path as a NumPy scalar. A
    ``Decimal`` is rejected too: money belongs in typed fields, not diagnostics."""
    with pytest.raises(ValidationError, match="must be a plain int/float/str/bool"):
        _signal(**{label: value})


def test_metadata_keys_are_enforced_by_pydantic_not_this_guard() -> None:
    """Keys need no check of ours -- ``dict[str, object]`` already rejects a
    non-str key at construction, so the validator covers values only."""
    with pytest.raises(ValidationError):
        Signal(symbol="BTCUSDT", action=SignalAction.BUY, metadata={1: "a"})


def test_metadata_error_names_the_offending_key() -> None:
    """An operator needs to know *which* field leaked, not just that one did."""
    numpy = pytest.importorskip("numpy")

    with pytest.raises(ValidationError, match=r"metadata\['rsi'\]"):
        _signal(strategy="rsi_strategy", rsi=numpy.float64(71.5))


def test_empty_metadata_is_still_the_default() -> None:
    assert Signal(symbol="BTCUSDT", action=SignalAction.BUY).metadata == {}


# --------------------------------------------------------------------------
# Order-list requests -- Q-C section 2's OTOCO and OTO rows
# --------------------------------------------------------------------------
def _otoco(**overrides: object) -> OtocoOrderListRequest:
    kwargs: dict[str, object] = {
        "symbol": "BTCUSDT",
        "quantity": Decimal("0.5"),
        "entry_limit": Decimal("100"),
        "stop_price": Decimal("90"),
        "take_profit": Decimal("120"),
        "entry_bar_time": BAR_TIME,
    }
    kwargs.update(overrides)
    return OtocoOrderListRequest(**kwargs)  # type: ignore[arg-type]


def _oto(**overrides: object) -> OtoOrderListRequest:
    kwargs: dict[str, object] = {
        "symbol": "BTCUSDT",
        "quantity": Decimal("0.5"),
        "entry_limit": Decimal("100"),
        "stop_price": Decimal("90"),
        "entry_bar_time": BAR_TIME,
    }
    kwargs.update(overrides)
    return OtoOrderListRequest(**kwargs)  # type: ignore[arg-type]


def test_an_otoco_request_carries_exactly_the_six_domain_facts_and_two_seeds() -> None:
    """Section 3's OTOCO set is SIXTEEN wire parameters; this is eight fields.

    Pinned as an exact set rather than a subset. A subset assertion would not
    notice a wire name arriving later -- and a domain type growing
    ``pendingAboveStopPrice`` is precisely the leak this commit exists to
    prevent.

    **OVERTURNED BY M5o P170 (H4, R-OI (2)), quoted.** Old name: "...the_five_domain_facts_and_two_seeds",
    old set: the seven fields without ``protective_quantity``. The P170 prompt has the request type carry
    both quantities, and ``pendingQuantity`` is the one wire parameter the domain now needs a second
    fact for (it was spelled twice from ``quantity``). It is a domain fact, not a wire name leaking in.
    """
    assert set(OtocoOrderListRequest.model_fields) == {
        "symbol",
        "quantity",
        "entry_limit",
        "stop_price",
        "take_profit",
        "entry_bar_time",
        "generation",
        "protective_quantity",
    }


def test_an_oto_request_is_the_otoco_set_minus_the_above_leg() -> None:
    """Thirteen wire parameters, six fields. The difference between the two
    types is exactly one domain fact, even though the wire spelling also
    changes prefix (``pending*`` versus ``pendingAbove*``/``pendingBelow*``)."""
    otoco = set(OtocoOrderListRequest.model_fields)
    oto = set(OtoOrderListRequest.model_fields)

    assert otoco - oto == {"take_profit"}
    assert oto - otoco == set()


@pytest.mark.parametrize(
    "forbidden",
    [
        "pendingAbovePrice",
        "pendingAboveTimeInForce",
        "pendingBelowPrice",
        "pendingBelowTimeInForce",
    ],
)
@pytest.mark.parametrize(
    "model", [OtocoOrderListRequest, OtoOrderListRequest], ids=["otoco", "oto"]
)
def test_the_minus_1106_fields_are_unrepresentable(model: type, forbidden: str) -> None:
    """UNREPRESENTABLE, not rejected -- which is stronger, because a check can
    be deleted and a missing field cannot be read.

    Both protective legs are stop-market, so each carries exactly one price and
    there is no second price field to become a limit; and neither type has a
    time-in-force field at all. A mapper enumerating these fields has nothing to
    emit ``-1106`` from.
    """
    assert forbidden not in model.model_fields
    # The general form, not just these four spellings: no field mentions a
    # limit price or a time in force on a pending leg.
    assert not any("time_in_force" in name for name in model.model_fields)


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"quantity": Decimal("0")}, "quantity must be > 0"),
        ({"entry_limit": Decimal("0")}, "entry_limit must be > 0"),
        ({"stop_price": Decimal("0")}, "stop_price must be > 0"),
        ({"take_profit": Decimal("0")}, "take_profit must be > 0"),
        ({"stop_price": Decimal("100")}, "not below entry_limit"),
        ({"take_profit": Decimal("100")}, "not above entry_limit"),
        ({"entry_bar_time": datetime(2026, 7, 25, 12, 0)}, "timezone-aware"),
        ({"generation": -1}, "greater than or equal to 0"),
    ],
    ids=["qty", "entry", "stop", "tp", "stop_above_entry", "tp_below_entry", "naive", "generation"],
)
def test_an_incoherent_otoco_request_is_refused(overrides: dict[str, object], match: str) -> None:
    """The two ORDERING rules are the ones that matter. Swap stop and target and
    the venue accepts the list happily -- it has no idea which leg we meant --
    and the position closes at a loss the moment it moves in our favour."""
    with pytest.raises(ValidationError, match=match):
        _otoco(**overrides)


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"quantity": Decimal("0")}, "quantity must be > 0"),
        ({"entry_limit": Decimal("0")}, "entry_limit must be > 0"),
        ({"stop_price": Decimal("0")}, "stop_price must be > 0"),
        ({"stop_price": Decimal("100")}, "not below entry_limit"),
        ({"entry_bar_time": datetime(2026, 7, 25, 12, 0)}, "timezone-aware"),
    ],
    ids=["qty", "entry", "stop", "stop_above_entry", "naive"],
)
def test_an_incoherent_oto_request_is_refused(overrides: dict[str, object], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        _oto(**overrides)


@pytest.mark.parametrize(
    "field", ["quantity", "entry_limit", "stop_price", "take_profit"], ids=lambda f: str(f)
)
def test_every_price_and_quantity_is_money_not_decimal(field: str) -> None:
    """The one boundary where a ``numpy.float64`` from indicator maths could
    reach a submitted order price. ``Money`` is what stops it; a bare
    ``Decimal`` annotation would take the float and round-trip it silently."""
    with pytest.raises(ValidationError, match="float"):
        _otoco(**{field: 1.5})


def test_generation_defaults_to_zero_and_carries_no_venue_ceiling() -> None:
    """Bounded below only. The 0..99 ceiling is derived from the venue's
    36-character ID limit and lives in ``exchange/ids.py``; ``core/`` must not
    encode a venue constraint, and a request above it fails at ID generation --
    the boundary that owns it."""
    assert _otoco().generation == 0
    # Constructs happily: this type has no opinion about 500.
    assert _otoco(generation=500).generation == 500


@pytest.mark.parametrize("build", [_otoco, _oto], ids=["otoco", "oto"])
def test_an_order_list_request_is_frozen(build: object) -> None:
    request = build()  # type: ignore[operator]
    with pytest.raises(ValidationError):
        request.quantity = Decimal("1")


# --------------------------------------------------------------------------
# Fee and Trade -- the accounting boundary
# --------------------------------------------------------------------------
FILL_TIME = datetime(2026, 9, 18, 15, 20, 58, 864000, tzinfo=timezone.utc)


def _trade(**overrides: object) -> dict[str, object]:
    """The keyword set for a well-formed ``Trade``, so a test can remove ONE.

    A test that omits a field by rebuilding the whole call by hand proves only
    that the hand-built call is wrong. Removing exactly one key from a set
    known to construct is what isolates the field under test.
    """
    base: dict[str, object] = {
        "trade_id": "1129443",
        "order_id": "3612839",
        "symbol": "BTCUSDT",
        "side": OrderSide.SELL,
        "quantity": Decimal("0.02308000"),
        "price": Decimal("80906.00000000"),
        "quote_quantity": Decimal("1867.31048000"),
        "fee": Fee(amount=Decimal("0.00000000"), asset="USDT"),
        "filled_at": FILL_TIME,
    }
    base.update(overrides)
    return base


def test_a_fee_refuses_an_empty_asset() -> None:
    """THE DEGENERATE CASE THE PAIRING WOULD OTHERWISE ADMIT.

    ``asset=""`` satisfies "both fields present" while denominating nothing,
    which is exactly what the defaulted ``fee_asset: str = ""`` it replaces
    did. Requiring the field is not enough; it must refuse the empty value.

    NOTE M5i-115: ``pytest.raises`` raises ``Failed``, NOT ``AssertionError``.
    A survey crediting only ``AssertionError`` scores this as a false
    abstention -- the expensive direction, because a green test nobody
    revisits reads as coverage that does not exist.

    FAILS ON: annotating ``asset`` as a bare ``str`` without
    ``Field(min_length=1)``, which passes every other test in this file.
    """
    with pytest.raises(ValidationError):
        Fee(amount=Decimal("0.001"), asset="")


def test_a_fee_refuses_a_float_amount() -> None:
    """``amount`` is ``Money``, not a bare ``Decimal``, and the guard proves which.

    A fee is money, so it carries the same ``_reject_float`` guard as every
    price and quantity in the domain. Typing it ``Decimal`` would accept
    ``0.001`` silently and lose whatever precision the venue sent.

    NOTE M5i-115: this fails by ``Failed``, not ``AssertionError``.

    FAILS ON: declaring ``amount: Decimal``.
    """
    with pytest.raises(ValidationError, match="must not be built from a float"):
        Fee(amount=0.001, asset="USDT")  # type: ignore[arg-type]


def test_a_fee_requires_both_halves() -> None:
    """NEITHER FIELD HAS A DEFAULT, and each absence is checked separately.

    A mutant restoring a default to ONE field passes the other's assertion, so
    one test asserting "a Fee needs arguments" would not localise it. This is
    the structural half of the denomination invariant: a charge whose
    denomination is unknown must be unconstructible, not merely discouraged.

    NOTE M5i-115: both branches fail by ``Failed``, not ``AssertionError``.

    FAILS ON: restoring ``amount: Money = Decimal(0)`` or ``asset: str = ""``.
    """
    with pytest.raises(ValidationError):
        Fee(amount=Decimal("0.001"))  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        Fee(asset="USDT")  # type: ignore[call-arg]


def test_a_trade_cannot_be_constructed_without_a_fee() -> None:
    """THE RULING, PINNED: the fee default is stripped and stays stripped.

    ``CLAUDE.md`` forbids ``fee=Decimal(0)`` as an interim stub by name -- it
    changes no behaviour, passes the gate, and closes the item that names the
    defect while leaving the defect where it is. The only way to make that
    unrepresentable is to give the field no default at all.

    The positive half is asserted too: the full keyword set DOES construct, so
    a mutant that made ``Trade`` unconstructible for some unrelated reason
    cannot pass by making the ``pytest.raises`` fire for the wrong cause.

    NOTE M5i-115: the refusal fails by ``Failed``, not ``AssertionError``.

    FAILS ON: restoring any default to ``fee``.
    """
    assert Trade(**_trade()).fee.asset == "USDT"  # type: ignore[arg-type]

    without_fee = {k: v for k, v in _trade().items() if k != "fee"}
    with pytest.raises(ValidationError):
        Trade(**without_fee)  # type: ignore[arg-type]


def test_a_trade_cannot_be_constructed_without_a_fill_time() -> None:
    """THE THIRD DEFAULT, and it is the same failure class as the fee stub.

    The field this replaces was ``timestamp: datetime =
    Field(default_factory=_utcnow)`` -- OUR clock standing in for the VENUE's
    on a field whose whole value is that it is the venue's. It is worse than
    the fee stub in one way: a zero fee is a suspicious number, where a
    timestamp a few seconds late is not, so the error is invisible to
    inspection.

    NOTE M5i-115: fails by ``Failed``, not ``AssertionError``.

    FAILS ON: restoring ``default_factory=_utcnow``, which makes every
    construction succeed and this assertion the only thing that would notice.
    """
    without_time = {k: v for k, v in _trade().items() if k != "filled_at"}
    with pytest.raises(ValidationError):
        Trade(**without_time)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# M5o H2 (R-OG): a sale that happened and has not been booked
# --------------------------------------------------------------------------
def _pending_booking(**overrides: object) -> dict[str, object]:
    """A MEASURED sale (R-OG-1 (a)): the sale leg's ``settlement`` is present."""
    fields: dict[str, object] = {
        "order_id": "2002",
        "quantity": Decimal("0.02000000"),
        "quote_total": Decimal("1700.00000000"),
        "total_source": "venue",
        "settlement": SaleSettlement(
            fee=Fee(amount=Decimal("1.70000000"), asset="USDT"),
            filled_at=BAR_TIME,
            fill_count=1,
        ),
    }
    fields.update(overrides)
    return fields


def test_a_position_carries_no_pending_booking_by_default() -> None:
    """Every position that has not been sold owes nothing to the books.

    MUTATION: default the field to a booking, or require it (every construction site
    in the tree would then fail to build).
    """
    position = Position(
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        quantity=Decimal("0.02"),
        entry_price=Decimal("80000"),
        entry_bar_time=BAR_TIME,
        protection=ProtectionState.UNKNOWN,
    )

    assert position.pending_booking is None
    # And a position is never born with its sale's proceeds already in the balance: that
    # flag is the boot's alone, so the default is the in-process case (credited on booking).
    assert position.pending_booking_in_balance is False


def test_a_pending_booking_keeps_its_amount_and_asset_together() -> None:
    """The fee is a ``Fee``, amount with asset, and the booking is exact and frozen.

    MUTATION: make the fee a bare ``Decimal`` (the denomination invariant), or unfreeze.
    """
    booking = PendingBooking(**_pending_booking())  # type: ignore[arg-type]

    assert booking.fee == Fee(amount=Decimal("1.70000000"), asset="USDT")
    assert booking.quote_total == Decimal("1700.00000000")
    with pytest.raises(ValidationError):
        booking.quote_total = Decimal("1")  # type: ignore[misc]


def test_a_pending_booking_refuses_a_float_total() -> None:
    """The money rule at the new boundary: a ``float`` never becomes a quote total."""
    with pytest.raises(ValidationError):
        PendingBooking(**_pending_booking(quote_total=1700.0))  # type: ignore[arg-type]


def _unmeasured(**overrides: object) -> PendingBooking:
    """A sale whose own fills were not read: no settlement, and maybe no total (R-OG-1 (a))."""
    fields = _pending_booking(settlement=None, **overrides)
    return PendingBooking(**fields)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad",
    [
        {"total_source": "estimate"},
        {"settlement": {"fee": Decimal("1.7"), "filled_at": BAR_TIME, "fill_count": 1}},
        {"quote_total": None},
    ],
    ids=["unknown-source", "bare-decimal-fee", "total-without-source"],
)
def test_a_pending_booking_refuses_what_no_writer_produces(bad: dict[str, object]) -> None:
    """A source outside the two, a fee with no asset, and a total missing its source."""
    with pytest.raises(ValidationError):
        PendingBooking(**_pending_booking(**bad))  # type: ignore[arg-type]


def test_a_sale_settlement_must_cover_at_least_one_fill() -> None:
    """A measured sale with no fills is the shape no writer produces."""
    with pytest.raises(ValidationError):
        SaleSettlement(fee=Fee(amount=Decimal("0"), asset="USDT"), filled_at=BAR_TIME, fill_count=0)


def test_an_unmeasured_sale_is_a_booking_with_no_settlement_and_says_so() -> None:
    """R-OG-1 (a): the sale's venue id and quantity are known, its fills are not.

    MUTATION: make `settlement` required (a sale whose fills are unreadable could not be
    recorded and would be dropped, which is what the ruling ends); or let `fee` return a
    default for an unmeasured sale (a fee of zero would be booked for it).
    """
    booking = _unmeasured()

    assert booking.measured is False and booking.settlement is None
    for read in (lambda: booking.fee, lambda: booking.filled_at, lambda: booking.fill_count):
        with pytest.raises(ValueError, match="not measured yet"):
            read()
    assert booking.figures() == (Decimal("1700.00000000"), "venue")


def test_a_sale_with_no_total_at_all_has_no_figures_to_give() -> None:
    """The venue gave no total and the fills are unread: `figures()` refuses, never guesses."""
    booking = PendingBooking(
        order_id="2002", quantity=Decimal("0.02000000"), quote_total=None, total_source=None
    )

    assert booking.measured is False
    with pytest.raises(ValueError, match="no quote total yet"):
        booking.figures()


def test_a_measured_sale_must_carry_the_total_it_is_booked_at() -> None:
    """A settlement without a total is a booking that could not be credited."""
    with pytest.raises(ValidationError, match="quote total"):
        PendingBooking(**_pending_booking(quote_total=None, total_source=None))  # type: ignore[arg-type]


def test_a_position_counts_the_sale_legs_failed_reads_apart_from_the_entrys() -> None:
    """The two legs spend separate ceilings. MUTATION: share one counter."""
    position = Position(
        symbol="BTCUSDT",
        side=PositionSide.LONG,
        quantity=Decimal("0.02"),
        entry_price=Decimal("80000"),
        entry_bar_time=BAR_TIME,
        protection=ProtectionState.UNKNOWN,
    )

    assert position.sale_settlement_attempts == 0
    position.sale_settlement_attempts = 2
    assert position.entry_settlement_attempts == 0
    with pytest.raises(ValidationError):
        position.sale_settlement_attempts = -1
