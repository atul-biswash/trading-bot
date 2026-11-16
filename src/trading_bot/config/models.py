"""Typed representation of ``config.yaml``.

Parsing YAML into these pydantic models means a malformed or nonsensical config
fails fast at startup with a clear error, instead of surfacing as an
``AttributeError`` deep inside the trading loop.

The ``float`` -> ``Decimal`` boundary
------------------------------------
YAML has no decimal type: ``fraction: 0.02`` arrives as a binary ``float``. Any
config value that is later *multiplied by money* is therefore declared
``Decimal`` here, and pydantic performs the conversion at validation time using
the value's shortest repr -- ``0.02`` becomes ``Decimal("0.02")``, not
``Decimal("0.020000000000000000416...")`` as ``Decimal(0.02)`` would give.

Doing it here rather than at each use site means the domain never sees a float
it would have to convert, and there is no ``Decimal(str(x))`` scattered through
the risk layer. Note the deliberate asymmetry with ``core.models.Money``: this
is the one place a float is *allowed* to become a Decimal, precisely because it
is the system's edge; inside the domain the ``Money`` guard rejects floats
outright.

Fields are converted at the milestone that first does money arithmetic with
them, not speculatively -- converting a field before the code that consumes it
exists would mean guessing its semantics. Fields still typed ``float`` below are
ones no money arithmetic touches yet.

**Caveat for any future "dump the effective config" feature:** ``yaml.safe_dump``
cannot represent a ``Decimal`` (it raises ``RepresenterError``). Config is
load-only today, so nothing is affected; a dumper would need an explicit
representer or ``model_dump(mode="json")``.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from trading_bot.core.enums import (
    PositionSizingMethod,
    StopType,
    TakeProfitType,
    TradingMode,
)
from trading_bot.utils.helpers import timeframe_to_ms


class _Model(BaseModel):
    # Reject unknown keys so typos in config.yaml are caught immediately.
    #
    # `validate_assignment` makes "config is loaded once and never mutated" an
    # enforced property rather than a convention. That convention is what
    # justifies leaving these models unguarded elsewhere -- notably the argument
    # for not worrying that a float assigned to a Decimal field would flow into
    # `move_pct < config.activation_percent` and decide a trailing stop without
    # raising, because `Decimal < float` is silent. Nothing in src/ or scripts/
    # assigns to a config model today (`settings.mode = ...` targets the plain
    # `Settings` facade, not these), so the guard costs nothing if the convention
    # holds -- and fails loudly the moment it stops holding.
    model_config = ConfigDict(extra="forbid", populate_by_name=True, validate_assignment=True)


class ExchangeConfig(_Model):
    name: str = "binance"
    recv_window_ms: int = 5000
    #: Seconds bounding ONE HTTP round trip, applied by handing
    #: ``requests_params={"timeout": ...}`` to ``AsyncClient.create``. It binds
    #: **per attempt**, never per ``_call``: ``base_client._get_request_kwargs``
    #: merges it into the keyword arguments for a single request.
    #:
    #: **IT OVERRUNS ``risk.dispatch_deadline_s`` BY 1.0 s TODAY, DELIBERATELY,
    #: AND THAT IS PINNED.** The ``MARKET`` sell in the close path is the one
    #: venue WRITE that cannot be handed the dispatch budget -- the *port's*
    #: ``create_order`` takes a request and nothing else -- so it runs under this
    #: value. At ``10`` against ``D = 9.0`` a single attempt overruns by 1.0 s,
    #: which ``DispatchBudget.remaining_s`` absorbs by charging the next
    #: invocation's share. The envelope is enforced by
    #: :meth:`AppConfig._check_transport_fits_the_dispatch_deadline`; see
    #: :data:`_TRANSPORT_OVERRUN_TOLERANCE_S` for the measurement.
    #:
    #: **RAISING THIS DISCARDS A CONNECT BOUND YOU DO NOT KNOW EXISTS.**
    #: MEASURED against ``aiohttp 3.14.2``: a per-request ``timeout`` that is a
    #: bare number is coerced by ``ClientSession._request`` to
    #: ``ClientTimeout(total=<number>)``, which **REPLACES** the session's
    #: ``DEFAULT_TIMEOUT`` wholesale rather than overlaying it. That default is
    #: ``ClientTimeout(total=300, connect=None, sock_read=None, sock_connect=30,
    #: ceil_threshold=5)``, so the library's ``sock_connect=30`` is **thrown
    #: away** and this value is the only bound left -- covering DNS, connect,
    #: send and read together. Safe at ``10`` only because 10 is stricter than
    #: the 30 it displaced. Above 30 the connect phase is silently *looser* than
    #: it would have been with no per-request timeout at all. The envelope
    #: validator refuses such a value first, at today's deadline, which is why
    #: this trap is documented rather than guarded twice.
    requests_timeout_s: int = 10
    rate_limit_safety: float = Field(0.9, gt=0, le=1)
    #: **M5o P171 (the second prompt of that number; H7 preparation): a TESTNET-ONLY commission
    #: rate that REPLACES the venue's read.** Every rate any Testnet capture holds is zero
    #: (``docs/RUN_LEDGER.md`` section 120), so the netting paths of H4 (the protective quantity
    #: below the entry, the residue, the sub-step, the affordability allowance) cannot run on
    #: Testnet unless the bot is TOLD a rate. When this is set the rate book holds it for every
    #: symbol, makes no commission read, and logs one WARNING with the value at boot.
    #:
    #: **A fraction, not a percentage: ``0.001`` is 0.1 percent.** It is a ``Decimal`` because it
    #: multiplies money, and ``0 < rate < 1``: zero is what Testnet already answers, so an
    #: override of it would change nothing, and one or more is not a commission. **It is refused
    #: at boot under any mode but ``testnet``** (``engine/modes.py``,
    #: ``_require_testnet_for_rate_override``), because a real venue charges what it charges and a
    #: configured rate must never size an order there. The mode is not known here (``BOT_MODE``
    #: and the CLI override it), which is why the refusal is the root's and not this model's.
    #: Absent by default, so the shipped behaviour is the venue's rate.
    testnet_commission_rate_override: Decimal | None = Field(default=None, gt=0, lt=1)


class PairConfig(_Model):
    symbol: str
    timeframe: str
    enabled: bool = True

    @field_validator("symbol")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.upper()


class TradingConfig(_Model):
    base_currency: str = "USDT"
    default_timeframe: str = "1m"
    pairs: list[PairConfig] = Field(default_factory=list)

    @field_validator("base_currency")
    @classmethod
    def _upper(cls, v: str) -> str:
        """Normalise the quote asset, mirroring ``PairConfig.symbol`` above.

        Exchange payloads name assets in upper case, so anything that compares
        this value against a ``Balance.asset`` or a ``SymbolInfo.quote_asset``
        is comparing an operator-typed string against an exchange-supplied one.
        The composition root normalises both sides itself and does not depend on
        this -- correctness there must not rest on a validator two layers away --
        but leaving the only *un*normalised asset field in the config next to a
        normalised one is an asymmetry the next reader would have to rediscover.
        """
        return v.upper()

    @property
    def enabled_pairs(self) -> list[PairConfig]:
        return [p for p in self.pairs if p.enabled]


class DataConfig(_Model):
    """Market-data history seeding and the in-memory rolling window.

    ``history_limit`` is how many closed candles are fetched per pair over REST
    at startup so strategies are warm immediately instead of waiting hours for a
    slow timeframe to fill. Binance caps a single ``klines`` call at 1000 bars,
    so that is the hard upper bound here (paginated deeper history belongs to
    the backtesting loader, not the live path).

    ``buffer_size`` bounds memory: each pair keeps at most this many candles and
    evicts the oldest, which is what makes 24/7 operation safe. It must be at
    least ``history_limit``, otherwise startup would immediately discard part of
    the history it just paid to fetch.
    """

    history_limit: int = Field(500, ge=1, le=1000)
    buffer_size: int = Field(1000, ge=1)

    @model_validator(mode="after")
    def _check_buffer_covers_history(self) -> DataConfig:
        if self.buffer_size < self.history_limit:
            raise ValueError("buffer_size must be >= history_limit")
        return self


class StrategyConfig(_Model):
    name: str
    params: dict[str, object] = Field(default_factory=dict)


class PositionSizingConfig(_Model):
    """Inputs to ``risk.position_sizing``. All three are money arithmetic.

    ``fraction`` and ``risk_per_trade`` multiply equity; ``fixed_amount`` *is* a
    quote-currency amount. All are ``Decimal`` so sizing never has to convert:
    ``Decimal("10000") * 0.02`` raises ``TypeError`` in Python, which is exactly
    the error this typing removes.
    """

    method: PositionSizingMethod = PositionSizingMethod.FIXED_FRACTION
    fraction: Decimal = Field(Decimal("0.02"), gt=0, le=1)
    fixed_amount: Decimal = Field(Decimal("100"), gt=0)
    risk_per_trade: Decimal = Field(Decimal("0.01"), gt=0, le=1)


class StopLossConfig(_Model):
    """Stop-loss placement.

    ``percent`` and ``atr_multiplier`` are ``Decimal``: Phase 5 M2 multiplies
    both by money (the entry price and the ATR value respectively), so the
    ``float`` -> ``Decimal`` conversion happens here, once, at config load -- see
    the module docstring. ``atr_period`` stays ``int``: it is a lookback passed
    to ``indicators.atr``, never multiplied by money.
    """

    enabled: bool = True
    type: StopType = StopType.PERCENT
    percent: Decimal = Field(Decimal("2.0"), gt=0)
    atr_period: int = Field(14, gt=0)
    atr_multiplier: Decimal = Field(Decimal("2.0"), gt=0)


class TakeProfitConfig(_Model):
    """Take-profit placement.

    ``percent`` multiplies the entry price and ``rr_multiple`` multiplies the
    stop distance -- both money arithmetic in Phase 5 M2 -- so both are
    ``Decimal`` from config load. See the module docstring.
    """

    enabled: bool = True
    type: TakeProfitType = TakeProfitType.PERCENT
    percent: Decimal = Field(Decimal("4.0"), gt=0)
    rr_multiple: Decimal = Field(Decimal("2.0"), gt=0)


class TrailingStopConfig(_Model):
    """Trailing-stop placement.

    ``activation_percent`` and ``trail_percent`` are multiplied by the position's
    high-water mark (money) in Phase 5 M2, so both become ``Decimal`` at config
    load. See the module docstring.
    """

    enabled: bool = False
    activation_percent: Decimal = Field(Decimal("1.0"), gt=0)
    trail_percent: Decimal = Field(Decimal("1.0"), gt=0)


class RiskLimitsConfig(_Model):
    """Hard limits applied on top of whatever the sizing method asks for.

    ``max_position_size_percent`` is ``Decimal`` because position sizing caps
    against equity with it. ``max_daily_loss_percent`` joins it as ``Decimal``
    in Phase 5 M3: the daily-loss tracker multiplies it by equity to derive the
    halt threshold, which is money arithmetic, and ``Decimal * float`` raises
    ``TypeError`` -- the error this typing removes.

    ``max_open_positions`` and ``cooldown_minutes`` stay ``int``. One is a count
    and the other a duration; neither is ever multiplied by money.
    """

    max_open_positions: int = Field(3, ge=1)
    max_daily_loss_percent: Decimal = Field(Decimal("5.0"), gt=0)
    max_position_size_percent: Decimal = Field(Decimal("20"), gt=0, le=100)
    cooldown_minutes: int = Field(15, ge=0)


class RiskConfig(_Model):
    """Risk policy. Five of these fields carry numbers that are **not measured**.

    ``max_entry_slippage`` and ``price_band_margin`` are ``Decimal`` because
    both multiply a price; the three ``_s`` durations are ``float`` because they
    are compared against clocks and never against money. That split is the money
    rule applied field by field rather than uniformly: a config field becomes
    ``Decimal`` at the milestone that first multiplies it by money *or compares
    it against money*, and a duration does neither.

    Statuses and provenance for every one of them live in
    ``docs/M5_NUMBERS.md``. Five of the six numbers there are **PLACEHOLDER --
    NOT MEASURED**, and the field docstrings below say which, so a rationale is
    never mistaken for a sample.
    """

    position_sizing: PositionSizingConfig = Field(default_factory=PositionSizingConfig)
    stop_loss: StopLossConfig = Field(default_factory=StopLossConfig)
    take_profit: TakeProfitConfig = Field(default_factory=TakeProfitConfig)
    trailing_stop: TrailingStopConfig = Field(default_factory=TrailingStopConfig)
    limits: RiskLimitsConfig = Field(default_factory=RiskLimitsConfig)

    #: How far above the reference price a marketable entry limit may sit, as a
    #: **fraction** (``0.001`` is 0.1%), not a whole percent. ``Decimal``: it
    #: multiplies a price.
    #:
    #: **The upper bound is a ceiling on absurdity, not a supported range.** The
    #: measured ``PERCENT_PRICE_BY_SIDE`` band is asymmetric: a buy's price may sit
    #: between 0.5x and 1.2x of a 5-minute average and a sell's between 0.8x and
    #: 2x (``bidMultiplierDown`` / ``bidMultiplierUp`` / ``askMultiplierDown`` /
    #: ``askMultiplierUp``; ``docs/RUN_LEDGER.md`` section 31, equal on both
    #: environments on 2026-10-08, and on Testnet again on 2026-10-09). The
    #: symmetric 2x-and-0.5x reading this comment used to give was the one of
    #: 2026-08-08. So a working price far above the recent average is itself band-refusable
    #: -- and a band violation refuses the **whole order list**, entry and both
    #: protective legs together, not gracefully. Anything approaching ``0.05`` is
    #: already in that territory and is asking for a market order in disguise.
    #:
    #: **PLACEHOLDER -- NOT MEASURED**, both the default and the bound. The real
    #: value is a quantile of the close-to-ask distance, and no sample exists.
    max_entry_slippage: Decimal = Field(Decimal("0.001"), gt=0, le=Decimal("0.05"))
    #: Safety margin applied to the ``PERCENT_PRICE_BY_SIDE`` band before a
    #: protective price is checked against it, as a fraction. ``Decimal``: it
    #: scales band multipliers that are themselves ``Decimal`` on ``SymbolInfo``.
    #:
    #: Biased **small** on purpose: the exchange enforces the band itself and a
    #: violation is a clean whole-list rejection, so this pre-check exists to
    #: make a refusal legible and save a round trip, not to be the authority.
    #:
    #: **PLACEHOLDER -- NOT MEASURED**, and blocked behind a prior question --
    #: whether the ``avgPrice`` endpoint reports the series the filter is
    #: actually evaluated against.
    price_band_margin: Decimal = Field(Decimal("0.02"), gt=0, le=Decimal("0.5"))
    #: How stale an open position's exchange read may be before new entries are
    #: refused, in **seconds**. A duration compared against the age of a
    #: reconciliation stamp, so ``float`` rather than ``Decimal``.
    #:
    #: **Its meaning is coupled to the shortest enabled timeframe, and a floor
    #: is now checked at config load** by
    #: :meth:`AppConfig._check_staleness_bound_covers_a_healthy_feed`. A value
    #: that fires on a healthy system is the worse failure, because an operator
    #: who sees the line every bar stops reading it.
    #:
    #: **The floor is DERIVED.** The guard reads a position's stamp only in
    #: ``evaluate``, after the reconciler has run on the same candle
    #: (``M5l-066``). So on a healthy feed the age it reads is at most:
    #: - one shortest bar ``T``, because a pass skips a position only while
    #:   its stamp is not yet older than ``T``;
    #: - plus the time from that candle's close to the read, which the
    #:   coherence check bounds at ``0.5 x T`` plus the 1.0 s transport overrun;
    #: - plus one ``T`` for each consecutive bar the per-pass call cap defers the
    #:   position. With the same positions open, that is at most ``n - 1`` in
    #:   a row, ``n`` being ``min(max_open_positions, enabled pairs)``:
    #:   derived from the pass's oldest-first order, and measured for ``n`` =
    #:   2, 3 and 4 at 3 calls (``M5l-084``).
    #: With a 5 s margin that is ``(1.5 + n - 1) x T + 1.0 s + 5 s``: 156 s on
    #: the committed two-pair 1m config, so 180 passes.
    #:
    #: **"With the same positions open" is a real condition, and it does not
    #: always hold.** A position opening on a slot another has just freed has
    #: no stamp, so it sorts FIRST. If its legs are absent on its first read,
    #: it defers the healthy position once more: an FOK entry that did not
    #: fill expires the whole list, and that is an ordinary event. MEASURED at
    #: ``n`` = 2 with 3 calls: two consecutive deferrals, the healthy stamp at
    #: 181 s (``M5l-088``). So this floor bounds the churn-free healthy case
    #: only, and whether to widen it is unruled.
    #:
    #: **The bound holds only while** ``max_open_positions >= 1 + L``, ``L``
    #: being a position's protective-leg count, 2 with a take-profit. Below
    #: that, a neighbour whose legs are all absent can never be completed,
    #: and a healthy position behind it goes unread without bound (``M5l-086``).
    #: Config load refuses that relation's breach, in
    #: :meth:`AppConfig._check_the_call_cap_can_complete_a_position`.
    #:
    #: (ANNOTATED AT M5l P89, C41, P-3o: **that refusal is GONE, and the relation
    #: holds by construction instead.** The per-pass call cap is no longer
    #: ``max_open_positions`` but ``RiskConfig.reconcile_call_cap``, ``max(N,
    #: L + 1)``, so it is at least ``L + 1`` in every configuration and
    #: ``max_open_positions = 1`` loads with a take-profit. Where the comment
    #: above says ``max_open_positions >= 1 + L``, read the call cap. What
    #: survives: the ``n - 1`` bound and the reason it needs ``L + 1`` calls;
    #: ``n`` is still ``min(max_open_positions, enabled pairs)``, because it
    #: counts open positions and not calls.)
    #:
    #: The old rationale, *"two consecutive budget skips are normal"*, named no
    #: mechanism in this code and did not hold under strict dedup (``M5l-072``).
    #:
    #: **The 180 s default is PLACEHOLDER -- NOT MEASURED**; only its floor is
    #: derived.
    max_position_staleness_s: float = Field(180.0, gt=0)
    #: Deadline for the **whole dispatch sequence** -- worst case a three-call
    #: ``CLOSE`` -- in seconds. The only configured number of the two; the
    #: per-call share is **derived** from it (3.0 s here), never set.
    #:
    #: Not ``exchange.requests_timeout_s``: at that general 10 s value a
    #: three-call ``CLOSE`` is 30 s and two pairs closing on the same minute is
    #: 60 s, the entire bar, before reconciliation has run.
    #:
    #: **PLACEHOLDER -- NOT MEASURED.** Too tight is the expensive direction: a
    #: placement that times out may in fact have placed.
    #:
    #: **That direction is about the TRANSPORT TIMEOUT -- the derived per-call
    #: share -- and not about the reservation.** A share that is too tight
    #: abandons a write whose outcome is then unknown, which is the expensive
    #: error and is what the sentence above names. A *reservation* that is too
    #: loose fails the other way: the sequence is permitted to spend past the
    #: deadline, and no later edit un-places what it placed. The two quantities
    #: are one division apart and a reader meets them together, so which is
    #: which is stated rather than inferred. This is a clarification; the
    #: sentence above is correct about what it is about.
    #:
    #: > **ANNOTATED at M5f -- "three-call ``CLOSE``" COUNTS Q-C SECTION 4b's
    #: > THREE *STEPS* AS THREE *CALLS*, AND THAT EQUATION IS FALSE.** Nothing
    #: > above is rewritten and the value is untouched: the field is still the
    #: > whole sequence, the share is still derived from it, and the status
    #: > mark still reads PLACEHOLDER -- NOT MEASURED. Only the divisor is
    #: > wrong.
    #: >
    #: > **Why, from three measured facts, each quoted from where it lives.**
    #: > Q-C section 4b, on the middle step: *"The confirming query decides
    #: > what happens next, and it reads ``executedQty`` on each leg, not
    #: > merely ``status``"*. :class:`~trading_bot.core.models.OrderListEntry`,
    #: > MEASURED against a captured payload: *"Q-C section 7's compare set
    #: > (``status``, ``executedQty``, ``origQty``, legally-sendable prices) is
    #: > therefore not obtainable from a list read-back at all; it needs a
    #: > per-order query per leg."* And
    #: > :meth:`~trading_bot.core.interfaces.ExchangeClient.get_order`,
    #: > MEASURED: *"immediately after a cancel, ``get_own_open_orders``
    #: > returned nothing while this endpoint still reported the order as
    #: > ``CANCELED``... never-placed, cancelled and filled are
    #: > indistinguishable from there, and only this separates them."* So the
    #: > confirm step is per-leg point queries; neither enumeration nor a list
    #: > read-back can serve it.
    #: >
    #: > **Measured worst cases, in calls.** OTOCO **5** -- one cancel
    #: > (MEASURED: one cancel collapses the whole list), three point queries,
    #: > one sell. OTO **4**. Unprotected **1**, there being no protection to
    #: > cancel. The recovery-bearing entry path **3** -- place, did-it-place?,
    #: > re-place.
    #: >
    #: > **NO REPLACEMENT SHARE IS STATED HERE.** Whether the confirm step
    #: > queries all three legs or only the two protective ones is **UNRULED**
    #: > and reserved to the project owner; it decides 5 against 4, and a
    #: > divisor written here before that ruling would be the same kind of
    #: > guess this annotation exists to record.
    dispatch_deadline_s: float = Field(9.0, gt=0)
    #: Deadline for **one** position's reconciliation query, in seconds. Bounds
    #: a single slow read so it cannot consume the reserved floor and starve the
    #: rest of the pass.
    #:
    #: **MEASURED, ONE SESSION** (``M5l-039``): P59 timed 300 of the three
    #: calls reconciliation makes, in one session on one host, and the maximum
    #: was 0.467 s. The default here is 3.0 s. The committed ``config.yaml``
    #: sets 2.3 s, kept by the project owner on that data. One session says
    #: nothing about another day's tail.
    reconcile_deadline_s: float = Field(3.0, gt=0)

    @property
    def protective_legs(self) -> int:
        """``L``: the protective legs a position carries, one per enabled level.

        A stop-loss is one resting leg and a take-profit another. The trailing
        stop is client-side and rests nowhere, so it is not counted.
        """
        return int(self.stop_loss.enabled) + int(self.take_profit.enabled)

    @property
    def reconcile_call_cap(self) -> int:
        """The most calls one reconciliation phase may spend: ``max(N, L + 1)``.

        ``N`` is ``limits.max_open_positions`` and ``L`` is
        :attr:`protective_legs`. Completing one position whose ``L`` legs have
        all left the book costs one enumeration and ``L`` point queries, so a
        cap below ``L + 1`` never completes it (``M5l-086``, ``M5l-087``) -- and
        a cap that was simply ``N`` made ``N = 1`` unconfigurable with a
        take-profit. Taking the larger decouples the two: ``N`` bounds how many
        positions are open, and this bounds the calls spent on reading them
        (P-3o, the owner's P76 sketch (a)).

        **The one definition both consumers read.** ``ReconciliationBudget``
        sets ``max_calls`` from it, and the coherence check reserves
        ``reconcile_deadline_s`` for exactly that many calls, so the two cannot
        drift. At ``N >= L + 1`` it IS ``N``, so every configuration that loaded
        before it existed has the cap it had.
        """
        return max(self.limits.max_open_positions, self.protective_legs + 1)

    @model_validator(mode="after")
    def _check_protective_coverage(self) -> RiskConfig:
        """Reject configurations whose protective coverage is incoherent.

        Four checks, and the third and fourth are different **in kind** from the
        first two.

        The first two are arithmetic: an ``rr`` take-profit and
        ``risk_per_trade`` sizing both derive their number from the stop
        distance, and with ``stop_loss.enabled`` false there is no such
        distance. Catching that here fails fast at startup rather than raising
        on the first signal hours into a run, and the runtime checks in
        ``risk.rules`` / ``risk.position_sizing`` stay as defence in depth --
        a caller can pass ``stop_price``/``stop_distance`` directly, bypassing
        config entirely.

        The third refuses a **take-profit with no stop at all**, and nothing
        downstream is unable to compute it: the exchange accepts that
        configuration, no filter forbids it, and this bot accepted it until
        now. It is refused as a **judgement about payoff shape** -- winners
        truncated while losers run unbounded, and under exchange-resting
        protection the favourable exit survives a crash while the unfavourable
        one does not. There is deliberately **no runtime counterpart** to it,
        because it is an opinion about configuration rather than a precondition
        for arithmetic.

        The fourth is the **same kind as the third** -- a judgement about
        coherence rather than a precondition for arithmetic -- and it refuses a
        trailing stop with no stop-loss. A trailing stop is a *client-side*
        level: it is computed on each closed bar and written onto the position,
        and nothing places or amends an order for it at the exchange. Q-C
        section 3 fixes the legs at three (the working ``LIMIT``, ``STOP_LOSS``
        and ``TAKE_PROFIT``) and section 5 retains the trailing fields "pending
        the trailing milestone". So with no stop leg nothing rests at the venue,
        and the position is protected only while this process is alive and
        evaluating -- which also contradicts what stops-off means, namely that
        the operator owns their exits via ``SignalAction.CLOSE``.

        Order matters between the first and the third. The ``rr`` case is a
        strict subset of the take-profit-only case, so it is checked first to
        earn its more specific message; checked second it would be unreachable.
        The fourth is independent of all three and is checked last, so an
        operator disabling stops while leaving both a take-profit and a trail
        enabled meets the third refusal first and this one after fixing it.
        """
        if (
            self.take_profit.enabled
            and self.take_profit.type is TakeProfitType.RR
            and not self.stop_loss.enabled
        ):
            raise ValueError(
                "take_profit.type='rr' sizes the target from the stop distance, but "
                "stop_loss.enabled is false -- enable stop_loss. (Switching to "
                "take_profit.type='percent' will not help: a take-profit with no stop "
                "is refused on its own account, see below.)"
            )
        if (
            self.position_sizing.method is PositionSizingMethod.RISK_PER_TRADE
            and not self.stop_loss.enabled
        ):
            raise ValueError(
                "position_sizing.method='risk_per_trade' sizes from the stop distance, "
                "but stop_loss.enabled is false -- enable stop_loss or choose another "
                "sizing method"
            )
        if self.take_profit.enabled and not self.stop_loss.enabled:
            raise ValueError(
                "take_profit.enabled is true while stop_loss.enabled is false. This bot "
                "refuses a take-profit-only configuration: it truncates winners while "
                "leaving losers unbounded, and under exchange-resting protection the "
                "favourable exit survives a crash while the unfavourable one does not. "
                "This is a JUDGEMENT about payoff shape made by this project -- the "
                "exchange accepts this configuration, no filter forbids it, and this bot "
                "accepted it until now. A wide stop_loss.percent expresses the same "
                "intent and names the tolerance. Disabling both is still supported."
            )
        if self.trailing_stop.enabled and not self.stop_loss.enabled:
            raise ValueError(
                "trailing_stop.enabled is true while stop_loss.enabled is false. A "
                "trailing stop is a CLIENT-SIDE level: it is computed on each closed "
                "bar and written onto the position, and nothing places or amends an "
                "order for it at the exchange -- Q-C places the working leg, the "
                "STOP_LOSS leg and the TAKE_PROFIT leg only, and retains the trailing "
                "fields 'pending the trailing milestone'. So with no stop leg, nothing "
                "rests at the venue and the position is protected only while this "
                "process is alive and evaluating. It also contradicts the meaning of "
                "stops-off, which is that the operator owns their exits via "
                "SignalAction.CLOSE. Enable stop_loss, or disable trailing_stop."
            )
        return self


class BacktestConfig(_Model):
    """The window a backtest replays and the costs it charges.

    **The four money-shaped fields are ``Decimal`` from load**, by the rule in this
    module's docstring: a field becomes ``Decimal`` at the milestone that first
    multiplies it by money, and the backtest's fill model (M5m S2) multiplies every
    one of them by a price or a notional. ``initial_balance`` seeds the simulated
    quote balance, so it is money itself. ``0.1`` in ``config.yaml`` arrives as
    ``Decimal("0.1")`` by shortest repr, never as ``0.1000000000000000055...``.

    **The ``*_percent`` fields are whole percents, not fractions** -- ``0.1`` is 0.1%,
    ten basis points -- unlike ``RiskConfig.max_entry_slippage``, which is a fraction.
    They keep the unit the file already used, and ``fee_percent: 0.1`` is Binance
    Spot's standard rate per leg.

    * ``fee_percent``: charged on each leg's notional, in the quote asset.
    * ``slippage_percent``: the adverse move on a market-like fill, which is the
      entry and a ``CLOSE`` (P99).
    * ``stop_slippage_percent``: the adverse move on a protective leg, the
      take-profit included, because both are market orders once triggered. Its
      default is 1.20%, the owner's R-B2: the mean of the census of record's eight
      stop-loss legs, rounded up.
    * ``exchange_info_environment``: which stored ``exchangeInfo`` the run sizes with,
      ``mainnet`` or ``testnet``, read from ``<data_dir>/_exchange_info/<environment>/``.
      Mainnet is the default, for a backtest on mainnet klines; S4 replays what the bot did
      on Testnet and sets ``testnet`` (P110 C3). The two names are the ones
      ``backtesting.exchange_info.ENVIRONMENTS`` keeps, and a test pins them equal because
      this module cannot import that one.

    **The window is half-open, in UTC dates**: ``[start_date, end_date)``, midnight to
    midnight, so ``end_date`` itself is not replayed. A date, not a string, so a
    mistyped day fails at load rather than as an empty replay, and an empty or
    reversed window is refused for the same reason. :attr:`window_start` and
    :attr:`window_end` are the same two instants as timezone-aware datetimes, which is
    what the historical store takes.
    """

    start_date: date
    end_date: date
    initial_balance: Decimal = Field(Decimal("10000"), gt=0)
    fee_percent: Decimal = Field(Decimal("0.1"), ge=0)
    slippage_percent: Decimal = Field(Decimal("0.05"), ge=0)
    stop_slippage_percent: Decimal = Field(Decimal("1.20"), ge=0)
    data_dir: str = "data/historical"
    exchange_info_environment: Literal["mainnet", "testnet"] = "mainnet"

    @model_validator(mode="after")
    def _check_window(self) -> BacktestConfig:
        """Refuse a window with no day in it: ``end_date`` must come after ``start_date``."""
        if self.end_date <= self.start_date:
            raise ValueError(
                f"backtesting.end_date {self.end_date} must be after start_date "
                f"{self.start_date}: the window is half-open, [start_date, end_date), so "
                "an end on or before the start replays nothing"
            )
        return self

    @property
    def window_start(self) -> datetime:
        """The first instant replayed: ``start_date`` at 00:00 UTC, timezone-aware."""
        return datetime(
            self.start_date.year, self.start_date.month, self.start_date.day, tzinfo=timezone.utc
        )

    @property
    def window_end(self) -> datetime:
        """The first instant NOT replayed: ``end_date`` at 00:00 UTC, timezone-aware."""
        return datetime(
            self.end_date.year, self.end_date.month, self.end_date.day, tzinfo=timezone.utc
        )


class PaperTradingConfig(_Model):
    initial_balance: float = Field(10_000.0, gt=0)
    fee_percent: float = Field(0.1, ge=0)
    slippage_percent: float = Field(0.05, ge=0)


class TelegramConfig(_Model):
    enabled: bool = False
    notify_on: list[str] = Field(default_factory=list)


class NotificationsConfig(_Model):
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)


class LogFileConfig(_Model):
    enabled: bool = True
    path: str = "logs/trading_bot.log"
    max_bytes: int = Field(10_485_760, gt=0)
    backup_count: int = Field(5, ge=0)
    # YAML key stays "json"; the field is renamed to avoid shadowing
    # pydantic's BaseModel.json method.
    json_format: bool = Field(False, alias="json")


class LoggingConfig(_Model):
    level: str = "INFO"
    console: bool = True
    file: LogFileConfig = Field(default_factory=LogFileConfig)


class DatabaseConfig(_Model):
    url: str = "sqlite:///data/trading_bot.db"
    echo: bool = False


class EngineConfig(_Model):
    loop_interval_s: float = Field(1.0, gt=0)
    # WebSocket auto-reconnection (see exchange/websocket_client.py). 0 means
    # retry indefinitely — the default for 24/7 operation, since a feed that
    # stops silently is the worst failure mode for money software. A positive
    # value caps *consecutive* failed reconnects; the counter resets after any
    # message arrives on a healthy connection.
    reconnect_max_retries: int = Field(0, ge=0)
    reconnect_backoff_s: float = Field(5.0, gt=0)  # base (first) backoff, seconds
    reconnect_backoff_max_s: float = Field(60.0, gt=0)  # backoff ceiling, seconds
    # Consecutive strategy failures tolerated for one pair before the engine
    # quarantines it (stops evaluating it until restart). A strategy raising on
    # every bar produces no signals but would otherwise log a traceback forever;
    # quarantining makes the failure loud once instead of endless. 0 disables
    # quarantine — errors are still logged, and the pair keeps being retried.
    max_strategy_errors: int = Field(5, ge=0)

    @model_validator(mode="after")
    def _check_backoff_bounds(self) -> EngineConfig:
        if self.reconnect_backoff_max_s < self.reconnect_backoff_s:
            raise ValueError("reconnect_backoff_max_s must be >= reconnect_backoff_s")
        return self


#: Pipeline headroom factor for the coherence constraint on :class:`AppConfig`:
#: at most this fraction of the shortest bar may be spent on dispatch plus
#: reconciliation. Not a config field -- it is a property of the pipeline's
#: headroom policy, not of an operator's account.
#:
#: **BOUNDED, not measured.** A measurement exists and constrains what the value
#: must clear, but does not derive it: worst observed pipeline overhead was 2.9%
#: of a 60 s bar across 90 minutes with no bar missed, so 0.5 leaves roughly a
#: 17x margin and jitter is not the binding term. Raising it does not buy
#: headroom; it relocates the constraint onto venue latency, which that probe
#: never sampled. Full provenance and method: ``docs/M5_NUMBERS.md`` section 3.
_PIPELINE_HEADROOM = 0.5


#: Seconds by which ONE transport attempt may exceed ``risk.dispatch_deadline_s``
#: before the dispatch sequence stops being coherent. Not a config field, for
#: :data:`_PIPELINE_HEADROOM`'s reason one step further: it is not a margin an
#: operator may spend but the measured SHAPE of an overrun that already exists.
#:
#: **It is named rather than written inline, and that is the point.** A bare
#: ``1.0`` beside a deadline reads as slack -- a spare second someone may claim --
#: and this is the opposite: it is the exact size of a known breach, recorded so
#: that the breach cannot grow unnoticed. This project has caught the same shape
#: before, in a number that looked like headroom and was a measurement.
#:
#: **MEASURED.** The ``MARKET`` sell in the close path is the one venue WRITE that
#: does not carry the dispatch budget: ``ExchangeClient.create_order`` takes a
#: request and nothing else -- where the *adapter* method accepts ``timeout_s``
#: and ``attempts`` -- so the sell cannot be handed the bounds its own call site
#: computes, and runs under the client's policy at ``requests_timeout_s``.
#:
#: On the path this governs -- a connection timeout -- ``idempotent=False``
#: narrows the retry set to ``RateLimitError`` alone, so exactly ONE attempt is
#: made and the bound is the transport total: **10.0 s against D = 9.0, an
#: overrun of 1.0 s.** Note what that means for the older figure: the 43.5 s
#: worst case (4 x 10 + 3.5) is arithmetically right and describes the
#: *rate-limit* path, and the mismatch here survives even if ``retry_attempts``
#: were cut to 1.
#:
#: **The overrun is ABSORBED, not ignored**, which is what makes this a tolerance
#: and not a breach left standing: ``DispatchBudget.remaining_s`` returns
#: negatives deliberately, so an overrun is charged against the next invocation's
#: share rather than forgotten. That absorption holds only while the gap stays
#: this size -- and pinning that is the whole job of
#: :meth:`AppConfig._check_transport_fits_the_dispatch_deadline`.
_TRANSPORT_OVERRUN_TOLERANCE_S = 1.0

#: Calls in the longest dispatch sequence -- the discretionary close, which is
#: cancel, then confirm by query, then sell. Used only to report the derived
#: per-call share in the refusal message; the configured number is the whole
#: sequence.
#:
#: > **ANNOTATED at M5f, twice over. This is the only place the three is a
#: > VALUE rather than prose, and both halves of the comment above are
#: > wrong.** Neither is rewritten and the value is not touched.
#: >
#: > **First: "cancel, then confirm by query, then sell" is three STEPS, not
#: > three CALLS**, and the middle step is not one call. Q-C section 4b:
#: > *"The confirming query decides what happens next, and it reads
#: > ``executedQty`` on each leg, not merely ``status``"*.
#: > :class:`~trading_bot.core.models.OrderListEntry`, MEASURED against a
#: > captured payload: *"Q-C section 7's compare set (``status``,
#: > ``executedQty``, ``origQty``, legally-sendable prices) is therefore not
#: > obtainable from a list read-back at all; it needs a per-order query per
#: > leg."* And :meth:`~trading_bot.core.interfaces.ExchangeClient.get_order`,
#: > MEASURED: *"immediately after a cancel, ``get_own_open_orders`` returned
#: > nothing while this endpoint still reported the order as ``CANCELED``...
#: > never-placed, cancelled and filled are indistinguishable from there, and
#: > only this separates them."* So the confirm step is per-leg point queries.
#: > **Measured worst cases, in calls:** OTOCO **5**, OTO **4**, unprotected
#: > **1**, and the recovery-bearing entry path **3**.
#: >
#: > **Second: "Used only to report the derived per-call share in the refusal
#: > message" is false -- nothing uses this name at all.** MEASURED by grep
#: > over ``src/`` and ``tests/``: one hit, this definition. The refusal
#: > message below reports the whole-sequence figures and never divides. So a
#: > reader is told this constant has a consumer, and it has none.
#: >
#: > **Neither is corrected here.** Changing the value needs the ruling below;
#: > removing the name is a code change, and this commit is documentation
#: > only. Whether the confirm step queries all three legs or only the two
#: > protective ones is **UNRULED** and reserved to the project owner -- it
#: > decides 5 against 4 -- so no replacement is written.
_CLOSE_SEQUENCE_CALLS = 3


#: Seconds of margin in the staleness floor, above everything the derivation
#: counts. A policy choice, not a measurement: it absorbs close-to-receipt
#: delivery latency, which no config term bounds, and nothing else.
_STALENESS_MARGIN_S = 5


#: pydantic's own ``float`` -> ``Decimal`` conversion, the one this module's
#: docstring describes for ``Decimal`` fields.
_DECIMAL = TypeAdapter(Decimal)


def _exact_seconds(value: float) -> Decimal:
    """``value`` as the decimal written in ``config.yaml``, for exact comparison.

    **Called only by :meth:`AppConfig._check_dispatch_budget_fits_the_bar`.**
    The durations stay ``float`` fields: they are timeouts the transport
    consumes as floats, and no money touches them. What must be exact is one
    comparison, a sum against a budget, and float products can refuse a total
    exactly at the budget -- MEASURED, 9 of 120 such configurations refused
    before this helper existed (``M5l-065``).

    **The conversion is pydantic's, not a new one.** It is the conversion config
    load already applies to every ``Decimal`` field, via the value's shortest
    repr, so ``2.24`` becomes ``Decimal("2.24")``. So this opens no new
    ``float`` -> ``Decimal`` boundary: it is the config-load boundary, run by
    the same code, at the same moment.
    """
    return _DECIMAL.validate_python(value)


class AppConfig(_Model):
    """Root config object — the fully parsed ``config.yaml``."""

    mode: TradingMode = TradingMode.TESTNET
    exchange: ExchangeConfig = Field(default_factory=ExchangeConfig)
    trading: TradingConfig = Field(default_factory=TradingConfig)
    data: DataConfig = Field(default_factory=DataConfig)
    strategy: StrategyConfig
    risk: RiskConfig = Field(default_factory=RiskConfig)
    backtesting: BacktestConfig
    paper_trading: PaperTradingConfig = Field(default_factory=PaperTradingConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    engine: EngineConfig = Field(default_factory=EngineConfig)

    @model_validator(mode="after")
    def _check_transport_fits_the_dispatch_deadline(self) -> AppConfig:
        """Refuse a transport timeout that overruns the dispatch deadline.

        ``exchange.requests_timeout_s <= risk.dispatch_deadline_s +
        _TRANSPORT_OVERRUN_TOLERANCE_S``.

        **A SECOND VALIDATOR RATHER THAN A CLAUSE IN THE FIRST**, because the two
        constrain different things and prescribe different remedies. Its sibling
        asks whether the whole budget fits the *bar*; this asks whether one
        *transport attempt* fits the budget. Folding them would produce one
        message naming five terms for two unrelated breaches, and an operator
        would have to work out which half fired.

        **It lives on :class:`AppConfig` for the structural reason, not by
        preference:** ``requests_timeout_s`` is ``ExchangeConfig``'s and
        ``dispatch_deadline_s`` is ``RiskConfig``'s, and neither model can see
        the other. ``AppConfig`` is the nearest scope holding both.

        **WHAT IT PINS IS A BREACH, NOT A MARGIN.** On the shipped values it
        holds at EXACT equality -- ``10 <= 9.0 + 1.0`` -- with zero headroom, and
        that is deliberate: the tolerance is sized to the overrun that exists, so
        any widening of the gap is a new fact and is refused. A reader who sees
        the equality and reads it as "just fits" has it backwards.

        Pure, runs at config load, costs no round trip, fails before any client
        exists -- the same posture as its sibling.
        """
        timeout_s = self.exchange.requests_timeout_s
        envelope = self.risk.dispatch_deadline_s + _TRANSPORT_OVERRUN_TOLERANCE_S
        if timeout_s <= envelope:
            return self

        raise ValueError(
            f"exchange.requests_timeout_s = {timeout_s}s exceeds the "
            f"{envelope}s envelope allowed by risk.dispatch_deadline_s = "
            f"{self.risk.dispatch_deadline_s}s plus the "
            f"{_TRANSPORT_OVERRUN_TOLERANCE_S}s measured overrun of one attempt.\n"
            "\n"
            "The MARKET sell in the close path is the one venue WRITE that cannot be\n"
            "handed the dispatch budget -- the port's create_order takes a request and\n"
            "nothing else -- so it runs for up to exchange.requests_timeout_s. That\n"
            "overrun is absorbed by DispatchBudget.remaining_s charging it to the next\n"
            "invocation's share, and only while it stays within the measured amount.\n"
            "Raising exchange.requests_timeout_s widens the gap that absorption covers.\n"
            "\n"
            "Lower exchange.requests_timeout_s, or raise risk.dispatch_deadline_s --\n"
            "noting the latter is separately bounded by the pipeline coherence\n"
            "constraint below. A timeout above 30 additionally discards aiohttp's\n"
            "sock_connect=30 default; see exchange.requests_timeout_s for why."
        )

    @model_validator(mode="after")
    def _check_dispatch_budget_fits_the_bar(self) -> AppConfig:
        """Refuse a budget that cannot fit inside the shortest bar.

        ``P_sim x D + N_max x T_recon + min(N_max, P_sim) x T_recon <= alpha x
        T_min``, per candle-handler invocation -- the right unit, because two
        pairs whose bars coincide produce two back-to-back invocations, each
        with a full budget.

        (ANNOTATED AT M5l P89, C41, P-3o: the reconciliation term is
        ``reconcile_call_cap x T_recon``, where the cap is ``max(N_max, L + 1)``,
        and not ``N_max x T_recon`` as written above. The two are equal whenever
        ``N_max >= L + 1``, which is every configuration that loaded before.
        The settlement term below is unchanged: it counts positions that can
        exit on one bar, ``min(N_max, P_sim)``, and not calls.)

        **THE THIRD TERM IS SETTLEMENT, added by the project owner's ruling at
        M5k.** Booking an exit fetches that order's fills once, bounded by
        ``reconcile_deadline_s`` at one attempt, and neither of the first two
        terms counts that call. At most one settlement runs per position per
        bar -- a position the reconciler books is gone before the executor
        runs, and one in the executor's hands has no fill for the reconciler
        to book -- and positions are keyed by symbol and capped at
        ``max_open_positions``, so ``min(N_max, P_sim)`` bounds how many can
        exit on one bar.

        It lives on :class:`AppConfig` rather than :class:`RiskConfig` because
        two of its five terms come from ``trading.pairs``, which ``RiskConfig``
        cannot see. Pure, runs at config load, costs no round trip, and fails
        before any client exists.

        Reconciliation does **not** carry ``P_sim``: passes are deduplicated by
        the reconciliation stamp, so the second invocation on a coinciding
        minute finds every stamp fresh and does nothing. Dispatch does, because
        two pairs can each emit a signal on the same minute.

        **THE ARITHMETIC IS EXACT.** Every term is a ``Decimal``: each duration
        through :func:`_exact_seconds`, ``T_min`` from integer milliseconds, and
        the headroom through the same helper. With ``float`` products a total
        exactly equal to the budget could be refused -- MEASURED, 9 of 120 such
        configurations were (``M5l-065``) -- so ``<=`` meant less than it said.
        """
        enabled = self.trading.enabled_pairs
        if not enabled:
            # Vacuously satisfied: no pipeline to overrun, and `T_min` is
            # undefined rather than zero. This is NOT an oversight and must not
            # be "fixed" into a refusal -- `engine.modes.live_system` already
            # refuses an empty enabled-pair set AT BOOT, with a message about
            # the operational consequence ("the bot would connect, seed nothing,
            # and sit silent"). Refusing here too would give one configuration
            # two different errors depending on which check ran first, and would
            # move a boot refusal into config load, where `main.py` reports it
            # differently.
            return self

        t_min_s = Decimal(min(timeframe_to_ms(pair.timeframe) for pair in enabled)) / 1000
        p_sim = len(enabled)
        n_max = self.risk.limits.max_open_positions
        exiting = min(n_max, p_sim)
        dispatch_s = _exact_seconds(self.risk.dispatch_deadline_s)
        reconcile_s = _exact_seconds(self.risk.reconcile_deadline_s)
        dispatch = p_sim * dispatch_s
        calls = self.risk.reconcile_call_cap
        reconcile = calls * reconcile_s
        settlement = exiting * reconcile_s
        budget = _exact_seconds(_PIPELINE_HEADROOM) * t_min_s

        total = dispatch + reconcile + settlement
        if total <= budget:
            return self

        # Every figure is printed EXACTLY, never rounded: with `:.1f` a total a
        # hair over the budget read "30.0s ... budget 30.0s" (`M5l-065`).
        shortest = min(enabled, key=lambda pair: timeframe_to_ms(pair.timeframe))
        # ANNOTATED AT M5l P91 (C44, P-3l): the refusal text below says a lost bar
        # makes SMA and ATR "silently span the gap". That is no longer the whole
        # story: the provider now logs `bars_gap_detected` for the gap and the
        # engine refuses a BUY while the window spans it. What survives: a lost
        # bar still leaves no NaN, the indicators still count rows, and the
        # window still spans the gap -- only "silently" and the absence of any
        # refusal are no longer true. The string is code and is left as written.
        #
        # ANNOTATED AT M5o P163 (H6): the string IS changed now, by the owner's
        # instruction in P163, because "never backfilled" stopped being true when the
        # REST repair landed. It says what happens to a lost bar today: the next bar
        # to arrive shows the hole, a REST repair fills it when it can, and a bar it
        # cannot recover still leaves no NaN and is guarded by the BUY refusal.
        raise ValueError(
            f"risk.dispatch_deadline_s = {dispatch_s} x {p_sim} pair(s) that can close "
            f"simultaneously = {dispatch}s, plus risk.reconcile_deadline_s = {reconcile_s} x "
            f"{calls} reconciliation calls per pass = max(limits.max_open_positions = "
            f"{n_max}, {self.risk.protective_legs} protective leg(s) + 1) = {reconcile}s, "
            f"plus settlement at "
            f"risk.reconcile_deadline_s = {reconcile_s} x {exiting} position(s) that can exit on "
            f"one bar = {settlement}s, is {total}s. That exceeds "
            f"{_PIPELINE_HEADROOM:.0%} of the shortest enabled timeframe "
            f"({shortest.symbol}/{shortest.timeframe} = {t_min_s}s, budget {budget}s).\n"
            "\n"
            "The signal handler runs inline on the candle pipeline, so a bar closing\n"
            "while it is still working waits in the stream's queue and is handled late;\n"
            "if the wait lasts long enough for that queue to fill, the socket is torn\n"
            "down and every bar still queued is lost. The next bar to arrive shows the\n"
            "hole and a REST repair fills it when it can; a bar it cannot recover leaves\n"
            "no NaN to warn anyone, because the indicators count rows, not time, so SMA\n"
            "and ATR span the gap until the engine's BUY refusal window has passed.\n"
            "\n"
            "Lower risk.dispatch_deadline_s, lower risk.reconcile_deadline_s, lower\n"
            "risk.limits.max_open_positions, enable fewer pairs, or configure a longer\n"
            "shortest timeframe in config.yaml."
        )

    @model_validator(mode="after")
    def _check_staleness_bound_covers_a_healthy_feed(self) -> AppConfig:
        """Refuse a staleness bound that a healthy feed can reach.

        ``max_position_staleness_s >= (1 + alpha + k_max) x T_min +
        overrun + margin``, where ``k_max = n - 1`` and ``n =
        min(max_open_positions, enabled pairs)``. With ``alpha = 0.5``, the
        1.0 s overrun and a 5 s margin, that is ``(1.5 + k_max) x T + 6 s``.

        **Each term is a bound the code already enforces.** One ``T`` because
        a pass skips a position only while its stamp is not yet older than
        ``T``. ``alpha x T`` plus the overrun because the coherence check
        bounds one candle's handling, which is what lies between its close
        and ``evaluate``'s clock read. ``k_max x T`` because the per-pass call
        cap can defer a healthy position on at most ``n - 1`` consecutive
        bars on a healthy feed while the same positions stay open
        (``M5l-084``). A position opening on a freed slot sorts first while
        unstamped, and churn can add deferrals beyond ``n - 1``; no bound is
        claimed for it (``M5l-088``, ``M5l-092``). So this floor bounds the
        churn-free case. The margin absorbs delivery latency,
        which no config term bounds.

        **Only the HEALTHY case is bounded.** A failed call, or a neighbour
        whose legs are never completed, lets a stamp age without bound
        (``M5l-085``), and catching that is the guard's purpose.
        ``max_open_positions < 1 + L`` (``M5l-086``) would break the
        ``n - 1`` bound too, and the sibling check before this one refuses it.

        (ANNOTATED AT M5l P89, C41, P-3o: that sibling is gone and the case it
        refused cannot arise. The call cap is ``max(N, L + 1)``, so it is at
        least ``L + 1`` by construction.)

        After its two siblings: an incoherent budget is refused first, with
        its own message. Vacuous with no enabled pairs, for the coherence
        check's reason. (Of those two siblings one remains, the coherence check,
        after the C41 removal.)
        """
        enabled = self.trading.enabled_pairs
        if not enabled:
            return self

        t_min_s = Decimal(min(timeframe_to_ms(pair.timeframe) for pair in enabled)) / 1000
        n = min(self.risk.limits.max_open_positions, len(enabled))
        k_max = n - 1
        headroom = _exact_seconds(_PIPELINE_HEADROOM)
        overrun = _exact_seconds(_TRANSPORT_OVERRUN_TOLERANCE_S)
        floor = (1 + headroom + k_max) * t_min_s + overrun + _STALENESS_MARGIN_S
        bound = _exact_seconds(self.risk.max_position_staleness_s)
        if bound >= floor:
            return self

        shortest = min(enabled, key=lambda pair: timeframe_to_ms(pair.timeframe))
        raise ValueError(
            f"risk.max_position_staleness_s = {bound}s is below the {floor}s a healthy feed "
            f"can reach: (1 + {headroom} + {k_max}) x {t_min_s}s + {overrun}s + "
            f"{_STALENESS_MARGIN_S}s = {floor}s, where {t_min_s}s is the shortest enabled "
            f"timeframe ({shortest.symbol}/{shortest.timeframe}), {headroom} is the coherence "
            f"headroom, {k_max} = n - 1 with n = min(limits.max_open_positions = "
            f"{self.risk.limits.max_open_positions}, {len(enabled)} enabled pair(s)) = {n}, "
            f"{overrun}s is the transport overrun and {_STALENESS_MARGIN_S}s the margin.\n"
            "\n"
            "The guard reads a position's stamp only on a candle, after reconciliation,\n"
            "so on a healthy feed the stamp can be up to one bar old, plus that candle's\n"
            "handling, plus one bar for each pass the call cap defers it. A bound below\n"
            "that refuses entries while nothing is wrong.\n"
            "\n"
            f"Set risk.max_position_staleness_s to at least {floor}; "
            f"{3 * t_min_s + (k_max * t_min_s)} (3 x T plus one T per possible deferral) "
            "is a round value above it."
        )
