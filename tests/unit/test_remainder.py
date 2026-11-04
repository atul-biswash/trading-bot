"""The pure decision between selling a remainder and calling it dust (M5o P166 C5, R-OH (3)).

Each case is a remainder against the venue's filters as the bot models them
(``SymbolInfo.effective_step_size``, ``effective_min_qty``, ``min_notional``). Exact ``Decimal``
assertions; each test names the mutation it exists for.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from trading_bot.core.models import MarketLotSize, SymbolInfo
from trading_bot.execution.remainder import REMAINDER_ATTEMPT_LIMIT, RemainderKind, plan_remainder

D = Decimal


def _info(
    *,
    step: str = "0.00001",
    min_qty: str = "0.00001",
    min_notional: str = "5",
    market_lot: MarketLotSize | None = None,
) -> SymbolInfo:
    return SymbolInfo(
        symbol="BTCUSDT",
        base_asset="BTC",
        quote_asset="USDT",
        price_tick=D("0.01"),
        step_size=D(step),
        min_qty=D(min_qty),
        min_notional=D(min_notional),
        market_lot=market_lot,
    )


def test_a_remainder_that_clears_every_filter_is_sold_whole() -> None:
    """MUTATION: return the rounded figure when nothing was rounded, or DUST."""
    plan = plan_remainder(D("0.01940000"), price=D("78350.50"), symbol_info=_info())

    assert plan.kind is RemainderKind.SELL
    assert plan.quantity == D("0.01940000")


def test_a_remainder_is_sold_for_the_quantity_rounded_down_to_the_step() -> None:
    """0.019404 on a step of 0.00001 sells 0.01940, never 0.01941. MUTATION: round up or half-up."""
    plan = plan_remainder(D("0.019409"), price=D("78350.50"), symbol_info=_info())

    assert plan.kind is RemainderKind.SELL
    assert plan.quantity == D("0.01940")


@pytest.mark.parametrize(
    ("quantity", "info", "needle"),
    [
        # **THE NEEDLE IS "nothing of it can be sold", NOT "lot step"** (`M5o-194`): the
        # minimum-quantity branch's own reason says "on the lot step" too, so "lot step" could not
        # tell the two branches apart, and the survey's e1 (no rounding) was not killed by these
        # two rows until the needle named the step branch's own words.
        (D("0.000009"), _info(), "nothing of it can be sold"),
        (D("0.0005"), _info(step="0.001", min_qty="0.001"), "nothing of it can be sold"),
        (D("0.00020"), _info(min_qty="0.0005"), "minimum quantity"),
        (D("0.00006"), _info(min_notional="5"), "minimum notional"),
    ],
    ids=["below-the-step", "rounds-to-zero", "below-min-qty", "below-min-notional"],
)
def test_a_remainder_the_venue_would_refuse_is_dust_and_says_which_filter(
    quantity: Decimal, info: SymbolInfo, needle: str
) -> None:
    """Each filter, one row each, the reason naming it. MUTATION: drop any one test."""
    plan = plan_remainder(quantity, price=D("78350.50"), symbol_info=info)

    assert plan.kind is RemainderKind.DUST
    assert plan.quantity == quantity
    assert needle in plan.reason


def test_the_notional_is_the_boundary_and_at_the_boundary_it_is_sold() -> None:
    """notional == min_notional is allowed (the filter is a floor). MUTATION: `<=`."""
    at = plan_remainder(D("0.0001"), price=D("50000"), symbol_info=_info(min_notional="5"))
    below = plan_remainder(D("0.0001"), price=D("49999"), symbol_info=_info(min_notional="5"))

    assert at.kind is RemainderKind.SELL
    assert below.kind is RemainderKind.DUST


def test_the_stricter_market_lot_filter_governs() -> None:
    """MARKET_LOT_SIZE binds where it is stricter than LOT_SIZE (the effective step).

    MUTATION: read the raw `step_size` (a quantity the sizer would refuse passes this guard).
    """
    info = _info(
        step="0.00001",
        market_lot=MarketLotSize(min_qty=D("0.001"), max_qty=D("100"), step_size=D("0.001")),
    )

    plan = plan_remainder(D("0.0005"), price=D("78350.50"), symbol_info=info)

    assert plan.kind is RemainderKind.DUST


def test_no_filters_held_means_sell_and_let_the_clients_guard_decide() -> None:
    """The cheap error: a refused order is an attempt spent; a wrong dust writes off a position.

    MUTATION: treat `None` as dust.
    """
    plan = plan_remainder(D("0.00000001"), price=D("78350.50"), symbol_info=None)

    assert plan.kind is RemainderKind.SELL
    assert plan.quantity == D("0.00000001")


@pytest.mark.parametrize(
    ("quantity", "price"), [(D("0"), D("1")), (D("-1"), D("1")), (D("1"), D("0"))]
)
def test_a_non_positive_input_is_refused_and_is_not_a_decision(
    quantity: Decimal, price: Decimal
) -> None:
    """MUTATION: drop either guard (zero would read as dust, a zero price as a free sale)."""
    with pytest.raises(ValueError):
        plan_remainder(quantity, price=price, symbol_info=_info())


def test_the_bound_is_five_and_matches_the_settlement_ceiling() -> None:
    """A PLACEHOLDER (`docs/M5_NUMBERS.md` section 7), pinned so a change is deliberate.

    MUTATION: change the number; decouple it from the settlement ceiling's.
    """
    from trading_bot.execution.bookability import SETTLEMENT_RETRY_LIMIT

    assert REMAINDER_ATTEMPT_LIMIT == 5
    assert REMAINDER_ATTEMPT_LIMIT == SETTLEMENT_RETRY_LIMIT
