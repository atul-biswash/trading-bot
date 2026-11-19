"""A portfolio rebalance simulator over daily bars of many pairs, with deposits, costs and order rules.

``simulate`` walks the calendar day by day from ``start`` to ``end``. On each day, in this order: the day's
deposit is credited at the start of the day; the policy is asked for a decision from a history that ends the day
before; a decision is executed at the day's open; a held pair whose data ends today is sold at its close; and the
day's equity is taken at the close. It returns the daily equity series, the daily time-weighted returns, every
fill and every skipped order.

**The policy cannot see the day it trades.** A policy gets a :class:`History` whose cutoff is the trading day, and
a read of any close on or after the cutoff raises :class:`LookaheadError`. The one thing it is told about the
day itself is which pairs have a bar to fill against, in :class:`Today`.

**Two modes.** ``REBALANCE`` takes the portfolio to equal weight among the decision's symbols (D8): each target is
the equity at the open divided by the number of slots, sells first in symbol order and then buys in rank order. A
sell that reduces a holding rounds down to the lot step and a sell to zero sells all of it; a buy rounds down to
the lot step and is capped by the cash left. An order whose rounded quantity is zero, or whose notional is below
the pair's minimum notional, is skipped and recorded, and the position stays as it is. ``INVEST`` spends the cash
in hand equally over the decision's symbols and never sells, which is buy-and-hold with deposits.

**Costs (D9).** A buy fills at the open times one plus the slippage and pays the fee on top; a sell fills at the
open times one less the slippage and the fee comes off the proceeds. The fee is taken in USDT.

**A pair whose data ends while held is sold at its last close (R-PA 2).** If a pair's last bar is before the
dataset's last day and the pair is held on that bar's day, it is sold at that close times one less the slippage,
with the fee, whatever the minimum notional. A pair whose last bar is the dataset's last day has not ended.

**Returns.** A day's time-weighted return is ``equity / (previous equity + deposit) - 1``, equity being cash plus
holdings at the close, so a deposit is a flow and not a gain. Cash earns nothing.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from enum import Enum
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from trading_bot.core.models import Money
from trading_bot.utils.helpers import round_step_size

__all__ = [
    "BoundedCloses",
    "CostModel",
    "DailyBar",
    "DayRecord",
    "Decision",
    "Fill",
    "History",
    "LookaheadError",
    "Mode",
    "Policy",
    "Side",
    "SimulationConfig",
    "SimulationError",
    "SimulationResult",
    "Skip",
    "SkipReason",
    "SymbolRules",
    "Today",
    "simulate",
    "time_weighted_returns",
]

ONE = Decimal(1)
ZERO = Decimal(0)
DAY = timedelta(days=1)


class SimulationError(Exception):
    """The bars, the configuration or a policy's decision cannot be simulated."""


class LookaheadError(SimulationError):
    """A policy asked for a close on or after the day it is trading."""


class Mode(str, Enum):
    REBALANCE = "rebalance"
    INVEST = "invest"


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class SkipReason(str, Enum):
    BELOW_MIN_NOTIONAL = "below_min_notional"
    BELOW_LOT_STEP = "below_lot_step"
    NO_CASH = "no_cash"
    NO_BAR = "no_bar"


class DailyBar(BaseModel):
    """One pair's day: its UTC date and the open and close prices."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    symbol: str = Field(min_length=1)
    day: date
    open: Money = Field(gt=0)
    close: Money = Field(gt=0)


class SymbolRules(BaseModel):
    """The venue's lot step and minimum notional for one pair."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_size: Money = Field(gt=0)
    min_notional: Money = Field(ge=0)


