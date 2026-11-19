"""``trading_bot.backtesting.m5p.rebalance``: the simulator's mechanics on the hand-worked fixtures of
``docs/RUN_LEDGER_M5P.md`` section 6, driven by scripted policies.

A scripted policy returns the decision the momentum policy would return on that Monday, so these tests pin the
simulator and nothing upstream of it; ``test_m5p_candidates`` runs the real policy over the same worlds. Every
price is invented and every expected figure was written in the ledger before the simulator existed.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal

import pytest

from tests.unit.m5p_world import (
    START,
    bars_from_levels,
    d,
    equity_runs,
    make_config,
    monday,
    nonzero_returns,
    runs,
    sunday,
)
from trading_bot.backtesting.m5p.rebalance import (
    BoundedCloses,
    CostModel,
    DailyBar,
    Decision,
    History,
    LookaheadError,
    Mode,
    SimulationConfig,
    SimulationError,
    SkipReason,
    SymbolRules,
    Today,
    simulate,
    time_weighted_returns,
)

REBALANCE = Mode.REBALANCE


class Scripted:
    """A policy that returns a fixed decision on fixed days and ``None`` on every other."""

    def __init__(self, plan: Mapping[date, Decision]) -> None:
        self.plan = plan

    def decide(self, today: Today, history: History) -> Decision | None:
        return self.plan.get(today.day)


def hold(*symbols: str, slots: int, mode: Mode = REBALANCE) -> Decision:
    return Decision(tuple(symbols), slots, mode)


def fills(result_fills: tuple) -> list[tuple]:  # type: ignore[type-arg]
    return [(f.day, f.symbol, f.side.value, f.quantity, f.price, f.reason) for f in result_fills]


F1_LEVELS = {
    "AAAUSDT": [100, 100, 160, 160, 128, 128],
    "BBBUSDT": [100, 100, 100, 200, 200, 250],
    "CCCUSDT": [100, 100, 128, 128, 128, 160],
    "DDDUSDT": [200, 200, 250, 250, 400, 500],
}


def test_f1_the_four_pair_world_trade_by_trade() -> None:
    plan = {
        monday(3): hold("AAAUSDT", "CCCUSDT", slots=2),
        monday(4): hold("BBBUSDT", "AAAUSDT", slots=2),
        monday(5): hold("BBBUSDT", "DDDUSDT", slots=2),
    }
    result = simulate(
        bars_from_levels(F1_LEVELS), Scripted(plan), make_config(list(F1_LEVELS), weeks=6)
    )
    assert fills(result.fills) == [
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
    assert nonzero_returns(result.days) == {monday(4): d("-0.1"), monday(5): d("0.125")}
    assert result.twr == d("0.0125")
    assert result.holdings == {"BBBUSDT": d("2.025"), "DDDUSDT": d("1.0125")}
    assert result.cash == 0
    assert len(result.days) == 42


def test_nothing_is_traded_on_a_day_the_policy_returns_none() -> None:
    result = simulate(
        bars_from_levels(F1_LEVELS), Scripted({}), make_config(list(F1_LEVELS), weeks=3)
    )
    assert result.fills == () and result.holdings == {}
    assert equity_runs(result.days) == [(d(1000), 21)]
    assert result.twr == 0


F4_LEVELS = {"AAAUSDT": [100, 100, 100, 125, 200], "BBBUSDT": [100] * 5}
F4_PLAN = {
    monday(2): hold("AAAUSDT", "BBBUSDT", slots=2),
    monday(3): hold("AAAUSDT", "BBBUSDT", slots=2),
    monday(4): hold("AAAUSDT", "BBBUSDT", slots=2),
}


def test_f4a_an_order_below_the_minimum_notional_is_skipped_and_the_position_stays() -> None:
    """The ledger predicted the buy's skip as below the minimum notional; it is for cash, because the sale that
    would have funded it was the order skipped first, so no cash was left to buy with (``M5p-035``)."""
    config = make_config(list(F4_LEVELS), weeks=5, min_notional="100")
    result = simulate(bars_from_levels(F4_LEVELS), Scripted(F4_PLAN), config)
    assert fills(result.fills) == [
        (monday(2), "AAAUSDT", "BUY", d(5), d(100), "rebalance"),
        (monday(2), "BBBUSDT", "BUY", d(5), d(100), "rebalance"),
        (monday(4), "AAAUSDT", "SELL", d("1.25"), d(200), "rebalance"),
        (monday(4), "BBBUSDT", "BUY", d("2.5"), d(100), "rebalance"),
    ]
    assert [
        (s.day, s.symbol, s.side.value, s.reason, s.quantity, s.notional) for s in result.skips
    ] == [
        (monday(3), "AAAUSDT", "SELL", SkipReason.BELOW_MIN_NOTIONAL, d("0.5"), d("62.5")),
        (monday(3), "BBBUSDT", "BUY", SkipReason.NO_CASH, d(0), d(0)),
    ]
    assert equity_runs(result.days) == [(d(1000), 21), (d(1125), 7), (d(1500), 7)]
    assert result.holdings == {"AAAUSDT": d("3.75"), "BBBUSDT": d("7.5")}
    assert result.cash == 0


def test_f4b_a_quantity_is_rounded_down_to_the_lot_step_and_a_buy_is_capped_by_cash() -> None:
    config = make_config(list(F4_LEVELS), weeks=5, step="0.5")
    result = simulate(bars_from_levels(F4_LEVELS), Scripted(F4_PLAN), config)
    assert fills(result.fills)[2:] == [
        (monday(3), "AAAUSDT", "SELL", d("0.5"), d(125), "rebalance"),
        (monday(3), "BBBUSDT", "BUY", d("0.5"), d(100), "rebalance"),
        (monday(4), "AAAUSDT", "SELL", d("0.5"), d(200), "rebalance"),
        (monday(4), "BBBUSDT", "BUY", d(1), d(100), "rebalance"),
    ]
    assert result.skips == ()
    assert result.holdings == {"AAAUSDT": d(4), "BBBUSDT": d("6.5")}
    assert result.cash == d("12.5")
    assert result.equity[-1] == d("1462.5")


def test_f4c_an_order_that_rounds_to_nothing_is_skipped_for_the_lot_step() -> None:
    config = make_config(list(F4_LEVELS), weeks=5, step="1")
    result = simulate(bars_from_levels(F4_LEVELS), Scripted(F4_PLAN), config)
    assert [(s.day, s.symbol, s.side.value, s.reason) for s in result.skips] == [
        (monday(3), "AAAUSDT", "SELL", SkipReason.BELOW_LOT_STEP),
        (monday(3), "BBBUSDT", "BUY", SkipReason.BELOW_LOT_STEP),
    ]
    assert result.holdings == {"AAAUSDT": d(4), "BBBUSDT": d(7)}
    assert result.cash == 0
    assert result.equity[-1] == d(1500)


F5_LEVELS = {
    "AAAUSDT": [100] * 5,
    "BBBUSDT": [100, 100, 100, 125, 125],
    "CCCUSDT": [100, 125, 160, 200],
}


def test_f5_a_pair_whose_data_ends_while_held_is_sold_at_its_last_close_less_slippage() -> None:
    plan = {
        monday(2): hold("CCCUSDT", slots=1),
        monday(3): hold("CCCUSDT", slots=1),
        monday(4): hold("BBBUSDT", slots=1),
    }
    bars = bars_from_levels(F5_LEVELS, last={"CCCUSDT": date(2020, 1, 22)})
    config = make_config(
        list(F5_LEVELS), weeks=5, deposits={START: 1200}, slippage="0.25", step="0.01"
    )
    result = simulate(bars, Scripted(plan), config)
    assert fills(result.fills) == [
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
    assert nonzero_returns(result.days) == {
        monday(2): d("-0.2"),
        monday(3): d("0.25"),
        date(2020, 1, 22): d("-0.25"),
        monday(4): d("-0.2"),
    }
    assert result.twr == d("-0.4")
    assert result.holdings == {"BBBUSDT": d("5.76")}
    assert result.cash == 0


def test_a_pair_that_reaches_the_datasets_last_day_has_not_ended() -> None:
    plan = {monday(1): hold("AAAUSDT", slots=1)}
    levels = {"AAAUSDT": [100, 100, 100], "BBBUSDT": [100, 100, 100]}
    bars = bars_from_levels(levels)
    result = simulate(bars, Scripted(plan), make_config(list(levels), weeks=3))
    assert result.holdings == {"AAAUSDT": d(10)}
    assert [f.reason for f in result.fills] == ["rebalance"]


def test_a_data_end_sale_ignores_the_minimum_notional() -> None:
    plan = {monday(1): hold("AAAUSDT", slots=1)}
    levels = {"AAAUSDT": [100, 100, 100], "BBBUSDT": [100, 100, 100]}
    bars = bars_from_levels(levels, last={"AAAUSDT": date(2020, 1, 8)})
    config = make_config(list(levels), weeks=3, min_notional="900", slippage="0.5")
    result = simulate(bars, Scripted(plan), config)
    assert result.skips == ()
    assert [(f.side.value, f.price, f.reason) for f in result.fills] == [
        ("BUY", d(150), "rebalance"),
        ("SELL", d(50), "data_end"),
    ]
    assert result.holdings == {}
    assert result.cash == d(1000) - d("6.666666") * d(100)


def test_f6_the_fee_alone_and_a_data_end_sale_that_pays_it() -> None:
    levels = {"AAAUSDT": [100, 125, 160, 200], "ZZZUSDT": [100] * 4}
    plan = {monday(2): hold("AAAUSDT", slots=1), monday(3): hold("AAAUSDT", slots=1)}
    bars = bars_from_levels(levels, last={"AAAUSDT": date(2020, 1, 22)})
    config = make_config(list(levels), weeks=4, fee="0.25", step="0.01")
    result = simulate(bars, Scripted(plan), config)
    assert [(f.day, f.side.value, f.quantity, f.price, f.fee, f.reason) for f in result.fills] == [
        (monday(2), "BUY", d(5), d(160), d(200), "rebalance"),
        (date(2020, 1, 22), "SELL", d(5), d(200), d(250), "data_end"),
    ]
    assert equity_runs(result.days) == [(d(1000), 14), (d(800), 7), (d(1000), 2), (d(750), 5)]
    assert result.twr == d("-0.25")
    assert result.cash == d(750)


def test_f10_invest_mode_is_buy_and_hold_with_deposits() -> None:
    levels = {
        "BTCUSDT": [100, 100, 125, 125, 160, 200],
        "ETHUSDT": [50, 50, "62.5", "87.5", 100, 125],
    }
    deposits = {START: 1000, date(2020, 1, 1): 200, date(2020, 2, 1): 200}
    invest = hold("BTCUSDT", "ETHUSDT", slots=2, mode=Mode.INVEST)
    result = simulate(
        bars_from_levels(levels),
        Scripted(dict.fromkeys(deposits, invest)),
        make_config(list(levels), weeks=6, deposits=deposits),
    )
    assert fills(result.fills) == [
        (START, "BTCUSDT", "BUY", d(5), d(100), "invest"),
        (START, "ETHUSDT", "BUY", d(10), d(50), "invest"),
        (date(2020, 1, 1), "BTCUSDT", "BUY", d(1), d(100), "invest"),
        (date(2020, 1, 1), "ETHUSDT", "BUY", d(2), d(50), "invest"),
        (date(2020, 2, 1), "BTCUSDT", "BUY", d("0.625"), d(160), "invest"),
        (date(2020, 2, 1), "ETHUSDT", "BUY", d(1), d(100), "invest"),
    ]
    assert equity_runs(result.days) == [
        (d(1000), 2),
        (d(1200), 12),
        (d(1500), 7),
        (d(1800), 7),
        (d(2160), 5),
        (d(2360), 2),
        (d(2950), 7),
    ]
    assert result.twr == d("1.25")
    assert sum((record.deposit for record in result.days), Decimal(0)) == d(1400)
    assert result.holdings == {"BTCUSDT": d("6.625"), "ETHUSDT": d(13)}
    assert result.cash == 0


def test_a_deposit_is_a_flow_and_not_a_return() -> None:
    levels = {"AAAUSDT": [100] * 2}
    config = make_config(list(levels), weeks=2, deposits={START: 1000, date(2020, 1, 3): 500})
    result = simulate(bars_from_levels(levels), Scripted({}), config)
    assert equity_runs(result.days) == [(d(1000), 4), (d(1500), 10)]
    assert result.twr == 0
    assert [r.deposit for r in result.days if r.deposit] == [d(1000), d(500)]


def test_f9_time_weighted_return_is_unaffected_by_a_deposit() -> None:
    with_deposit = time_weighted_returns(
        [d(1000), d(1100), d(1760), d(1760)], [d(1000), d(0), d(500), d(0)]
    )
    assert with_deposit == (d(0), d("0.1"), d("0.1"), d(0))
    without = time_weighted_returns(
        [d(1000), d(1100), d(1210), d(1210)], [d(1000), d(0), d(0), d(0)]
    )
    assert without == (d(0), d("0.1"), d("0.1"), d(0))
    growth = Decimal(1)
    for value in with_deposit:
        growth *= 1 + value
    assert growth - 1 == d("0.21")


def test_time_weighted_returns_refuse_mismatched_series_and_survive_zero_equity() -> None:
    with pytest.raises(ValueError, match="2 equity values and 1 deposits"):
        time_weighted_returns([d(1), d(2)], [d(1)])
    assert time_weighted_returns([d(0), d(0)], [d(0), d(0)]) == (d(0), d(0))


def test_the_history_forbids_the_day_being_traded_and_everything_after() -> None:
    closes = {date(2020, 1, 5): d(100), date(2020, 1, 6): d(110), date(2020, 1, 7): d(120)}
    view = BoundedCloses(closes, date(2020, 1, 6))
    assert view[date(2020, 1, 5)] == d(100)
    assert view.get(date(2020, 1, 5)) == d(100)
    assert list(view) == [date(2020, 1, 5)] and len(view) == 1
    for forbidden in (date(2020, 1, 6), date(2020, 1, 7)):
        with pytest.raises(LookaheadError):
            view[forbidden]
        with pytest.raises(LookaheadError):
            view.get(forbidden)
    assert History({"AAAUSDT": closes}, date(2020, 1, 6)).closes("NOPE") == {}


def test_a_policy_that_reads_todays_close_is_stopped() -> None:
    class Peeker:
        def decide(self, today: Today, history: History) -> Decision | None:
            history.closes("AAAUSDT").get(today.day)
            return None

    levels = {"AAAUSDT": [100]}
    with pytest.raises(LookaheadError):
        simulate(bars_from_levels(levels), Peeker(), make_config(list(levels), weeks=1))


def test_a_policy_sees_the_day_before_and_which_pairs_have_a_bar_today() -> None:
    seen: list[tuple[date, frozenset[str], Decimal, int]] = []

    class Watcher:
        def decide(self, today: Today, history: History) -> Decision | None:
            seen.append((today.day, today.tradable, today.deposit, len(history.closes("AAAUSDT"))))
            return None

    levels = {"AAAUSDT": [100], "BBBUSDT": [100]}
    bars = bars_from_levels(levels, first={"BBBUSDT": date(2020, 1, 1)})
    simulate(
        bars,
        Watcher(),
        make_config(list(levels), weeks=1, deposits={START: 7, date(2020, 1, 2): 3}),
    )
    assert seen[0] == (START, frozenset({"AAAUSDT"}), d(7), 0)
    assert seen[1] == (date(2019, 12, 31), frozenset({"AAAUSDT"}), d(0), 1)
    assert seen[2] == (date(2020, 1, 1), frozenset({"AAAUSDT", "BBBUSDT"}), d(0), 2)
    assert seen[3][2] == d(3)


def test_selling_a_pair_with_no_bar_today_is_skipped_and_it_is_marked_at_its_last_close() -> None:
    levels = {"AAAUSDT": [100, 100, 100]}
    bars = bars_from_levels(levels)
    bars["AAAUSDT"] = [bar for bar in bars["AAAUSDT"] if bar.day != monday(1)]
    plan = {monday(0): hold("AAAUSDT", slots=1), monday(1): hold(slots=1)}
    levels_two = {"BBBUSDT": [100, 100, 100]}
    bars.update(bars_from_levels(levels_two))
    config = make_config(["AAAUSDT", "BBBUSDT"], weeks=3)
    result = simulate(bars, Scripted(plan), config)
    assert [(s.day, s.symbol, s.side.value, s.reason) for s in result.skips] == [
        (monday(1), "AAAUSDT", "SELL", SkipReason.NO_BAR)
    ]
    assert result.holdings == {"AAAUSDT": d(10)}
    assert result.equity[7] == d(1000)


def test_a_buy_with_no_cash_left_is_skipped_for_cash() -> None:
    levels = {"AAAUSDT": [100] * 3, "BBBUSDT": [100, 40, 40]}
    plan = {monday(0): hold("BBBUSDT", slots=1), monday(1): hold("AAAUSDT", slots=1)}
    rules = {"BBBUSDT": SymbolRules(step_size=d(1), min_notional=d(500))}
    config = make_config(list(levels), weeks=3, deposits={START: 1000}, step="1", rules=rules)
    result = simulate(bars_from_levels(levels), Scripted(plan), config)
    assert [(s.symbol, s.side.value, s.reason) for s in result.skips] == [
        ("BBBUSDT", "SELL", SkipReason.BELOW_MIN_NOTIONAL),
        ("AAAUSDT", "BUY", SkipReason.NO_CASH),
    ]


def test_costs_are_charged_on_both_sides() -> None:
    levels = {"AAAUSDT": [100] * 2}
    plan = {monday(0): hold("AAAUSDT", slots=1), monday(1): hold(slots=1)}
    config = make_config(list(levels), weeks=2, fee="0.001", slippage="0.001", step="0.00000001")
    result = simulate(bars_from_levels(levels), Scripted(plan), config)
    buy, sell = result.fills
    assert buy.price == d("100.1") and sell.price == d("99.9")
    assert buy.quantity * buy.price * d("1.001") <= d(1000)
    assert sell.fee == sell.quantity * sell.price * d("0.001")
    assert result.cash == buy.quantity * sell.price * d("0.999") + d(
        1000
    ) - buy.quantity * buy.price * d("1.001")


def test_a_decision_is_checked() -> None:
    with pytest.raises(SimulationError, match="at least one slot"):
        Decision((), 0, REBALANCE)
    with pytest.raises(SimulationError, match="do not fit"):
        Decision(("A", "B", "C"), 2, REBALANCE)
    with pytest.raises(SimulationError, match="chosen twice"):
        Decision(("A", "A"), 2, REBALANCE)


def test_a_chosen_pair_with_no_bar_that_day_is_a_policy_fault() -> None:
    levels = {"AAAUSDT": [100] * 2, "BBBUSDT": [100] * 2}
    bars = bars_from_levels(levels, first={"BBBUSDT": date(2020, 1, 8)})
    plan = {monday(0): hold("BBBUSDT", slots=1)}
    with pytest.raises(SimulationError, match="no bar that day"):
        simulate(bars, Scripted(plan), make_config(list(levels), weeks=2))
    invest = {monday(0): hold("BBBUSDT", slots=1, mode=Mode.INVEST)}
    with pytest.raises(SimulationError, match="no bar that day"):
        simulate(bars, Scripted(invest), make_config(list(levels), weeks=2))


def test_the_inputs_are_checked() -> None:
    levels = {"AAAUSDT": [100] * 2}
    good = bars_from_levels(levels)
    config = make_config(list(levels), weeks=2)
    with pytest.raises(SimulationError, match="there are no bars"):
        simulate({}, Scripted({}), config)
    with pytest.raises(SimulationError, match="no rules for"):
        simulate(good, Scripted({}), make_config([], weeks=2))
    with pytest.raises(SimulationError, match="two bars"):
        simulate({"AAAUSDT": good["AAAUSDT"] + good["AAAUSDT"][:1]}, Scripted({}), config)
    with pytest.raises(SimulationError, match="filed under"):
        simulate({"BBBUSDT": good["AAAUSDT"]}, Scripted({}), config)


def test_the_configuration_is_checked() -> None:
    costs = CostModel(fee=d(0), slippage=d(0))
    rules = {"AAAUSDT": SymbolRules(step_size=d(1), min_notional=d(0))}
    with pytest.raises(ValueError, match="is before the start"):
        SimulationConfig(start=sunday(1), end=monday(0), deposits={}, costs=costs, rules=rules)
    with pytest.raises(ValueError, match="is outside"):
        SimulationConfig(
            start=monday(0), end=sunday(0), deposits={sunday(1): d(1)}, costs=costs, rules=rules
        )
    with pytest.raises(ValueError, match="negative"):
        SimulationConfig(
            start=monday(0), end=sunday(0), deposits={monday(0): d(-1)}, costs=costs, rules=rules
        )
    with pytest.raises(ValueError):
        CostModel(fee=d(1), slippage=d(0))
    with pytest.raises(ValueError):
        SymbolRules(step_size=d(0), min_notional=d(0))
    with pytest.raises(ValueError):
        DailyBar(symbol="AAAUSDT", day=monday(0), open=d(0), close=d(1))
    with pytest.raises(ValueError):
        DailyBar(symbol="AAAUSDT", day=monday(0), open=1.5, close=d(1))  # type: ignore[arg-type]


def test_runs_encodes_consecutive_equal_values() -> None:
    assert runs([d(1), d(1), d(2), d(1)]) == [(d(1), 2), (d(2), 1), (d(1), 1)]
