"""``trading_bot.backtesting.m5p.ranking`` on the hand-worked fixtures of ``docs/RUN_LEDGER_M5P.md`` section 6.

Every price is invented. F1's weekly levels give the three rankings of the 4-pair world, F2's BTC levels give the
trend filter at every Sunday of its world, F8 is the tie. The expected values were written in the ledger before
this module existed.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from trading_bot.backtesting.m5p.ranking import WEEK, lookback_return, select_top, trend_is_on

FIRST_SUNDAY = date(2020, 1, 5)


def sunday(week: int) -> date:
    return FIRST_SUNDAY + week * WEEK


def closes(levels: list[int | str]) -> dict[date, Decimal]:
    return {sunday(week): Decimal(str(level)) for week, level in enumerate(levels)}


F1_LEVELS = {
    "AAAUSDT": [100, 100, 160, 160, 128, 128],
    "BBBUSDT": [100, 100, 100, 200, 200, 250],
    "CCCUSDT": [100, 100, 128, 128, 128, 160],
    "DDDUSDT": [200, 200, 250, 250, 400, 500],
}
F2_BTC = [100, 100, 100, 100, 80, 80, 160, 160]


def test_a_week_is_seven_days() -> None:
    assert timedelta(days=7) == WEEK


def test_the_lookback_return_is_close_over_base_close_less_one() -> None:
    series = {date(2020, 1, 5): Decimal(100), date(2020, 1, 19): Decimal(125)}
    assert lookback_return(series, date(2020, 1, 19), 2) == Decimal("0.25")
    assert lookback_return(
        {date(2020, 1, 5): Decimal(160), date(2020, 1, 12): Decimal(128)}, date(2020, 1, 12), 1
    ) == Decimal("-0.2")


def test_a_missing_base_or_decision_close_is_unranked() -> None:
    series = {date(2020, 1, 5): Decimal(100), date(2020, 1, 19): Decimal(125)}
    assert lookback_return(series, date(2020, 1, 19), 1) is None
    assert lookback_return(series, date(2020, 1, 19), 3) is None
    assert lookback_return(series, date(2020, 1, 26), 3) is None
    assert lookback_return({}, date(2020, 1, 19), 2) is None


def test_the_base_day_is_exactly_the_lookback_weeks_back_and_nothing_closer_counts() -> None:
    series = {date(2020, 1, 12): Decimal(100), date(2020, 1, 19): Decimal(125)}
    assert lookback_return(series, date(2020, 1, 19), 2) is None
    assert lookback_return(series, date(2020, 1, 19), 1) == Decimal("0.25")


def test_a_non_positive_base_or_lookback_is_refused() -> None:
    with pytest.raises(ValueError, match="not a price"):
        lookback_return(
            {date(2020, 1, 5): Decimal(0), date(2020, 1, 12): Decimal(1)}, date(2020, 1, 12), 1
        )
    with pytest.raises(ValueError, match="at least one week"):
        lookback_return({}, date(2020, 1, 12), 0)


@pytest.mark.parametrize(
    ("week", "expected"),
    [(2, ["AAAUSDT", "CCCUSDT"]), (3, ["BBBUSDT", "AAAUSDT"]), (4, ["BBBUSDT", "DDDUSDT"])],
)
def test_f1_the_top_two_at_each_sunday(week: int, expected: list[str]) -> None:
    returns: dict[str, Decimal] = {}
    for symbol, levels in F1_LEVELS.items():
        found = lookback_return(closes(levels), sunday(week), 2)
        assert found is not None
        returns[symbol] = found
    assert select_top(returns, 2) == tuple(expected)


def test_f1_the_momentum_values_at_week_two() -> None:
    values = {s: lookback_return(closes(v), sunday(2), 2) for s, v in F1_LEVELS.items()}
    assert values == {
        "AAAUSDT": Decimal("0.6"),
        "BBBUSDT": Decimal("0"),
        "CCCUSDT": Decimal("0.28"),
        "DDDUSDT": Decimal("0.25"),
    }


def test_f1_no_pair_has_two_weeks_of_history_at_the_first_two_sundays() -> None:
    for week in (0, 1):
        for levels in F1_LEVELS.values():
            assert lookback_return(closes(levels), sunday(week), 2) is None


def test_f2_the_trend_filter_at_every_sunday_with_a_four_week_window() -> None:
    series = closes(F2_BTC)
    assert [trend_is_on(series, sunday(week), 4) for week in range(8)] == [
        None,
        None,
        None,
        True,
        False,
        False,
        True,
        True,
    ]


def test_a_close_equal_to_the_average_is_on_and_just_below_is_off() -> None:
    assert trend_is_on(closes([100, 100, 100, 100]), sunday(3), 4) is True
    assert trend_is_on(closes([100, 80, 120, 100]), sunday(3), 4) is True
    assert trend_is_on(closes([100, 80, 120, 99]), sunday(3), 4) is False
    assert trend_is_on(closes([100, 80, 120, 101]), sunday(3), 4) is True
    assert trend_is_on(closes([100, 100, 100, "99.99999999"]), sunday(3), 4) is False
    assert trend_is_on(closes([100, 100, 100, 80]), sunday(3), 4) is False


def test_the_average_includes_the_decision_days_own_close() -> None:
    assert trend_is_on(closes([100, 100, 100, 100, "100.00000001"]), sunday(4), 4) is True
    assert trend_is_on(closes([100, 100, 100, 100, "99.99999999"]), sunday(4), 4) is False
    assert trend_is_on(closes([1000, 100, 100, 100, 100]), sunday(4), 4) is True


def test_the_window_length_matters() -> None:
    series = closes([200, 100, 100, 100])
    assert trend_is_on(series, sunday(3), 3) is True
    assert trend_is_on(series, sunday(3), 4) is False
    assert trend_is_on(series, sunday(3), 1) is True


def test_a_hole_in_the_window_makes_the_filter_undefined() -> None:
    series = closes([100, 100, 100, 100])
    del series[sunday(1)]
    assert trend_is_on(series, sunday(3), 4) is None
    assert trend_is_on(series, sunday(3), 2) is True


def test_the_filter_needs_the_decision_days_own_close() -> None:
    series = closes([100, 100, 100])
    assert trend_is_on(series, sunday(3), 1) is None


def test_the_trend_window_must_be_at_least_one_week() -> None:
    with pytest.raises(ValueError, match="at least one week"):
        trend_is_on({}, sunday(0), 0)


def test_the_default_twenty_week_window_needs_twenty_sundays() -> None:
    flat = closes([100] * 20)
    assert trend_is_on(flat, sunday(19), 20) is True
    assert trend_is_on(flat, sunday(18), 20) is None
    assert trend_is_on(closes([100] * 19 + [99]), sunday(19), 20) is False


def test_f8_a_tie_is_broken_by_ascending_symbol() -> None:
    returns = {
        "BBBUSDT": Decimal("0.1"),
        "DDDUSDT": Decimal("0.2"),
        "CCCUSDT": Decimal("0.1"),
        "AAAUSDT": Decimal("0.1"),
    }
    assert select_top(returns, 2) == ("DDDUSDT", "AAAUSDT")
    assert select_top(returns, 3) == ("DDDUSDT", "AAAUSDT", "BBBUSDT")
    assert select_top(returns, 4) == ("DDDUSDT", "AAAUSDT", "BBBUSDT", "CCCUSDT")
    assert select_top(returns, 6) == ("DDDUSDT", "AAAUSDT", "BBBUSDT", "CCCUSDT")


def test_the_selection_does_not_depend_on_the_order_the_mapping_was_built_in() -> None:
    pairs = [("CCCUSDT", "0.1"), ("AAAUSDT", "0.1"), ("BBBUSDT", "0.1")]
    forward = {symbol: Decimal(value) for symbol, value in pairs}
    backward = {symbol: Decimal(value) for symbol, value in reversed(pairs)}
    assert select_top(forward, 2) == select_top(backward, 2) == ("AAAUSDT", "BBBUSDT")


def test_a_tie_among_negative_returns_breaks_the_same_way() -> None:
    returns = {"ZZZUSDT": Decimal("-0.1"), "AAAUSDT": Decimal("-0.1"), "MMMUSDT": Decimal("-0.3")}
    assert select_top(returns, 2) == ("AAAUSDT", "ZZZUSDT")


def test_the_highest_return_comes_first_and_a_lower_symbol_does_not_outrank_it() -> None:
    returns = {"AAAUSDT": Decimal("0.05"), "ZZZUSDT": Decimal("0.06")}
    assert select_top(returns, 1) == ("ZZZUSDT",)
    assert select_top(returns, 2) == ("ZZZUSDT", "AAAUSDT")


def test_the_empty_selection_and_a_bad_k() -> None:
    assert select_top({}, 3) == ()
    with pytest.raises(ValueError, match="at least 1"):
        select_top({"AAAUSDT": Decimal(1)}, 0)