class CostModel(BaseModel):
    """The fee and the slippage per side, each a fraction of the notional or the price."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    fee: Money = Field(ge=0, lt=1)
    slippage: Money = Field(ge=0, lt=1)


class SimulationConfig(BaseModel):
    """The window, the deposits by day, the costs and the rules of every pair."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    start: date
    end: date
    deposits: dict[date, Money]
    costs: CostModel
    rules: dict[str, SymbolRules]

    @model_validator(mode="after")
    def _check(self) -> SimulationConfig:
        if self.end < self.start:
            raise ValueError(f"the end {self.end} is before the start {self.start}")
        for moment, amount in self.deposits.items():
            if amount < 0:
                raise ValueError(f"a deposit of {amount} on {moment} is negative")
            if not self.start <= moment <= self.end:
                raise ValueError(f"the deposit on {moment} is outside {self.start} to {self.end}")
        return self


@dataclass(frozen=True)
class Today:
    """What a policy is told about the day it trades: its date, the pairs with a bar, the deposit."""

    day: date
    tradable: frozenset[str]
    deposit: Decimal


@dataclass(frozen=True)
class Decision:
    """The pairs to hold, in rank order, and the number of equal slots the equity is divided into."""

    symbols: tuple[str, ...]
    slots: int
    mode: Mode

    def __post_init__(self) -> None:
        if self.slots < 1:
            raise SimulationError(f"a decision has at least one slot, not {self.slots}")
        if len(self.symbols) > self.slots:
            raise SimulationError(f"{len(self.symbols)} symbols do not fit {self.slots} slots")
        if len(set(self.symbols)) != len(self.symbols):
            raise SimulationError(f"a symbol is chosen twice: {self.symbols}")


class BoundedCloses(Mapping[date, Decimal]):
    """A pair's daily closes with every date on or after ``cutoff`` forbidden."""

    def __init__(self, closes: Mapping[date, Decimal], cutoff: date) -> None:
        self._closes = closes
        self._cutoff = cutoff

    def __getitem__(self, day: date) -> Decimal:
        if day >= self._cutoff:
            raise LookaheadError(
                f"a close on {day} was asked for before the open of {self._cutoff}"
            )
        return self._closes[day]

    def __iter__(self) -> Iterator[date]:
        return (day for day in self._closes if day < self._cutoff)

    def __len__(self) -> int:
        return sum(1 for _ in self)


class History:
    """Every pair's closes up to, and excluding, ``cutoff``."""

    def __init__(self, closes: Mapping[str, Mapping[date, Decimal]], cutoff: date) -> None:
        self._closes = closes
        self.cutoff = cutoff

    def closes(self, symbol: str) -> Mapping[date, Decimal]:
        return BoundedCloses(self._closes.get(symbol, {}), self.cutoff)


class Policy(Protocol):
    def decide(self, today: Today, history: History) -> Decision | None: ...


@dataclass(frozen=True)
class Fill:
    day: date
    symbol: str
    side: Side
    quantity: Decimal
    price: Decimal
    fee: Decimal
    reason: str


@dataclass(frozen=True)
class Skip:
    day: date
    symbol: str
    side: Side
    reason: SkipReason
    quantity: Decimal
    notional: Decimal


@dataclass(frozen=True)
class DayRecord:
    day: date
    deposit: Decimal
    equity: Decimal
    daily_return: Decimal


@dataclass(frozen=True)
class SimulationResult:
    days: tuple[DayRecord, ...]
    fills: tuple[Fill, ...]
    skips: tuple[Skip, ...]
    cash: Decimal
    holdings: dict[str, Decimal]

    @property
    def equity(self) -> tuple[Decimal, ...]:
        return tuple(record.equity for record in self.days)

    @property
    def twr(self) -> Decimal:
        """The cumulative time-weighted return over the whole window."""
        growth = ONE
        for record in self.days:
            growth *= ONE + record.daily_return
        return growth - ONE


def time_weighted_returns(
    equity: Sequence[Decimal], deposits: Sequence[Decimal]
) -> tuple[Decimal, ...]:
    """Each day's return, ``equity / (previous equity + deposit) - 1``, from end-of-day equity and deposits.

    The first day's previous equity is zero. A day with nothing to measure against, zero previous equity and
    no deposit, returns zero.
    """
    if len(equity) != len(deposits):
        raise ValueError(f"{len(equity)} equity values and {len(deposits)} deposits")
    returns: list[Decimal] = []
    previous = ZERO
    for value, flow in zip(equity, deposits, strict=True):
        base = previous + flow
        returns.append(value / base - ONE if base > 0 else ZERO)
        previous = value
    return tuple(returns)


