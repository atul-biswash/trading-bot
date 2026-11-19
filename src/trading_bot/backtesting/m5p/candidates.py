"""The four M5p momentum candidates, the 50/50 BTC and ETH benchmark, and the owner's deposit schedule.

**The momentum policy (D2, D7, D8, D11, D12).** On a Monday it decides from the Sunday close before it: the
BTCUSDT trend filter first (undefined or off means every holding is sold and the portfolio goes to USDT), then
the close-to-close return of every pair that has a bar to fill against, over the lookback ending at that close, and
the top k of them in equal weight. A pair is ranked only if it has the full lookback; ties break by ascending
symbol. There is no per-position stop.

**The four candidates (D3).** k of 3 and 5 by a lookback of 2 and 4 weeks, each with the 20-week trend filter on
BTCUSDT over the 15 frozen symbols; no other value is tried.

**The benchmark (D4).** Half of each deposit into BTCUSDT and half into ETHUSDT at that day's open, nothing ever
sold, through the same simulator and with the same costs, which makes it ``INVEST`` mode on the days a deposit
lands.

**The capital (D10).** 30,000 BDT at the start and 10,000 BDT on the first day of each later month, at 122 BDT per
USDT, each converted to USDT rounded down to eight places: 245.90163934 and 81.96721311.

**Costs (D9).** 0.10 percent fee and 0.10 percent slippage per side; the sensitivity changes the slippage to
0.25 percent and nothing else.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Final

from trading_bot.backtesting.m5p.ranking import lookback_return, select_top, trend_is_on
from trading_bot.backtesting.m5p.rebalance import CostModel, Decision, History, Mode, Today

__all__ = [
    "BASE_COSTS",
    "BDT_PER_USDT",
    "BENCHMARK_SYMBOLS",
    "CANDIDATE_GRID",
    "INITIAL_BDT",
    "MONTHLY_BDT",
    "SENSITIVITY_COSTS",
    "TREND_SYMBOL",
    "TREND_WEEKS",
    "UNIVERSE",
    "BuyAndHoldPolicy",
    "MomentumPolicy",
    "candidate_name",
    "deposit_schedule",
    "momentum_candidates",
    "owner_deposits",
    "usdt_from_bdt",
]

UNIVERSE: Final = (
    "BTCUSDT",
    "ETHUSDT",
    "BNBUSDT",
    "XRPUSDT",
    "EOSUSDT",
    "BCHABCUSDT",
    "LTCUSDT",
    "TRXUSDT",
    "LINKUSDT",
    "MATICUSDT",
    "VETUSDT",
    "ADAUSDT",
    "ETCUSDT",
    "ONTUSDT",
    "NEOUSDT",
)
BENCHMARK_SYMBOLS: Final = ("BTCUSDT", "ETHUSDT")
TREND_SYMBOL: Final = "BTCUSDT"
TREND_WEEKS: Final = 20
CANDIDATE_GRID: Final = ((3, 2), (3, 4), (5, 2), (5, 4))
BASE_COSTS: Final = CostModel(fee=Decimal("0.001"), slippage=Decimal("0.001"))
SENSITIVITY_COSTS: Final = CostModel(fee=Decimal("0.001"), slippage=Decimal("0.0025"))
BDT_PER_USDT: Final = Decimal(122)
INITIAL_BDT: Final = Decimal(30000)
MONTHLY_BDT: Final = Decimal(10000)
_EIGHT_PLACES: Final = Decimal("0.00000001")


@dataclass(frozen=True)
class MomentumPolicy:
    """Hold the top ``k`` of ``symbols`` by ``lookback_weeks`` momentum, weekly, behind a trend filter."""

    symbols: tuple[str, ...]
    k: int
    lookback_weeks: int
    trend_weeks: int | None = TREND_WEEKS
    trend_symbol: str = TREND_SYMBOL

    def decide(self, today: Today, history: History) -> Decision | None:
        if today.day.weekday() != 0:
            return None
        decision_day = today.day - timedelta(days=1)
        if self.trend_weeks is not None:
            trend = trend_is_on(history.closes(self.trend_symbol), decision_day, self.trend_weeks)
            if trend is not True:
                return Decision((), self.k, Mode.REBALANCE)
        returns: dict[str, Decimal] = {}
        for symbol in self.symbols:
            if symbol not in today.tradable:
                continue
            momentum = lookback_return(history.closes(symbol), decision_day, self.lookback_weeks)
            if momentum is not None:
                returns[symbol] = momentum
        return Decision(select_top(returns, self.k), self.k, Mode.REBALANCE)


@dataclass(frozen=True)
class BuyAndHoldPolicy:
    """Invest every deposit equally in ``symbols`` at that day's open and never sell."""

    symbols: tuple[str, ...] = BENCHMARK_SYMBOLS

    def decide(self, today: Today, history: History) -> Decision | None:
        if today.deposit <= 0 or not all(symbol in today.tradable for symbol in self.symbols):
            return None
        return Decision(self.symbols, len(self.symbols), Mode.INVEST)


def candidate_name(k: int, lookback_weeks: int) -> str:
    return f"mom_k{k}_l{lookback_weeks}w"


def momentum_candidates(symbols: tuple[str, ...] = UNIVERSE) -> dict[str, MomentumPolicy]:
    """The four candidates of D3, by name, each with the 20-week BTCUSDT trend filter."""
    return {
        candidate_name(k, weeks): MomentumPolicy(symbols, k, weeks) for k, weeks in CANDIDATE_GRID
    }


def usdt_from_bdt(bdt: Decimal, rate: Decimal = BDT_PER_USDT) -> Decimal:
    """``bdt`` at ``rate`` BDT per USDT, rounded down to eight places."""
    if rate <= 0:
        raise ValueError(f"a rate of {rate} is not a rate")
    return (bdt / rate).quantize(_EIGHT_PLACES, rounding=ROUND_DOWN)


def deposit_schedule(
    start: date, end: date, initial_usdt: Decimal, monthly_usdt: Decimal
) -> dict[date, Decimal]:
    """The initial deposit on ``start`` and ``monthly_usdt`` on the first of every later month to ``end``.

    A run that starts on the first of a month deposits once that day, the initial amount.
    """
    if end < start:
        raise ValueError(f"the end {end} is before the start {start}")
    schedule = {start: initial_usdt}
    year, month = start.year, start.month
    while True:
        month += 1
        if month > 12:
            year, month = year + 1, 1
        first = date(year, month, 1)
        if first > end:
            return schedule
        schedule[first] = monthly_usdt


def owner_deposits(start: date, end: date) -> dict[date, Decimal]:
    """D10: 30,000 BDT on ``start`` and 10,000 BDT on the first of each later month, at 122 BDT per USDT."""
    return deposit_schedule(start, end, usdt_from_bdt(INITIAL_BDT), usdt_from_bdt(MONTHLY_BDT))
