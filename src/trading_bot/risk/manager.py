"""The risk manager -- where limits, sizing and protective levels compose.

:class:`RiskManager` implements the port of the same name and is the handler
wired into :meth:`~trading_bot.engine.live_engine.TradingEngine.on_signal`. It
turns a strategy's signal into an approved, sized, protected **intent** -- and
stops there. Placing that intent is the next milestone; keeping the boundary
here means the whole decision path can be verified without anything being able
to send an order.

Policy, not state, and no I/O
-----------------------------
The manager owns configuration, a market-data reference, per-pair exchange
filters and a clock. The account state it reasons about lives on
:class:`~trading_bot.core.portfolio.Portfolio` and arrives per call. It performs
no network I/O: ``SymbolInfo`` is *injected* rather than fetched, because
``size_position`` is synchronous while ``ExchangeClient.get_symbol_info`` is a
coroutine, and because ``risk/`` promises that every rule is testable by calling
it with numbers. Priming the mapping at startup also means a symbol the exchange
does not know fails at boot rather than on the first signal hours later, and a
unit test can build a manager from a plain dict with no fake client at all.

Order of operations -- fixed, and the reason it is fixed
--------------------------------------------------------
``risk_per_trade`` sizes from the distance to the stop, an ``rr`` take-profit
multiplies that same distance, and an ATR stop needs a market statistic that
does not exist during warmup. Only one order satisfies all three::

    preconditions -> equity -> _approve -> ATR -> levels -> stop gate -> size
    -> affordability -> intent

Nine steps. This read as seven until M5b's rotation -- the stop gate and the
intent were missing, and ``_approve`` was written as the public ``approve``
deleted at M5b commit 8 when the port widened to carry :meth:`evaluate`.

Every step can refuse, and **a refusal is a value, not an exception**. The
engine isolates a raising handler and logs it, so a raise here would not
quarantine the pair -- it would simply print a traceback on every bar forever,
for conditions ("too small to trade", "no placeable stop this bar") that are
routine market states rather than faults. Genuinely incoherent input still
raises, in ``position_sizing`` and ``rules`` where it always did.

Two refusals are worth naming because they are policy, not mechanics:

* **ATR unavailable and the stop is an ATR stop.** The signal is refused. The
  alternatives were falling back to a percent stop, which silently substitutes
  a different risk model for the one the operator configured, and entering
  unprotected, which breaks ``risk_per_trade`` sizing outright.
* **A stop is configured but none is placeable this bar** (the sub-tick case
  M2 makes representable). The entry is skipped for *every* sizing method, not
  only ``risk_per_trade``. The operator asked for a stop; entering without one
  contradicts that instruction, and the condition is transient -- the next bar
  usually clears it. ``stop_loss.enabled`` is what distinguishes "the operator
  turned stops off" from "no level fits on the tick right now".

Exits are defined here and driven elsewhere
-------------------------------------------
:meth:`check_exit` and :meth:`advance_trailing_stop` compose M2's pure rules
with a deliberate choice of price, but nothing here subscribes to candles. An
exit check is per-candle-per-position, while ``on_signal`` fires only when a
strategy has an opinion -- wiring exits into the signal path would skip every
quiet bar, which is precisely the set of bars a stop exists for. The candle
subscription, and acting on the result, belong with execution.

Both feed the closed candle's **close**. On a close-driven engine the bot reacts
at bar close and would fill near it; using the bar's low for a long stop would
claim a fill at a price that has already gone, which is optimistic in backtest
and dishonest live. Real protective orders rest at the exchange and fill
intrabar -- this path is the fallback, and close makes it trigger late, never
early.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from trading_bot.core.assessment import (
    EntryIntent,
    ExitIntent,
    PairContext,
    RiskAssessment,
)
from trading_bot.core.enums import (
    OrderSide,
    PositionSide,
    RefusalStage,
    RiskRule,
    SignalAction,
    StopType,
)
from trading_bot.core.exceptions import CommissionRateUnavailableError, DataError
from trading_bot.core.interfaces import MarketDataProvider
from trading_bot.core.interfaces import RiskManager as RiskManagerPort
from trading_bot.core.models import RiskDecision, Signal, SizingDecision
from trading_bot.indicators import atr
from trading_bot.risk.position_sizing import calculate_position_size
from trading_bot.risk.rules import (
    ExitDecision,
    ProtectiveLevels,
    TrailingStopUpdate,
    compute_protective_levels,
    derive_entry_limit,
    should_exit,
    update_trailing_stop,
)
from trading_bot.utils.helpers import utc_now
from trading_bot.utils.logger import get_logger

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import Callable, Mapping

    from trading_bot.config.models import RiskConfig
    from trading_bot.core.models import Candle, Position
    from trading_bot.core.portfolio import Portfolio

_log = get_logger(__name__)

__all__ = [
    "Clock",
    "EntryIntent",
    "ExitIntent",
    "PairContext",
    "RiskAssessment",
    "RiskManager",
]

#: Source of "now". Injected so the daily-loss and cooldown rules -- the only
#: time-dependent risk in the system -- are testable without real time, mirroring
#: the injected ``sleep`` in ``exchange/base.py``.
Clock = Callable[[], datetime]


class RiskManager(RiskManagerPort):
    """Vets, sizes and protects signals against configured limits."""

    def __init__(
        self,
        *,
        config: RiskConfig,
        provider: MarketDataProvider,
        pairs: Mapping[str, PairContext],
        clock: Clock = utc_now,
        commission_rate: Callable[[str], Decimal] | None = None,
    ) -> None:
        """Build a manager over injected config, market data, filters and a clock.

        ``pairs`` maps symbol to its timeframe and exchange filters, primed by
        the composition root so this object performs no I/O. ``clock`` returns
        timezone-aware UTC; the default is the process wall clock.

        ``commission_rate`` (M5o P172, step 3(e), R-OI (7)) answers a symbol's predicted taker
        rate, synchronously and from memory (the commission book's ``rate_for``), so the
        affordability check can hold back *rate x cost* for the commission. ``None`` is a manager
        with no rate source, which holds back nothing: every caller before this parameter.
        """
        self._config = config
        self._provider = provider
        self._pairs = dict(pairs)
        self._clock = clock
        self._commission_rate = commission_rate

    def _commission_allowance(self, symbol: str, cost: Decimal) -> Decimal:
        """What to hold back for the entry's commission: ``rate x cost``, or zero. R-OI (7).

        *"Affordability includes rate x cost."* A commission charged in the QUOTE asset (or in BNB
        that the account must also hold) leaves the account beyond the order's own cost, so a free
        balance equal to the cost passes a check that ignores it and then fails at the debit
        (``M5o-259``). **A rate that is not available reads as zero HERE**, because the executor
        refuses the placement as ``no_commission_rate`` and a second refusal would name the same
        cause twice. At a zero rate, or with no rate source, the allowance is zero and the check is
        exactly what it was.
        """
        if self._commission_rate is None:
            return Decimal(0)
        try:
            rate = self._commission_rate(symbol)
        except CommissionRateUnavailableError:
            return Decimal(0)
        return cost * rate

    # -- limits -------------------------------------------------------------
    def _approve(
        self,
        signal: Signal,
        *,
        portfolio: Portfolio,
        equity: Decimal,
        committed: Decimal,
        now: datetime,
    ) -> RiskDecision:
        """Evaluate the limits against an already-computed ``equity``.

        ``now`` is SUPPLIED rather than read here. It used to be this method's
        own ``self._clock()`` call; :meth:`evaluate` hoisted it so that the
        staleness guard and the daily-loss and cooldown comparisons all measure
        against **one instant**. Two readings would let a signal be fresh
        against one and in cooldown against another, which is a boundary nobody
        would find twice.

        First failure wins, in a fixed order: the portfolio-wide halt that makes
        every entry unacceptable, then the facts about this one symbol, then the
        portfolio-wide count -- which only bears on a position that would
        genuinely be new, so it is checked after "we already hold this".
        """
        limits = self._config.limits

        def refuse(rule: RiskRule, detail: str) -> RiskDecision:
            return RiskDecision(symbol=signal.symbol, approved=False, rule=rule, reason=detail)

        if equity <= 0:
            return refuse(RiskRule.NO_EQUITY, f"equity is {equity}; nothing to risk")

        realised = portfolio.realised_today(now)
        if portfolio.daily_loss_exceeded(
            limit_percent=limits.max_daily_loss_percent,
            equity=equity,
            now=now,
            committed=committed,
        ):
            return refuse(
                RiskRule.DAILY_LOSS_HALT,
                f"realised {realised} plus committed risk {committed} is "
                f"{realised + committed}, which breaches "
                f"{limits.max_daily_loss_percent}% of equity {equity}; halted until "
                "the next UTC day",
            )

        if portfolio.has_position(signal.symbol):
            return refuse(
                RiskRule.ALREADY_IN_POSITION,
                f"{signal.symbol} already has an open position; this system does not add to one",
            )

        if portfolio.in_cooldown(signal.symbol, now):
            return refuse(
                RiskRule.COOLDOWN,
                f"{signal.symbol} is in cooldown until {portfolio.cooldown_expiry(signal.symbol)}",
            )

        if portfolio.position_count >= limits.max_open_positions:
            return refuse(
                RiskRule.MAX_OPEN_POSITIONS,
                f"{portfolio.position_count} open positions is at the limit of "
                f"{limits.max_open_positions}",
            )

        return RiskDecision(
            symbol=signal.symbol,
            approved=True,
            reason=(
                f"within all risk limits: {portfolio.position_count}/"
                f"{limits.max_open_positions} positions, equity {equity}, "
                f"realised {realised} plus committed risk {committed} "
                f"is {realised + committed}"
            ),
        )

    # -- port: sizing -------------------------------------------------------
    def size_position(
        self,
        signal: Signal,
        *,
        equity: Decimal,
        price: Decimal,
        stop_price: Decimal | None = None,
    ) -> SizingDecision:
        """Size ``signal`` against ``equity``. See the port docstring.

        The exchange filters come from the injected ``pairs`` mapping. An
        unknown symbol is a wiring or configuration mistake rather than a market
        state, but it is still returned as a refusal: it would otherwise raise
        on every bar of a mis-configured pair.
        """
        context = self._pairs.get(signal.symbol)
        if context is None:
            return SizingDecision(
                symbol=signal.symbol,
                quantity=Decimal(0),
                requested_quantity=Decimal(0),
                reason=(
                    f"no trade: {signal.symbol} has no exchange filters loaded; "
                    "it is not in the manager's configured pairs"
                ),
            )
        return calculate_position_size(
            symbol_info=context.symbol_info,
            equity=equity,
            price=price,
            sizing=self._config.position_sizing,
            limits=self._config.limits,
            stop_price=stop_price,
        )

    # -- the composed path --------------------------------------------------
    def evaluate(self, signal: Signal, *, portfolio: Portfolio) -> RiskAssessment:
        """Turn one signal into an intent to trade, or into the reason there is none.

        The fixed sequence documented in the module docstring. Every refusal is
        a returned value; nothing on this path raises for a market condition.

        Every refusal names the :class:`~trading_bot.core.enums.RefusalStage` it
        stopped at, at the site that refuses. That is the whole reason the stage
        lives on :class:`RiskAssessment`: until M4b it was re-derived from this
        control flow in ``engine.modes``, and four of the refusals -- unknown
        pair, unusable price, ``SELL``, nothing-to-close -- return every
        component as ``None``, so they were separable only by their position in
        this sequence. Adding a path or reordering two checks mislabelled a log
        line with nothing else failing. Now a new refusal cannot be added
        without naming a stage, because the parameter is required.

        .. note::
           The **order** of the checks below is still load-bearing, just no
           longer duplicated: it is what decides which stage an input
           satisfying two guards at once reports.
           ``tests/unit/test_modes.py::TestRefusalStages`` drives the real
           ``evaluate`` down every branch and pins four adjacent pairs by
           supplying an input that trips both. Not every pair is pinned -- some
           are order-independent and some are not separately satisfiable; see
           the M4b entry in ``docs/PHASE_HISTORY.md``.
        """
        symbol = signal.symbol

        def refuse(
            detail: str,
            *,
            stage: RefusalStage,
            decision: RiskDecision | None = None,
            levels: ProtectiveLevels | None = None,
            sizing: SizingDecision | None = None,
        ) -> RiskAssessment:
            return RiskAssessment(
                symbol=symbol,
                approved=False,
                reason=detail,
                stage=stage,
                decision=decision,
                levels=levels,
                sizing=sizing,
            )

        context = self._pairs.get(symbol)
        if context is None:
            return refuse(
                f"{symbol} has no exchange filters loaded; it is not in the manager's "
                "configured pairs",
                stage=RefusalStage.UNKNOWN_PAIR,
            )

        price = signal.price
        if price is None or price <= 0:
            return refuse(
                f"signal carries no usable reference price ({price}); every level and "
                "size is derived from it",
                stage=RefusalStage.NO_REFERENCE_PRICE,
            )

        if signal.action is SignalAction.CLOSE:
            return self._exit_assessment(signal, portfolio=portfolio, price=price)

        if signal.action is not SignalAction.BUY:
            return refuse(
                f"{signal.action.value} opens a short, which is unreachable on spot; "
                "only BUY and CLOSE are actionable",
                stage=RefusalStage.UNSUPPORTED_ACTION,
            )

        # ONE reading, hoisted here from `_approve`, and after the CLOSE
        # dispatch above so the exit path stays clock-free. Everything below
        # that compares against a clock -- staleness, the daily-loss roll,
        # cooldown expiry -- measures against this instant.
        now = self._clock()

        marks, unpriced = self._mark_prices(portfolio)
        if unpriced:
            decision = RiskDecision(
                symbol=symbol,
                approved=False,
                rule=RiskRule.NO_MARK_PRICE,
                reason=(
                    "cannot value open position(s) "
                    f"{', '.join(unpriced)}; equity is unknown, so no limit can be checked"
                ),
            )
            return refuse(decision.reason, stage=RefusalStage.NO_MARK_PRICE, decision=decision)

        # THE LEDGER'S CURRENCY, checked before anything is computed from it.
        #
        # Ahead of COMMITTED_RISK_UNKNOWN deliberately: this names the CAUSE
        # where that one names the CONSEQUENCE. An operator reading "the ledger
        # is not current" can act -- the feed, the budget, the reconciler --
        # while one reading "committed risk is unknown" has to work backwards to
        # the same place. The two overlap on inputs the pass really produces, so
        # the order is pinned by a test rather than left to this sequence.
        #
        # UNGATED BY `stop_loss.enabled`, unlike the guard below, and that is
        # THE ONE BEHAVIOUR CHANGE this introduces. The opt-out that gate
        # honours is about COMMITTED RISK -- the operator has declared they own
        # their exits -- while this is about whether `positions`,
        # `position_count` and `has_position` describe reality. A CLOSE-owning
        # operator still needs `has_position` correct, or a BUY pyramids onto a
        # position that closed at the venue. The change is narrow: a
        # stop-disabled position classifies ABSENT_BY_DESIGN and is stamped on
        # the first pass, so this fires only once the pass STOPS RUNNING -- and
        # an operator who opted out of protective orders is the least equipped
        # to notice that on their own.
        #
        # `None` is MAXIMALLY STALE. Under the executor constraint (a position
        # is constructed UNKNOWN and nothing trusts it until the reconciler has
        # seen its protection resting) every reading of `None` coincides in
        # behaviour, so this is a label decision everywhere except the
        # stop-disabled case above.
        stale = self._stale_positions(portfolio, now=now)
        if stale:
            # P-3d (the owner's P94): a HELD position (R2, or P-3b's timeout) is
            # no longer reconciled, so its stamp stops and it reaches THIS
            # refusal by ageing -- and until now the text blamed reconciliation
            # for a position whose exit had already filled and could not be
            # booked. Naming it tells an operator the work is at the venue and
            # the release tool, not in waiting for a pass. Only held symbols
            # that ARE in the stale set are named; one still inside the bound
            # refuses as COMMITTED_RISK_UNKNOWN below, which this does not touch.
            held = [
                position.symbol
                for position in portfolio.open_positions
                if position.settlement_hold and position.symbol in stale
            ]
            held_clause = f" (held: {', '.join(held)})" if held else ""
            return refuse(
                f"{len(stale)} open position(s) have not been fully reconciled within "
                f"{self._config.max_position_staleness_s}s ({', '.join(stale)}){held_clause}; "
                "the ledger is not current enough for any limit to mean anything",
                stage=RefusalStage.POSITION_STALE,
            )

        # Forward risk that cannot be priced refuses BEFORE the limits, in the
        # shape NO_MARK_PRICE already has: an inability to compute, not a
        # limit's verdict. Scoped by `stop_loss.enabled`, because the two states
        # are different facts -- stops on with a position lacking one is a
        # divergence and refusing is correct, while stops off means the operator
        # has declared they own their exits, so the check honestly degrades to
        # realised-only. There is deliberately no RiskDecision here: no RiskRule
        # names this, which keeps NO_MARK_PRICE the single place the two
        # vocabularies coincide.
        committed, uncomputable = portfolio.committed_risk(marks)
        if uncomputable and self._config.stop_loss.enabled:
            return refuse(
                f"{uncomputable} open position(s) have no computable stop while "
                "risk.stop_loss.enabled is true; committed risk cannot be summed, so "
                "no daily-loss limit can be checked and all entries are refused",
                stage=RefusalStage.COMMITTED_RISK_UNKNOWN,
            )

        equity = portfolio.equity(marks)
        decision = self._approve(
            signal, portfolio=portfolio, equity=equity, committed=committed, now=now
        )
        if not decision.approved:
            return refuse(decision.reason, stage=RefusalStage.LIMIT_REFUSED, decision=decision)

        # BESIDE the unmanaged-holding check below and AHEAD of it. Both are
        # facts about one symbol that leave every limit computable, so both
        # belong after the limits rather than beside `NO_MARK_PRICE`. This one
        # goes first because it is the one an operator must act on: an order
        # list of OURS is working at the venue with no `Position` against it,
        # where an unmanaged holding is somebody else's asset sitting still.
        #
        # The two are near-disjoint in practice and not exclusive. Base locked
        # by our own protective legs reads as dust to the holdings snapshot --
        # it tests `balance.free` -- so the measured case blocks here and not
        # there; a partly-free holding could do both.
        if portfolio.is_blocked(symbol):
            return refuse(
                f"{symbol}: {portfolio.blocked_symbols[symbol]}",
                stage=RefusalStage.LIVE_ORDER_LIST,
                decision=decision,
            )

        # M5o P172 (step 3(e), R-OI (6)): *"the first third-asset fee blocks new entries on that
        # symbol"*. A fact about ONE symbol that leaves every limit computable, so it sits here
        # with the other per-symbol facts and not beside the inabilities to compute. It is on the
        # ENTRY path only: the `CLOSE` branch returned above and never reads it, so an exit on a
        # blocked symbol is still sent.
        if portfolio.is_fee_blocked(symbol):
            block = portfolio.fee_blocks[symbol]
            return refuse(
                f"{symbol}: an entry was charged commission in {block.asset}, which is neither "
                "its base nor its quote asset, so entries here are blocked until an operator "
                f"releases it (python scripts/release_position.py --release-fee-block {symbol})",
                stage=RefusalStage.FEE_ASSET_BLOCKED,
                decision=decision,
            )

        # AFTER the limits, not before, and the position is the argument. An
        # unmanaged holding leaves the ledger INTACT -- nothing is uncomputable,
        # one symbol is simply not ours to trade -- so it does not belong beside
        # NO_MARK_PRICE and COMMITTED_RISK_UNKNOWN, which are inabilities to
        # compute. It is a fact about one symbol, and `_approve`'s own order
        # puts the portfolio-wide halts ahead of those. Checking it here keeps
        # that order intact while still letting it carry its own stage.
        if portfolio.has_unmanaged_holding(symbol):
            return refuse(
                f"{symbol}: the account holds {portfolio.unmanaged_holdings[symbol]} of the "
                "base asset that this bot did not open. It is counted toward equity and the "
                "bot will not trade or sell it; entries here are excluded while it remains",
                stage=RefusalStage.UNMANAGED_HOLDING,
                decision=decision,
            )

        stop_loss = self._config.stop_loss
        atr_value: float | None = None
        if stop_loss.enabled and stop_loss.type is StopType.ATR:
            atr_value = self._atr_value(symbol, context.timeframe)
            if atr_value is None:
                return refuse(
                    f"stop_loss.type='atr' needs an ATR value and none is available for "
                    f"{symbol}/{context.timeframe} (warming up, or the window contains a "
                    f"gap); ATR needs {stop_loss.atr_period + 1} clean bars",
                    stage=RefusalStage.ATR_UNAVAILABLE,
                    decision=decision,
                )

        # Derived here, immediately before the levels that must be priced with
        # it. A pure computation, not a stage: no refusal, no I/O, and no
        # reachable raise, so the locked order of operations is unchanged.
        entry_limit = derive_entry_limit(
            price,
            max_slippage=self._config.max_entry_slippage,
            tick_size=context.symbol_info.price_tick,
        )

        levels = compute_protective_levels(
            symbol=symbol,
            side=PositionSide.LONG,
            entry_price=entry_limit,
            stop_loss=stop_loss,
            take_profit=self._config.take_profit,
            tick_size=context.symbol_info.price_tick,
            atr_value=atr_value,
        )

        # A stop the operator asked for but that cannot be placed this bar. Skip
        # the entry for every sizing method: entering unprotected contradicts the
        # instruction, and this state is transient. It is also what keeps a
        # sub-tick stop from reaching the sizer's contract check, which raises.
        if stop_loss.enabled and levels.stop_loss is None:
            return refuse(
                f"stop-loss is enabled but no level is placeable this bar ({levels.basis}); "
                "not entering unprotected",
                stage=RefusalStage.STOP_UNPLACEABLE,
                decision=decision,
                levels=levels,
            )

        # Priced at the limit, not the close: sizing and the levels must share
        # one basis, or the realised entry-to-stop distance differs from the one
        # the quantity was derived from and realised risk exceeds the budget.
        sizing = self.size_position(
            signal, equity=equity, price=entry_limit, stop_price=levels.stop_loss
        )
        if not sizing.is_tradeable:
            return refuse(
                sizing.reason,
                stage=RefusalStage.SIZE_NOT_TRADEABLE,
                decision=decision,
                levels=levels,
                sizing=sizing,
            )

        # Equity is total portfolio value; free balance is what can actually be
        # spent. The sizer documents that this check is the caller's job. Fees
        # are not modelled here, and ANNOTATED AT M5o P168 (H3): "execution applies
        # them at dispatch" was never true -- nothing at dispatch applies a fee. The
        # ledger nets a QUOTE-asset entry fee when the entry is booked, from the
        # entry's own settlement (R-OE), and a base-asset fee is netted nowhere until
        # H4 changes the sizing and placement half. So this affordability check sees
        # the cost WITHOUT the fee, and the entry's debit can exceed it by the fee (a
        # free balance within one fee of the cost is a case this check does not cover).
        cost = sizing.quantity * entry_limit
        # **ANNOTATED AT M5o P172 (step 3(e), R-OI (7)): THE PARAGRAPH ABOVE IS NO LONGER TRUE OF A
        # QUOTE-ASSET COMMISSION.** *"A free balance within one fee of the cost is a case this check
        # does not cover"* was `M5o-259`. The check now holds back `rate x cost`
        # (`_commission_allowance`), so a balance within the commission of the cost is refused here
        # rather than raising at the debit after the order filled. **What survives:** the debit
        # itself is still the cost alone, and a BASE-asset commission is netted from the quantity,
        # not from the balance.
        allowance = self._commission_allowance(symbol, cost)
        if cost + allowance > portfolio.free_quote:
            reserved = f" plus {allowance} for its commission" if allowance > 0 else ""
            return refuse(
                f"{sizing.quantity} at {entry_limit} costs {cost} {portfolio.quote_asset}"
                f"{reserved} but only {portfolio.free_quote} is free",
                stage=RefusalStage.UNAFFORDABLE,
                decision=decision,
                levels=levels,
                sizing=sizing,
            )

        intent = EntryIntent(
            symbol=symbol,
            side=OrderSide.BUY,
            quantity=sizing.quantity,
            reference_price=price,
            entry_limit=entry_limit,
            levels=levels,
        )
        # `entry_limit`, not `price`: the levels in `basis` are priced at the
        # limit, so logging the close here made one line report two entries.
        # The close is not lost -- it reaches the structured record beside this
        # one as `reference`.
        _log.info(
            "Risk approved %s: %s at %s (%s)",
            symbol,
            sizing.quantity,
            entry_limit,
            levels.basis,
        )
        return RiskAssessment(
            symbol=symbol,
            approved=True,
            reason=f"{decision.reason}; {sizing.reason}",
            stage=None,
            intent=intent,
            decision=decision,
            levels=levels,
            sizing=sizing,
        )

    def _exit_assessment(
        self, signal: Signal, *, portfolio: Portfolio, price: Decimal
    ) -> RiskAssessment:
        """Build the intent that closes an open position.

        No limits, no sizing and no protective levels: an exit is not a new
        risk, and a limit that could trap an open position would be a risk rule
        that creates risk. The quantity is whatever is held.
        """
        position = portfolio.positions.get(signal.symbol)
        if position is None or not position.is_open:
            return RiskAssessment(
                symbol=signal.symbol,
                approved=False,
                reason=f"nothing to close: no open position in {signal.symbol}",
                stage=RefusalStage.NOTHING_TO_CLOSE,
            )
        # M5o P171 (R-OI-1 (4)): the exit sells what the account HOLDS of the position, not what
        # was bought; the two differ by the entry's base-asset commission. Equal at a zero fee.
        sell_quantity = position.sellable_quantity
        intent = ExitIntent(
            symbol=signal.symbol,
            side=OrderSide.SELL,
            quantity=sell_quantity,
            reference_price=price,
        )
        return RiskAssessment(
            symbol=signal.symbol,
            approved=True,
            reason=f"closing {sell_quantity} {signal.symbol} at {price}",
            stage=None,
            intent=intent,
        )

    # -- exits (defined here, driven by execution) --------------------------
    def check_exit(self, position: Position, candle: Candle) -> ExitDecision | None:
        """Whether ``position`` should exit on this closed bar, and by which rule.

        Fed the bar's **close** -- see the module docstring for why not the
        high/low. The close is ``Money`` from the candle, so no float enters.
        """
        return should_exit(position=position, price=candle.close)

    def advance_trailing_stop(
        self, position: Position, candle: Candle
    ) -> TrailingStopUpdate | None:
        """Advance ``position``'s trailing stop by one bar, storing the new state.

        Returns ``None`` when trailing stops are disabled. M2's
        ``update_trailing_stop`` is pure and hands back the new high-water mark
        and level; writing them onto the position is this layer's job, and the
        high-water mark is stored on the side that matches the position's
        direction. Fed the bar's close, for the same reason
        :meth:`check_exit` is.
        """
        config = self._config.trailing_stop
        if not config.enabled:
            return None

        long = position.side is PositionSide.LONG
        update = update_trailing_stop(
            side=position.side,
            # THE REQUESTED LIMIT, AND ARGUABLY THE WRONG ONE. This measures a
            # favourable move from cost, so it wants `entry_fill_price` -- the
            # field M5h added and this site does NOT read. Left deliberately:
            # `advance_trailing_stop` has ZERO call sites in `src/`, so
            # switching it would change a number nothing computes, and the
            # trailing milestone that gives it a caller is where the choice
            # belongs. Flagged rather than fixed.
            entry_price=position.entry_price,
            price=candle.close,
            high_water=position.highest_price if long else position.lowest_price,
            existing_stop=position.trailing_stop,
            config=config,
            tick_size=self._tick_size(position.symbol),
        )
        # Two statements, so the position is briefly observable with a new
        # high-water mark and the previous stop. Harmless today: Position
        # declares no cross-field validator, and nothing reads it between these
        # lines. If such an invariant is ever added, collapse these writes into
        # a single method on Position rather than relaxing the validator to
        # tolerate the intermediate state -- an invariant that accepts the
        # halfway position is not an invariant. `Position.validate_assignment`
        # keeps the Money guard on each of these writes.
        if long:
            position.highest_price = update.high_water
        else:
            position.lowest_price = update.high_water
        position.trailing_stop = update.stop_price
        return update

    # -- internals ----------------------------------------------------------
    def _tick_size(self, symbol: str) -> Decimal:
        """The symbol's price tick, or zero when the pair is unknown.

        ``round_to_tick`` treats a non-positive tick as "do not round", which is
        the right degradation here: an unknown tick must not silently move a
        protective level onto the wrong grid.
        """
        context = self._pairs.get(symbol)
        return context.symbol_info.price_tick if context is not None else Decimal(0)

    def _stale_positions(self, portfolio: Portfolio, *, now: datetime) -> list[str]:
        """Symbols whose last COMPLETE reconciliation is older than the bound.

        **``last_reconciled_at is None`` is maximally stale**, and the ``None``
        branch is separate arithmetic rather than a sentinel folded into the
        comparison -- ``None`` has no subtraction. Keeping it a branch is also
        what lets a mutation of either half be attributed to one of them.

        **THE STAMP MEANS LAST COMPLETELY RECONCILED**, not last read. A
        position under active reconciliation that never finishes -- legs the
        budget could not query -- carries ``None`` while being visited every
        bar, and is stale here on purpose: it is being *looked at* and is not
        *understood*, and only the second is what a limit can be computed from.

        **The conversion boundary sits here and creates nothing new.**
        ``now - stamp`` is a ``timedelta``, ``.total_seconds()`` is a ``float``,
        and ``max_position_staleness_s`` is already ``float`` by M5a's type
        split -- the fields that multiply money are ``Decimal``, the durations
        compared against clocks are not. No money is involved, so the
        ``Decimal`` rule has nothing to say about it.

        **MECHANISM WITHOUT A MEASURED NUMBER.** The bound is
        ``risk.max_position_staleness_s``, whose status is **PLACEHOLDER -- NOT
        MEASURED** and is untouched here. ``T_recon`` is measured for one
        session only: P59's 300 readings came from one session on one host
        (``M5l-039``, maximum 0.467 s), which says nothing about another day.
        What a healthy feed lets this guard see is derived rather than
        measured: it samples the stamp only on a candle, after the reconciler
        has run on it, so the age it reads is at most one shortest bar plus
        the time from that candle's close to this clock read, plus one bar
        for each consecutive bar the position was due and not refreshed
        (``M5l-066``). The floor that implies is unruled. So this is
        enforced arithmetic on an unmeasured threshold -- strictly better
        than an unenforced one, strictly worse than a measured one.
        """
        bound = self._config.max_position_staleness_s
        stale: list[str] = []
        for position in portfolio.open_positions:
            stamp = position.last_reconciled_at
            if stamp is None or (now - stamp).total_seconds() > bound:
                stale.append(position.symbol)
        return stale

    def _mark_prices(self, portfolio: Portfolio) -> tuple[dict[str, Decimal], list[str]]:
        """Latest close per symbol equity must value, plus the ones that have none.

        Covers open positions **and** unmanaged base holdings: both are counted
        by ``equity``, so pricing only the first would make ``equity`` raise on
        a mark it was never given. ``marked_symbols`` supplies the union in a
        stable order.

        Prices come from ``last_candle`` -- exact ``Decimal`` -- never from the
        ``float`` frame. Returning the unpriced symbols rather than raising lets
        the caller turn "equity is unknown" into a refusal an operator can read.
        """
        marks: dict[str, Decimal] = {}
        unpriced: list[str] = []
        for symbol in portfolio.marked_symbols():
            price = self._last_close(symbol)
            if price is None:
                unpriced.append(symbol)
            else:
                marks[symbol] = price
        return marks, unpriced

    def _last_close(self, symbol: str) -> Decimal | None:
        """Close of the latest buffered candle for ``symbol``, or ``None``."""
        context = self._pairs.get(symbol)
        if context is None:
            return None
        try:
            candle = self._provider.last_candle(symbol, context.timeframe)
        except DataError:
            # Present in `pairs` but never tracked by the provider: a wiring
            # mismatch. Degrade to "unpriced" -- the caller reports it once per
            # signal, rather than raising on every bar.
            return None
        return None if candle is None else candle.close

    def _atr_value(self, symbol: str, timeframe: str) -> float | None:
        """Scalar ATR for the latest bar, or ``None`` when there is none.

        The bridge M2 anticipated: ``rules.py`` takes a scalar so the risk layer
        stays free of pandas, and this is the one place that turns a frame into
        that scalar. ``rules.py`` rejects a non-finite ATR, so nothing NaN may
        cross -- which takes two gates, not one:

        * ``is_ready`` for ``atr_period + 1`` bars, because true range is
          undefined on the first bar. Checked before building the frame, so
          warmup costs nothing.
        * ``isfinite`` on the scalar itself. Bar count alone is *not* sufficient:
          the indicator re-masks NaN inputs after the seed, so a single gap in
          the window produces a NaN long after warmup has passed.

        ATR is only computed when the configured stop actually needs it, so a
        percent stop never inherits this warmup gate.
        """
        period = self._config.stop_loss.atr_period
        try:
            if not self._provider.is_ready(symbol, timeframe, period + 1):
                return None
            frame = self._provider.get_dataframe(symbol, timeframe)
        except DataError:
            return None

        series = atr(frame["high"], frame["low"], frame["close"], period)
        value = float(series.iloc[-1])
        return value if math.isfinite(value) else None
