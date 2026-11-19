"""Invented worlds for the M5p simulator and momentum tests: weekly price levels turned into daily bars.

A week runs Monday to Sunday and week ``w`` starts on ``START`` plus ``7 w``; every day of a week has the same
open and close, the pair's level for that week. A Sunday close is therefore the level of the week just ended and
the next Monday's open is the level of the new week. ``docs/RUN_LEDGER_M5P.md`` section 6 works every fixture
from these conventions before the code under test existed.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from decimal import Decimal

from trading_bot.backtesting.m5p.rebalance import (
    CostModel,
    DailyBar,
    DayRecord,
    SimulationConfig,
    SymbolRules,
)

START = date(2019, 12, 30)


def monday(week: int) -> date:
    return START + timedelta(days=7 * week)


def sunday(week: int) -> date:
    return monday(week) + timedelta(days=6)


def d(value: int | str) -> Decimal:
    return Decimal(str(value))


def bars_from_levels(
    levels: Mapping[str, Sequence[int | str]],
    *,
    first: Mapping[str, date] | None = None,
    last: Mapping[str, date] | None = None,
) -> dict[str, list[DailyBar]]:
    """Daily bars from weekly levels, a pair's days before ``first`` and after ``last`` left out."""
    world: dict[str, list[DailyBar]] = {}
    for symbol, series in levels.items():
        bars: list[DailyBar] = []
        for week, level in enumerate(series):
            for offset in range(7):
                day = monday(week) + timedelta(days=offset)
                if first is not None and symbol in first and day < first[symbol]:
                    continue
                if last is not None and symbol in last and day > last[symbol]:
                    continue
                bars.append(DailyBar(symbol=symbol, day=day, open=d(level), close=d(level)))
        world[symbol] = bars
    return world


def make_config(
    symbols: Sequence[str],
    *,
    weeks: int,
    deposits: Mapping[date, int | str] | None = None,
    fee: str = "0",
    slippage: str = "0",
    step: str = "0.000001",
    min_notional: str = "0",
    rules: Mapping[str, SymbolRules] | None = None,
) -> SimulationConfig:
    """A configuration from the first Monday to the last Sunday of ``weeks`` weeks."""
    default = {
        symbol: SymbolRules(step_size=d(step), min_notional=d(min_notional)) for symbol in symbols
    }
    if rules is not None:
        default.update(rules)
    schedule = {day: d(amount) for day, amount in (deposits or {START: 1000}).items()}
    return SimulationConfig(
        start=START,
        end=sunday(weeks - 1),
        deposits=schedule,
        costs=CostModel(fee=d(fee), slippage=d(slippage)),
        rules=default,
    )


def runs(values: Sequence[Decimal]) -> list[tuple[Decimal, int]]:
    """Run-length encoding: ``[(value, how many consecutive days), ...]``."""
    encoded: list[tuple[Decimal, int]] = []
    for value in values:
        if encoded and encoded[-1][0] == value:
            encoded[-1] = (value, encoded[-1][1] + 1)
        else:
            encoded.append((value, 1))
    return encoded


def equity_runs(days: Sequence[DayRecord]) -> list[tuple[Decimal, int]]:
    return runs([record.equity for record in days])


def nonzero_returns(days: Sequence[DayRecord]) -> dict[date, Decimal]:
    return {record.day: record.daily_return for record in days if record.daily_return != 0}
