"""Enumerations shared across the domain.

Values are chosen to line up with Binance's REST API strings where relevant so
that mapping to/from the exchange stays trivial.
"""

from __future__ import annotations

from enum import Enum


class TradingMode(str, Enum):
    """How the bot connects to the market and whether real orders are placed."""

    TESTNET = "testnet"  # real API, fake money
    LIVE = "live"  # real API, real money
    PAPER = "paper"  # local simulator, live prices, no orders sent
    BACKTEST = "backtest"  # historical replay, no live connection

    @property
    def uses_real_money(self) -> bool:
        return self is TradingMode.LIVE

    @property
    def is_live_connection(self) -> bool:
        """True when a live exchange connection is required (testnet or live)."""
        return self in (TradingMode.TESTNET, TradingMode.LIVE)


class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"

    @property
    def opposite(self) -> OrderSide:
        return OrderSide.SELL if self is OrderSide.BUY else OrderSide.BUY


class OrderType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP_LOSS = "STOP_LOSS"
    STOP_LOSS_LIMIT = "STOP_LOSS_LIMIT"
    TAKE_PROFIT = "TAKE_PROFIT"
    TAKE_PROFIT_LIMIT = "TAKE_PROFIT_LIMIT"


class OrderStatus(str, Enum):
    """An order's lifecycle state, as Binance reports it.

    **The split is a blacklist of terminal states, not a whitelist of live
    ones**, and the direction is the whole decision. A member added later
    without anyone classifying it defaults to *open*. Being wrong that way
    costs one wasted reconciliation round trip against the reserved floor.
    Being wrong the other way makes a reconciler stop watching an order that
    is still working at the venue, which is a position going unmonitored --
    and it does so silently, because a status nobody thought about is exactly
    the one nobody writes a test for.
    """

    NEW = "NEW"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELED = "CANCELED"
    PENDING_CANCEL = "PENDING_CANCEL"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    #: Accepted but not yet working. Every protective leg of an order list
    #: reads this from placement until the working order fills, so this is the
    #: state a reconciler most needs to keep watching.
    PENDING_NEW = "PENDING_NEW"
    # Expired during matching. **Its classification is UNMEASURED.** Nothing in
    # this tree defines it and neither does `python-binance`; it is on the open
    # side because under a blacklist an unmeasured member takes the side whose
    # error costs a round trip, not the side whose error stops a reconciler
    # watching a live order. It looks obviously terminal and may well be.
    # Moving it requires a **measurement**, not an argument from its name.
    EXPIRED_IN_MATCH = "EXPIRED_IN_MATCH"

    @property
    def is_closed(self) -> bool:
        """Whether the order has finished and nothing further will happen to it."""
        return self in _TERMINAL_STATUSES

    @property
    def is_open(self) -> bool:
        """Whether the order may still rest, fill, or change at the venue."""
        return not self.is_closed


#: The states from which nothing further happens. Membership here is the
#: deliberate half of :class:`OrderStatus`'s split -- everything absent is open
#: by default, which is the cheap direction to be wrong in.
_TERMINAL_STATUSES = frozenset(
    {
        OrderStatus.FILLED,
        OrderStatus.CANCELED,
        OrderStatus.REJECTED,
        OrderStatus.EXPIRED,
    }
)


class TimeInForce(str, Enum):
    GTC = "GTC"  # good till canceled
    IOC = "IOC"  # immediate or cancel
    FOK = "FOK"  # fill or kill