class _Book:
    def __init__(self, bars: Mapping[str, Sequence[DailyBar]]) -> None:
        if not any(bars.values()):
            raise SimulationError("there are no bars")
        self.by_day: dict[str, dict[date, DailyBar]] = {}
        for symbol, series in bars.items():
            table: dict[date, DailyBar] = {}
            for bar in series:
                if bar.symbol != symbol:
                    raise SimulationError(f"a bar of {bar.symbol} is filed under {symbol}")
                if bar.day in table:
                    raise SimulationError(f"{symbol} has two bars on {bar.day}")
                table[bar.day] = bar
            if table:
                self.by_day[symbol] = table
        self.closes = {
            symbol: {day: bar.close for day, bar in table.items()}
            for symbol, table in self.by_day.items()
        }
        self.last_day = {symbol: max(table) for symbol, table in self.by_day.items()}
        self.horizon = max(self.last_day.values())


class _Account:
    def __init__(self, book: _Book, config: SimulationConfig) -> None:
        self.book = book
        self.config = config
        self.cash = ZERO
        self.holdings: dict[str, Decimal] = {}
        self.last_close: dict[str, Decimal] = {}
        self.fills: list[Fill] = []
        self.skips: list[Skip] = []

    def mark(self, symbol: str, day: date, *, at_open: bool) -> Decimal:
        bar = self.book.by_day[symbol].get(day)
        if bar is None:
            return self.last_close[symbol]
        return bar.open if at_open else bar.close

    def equity(self, day: date, *, at_open: bool) -> Decimal:
        total = self.cash
        for symbol, quantity in self.holdings.items():
            total += quantity * self.mark(symbol, day, at_open=at_open)
        return total

    def rules(self, symbol: str) -> SymbolRules:
        rules = self.config.rules.get(symbol)
        if rules is None:
            raise SimulationError(f"no rules for {symbol}")
        return rules

    def skip(
        self,
        day: date,
        symbol: str,
        side: Side,
        reason: SkipReason,
        quantity: Decimal,
        price: Decimal,
    ) -> None:
        self.skips.append(Skip(day, symbol, side, reason, quantity, quantity * price))

    def sell(
        self,
        day: date,
        symbol: str,
        quantity: Decimal,
        price: Decimal,
        reason: str,
        *,
        forced: bool,
    ) -> None:
        costs = self.config.costs
        fill_price = price * (ONE - costs.slippage)
        if not forced:
            if quantity <= 0:
                self.skip(day, symbol, Side.SELL, SkipReason.BELOW_LOT_STEP, quantity, fill_price)
                return
            if quantity * fill_price < self.rules(symbol).min_notional:
                self.skip(
                    day, symbol, Side.SELL, SkipReason.BELOW_MIN_NOTIONAL, quantity, fill_price
                )
                return
        notional = quantity * fill_price
        fee = notional * costs.fee
        self.cash += notional - fee
        remaining = self.holdings[symbol] - quantity
        if remaining > 0:
            self.holdings[symbol] = remaining
        else:
            del self.holdings[symbol]
        self.fills.append(Fill(day, symbol, Side.SELL, quantity, fill_price, fee, reason))

    def buy(self, day: date, symbol: str, wanted: Decimal, price: Decimal, reason: str) -> None:
        costs = self.config.costs
        rules = self.rules(symbol)
        fill_price = price * (ONE + costs.slippage)
        rounded = round_step_size(wanted, rules.step_size)
        if rounded <= 0:
            self.skip(day, symbol, Side.BUY, SkipReason.BELOW_LOT_STEP, rounded, fill_price)
            return
        affordable = round_step_size(self.cash / (fill_price * (ONE + costs.fee)), rules.step_size)
        quantity = min(rounded, affordable)
        if quantity <= 0:
            self.skip(day, symbol, Side.BUY, SkipReason.NO_CASH, quantity, fill_price)
            return
        notional = quantity * fill_price
        if notional < rules.min_notional:
            self.skip(day, symbol, Side.BUY, SkipReason.BELOW_MIN_NOTIONAL, quantity, fill_price)
            return
        fee = notional * costs.fee
        self.cash -= notional + fee
        self.holdings[symbol] = self.holdings.get(symbol, ZERO) + quantity
        self.fills.append(Fill(day, symbol, Side.BUY, quantity, fill_price, fee, reason))

    def rebalance(self, day: date, decision: Decision, tradable: frozenset[str]) -> None:
        target_value = self.equity(day, at_open=True) / decision.slots
        chosen = set(decision.symbols)
        opens = {symbol: self.book.by_day[symbol][day].open for symbol in tradable}
        for symbol in sorted(self.holdings):
            held = self.holdings[symbol]
            wanted = target_value / opens[symbol] if symbol in chosen and symbol in opens else ZERO
            if held <= wanted:
                continue
            if symbol not in opens:
                self.skip(day, symbol, Side.SELL, SkipReason.NO_BAR, held, self.last_close[symbol])
                continue
            quantity = (
                held
                if wanted == 0
                else round_step_size(held - wanted, self.rules(symbol).step_size)
            )
            self.sell(day, symbol, quantity, opens[symbol], "rebalance", forced=False)
        for symbol in decision.symbols:
            if symbol not in opens:
                raise SimulationError(f"{symbol} was chosen on {day} and has no bar that day")
            wanted = target_value / opens[symbol]
            held = self.holdings.get(symbol, ZERO)
            if wanted > held:
                self.buy(day, symbol, wanted - held, opens[symbol], "rebalance")

    def invest(self, day: date, decision: Decision, tradable: frozenset[str]) -> None:
        share = self.cash / decision.slots
        for symbol in decision.symbols:
            if symbol not in tradable:
                raise SimulationError(f"{symbol} was chosen on {day} and has no bar that day")
            price = self.book.by_day[symbol][day].open
            fill_price = price * (ONE + self.config.costs.slippage)
            wanted = share / (fill_price * (ONE + self.config.costs.fee))
            self.buy(day, symbol, wanted, price, "invest")

    def liquidate_ended(self, day: date) -> None:
        if day >= self.book.horizon:
            return
        for symbol in sorted(self.holdings):
            if self.book.last_day[symbol] == day:
                close = self.book.by_day[symbol][day].close
                self.sell(day, symbol, self.holdings[symbol], close, "data_end", forced=True)


