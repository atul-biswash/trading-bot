"""``trading_bot.backtesting.m5p.candidates``: the momentum policy, the benchmark and the deposit schedule, run
through the simulator over the hand-worked fixtures of ``docs/RUN_LEDGER_M5P.md`` section 6.

Every price is invented; nothing here reads a bar of ``data/m5p``. The one committed file read is
``docs/research/m5p/UNIVERSE.json``, whose symbols (and no price) pin the constant universe.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from tests.unit.m5p_world import (
    START,
    bars_from_levels,
    d,
    equity_runs,
    make_config,
    monday,
    nonzero_returns,
    sunday,
)
from trading_bot.backtesting.m5p.candidates import (
    BASE_COSTS,
    BDT_PER_USDT,
    BENCHMARK_SYMBOLS,
    CANDIDATE_GRID,
    INITIAL_BDT,
    MONTHLY_BDT,
    SENSITIVITY_COSTS,
    TREND_SYMBOL,
    TREND_WEEKS,
    UNIVERSE,
    BuyAndHoldPolicy,
    MomentumPolicy,
    candidate_name,
    deposit_schedule,
    momentum_candidates,
    owner_deposits,
    usdt_from_bdt,
)
from trading_bot.backtesting.m5p.ranking import lookback_return, select_top
from trading_bot.backtesting.m5p.rebalance import (
    DailyBar,
    Decision,
    History,
    LookaheadError,
    Mode,
    Today,
    simulate,
)

UNIVERSE_FILE = Path(__file__).resolve().parents[2] / "docs" / "research" / "m5p" / "UNIVERSE.json"


def summary(result_fills: tuple) -> list[tuple]:  # type: ignore[type-arg]
    return [(f.day, f.symbol, f.side.value, f.quantity, f.price, f.reason) for f in result_fills]


F1_LEVELS = {
    "AAAUSDT": [100, 100, 160, 160, 128, 128],
    "BBBUSDT": [100, 100, 100, 200, 200, 250],
    "CCCUSDT": [100, 100, 128, 128, 128, 160],
    "DDDUSDT": [200, 200, 250, 250, 400, 500],
}


def test_f1_the_momentum_policy_over_the_four_pair_world() -> None:
    symbols = tuple(F1_LEVELS)
    policy = MomentumPolicy(symbols, k=2, lookback_weeks=2, trend_weeks=None)
    result = simulate(bars_from_levels(F1_LEVELS), policy, make_config(list(symbols), weeks=6))
    assert summary(result.fills) == [
        (monday(3), "AAAUSDT", "BUY", d("3.125"), d(160), "rebalance"),
        (monday(3), "CCCUSDT", "BUY", d("3.90625"), d(128), "rebalance"),
        (monday(4), "CCCUSDT", "SELL", d("3.90625"), d(128), "rebalance"),
        (monday(4), "BBBUSDT", "BUY", d("2.25"), d(200), "rebalance"),
        (monday(4), "AAAUSDT", "BUY", d("0.390625"), d(128), "rebalance"),
        (monday(5), "AAAUSDT", "SELL", d("3.515625"), d(128), "rebalance"),
        (monday(5), "BBBUSDT", "SELL", d("0.225"), d(250), "rebalance"),
        (monday(5), "DDDUSDT", "BUY", d("1.0125"), d(500), "rebalance"),
    ]
    assert result.skips == ()
    assert equity_runs(result.days) == [(d(1000), 28), (d(900), 7), (d("1012.5"), 7)]
    assert result.twr == d("0.0125")


TREND_LEVELS = {
    "BTCUSDT": [100, 100, 100, 100, 80, 80, 160, 160],
    "ETHUSDT": [100, 100, 100, 125, 125, 160, 200, 250],
}


def test_f2_the_trend_filter_sends_the_portfolio_to_usdt_and_back() -> None:
    policy = MomentumPolicy(tuple(TREND_LEVELS), k=1, lookback_weeks=1, trend_weeks=4)
    result = simulate(
        bars_from_levels(TREND_LEVELS), policy, make_config(list(TREND_LEVELS), weeks=8)
    )
    assert summary(result.fills) == [
        (monday(4), "ETHUSDT", "BUY", d(8), d(125), "rebalance"),
        (monday(5), "ETHUSDT", "SELL", d(8), d(160), "rebalance"),
        (monday(7), "BTCUSDT", "BUY", d(8), d(160), "rebalance"),
    ]
    assert equity_runs(result.days) == [(d(1000), 35), (d(1280), 21)]
    assert nonzero_returns(result.days) == {monday(5): d("0.28")}
    assert result.twr == d("0.28")
    assert result.holdings == {"BTCUSDT": d(8)}
    assert result.cash == 0


def test_f2_control_without_the_filter_the_same_world_stays_invested_through_the_dip() -> None:
    """Worked by hand after the ledger section was committed, as a control for F2: with no filter the tie of
    week 1 goes to BTCUSDT by symbol, the 2020-01-27 rotation into ETHUSDT sells BTC at 80, the dip is held, and
    the portfolio ends in BTC at 1600 (return 0.6) where the filtered run ends at 1280 (0.28)."""
    policy = MomentumPolicy(tuple(TREND_LEVELS), k=1, lookback_weeks=1, trend_weeks=None)
    result = simulate(
        bars_from_levels(TREND_LEVELS), policy, make_config(list(TREND_LEVELS), weeks=8)
    )
    assert summary(result.fills) == [
        (monday(2), "BTCUSDT", "BUY", d(10), d(100), "rebalance"),
        (monday(4), "BTCUSDT", "SELL", d(10), d(80), "rebalance"),
        (monday(4), "ETHUSDT", "BUY", d("6.4"), d(125), "rebalance"),
        (monday(7), "ETHUSDT", "SELL", d("6.4"), d(250), "rebalance"),
        (monday(7), "BTCUSDT", "BUY", d(10), d(160), "rebalance"),
    ]
    assert equity_runs(result.days) == [
        (d(1000), 28),
        (d(800), 7),
        (d(1024), 7),
        (d(1280), 7),
        (d(1600), 7),
    ]
    assert result.twr == d("0.6")


def test_f3_a_deposit_landing_mid_week_waits_for_the_next_monday() -> None:
    levels = {"AAAUSDT": [100, 125, 125, 160, 160, 200]}
    deposits = {START: 1000, date(2020, 1, 1): 100, date(2020, 2, 1): 192}
    policy = MomentumPolicy(("AAAUSDT",), k=1, lookback_weeks=1, trend_weeks=None)
    config = make_config(["AAAUSDT"], weeks=6, deposits=deposits, step="0.01")
    result = simulate(bars_from_levels(levels), policy, config)
    assert summary(result.fills) == [
        (monday(2), "AAAUSDT", "BUY", d("8.8"), d(125), "rebalance"),
        (monday(5), "AAAUSDT", "BUY", d("0.96"), d(200), "rebalance"),
    ]
    assert equity_runs(result.days) == [
        (d(1000), 2),
        (d(1100), 19),
        (d(1408), 12),
        (d(1600), 2),
        (d(1952), 7),
    ]
    assert nonzero_returns(result.days) == {monday(3): d("0.28"), monday(5): d("0.22")}
    assert result.twr == d("0.5616")
    assert result.holdings == {"AAAUSDT": d("9.76")}
    assert result.cash == 0
    assert [r.deposit for r in result.days if r.deposit] == [d(1000), d(100), d(192)]


F5_LEVELS = {
    "AAAUSDT": [100] * 5,
    "BBBUSDT": [100, 100, 100, 125, 125],
    "CCCUSDT": [100, 125, 160, 200],
}


def test_f5_the_policy_drops_a_pair_whose_data_ended_and_the_simulator_sells_it() -> None:
    bars = bars_from_levels(F5_LEVELS, last={"CCCUSDT": date(2020, 1, 22)})
    policy = MomentumPolicy(tuple(F5_LEVELS), k=1, lookback_weeks=1, trend_weeks=None)
    config = make_config(
        list(F5_LEVELS), weeks=5, deposits={START: 1200}, slippage="0.25", step="0.01"
    )
    result = simulate(bars, policy, config)
    assert summary(result.fills) == [
        (monday(2), "CCCUSDT", "BUY", d(6), d(200), "rebalance"),
        (date(2020, 1, 22), "CCCUSDT", "SELL", d(6), d(150), "data_end"),
        (monday(4), "BBBUSDT", "BUY", d("5.76"), d("156.25"), "rebalance"),
    ]
    assert equity_runs(result.days) == [
        (d(1200), 14),
        (d(960), 7),
        (d(1200), 2),
        (d(900), 5),
        (d(720), 7),
    ]
    assert result.twr == d("-0.4")


def test_f6_the_fee_alone_through_the_policy() -> None:
    levels = {"AAAUSDT": [100, 125, 160, 200], "ZZZUSDT": [100] * 4}
    bars = bars_from_levels(levels, last={"AAAUSDT": date(2020, 1, 22)})
    policy = MomentumPolicy(tuple(levels), k=1, lookback_weeks=1, trend_weeks=None)
    result = simulate(bars, policy, make_config(list(levels), weeks=4, fee="0.25", step="0.01"))
    assert [(f.side.value, f.quantity, f.price, f.fee) for f in result.fills] == [
        ("BUY", d(5), d(160), d(200)),
        ("SELL", d(5), d(200), d(250)),
    ]
    assert equity_runs(result.days) == [(d(1000), 14), (d(800), 7), (d(1000), 2), (d(750), 5)]
    assert result.twr == d("-0.25")


F7_LEVELS = {
    "AAAUSDT": [100, 100, 100, 125, 125, 125],
    "NEWUSDT": [100, 100, 100, 400, 800, 1000],
}


def test_f7_a_pair_enters_the_ranking_only_after_its_full_lookback() -> None:
    bars = bars_from_levels(F7_LEVELS, first={"NEWUSDT": date(2020, 1, 14)})
    policy = MomentumPolicy(("AAAUSDT", "NEWUSDT"), k=1, lookback_weeks=2, trend_weeks=None)
    result = simulate(bars, policy, make_config(["AAAUSDT", "NEWUSDT"], weeks=6))
    assert summary(result.fills) == [
        (monday(3), "AAAUSDT", "BUY", d(8), d(125), "rebalance"),
        (monday(5), "AAAUSDT", "SELL", d(8), d(125), "rebalance"),
        (monday(5), "NEWUSDT", "BUY", d(1), d(1000), "rebalance"),
    ]
    assert equity_runs(result.days) == [(d(1000), 42)]
    assert result.twr == 0

    closes = {s: {b.day: b.close for b in series} for s, series in bars.items()}
    wide = MomentumPolicy(("AAAUSDT", "NEWUSDT"), k=2, lookback_weeks=2, trend_weeks=None)
    both = frozenset({"AAAUSDT", "NEWUSDT"})
    at_jan_27 = wide.decide(Today(monday(4), both, d(0)), History(closes, monday(4)))
    at_feb_3 = wide.decide(Today(monday(5), both, d(0)), History(closes, monday(5)))
    assert at_jan_27 == Decision(("AAAUSDT",), 2, Mode.REBALANCE)
    assert at_feb_3 == Decision(("NEWUSDT", "AAAUSDT"), 2, Mode.REBALANCE)


def test_f10_the_benchmark_buys_half_of_each_deposit_into_each_pair_and_never_sells() -> None:
    levels = {
        "BTCUSDT": [100, 100, 125, 125, 160, 200],
        "ETHUSDT": [50, 50, "62.5", "87.5", 100, 125],
    }
    deposits = {START: 1000, date(2020, 1, 1): 200, date(2020, 2, 1): 200}
    config = make_config(list(levels), weeks=6, deposits=deposits)
    result = simulate(bars_from_levels(levels), BuyAndHoldPolicy(), config)
    assert summary(result.fills) == [
        (START, "BTCUSDT", "BUY", d(5), d(100), "invest"),
        (START, "ETHUSDT", "BUY", d(10), d(50), "invest"),
        (date(2020, 1, 1), "BTCUSDT", "BUY", d(1), d(100), "invest"),
        (date(2020, 1, 1), "ETHUSDT", "BUY", d(2), d(50), "invest"),
        (date(2020, 2, 1), "BTCUSDT", "BUY", d("0.625"), d(160), "invest"),
        (date(2020, 2, 1), "ETHUSDT", "BUY", d(1), d(100), "invest"),
    ]
    assert equity_runs(result.days)[-1] == (d(2950), 7)
    assert result.twr == d("1.25")
    assert result.holdings == {"BTCUSDT": d("6.625"), "ETHUSDT": d(13)}
    assert all(f.side.value == "BUY" for f in result.fills)

    momentum = MomentumPolicy(tuple(levels), k=1, lookback_weeks=1, trend_weeks=None)
    other = simulate(bars_from_levels(levels), momentum, config)
    assert sum((r.deposit for r in other.days), Decimal(0)) == d(1400)
    assert sum((r.deposit for r in result.days), Decimal(0)) == d(1400)


def test_the_momentum_policy_decides_on_mondays_only_and_from_the_sunday_before() -> None:
    policy = MomentumPolicy(("AAAUSDT",), k=1, lookback_weeks=1, trend_weeks=None)
    closes = {"AAAUSDT": {sunday(0): d(100), sunday(1): d(125)}}
    tradable = frozenset({"AAAUSDT"})
    for offset in range(1, 7):
        day = monday(2) + timedelta(days=offset)
        assert policy.decide(Today(day, tradable, d(0)), History(closes, day)) is None
    on_monday = policy.decide(Today(monday(2), tradable, d(0)), History(closes, monday(2)))
    assert on_monday == Decision(("AAAUSDT",), 1, Mode.REBALANCE)


def test_a_pair_with_no_bar_to_fill_against_is_not_ranked() -> None:
    policy = MomentumPolicy(("AAAUSDT", "BBBUSDT"), k=2, lookback_weeks=1, trend_weeks=None)
    closes = {
        "AAAUSDT": {sunday(0): d(100), sunday(1): d(125)},
        "BBBUSDT": {sunday(0): d(100), sunday(1): d(150)},
    }
    only_a = policy.decide(
        Today(monday(2), frozenset({"AAAUSDT"}), d(0)), History(closes, monday(2))
    )
    assert only_a == Decision(("AAAUSDT",), 2, Mode.REBALANCE)


def test_an_off_or_undefined_trend_filter_returns_an_empty_decision_with_k_slots() -> None:
    policy = MomentumPolicy(("AAAUSDT", "BTCUSDT"), k=3, lookback_weeks=1, trend_weeks=2)
    closes = {
        "AAAUSDT": {sunday(0): d(100), sunday(1): d(125)},
        "BTCUSDT": {sunday(0): d(100), sunday(1): d(80)},
    }
    tradable = frozenset({"AAAUSDT", "BTCUSDT"})
    off = policy.decide(Today(monday(2), tradable, d(0)), History(closes, monday(2)))
    assert off == Decision((), 3, Mode.REBALANCE)
    undefined = policy.decide(Today(monday(1), tradable, d(0)), History(closes, monday(1)))
    assert undefined == Decision((), 3, Mode.REBALANCE)
    closes["BTCUSDT"][sunday(1)] = d(120)
    on = policy.decide(Today(monday(2), tradable, d(0)), History(closes, monday(2)))
    assert on == Decision(("AAAUSDT", "BTCUSDT"), 3, Mode.REBALANCE)


def test_the_benchmark_waits_for_a_deposit_and_for_both_pairs_to_trade() -> None:
    policy = BuyAndHoldPolicy()
    both = frozenset(BENCHMARK_SYMBOLS)
    history = History({}, START)
    assert policy.decide(Today(START, both, d(0)), history) is None
    assert policy.decide(Today(START, frozenset({"BTCUSDT"}), d(100)), history) is None
    assert policy.decide(Today(START, both, d(100)), history) == Decision(
        BENCHMARK_SYMBOLS, 2, Mode.INVEST
    )


def test_the_four_candidates_are_the_grid_of_d3_with_the_twenty_week_filter() -> None:
    assert CANDIDATE_GRID == ((3, 2), (3, 4), (5, 2), (5, 4))
    candidates = momentum_candidates()
    assert list(candidates) == ["mom_k3_l2w", "mom_k3_l4w", "mom_k5_l2w", "mom_k5_l4w"]
    assert candidate_name(5, 4) == "mom_k5_l4w"
    assert {(c.k, c.lookback_weeks) for c in candidates.values()} == set(CANDIDATE_GRID)
    for policy in candidates.values():
        assert policy.symbols == UNIVERSE
        assert policy.trend_weeks == TREND_WEEKS == 20
        assert policy.trend_symbol == TREND_SYMBOL == "BTCUSDT"


def test_the_universe_constant_is_the_committed_universe_in_rank_order() -> None:
    record = json.loads(UNIVERSE_FILE.read_text(encoding="ascii"))
    assert [entry["symbol"] for entry in record["universe"]] == list(UNIVERSE)
    assert len(UNIVERSE) == 15
    assert set(BENCHMARK_SYMBOLS) <= set(UNIVERSE)


def test_the_costs_are_the_owners_d9() -> None:
    assert (BASE_COSTS.fee, BASE_COSTS.slippage) == (d("0.001"), d("0.001"))
    assert (SENSITIVITY_COSTS.fee, SENSITIVITY_COSTS.slippage) == (d("0.001"), d("0.0025"))


def test_the_bdt_amounts_convert_at_122_and_round_down_to_eight_places() -> None:
    assert (d(30000), d(10000), d(122)) == (INITIAL_BDT, MONTHLY_BDT, BDT_PER_USDT)
    assert usdt_from_bdt(INITIAL_BDT) == d("245.90163934")
    assert usdt_from_bdt(MONTHLY_BDT) == d("81.96721311")
    assert usdt_from_bdt(d(12200)) == d(100)
    assert usdt_from_bdt(d(100), d(3)) == d("33.33333333")
    with pytest.raises(ValueError, match="not a rate"):
        usdt_from_bdt(d(1), d(0))


def test_the_owners_deposit_schedule_over_the_in_sample_window() -> None:
    schedule = owner_deposits(date(2020, 1, 1), date(2023, 12, 31))
    assert len(schedule) == 48
    assert schedule[date(2020, 1, 1)] == d("245.90163934")
    assert min(day for day in schedule if day > date(2020, 1, 1)) == date(2020, 2, 1)
    assert max(schedule) == date(2023, 12, 1)
    assert all(schedule[day] == d("81.96721311") for day in schedule if day != date(2020, 1, 1))
    assert sum(schedule.values(), Decimal(0)) == d("4098.36065551")


def test_a_run_starting_before_the_first_deposits_on_the_first_and_one_ending_early_stops_there() -> (
    None
):
    schedule = deposit_schedule(date(2019, 12, 30), date(2020, 2, 29), d(1000), d(100))
    assert schedule == {
        date(2019, 12, 30): d(1000),
        date(2020, 1, 1): d(100),
        date(2020, 2, 1): d(100),
    }
    assert deposit_schedule(date(2020, 1, 2), date(2020, 1, 31), d(5), d(1)) == {
        date(2020, 1, 2): d(5)
    }
    assert deposit_schedule(date(2020, 12, 15), date(2021, 2, 1), d(5), d(1)) == {
        date(2020, 12, 15): d(5),
        date(2021, 1, 1): d(1),
        date(2021, 2, 1): d(1),
    }
    with pytest.raises(ValueError, match="before the start"):
        deposit_schedule(date(2020, 2, 1), date(2020, 1, 1), d(1), d(1))


F11_LEVELS = {"AAAUSDT": [100, 125, 160], "BBBUSDT": [100, 120, 160]}
F11_WITHIN_THE_WEEK = {
    "AAAUSDT": {date(2020, 1, 10): 80, date(2020, 1, 11): 90},
    "BBBUSDT": {date(2020, 1, 10): 140, date(2020, 1, 11): 130},
}


def f11_bars() -> dict[str, list[DailyBar]]:
    bars = bars_from_levels(F11_LEVELS)
    for symbol, moves in F11_WITHIN_THE_WEEK.items():
        bars[symbol] = [
            DailyBar(symbol=symbol, day=bar.day, open=d(moves[bar.day]), close=d(moves[bar.day]))
            if bar.day in moves
            else bar
            for bar in bars[symbol]
        ]
    return bars


class DecidesFrom:
    """A one-week momentum policy, k = 1, that reads the close ``days_before`` days before the Monday."""

    def __init__(self, days_before: int) -> None:
        self.days_before = days_before

    def decide(self, today: Today, history: History) -> Decision | None:
        if today.day.weekday() != 0:
            return None
        decision_day = today.day - timedelta(days=self.days_before)
        returns = {}
        for symbol in sorted(today.tradable):
            found = lookback_return(history.closes(symbol), decision_day, 1)
            if found is not None:
                returns[symbol] = found
        return Decision(select_top(returns, 1), 1, Mode.REBALANCE)


def test_f11_the_decision_is_the_sunday_close_and_the_fill_is_the_mondays_open() -> None:
    policy = MomentumPolicy(tuple(F11_LEVELS), k=1, lookback_weeks=1, trend_weeks=None)
    result = simulate(f11_bars(), policy, make_config(list(F11_LEVELS), weeks=3))
    assert summary(result.fills) == [(monday(2), "AAAUSDT", "BUY", d("6.25"), d(160), "rebalance")]
    assert equity_runs(result.days) == [(d(1000), 21)]
    assert nonzero_returns(result.days) == {}
    assert result.twr == 0
    assert result.holdings == {"AAAUSDT": d("6.25")}
    assert result.cash == 0
    closes = {s: {bar.day: bar.close for bar in series} for s, series in f11_bars().items()}
    both = frozenset(F11_LEVELS)
    decision = policy.decide(Today(monday(2), both, d(0)), History(closes, monday(2)))
    assert decision == Decision(("AAAUSDT",), 1, Mode.REBALANCE)


def test_f11_the_momentum_differs_by_the_day_it_is_read_on() -> None:
    closes = {s: {bar.day: bar.close for bar in series} for s, series in f11_bars().items()}
    by_day = {
        "sunday": date(2020, 1, 12),
        "saturday": date(2020, 1, 11),
        "friday": date(2020, 1, 10),
    }
    expected = {
        "sunday": {"AAAUSDT": d("0.25"), "BBBUSDT": d("0.2")},
        "saturday": {"AAAUSDT": d("-0.1"), "BBBUSDT": d("0.3")},
        "friday": {"AAAUSDT": d("-0.2"), "BBBUSDT": d("0.4")},
    }
    top = {"sunday": ("AAAUSDT",), "saturday": ("BBBUSDT",), "friday": ("BBBUSDT",)}
    for name, day in by_day.items():
        found = {s: lookback_return(closes[s], day, 1) for s in closes}
        assert found == expected[name]
        assert select_top({s: v for s, v in found.items() if v is not None}, 1) == top[name]


@pytest.mark.parametrize(
    ("days_before", "bought"), [(1, "AAAUSDT"), (2, "BBBUSDT"), (3, "BBBUSDT")]
)
def test_f11_a_decision_from_any_other_day_changes_the_result(
    days_before: int, bought: str
) -> None:
    result = simulate(f11_bars(), DecidesFrom(days_before), make_config(list(F11_LEVELS), weeks=3))
    assert [(f.day, f.symbol, f.quantity, f.price) for f in result.fills] == [
        (monday(2), bought, d("6.25"), d(160))
    ]


def test_f11_a_decision_from_the_trading_day_itself_is_stopped_by_the_history() -> None:
    with pytest.raises(LookaheadError):
        simulate(f11_bars(), DecidesFrom(0), make_config(list(F11_LEVELS), weeks=3))


def test_f12_the_bdt_conversion_rounds_toward_zero_where_nearest_would_not() -> None:
    assert usdt_from_bdt(d(10001)) == d("81.97540983")
    assert usdt_from_bdt(d(30001)) == d("245.90983606")
    assert usdt_from_bdt(d(5)) == d("0.04098360")
    assert usdt_from_bdt(d(-10001)) == d("-81.97540983")
    assert usdt_from_bdt(d(10001)) != d("81.97540984")
    assert usdt_from_bdt(d(-10001)) != d("-81.97540984")
    schedule = deposit_schedule(
        date(2020, 1, 1), date(2020, 3, 31), usdt_from_bdt(d(30001)), usdt_from_bdt(d(10001))
    )
    assert schedule == {
        date(2020, 1, 1): d("245.90983606"),
        date(2020, 2, 1): d("81.97540983"),
        date(2020, 3, 1): d("81.97540983"),
    }
    assert sum(schedule.values(), Decimal(0)) == d("409.86065572")