class PositionSide(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"
    FLAT = "FLAT"


class SignalAction(str, Enum):
    """A strategy's instruction for a single symbol on a single candle.

    There is deliberately no ``HOLD``. ``Strategy.generate_signal`` returns
    ``None`` to mean "no opinion", and two spellings of the same state is an
    invitation for one consumer to handle one of them and miss the other. A
    strategy with nothing to say emits nothing at all.
    """

    BUY = "BUY"  # open / add to a long
    SELL = "SELL"  # open / add to a short (spot: typically ignored)
    CLOSE = "CLOSE"  # exit any open position


class RiskRule(str, Enum):
    """Which risk rule refused a signal, carried on ``RiskAssessment.decision``.

    Richer than a boolean for the same reason :class:`SignalAction` has no
    ``HOLD``: an operator staring at a bot that stopped entering needs to know
    *which* limit is holding it back, and "False" cannot say. It names only the
    rules the limit check itself evaluates, reached through
    :meth:`~trading_bot.core.interfaces.RiskManager.evaluate` -- sizing and
    protective-level refusals carry their own reasons on ``SizingDecision`` /
    ``ProtectiveLevels``.

    The first two are portfolio-wide states in which *no* entry is acceptable;
    the middle two are facts about one symbol; the last is the portfolio-wide
    count, which only applies to a genuinely new position.
    """

    NO_MARK_PRICE = "no_mark_price"  # an open position cannot be valued
    NO_EQUITY = "no_equity"  # equity is not strictly positive
    DAILY_LOSS_HALT = "daily_loss_halt"  # realised loss + committed risk breached the cap
    ALREADY_IN_POSITION = "already_in_position"
    COOLDOWN = "cooldown"  # symbol still cooling down after an exit
    MAX_OPEN_POSITIONS = "max_open_positions"


class RefusalStage(str, Enum):
    """Where in ``RiskManager.evaluate`` a signal stopped.

    One value per refusal path, in the order ``evaluate`` reaches them, and
    reported by ``evaluate`` itself on
    :attr:`~trading_bot.core.assessment.RiskAssessment.stage`. Nothing infers it:
    four of the refusals return every component as ``None`` -- unknown pair,
    unusable price, ``SELL``, nothing-to-close -- so an outside observer could
    tell them apart only by re-deriving ``evaluate``'s control flow, which is
    exactly what a new refusal path or a reordered pair of checks would
    invalidate in silence.

    **Coarser than :class:`RiskRule`, and deliberately so.**
    :attr:`LIMIT_REFUSED` covers all five limit rules, because a stage says
    *where* evaluation stopped while ``RiskDecision.rule`` says *which* limit
    fired -- and the decision is populated at that site, so nothing is lost.
    Splitting it would duplicate ``RiskRule`` into a second vocabulary that has
    to be kept in sync by hand. :attr:`NO_MARK_PRICE` looks like the exception
    but is not: it refuses structurally *before* the limits are consulted at
    all, so it is an inability to compute equity rather than a limit's verdict,
    and it is the one place the two vocabularies genuinely coincide.
    :attr:`COMMITTED_RISK_UNKNOWN` sits in the same family and for the same
    reason -- forward risk that cannot be priced is an inability to compute,
    not a limit firing -- and it deliberately has **no** ``RiskRule`` twin, so
    the coincidence above stays the single one it claims to be.

    :attr:`POSITION_STALE` is the third of that family and sits **ahead of**
    ``COMMITTED_RISK_UNKNOWN`` on purpose: it names the **cause** where that
    one names the **consequence**. An operator reading "the ledger is not
    current" can act -- the feed, the budget, the reconciler; one reading
    "committed risk is unknown" has to work backwards to the same place. The
    two overlap on real inputs rather than in theory, so their order is pinned
    by a test rather than left to the sequence.

    :attr:`UNMANAGED_HOLDING` is deliberately **not** in that family, and its
    position says so: it is checked *after* the limits pass, because under an
    unmanaged holding the ledger is **intact**. Nothing is uncomputable; one
    symbol is simply not ours to trade. Placing it beside the two guards above
    would assert the opposite in the structure of the code.

    :attr:`LIVE_ORDER_LIST` sits beside it, for the same structural reason and
    on a fact that is nearly its opposite. **Both clauses above are FALSE
    here.** The ledger is *not* intact: an order list of ours is working at the
    venue and no ``Position`` corresponds to it, because ``Position`` is
    in-process only and a restart forgets it. And the symbol *is* ours to
    trade -- the problem is that we already are. Reusing
    ``UNMANAGED_HOLDING`` would file this under a name whose own documentation
    asserts the reverse, and its message would tell an operator the bot did not
    open something it did.

    **ANNOTATED AT M5l P81 (C32a): "because ``Position`` is in-process only
    and a restart forgets it" IS NO LONGER THE WHOLE CAUSE.** From C32a a
    boot restores the position a live list of ours belongs to when the store
    holds its record, and that list is then not blocked. What survives: a live
    list of ours with no restored position -- no record, or a record left out
    -- still has no ``Position``, and this stage is still what it refuses as.
    (ANNOTATED AT M5l P82, C32b-3: no record is left out any more. A record
    beside a pending close is classified with its close, so "a record left
    out" names a case that no longer occurs; "no record" stands.)

    What the two share is the only thing that decides placement: both are facts
    about ONE symbol, discovered at boot, that leave every limit computable. So
    both are checked after the limits and neither belongs beside the guards
    above. :attr:`LIVE_ORDER_LIST` is checked FIRST of the two, because it is
    the one an operator must act on -- money is resting at the venue unwatched
    -- where an unmanaged holding is somebody else's asset sitting still.

    There is no ``UNCLASSIFIED``. Every member here is reachable, because
    ``RiskAssessment``'s validator binds a refusal to naming one; an
    unreachable member would invite defensive branching on a state the domain
    forbids, and would sit there as a tempting default for the next refusal
    path somebody adds.
    """

    UNKNOWN_PAIR = "unknown_pair"
    NO_REFERENCE_PRICE = "no_reference_price"
    NOTHING_TO_CLOSE = "nothing_to_close"
    UNSUPPORTED_ACTION = "unsupported_action"
    NO_MARK_PRICE = "no_mark_price"
    POSITION_STALE = "position_stale"
    COMMITTED_RISK_UNKNOWN = "committed_risk_unknown"
    LIMIT_REFUSED = "limit_refused"
    LIVE_ORDER_LIST = "live_order_list"
    UNMANAGED_HOLDING = "unmanaged_holding"
    #: **M5o P172 (step 3(e), R-OI (6)): AN ENTRY WAS CHARGED ITS COMMISSION IN AN ASSET THAT IS
    #: NEITHER BASE NOR QUOTE (BNB).** Refuses new entries on that symbol until the operator
    #: releases the block. A fact about one symbol that leaves every limit computable, so it sits
    #: beside :attr:`UNMANAGED_HOLDING` and not beside the inabilities to compute; an exit is never
    #: refused by it.
    FEE_ASSET_BLOCKED = "fee_asset_blocked"
    ATR_UNAVAILABLE = "atr_unavailable"
    STOP_UNPLACEABLE = "stop_unplaceable"
    SIZE_NOT_TRADEABLE = "size_not_tradeable"
    UNAFFORDABLE = "unaffordable"


class CommissionSource(str, Enum):
    """Which venue endpoint a :class:`~trading_bot.core.models.CommissionRate` was read from.

    **M5o P170 (H4, R-OI (1)).** Two members, both written: the per-symbol endpoint
    (``GET /api/v3/account/commission``) is the first source, and the account endpoint
    (``GET /api/v3/account``, its ``commissionRates``) is the fallback for a venue on which the
    first is missing or failing. The value is what a log line carries.

    **Annotated at M5o P171 (the second prompt of that number; H7 preparation), and the count
    above is no longer the count:** ``CONFIG_OVERRIDE`` is a third member, written by
    :class:`~trading_bot.execution.commission.CommissionRateBook` when
    ``exchange.testnet_commission_rate_override`` is set, and read from no endpoint at all.
    """

    SYMBOL_ENDPOINT = "symbol_endpoint"
    ACCOUNT_ENDPOINT = "account_endpoint"
    CONFIG_OVERRIDE = "config_override"


class ProtectionState(str, Enum):
    """What is known about a position's protective orders at the exchange.

    Carried by :attr:`~trading_bot.core.models.Position.protection`, which is
    **required and non-nullable**: a wrong value here is the off-switch for the
    divergence detector on that position, so there is no default to forget.

    **Members arrive with their writers, and that discipline is the point.** Two
    shipped at M5a because only those two were written by rules already decided;
    the other three arrive here with
    :func:`~trading_bot.execution.reconciliation.classify_protection`, which is
    the first thing in this tree that produces them. An unwritten member sitting
    in this enum is a plausible-looking value available to whoever is nearest a
    construction site and needs something to type, in the one field whose wrong
    value is **silent**: it does not fail, it switches off the detector that
    would have noticed.

    **All three additions default UNTRUSTED, and that is not an oversight.**
    ``_TRUSTED_PROTECTION`` in ``core/portfolio.py`` is a whitelist and is
    deliberately untouched, so a position in any of them counts as uncomputable
    and refuses entries. For ``ACTIVE`` that is wrong and cheap -- a spurious
    refusal until something admits it. For ``DIVERGED`` and ``PENDING`` it is
    right. The error that refuses an entry costs a missed trade; the error that
    trusts a stop that is not there costs the position.
    """

    #: No protection is expected here, because none was requested -- a
    #: both-disabled configuration. Distinct from unexpected absence, or such a
    #: position would read as permanently diverged on every reconciliation.
    ABSENT_BY_DESIGN = "absent_by_design"
    #: The protection story is not established. The placement may or may not
    #: have landed -- the state a timed-out write leaves, which is resolved by
    #: querying the IDs we would have sent rather than by retrying.
    #:
    #: **Also what an ABSENT leg produces, and that is a refusal to guess rather
    #: than a gap.** Absence means never-placed, cancelled or filled, and those
    #: are distinguishable only by a point query -- MEASURED: after a cancel,
    #: ``get_open_orders`` returned ``[]`` while ``get_order`` by
    #: ``origClientOrderId`` still reported ``CANCELED``. A pure classifier
    #: cannot query, so it names what must be queried and stops.
    UNKNOWN = "unknown"
    #: Every requested leg rests at the venue, at the requested trigger, with
    #: nothing executed. The protection is not merely accepted but working.
    ACTIVE = "active"
    #: Accepted and not yet activated -- a pending leg sits ``PENDING_NEW`` from
    #: placement and becomes live only when the working order fills. Acceptance
    #: is not activation, so this is distinct from :attr:`ACTIVE` rather than a
    #: weaker form of it.
    PENDING = "pending"
    #: Protection was requested and what rests does not match it. Keyed off the
    #: REQUEST, never off absence: a missing leg is :attr:`UNKNOWN`, because
    #: absence is unresolved rather than contradicted.
    DIVERGED = "diverged"


class EntrySettlementState(str, Enum):
    """Whether an entry's fills have been read back from the venue (M5o H1).

    Carried by :attr:`~trading_bot.core.models.Position.entry_settlement`. Both
    members have a writer, as the discipline in :class:`ProtectionState` asks:
    ``OrderExecutor`` writes :attr:`PENDING_SETTLEMENT` when its bounded retries
    could not read the entry's fills, and the same executor and the
    reconciliation driver write :attr:`SETTLED` when they did.

    **The default on ``Position`` is** :attr:`SETTLED`, **and that is the
    expensive direction in principle**: a position wrongly ``SETTLED`` is simply
    today's ``NO_COST_BASIS`` state, which nothing retries. It is confined to
    construction sites that never ran a settlement -- every fixture, a restored
    position whose record did not say pending, and the backtester's simulated
    executors -- whose behaviour is unchanged. A required field would have
    changed about forty sites for no new safety (``M5o-041``).
    """

    #: Nothing is waiting: the entry's fills were read, or no read was attempted.
    SETTLED = "settled"
    #: The entry filled and its fills could not be read. The cost basis, the
    #: quote total and the entry commission are unknown, and the reconciliation
    #: driver retries each pass.
    PENDING_SETTLEMENT = "pending_settlement"


class PositionSizingMethod(str, Enum):
    FIXED_FRACTION = "fixed_fraction"
    FIXED_AMOUNT = "fixed_amount"
    RISK_PER_TRADE = "risk_per_trade"


class StopType(str, Enum):
    PERCENT = "percent"
    ATR = "atr"


class TakeProfitType(str, Enum):
    PERCENT = "percent"
    RR = "rr"  # multiple of the stop distance (risk/reward)