def simulate(
    bars: Mapping[str, Sequence[DailyBar]], policy: Policy, config: SimulationConfig
) -> SimulationResult:
    """Run ``policy`` over ``bars`` from ``config.start`` to ``config.end`` and return the account's history."""
    book = _Book(bars)
    missing = sorted(set(book.by_day) - set(config.rules))
    if missing:
        raise SimulationError(f"no rules for {missing}")
    account = _Account(book, config)
    records: list[DayRecord] = []
    previous = ZERO
    day = config.start
    while day <= config.end:
        deposit = config.deposits.get(day, ZERO)
        account.cash += deposit
        tradable = frozenset(symbol for symbol, table in book.by_day.items() if day in table)
        decision = policy.decide(Today(day, tradable, deposit), History(book.closes, day))
        if decision is not None:
            if decision.mode is Mode.REBALANCE:
                account.rebalance(day, decision, tradable)
            else:
                account.invest(day, decision, tradable)
        account.liquidate_ended(day)
        for symbol in tradable:
            account.last_close[symbol] = book.by_day[symbol][day].close
        equity = account.equity(day, at_open=False)
        base = previous + deposit
        records.append(DayRecord(day, deposit, equity, equity / base - ONE if base > 0 else ZERO))
        previous = equity
        day += DAY
    return SimulationResult(
        tuple(records),
        tuple(account.fills),
        tuple(account.skips),
        account.cash,
        dict(account.holdings),
    )
