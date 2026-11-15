"""Domain models — the vocabulary the whole bot speaks.

Design notes
------------
* **Money is ``Decimal``, never ``float``.** Prices, quantities and P&L use
  :class:`decimal.Decimal` to avoid binary floating-point rounding errors in
  accounting. Indicator maths (pandas/NumPy) works in ``float`` on the way in;
  the boundary is deliberate and lives in the data layer.
* Value objects (candles, tickers, signals) are **frozen**. Stateful objects
  that accumulate over a trade's life (``Position``) are mutable.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    model_validator,
)

from trading_bot.core.enums import (
    CommissionSource,
    EntrySettlementState,
    OrderSide,
    OrderStatus,
    OrderType,
    PositionSide,
    ProtectionState,
    RiskRule,
    SignalAction,
    TimeInForce,
)


def _utcnow() -> datetime:
    """Timezone-aware UTC now (used as a pydantic default factory)."""
    return datetime.now(timezone.utc)


def _reject_float(value: object) -> object:
    """Refuse to build a money value out of a binary float.

    Pydantic would otherwise accept one silently: ``Decimal(65050.1)`` via
    pydantic's coercion yields ``Decimal('65050.1')``, which *looks* right and
    has already lost whatever precision the exchange actually sent. Every price
    in this system originates as an exchange-supplied decimal string, so a
    ``float`` arriving here means someone round-tripped money through the
    indicator layer -- the one place floats legitimately live.

    ``numpy.float64`` is a ``float`` subclass and is rejected by the same check,
    which is the common case: it is what ``DataFrame.iloc`` hands back.

    ``int`` and ``str`` are allowed through: both convert to ``Decimal``
    exactly, so neither can lose precision.
    """
    if isinstance(value, float):
        raise ValueError(
            f"money must not be built from a float (got {value!r}); "
            "pass a Decimal or a decimal string. If this came from the OHLCV "
            "frame, take the value from the Candle instead."
        )
    return value


#: A ``Decimal`` money field that refuses to be constructed from a ``float``.
#: Used for every price, quantity and balance in the domain.
Money = Annotated[Decimal, BeforeValidator(_reject_float)]

#: Types ``Signal.metadata`` may carry. Matched by **exact type**, not
#: ``isinstance`` -- see :func:`_reject_exotic_metadata`. ``bool`` is listed
#: explicitly because ``type(True) is int`` is ``False``; it is admitted because
#: it serialises cleanly in both log sinks and in JSON.
_METADATA_SCALARS: tuple[type, ...] = (str, int, float, bool)


def _reject_exotic_metadata(value: dict[str, object]) -> dict[str, object]:
    """Keep ``Signal.metadata`` to plain scalars, rejecting NumPy lookalikes.

    Metadata is persisted and logged, so a value that merely *looks* like a
    number is a durable problem. It is checked by **exact type** rather than
    ``isinstance``, which is a deliberate departure from :func:`_reject_float`
    and worth explaining, because the two guards need opposite discriminations:

    * ``_reject_float`` rejects the whole ``float`` family, so ``isinstance``
      is exactly right -- ``numpy.float64`` is a ``float`` subclass and is
      caught for free.
    * Here ``float`` is *allowed* and ``numpy.float64`` is not, and no
      ``isinstance`` test can separate them. ``type(x) is float`` can.

    The pleasant consequence is that this rejects every NumPy scalar without
    ``core/`` importing, or even naming, NumPy -- which is what keeps the
    innermost layer free of the data stack. It costs the ability to accept
    deliberate subclasses (a ``str``-based ``Enum`` member, say), and that is the
    right trade: the fix at such a call site is to pass ``.value``, which is what
    lands in the log anyway.

    ``None`` is permitted so a field can be present and empty rather than
    absent, which keeps a structured log line's shape stable across records.
    """
    for key, item in value.items():
        if item is None or type(item) in _METADATA_SCALARS:
            continue
        raise ValueError(
            f"metadata[{key!r}] must be a plain int/float/str/bool or None, got "
            f"{type(item).__name__} ({item!r}). NumPy scalars are the usual cause: "
            "they reach here from indicator maths and would be persisted, and "
            "serialised into logs, as a repr like 'np.float64(1.5)' rather than "
            "failing. Convert with float(x) / int(x) at the strategy boundary."
        )
    return value


#: ``Signal.metadata``: a str-keyed mapping of plain scalars. Keys are enforced
#: by pydantic from the ``dict[str, object]`` annotation; the values are what
#: this guard covers. ``AfterValidator`` so the dict shape is already validated.
Metadata = Annotated[dict[str, object], AfterValidator(_reject_exotic_metadata)]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class Candle(_Frozen):
    """A single OHLCV bar for one symbol/timeframe."""

    symbol: str
    timeframe: str
    open_time: datetime
    close_time: datetime
    open: Money
    high: Money
    low: Money
    close: Money
    volume: Money
    is_closed: bool = True


class Ticker(_Frozen):
    """Latest best bid/ask and last price for a symbol."""

    symbol: str
    bid: Money
    ask: Money
    last: Money
    timestamp: datetime

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / Decimal(2)


class Balance(_Frozen):
    """Free and locked balance for a single asset."""

    asset: str
    free: Money
    locked: Money

    @property
    def total(self) -> Decimal:
        return self.free + self.locked


class MarketLotSize(_Frozen):
    """The ``MARKET_LOT_SIZE`` filter. Optional -- not every symbol reports it.

    Binance applies this filter to orders that execute *at market*. Whether it
    also binds an order that becomes a market order on trigger -- a
    ``STOP_LOSS`` -- is **not stated** by the exchange response or by
    ``python-binance``, both of which carry the values and no semantics. Sizing
    therefore takes the stricter of this and ``LOT_SIZE`` rather than guessing;
    see :attr:`SymbolInfo.effective_step_size`.

    **The "0 means no constraint" convention is per-field, not filter-wide.**
    ``min_qty`` and ``step_size`` follow it. ``max_qty`` does **not**: a symbol
    can report a real maximum alongside zeroed min/step, and both Binance Spot
    Testnet and mainnet do exactly that for BTCUSDT. Applying one rule to all
    three would either discard a live maximum or refuse every trade.

    ``max_qty`` is therefore parsed for fidelity to the wire and deliberately
    **not read**: nothing in this system enforces a maximum quantity today, and
    ``limits.max_position_size_percent`` already bounds size from above. It is
    here so the mapper is tested against the whole filter rather than a
    convenient subset.
    """

    min_qty: Money  # MARKET_LOT_SIZE minQty; 0 means unconstrained
    max_qty: Money  # MARKET_LOT_SIZE maxQty; parsed, not read -- see above
    step_size: Money  # MARKET_LOT_SIZE stepSize; 0 means unconstrained


class PercentPriceBySide(_Frozen):
    """The ``PERCENT_PRICE_BY_SIDE`` filter. Optional -- not every symbol has it.

    Bounds every order price to a band around the *average* price of the last
    :attr:`avg_price_mins` minutes, evaluated at submission. A violation refuses
    the **whole order list**, so a take-profit that drifts outside kills the
    entry and the stop with it.

    **Four multipliers, not two.** BTCUSDT and ETHUSDT both report a symmetric
    band -- ``2`` up and ``0.5`` down on each side -- and collapsing the four
    fields to two would encode that symmetry as a property of the *filter*
    rather than of those two symbols. It is not one: the wire carries a
    per-side structure and nothing promises the sides agree. Same
    fidelity-to-the-wire reasoning that keeps :attr:`MarketLotSize.max_qty`
    parsed and unread.

    **``Decimal``, not ``Money``.** These are ratios that will multiply a price,
    not prices. ``Money`` exists to stop a price being built from a float;
    applying it to a band multiplier is a category error, and the same logic
    already types ``max_entry_slippage`` as a plain ``Decimal``. The wire sends
    them **unpadded** -- ``"2"`` and ``"0.5"``, not the eight-place form every
    other decimal on this payload uses -- and both convert exactly.
    """

    bid_multiplier_up: Decimal
    bid_multiplier_down: Decimal
    ask_multiplier_up: Decimal
    ask_multiplier_down: Decimal
    #: Minutes of average price the band is measured against. Arrives as a JSON
    #: number, not a string. It is the measured input to the band-margin
    #: question -- the interval over which the average can move between the bar
    #: close that computes a level and the submission that is judged against it.
    avg_price_mins: int


class SymbolInfo(_Frozen):
    """Trading rules (filters) for a symbol, needed to size and round orders."""

    symbol: str
    base_asset: str
    quote_asset: str
    price_tick: Money  # PRICE_FILTER tickSize
    step_size: Money  # LOT_SIZE stepSize
    min_qty: Money  # LOT_SIZE minQty
    min_notional: Money  # MIN_NOTIONAL / NOTIONAL
    #: ``MARKET_LOT_SIZE``, when the symbol reports it. ``None`` is normal.
    market_lot: MarketLotSize | None = None
    #: ``PERCENT_PRICE_BY_SIDE``, when the symbol reports it. ``None`` is normal.
    percent_price: PercentPriceBySide | None = None
    #: ``MAX_NUM_ALGO_ORDERS.maxNumAlgoOrders``. A protected position costs two
    #: of these -- a stop-market and a take-profit-market. Parsed, not read.
    max_num_algo_orders: int | None = None
    #: ``MAX_NUM_ORDER_LISTS.maxNumOrderLists``. Under the order-list design
    #: every protected position *is* a list, so this is a second ceiling on the
    #: same thing. Parsed, not read -- captured precisely because no design
    #: document mentions it, which is how a ceiling gets discovered by hitting
    #: it. Both configured symbols report 20.
    max_num_order_lists: int | None = None

    @property
    def effective_step_size(self) -> Decimal:
        """The coarser of the two lot steps -- the conservative one.

        A larger step is stricter, and ``max`` also disposes of the "0 means
        unconstrained" case for free: a zeroed market step can never win.
        """
        if self.market_lot is None:
            return self.step_size
        return max(self.step_size, self.market_lot.step_size)

    @property
    def effective_min_qty(self) -> Decimal:
        """The higher of the two minimum quantities -- the conservative one.

        Same reasoning as :attr:`effective_step_size`: a higher floor is
        stricter, and a zeroed market minimum cannot win.
        """
        if self.market_lot is None:
            return self.min_qty
        return max(self.min_qty, self.market_lot.min_qty)


class OrderRequest(_Frozen):
    """An intent to trade, produced by execution before hitting the exchange."""

    symbol: str
    side: OrderSide
    type: OrderType
    quantity: Money
    price: Money | None = None  # required for LIMIT orders
    stop_price: Money | None = None  # required for STOP/TAKE_PROFIT orders
    client_order_id: str | None = None
    #: What this order asks for, when it asks for something other than the
    #: dispatch default. ``None`` means "not stated", and the mapper's own
    #: default applies -- so every request written before this field existed
    #: keeps behaving exactly as it did. A working ``LIMIT`` leg needs ``FOK``,
    #: which the request had no way to say.
    time_in_force: TimeInForce | None = None


class Order(_Frozen):
    """The exchange's view of an order at a point in time."""

    order_id: str
    symbol: str
    side: OrderSide
    type: OrderType
    status: OrderStatus
    quantity: Money
    filled_quantity: Money = Decimal(0)
    price: Money | None = None
    average_price: Money | None = None
    #: The venue's own quote-currency total for the fill -- the wire's
    #: ``cummulativeQuoteQty``, carried whole rather than only as the quotient
    #: :attr:`average_price` derives from it.
    #:
    #: **THE QUOTIENT IS NOT A LOSSLESS STAND-IN, WHICH IS THE WHOLE REASON
    #: THIS FIELD EXISTS.** ``average_price`` is ``cummulativeQuoteQty /
    #: executedQty``, computed in the ambient ``decimal`` context, so a division
    #: that does not terminate is silently rounded to 28 significant digits
    #: before anything sees it. MEASURED: leg
    #: ``tb1-BTCUSDT-1787982059999-0-SL`` returned
    #: ``75872.09601025202904741563434`` -- **28** significant digits, which is
    #: the context precision exactly, from wire operands of eight or fewer. (An
    #: earlier finding recorded that value as twenty-nine. It is 28, and 29 was
    #: never possible: the default context precision IS 28, so a quotient
    #: cannot exceed it. The wrong number contradicted the mechanism it was
    #: offered as evidence for.) Booking realised P&L needs the TOTAL: proceeds
    #: are a
    #: quote amount the venue has already added up, and re-deriving them by
    #: multiplying a rounded quotient reintroduces the error the exchange's own
    #: accounting does not have.
    #:
    #: **``None`` means THE VENUE DID NOT REPORT IT; zero means it reported
    #: nothing filled.** The two are kept apart deliberately, and this field is
    #: the first in this model to keep them apart: :attr:`filled_quantity`
    #: defaults to ``Decimal(0)`` and so reads identically for an absent key and
    #: a genuine zero.
    #:
    #: **A RESTING PROTECTIVE LEG REPORTS status=NEW, filled_quantity=0 AND
    #: average_price=None** -- MEASURED on 2026-09-02 across two symbols and
    #: both leg types: ``tb1-BTCUSDT-1788347519999-0-SL``,
    #: ``tb1-BTCUSDT-1788347519999-0-TP`` and
    #: ``tb1-ETHUSDT-1788353399999-0-SL``. So **a consumer must branch on
    #: ``status``, never on ``average_price is None``**: absent-because-resting
    #: and absent-because-unreported are the same value, and only ``status``
    #: separates them.
    filled_quote_quantity: Money | None = None
    created_at: datetime | None = None
    client_order_id: str | None = None
    #: The trigger price on a stop-type order. ``None`` on an order that has
    #: none, following ``price``'s convention rather than carrying the
    #: exchange's ``"0.00000000"`` into the domain as a real zero.
    stop_price: Money | None = None
    #: Which order list this order belongs to, or ``None`` when it belongs to
    #: none. The exchange spells "no list" as ``-1``; that is a sentinel, not a
    #: list identity, and it is not carried into the domain.
    order_list_id: str | None = None


class OtocoOrderListRequest(_Frozen):
    """An entry with both protective legs: Q-C section 2's ``stop + TP`` row.

    **Sixteen wire parameters, five domain facts, and the compression is the
    point.** Section 3's OTOCO set spells one quantity twice
    (``workingQuantity`` and ``pendingQuantity``), fixes six values that are
    design constants rather than caller decisions (``workingType=LIMIT``,
    ``workingSide=BUY``, ``workingTimeInForce=FOK``, ``pendingSide=SELL``,
    ``pendingAboveType=TAKE_PROFIT``, ``pendingBelowType=STOP_LOSS``), and
    carries four client order IDs that section 6 makes *derivable*. None of
    those is a fact about the trade, so none is a field here. A domain type
    holding ``pendingAboveStopPrice`` under that name would have leaked the wire
    inward; the mapper owns the spelling.

    **The four forbidden fields are unrepresentable, not rejected.**
    ``pendingAbovePrice``, ``pendingAboveTimeInForce``, ``pendingBelowPrice``
    and ``pendingBelowTimeInForce`` each yield ``-1106``. Both protective legs
    are stop-market, so each carries exactly **one** price here and there is no
    second price field to become a limit; and this type has **no** time-in-force
    field at all. A mapper enumerating these fields has nothing to emit them
    from -- which is stronger than a check, because a check can be deleted.

    **Two types rather than one with an optional take-profit.** Section 2 calls
    the arity branch irreducible, and it dispatches to a different endpoint, so
    the shape is a *type* distinction. An optional field would push that branch
    into every consumer and make "OTOCO with no take-profit" representable --
    a request the venue has no endpoint for.

    They do not share a base. The shared part is five field declarations, not
    logic: the invariants differ, and a public base in the domain layer is a
    decision `CLAUDE.md` records as deliberately deferred.
    """

    symbol: str
    quantity: Money
    #: The working leg's price -- a derived marketable limit, not the bar close.
    entry_limit: Money
    #: The below leg's trigger. Below ``entry_limit`` for a long.
    stop_price: Money
    #: The above leg's trigger. Above ``entry_limit`` for a long.
    take_profit: Money
    #: Identity seed, with :attr:`generation`. Section 6 derives all four client
    #: order IDs from ``(symbol, entry_bar_time, generation, leg)``, so carrying
    #: the IDs themselves would put four wire strings in the domain and create a
    #: second source of truth for something guaranteed derivable.
    entry_bar_time: datetime
    #: Bounded below only. The 0..99 ceiling is derived from the venue's
    #: 36-character client-order-ID limit and lives in ``exchange/ids.py``;
    #: ``core/`` must not encode a venue constraint. A request above it
    #: constructs and fails at ID generation, at the boundary that owns it.
    generation: int = Field(0, ge=0)
    #: **M5o P170 (H4, R-OI (2)): WHAT THE PROTECTIVE LEGS REST FOR, when it is less than the
    #: entry.** The venue deducts a BUY's commission from the base asset received, so the account
    #: holds less than was bought and a leg sized to the whole entry would ask to sell base that
    #: is not there. ``None`` means the legs are placed for the whole :attr:`quantity`, as every
    #: request before this field was, and it is a real state rather than a missing value; a
    #: caller that nets the quantity passes ``floor_to_step(quantity x (1 - rate))``. Refused
    #: unless ``0 < protective_quantity <= quantity``: a leg cannot rest for more than was bought.
    protective_quantity: Money | None = None

    @model_validator(mode="after")
    def _check_invariants(self) -> OtocoOrderListRequest:
        _check_order_list_entry(self.quantity, self.entry_limit, self.entry_bar_time)
        _check_protective_quantity(self.quantity, self.protective_quantity)
        if self.stop_price <= 0:
            raise ValueError(f"stop_price must be > 0, got {self.stop_price}")
        if self.take_profit <= 0:
            raise ValueError(f"take_profit must be > 0, got {self.take_profit}")
        # The ORDERING is what makes the leg assignment unfakeable. Swap the two
        # and the mapper would place the stop above and the target below --
        # accepted by the venue, and the position would be closed at a loss the
        # moment it moved in our favour.
        if self.stop_price >= self.entry_limit:
            raise ValueError(
                f"stop_price {self.stop_price} is not below entry_limit "
                f"{self.entry_limit}; a long's stop is the BELOW leg"
            )
        if self.take_profit <= self.entry_limit:
            raise ValueError(
                f"take_profit {self.take_profit} is not above entry_limit "
                f"{self.entry_limit}; a long's target is the ABOVE leg"
            )
        return self


class OtoOrderListRequest(_Frozen):
    """An entry with a stop and no target: Q-C section 2's ``stop only`` row.

    Thirteen wire parameters, four domain facts. Identical to
    :class:`OtocoOrderListRequest` minus the above leg -- and note the wire
    spelling differs by more than that omission: section 3's OTO set uses the
    plain ``pending*`` prefix where OTOCO uses ``pendingAbove*``/
    ``pendingBelow*``. That difference is the mapper's to know; nothing here
    mirrors it.

    The ``TP only`` row of section 2's table has no type because it is refused
    at config load, and the ``neither`` row has none because it stays a plain
    :class:`OrderRequest` -- M5a gave that type ``time_in_force`` precisely so a
    working ``LIMIT`` leg could ask for ``FOK`` itself.
    """

    symbol: str
    quantity: Money
    entry_limit: Money
    #: The pending leg's trigger. Below ``entry_limit`` for a long.
    stop_price: Money
    #: See :attr:`OtocoOrderListRequest.entry_bar_time`.
    entry_bar_time: datetime
    generation: int = Field(0, ge=0)
    #: See :attr:`OtocoOrderListRequest.protective_quantity`.
    protective_quantity: Money | None = None

    @model_validator(mode="after")
    def _check_invariants(self) -> OtoOrderListRequest:
        _check_order_list_entry(self.quantity, self.entry_limit, self.entry_bar_time)
        _check_protective_quantity(self.quantity, self.protective_quantity)
        if self.stop_price <= 0:
            raise ValueError(f"stop_price must be > 0, got {self.stop_price}")
        if self.stop_price >= self.entry_limit:
            raise ValueError(
                f"stop_price {self.stop_price} is not below entry_limit "
                f"{self.entry_limit}; a long's stop is the BELOW leg"
            )
        return self


class OcoOrderListRequest(_Frozen):
    """A protective pair on its own: below stop, above target, no entry leg (M5o P171, R-OI-1 (6)).

    *"Held below protective: cancel the OCO and place a new one sized to held with the next
    generation's client ids."* An entry whose base commission took the account below the quantity
    its protective legs rest for must be re-protected for what is HELD, and the entry has already
    filled, so there is no working leg to attach to: a plain OCO.

    **THE WIRE IS UNMEASURED.** The P170 probe authorised one venue write, the OTOCO, and nothing
    has ever placed this shape. :func:`~trading_bot.exchange.models.oco_request_to_params` is
    written against the documented ``POST /api/v3/orderList/oco`` parameter set and tested against
    scripted clients. A venue that refuses it fails safe: the caller's fallback is a ``MARKET``
    sell of what is held.

    Identity is the same ``(symbol, entry_bar_time, generation, leg)`` seed as the OTOCO's, with
    the working leg unused: the legs keep their ``STOP_LOSS`` and ``TAKE_PROFIT`` names at the
    next generation, so one id scheme names every protective order a position ever had.
    """

    symbol: str
    #: What the legs rest for: the held quantity, already step-aligned by its derivation.
    quantity: Money
    #: The below leg's trigger.
    stop_price: Money
    #: The above leg's trigger; an OCO has both, and a stop-only position re-places a single stop.
    take_profit: Money
    entry_bar_time: datetime
    #: The generation these legs are named under: at least 1, because generation 0 is the list the
    #: entry placed and a re-place under it would collide with that list's cancelled legs.
    generation: int = Field(1, ge=1)

    @model_validator(mode="after")
    def _check_invariants(self) -> OcoOrderListRequest:
        if self.quantity <= 0:
            raise ValueError(f"quantity must be > 0, got {self.quantity}")
        if self.stop_price <= 0:
            raise ValueError(f"stop_price must be > 0, got {self.stop_price}")
        if self.take_profit <= self.stop_price:
            raise ValueError(
                f"take_profit {self.take_profit} is not above stop_price {self.stop_price}; "
                "a long's target is the ABOVE leg and its stop the BELOW leg"
            )
        if self.entry_bar_time.tzinfo is None or self.entry_bar_time.utcoffset() is None:
            raise ValueError(
                f"entry_bar_time must be timezone-aware, got naive {self.entry_bar_time!r}"
            )
        return self


def _check_order_list_entry(quantity: Money, entry_limit: Money, entry_bar_time: datetime) -> None:
    """The working-leg invariants both order-list shapes share.

    A free function rather than a shared base class: what the two types have in
    common is these three checks, and factoring the *logic* leaves the field
    declarations readable top-to-bottom in each type.
    """
    if quantity <= 0:
        raise ValueError(f"quantity must be > 0, got {quantity}")
    if entry_limit <= 0:
        raise ValueError(f"entry_limit must be > 0, got {entry_limit}")
    # This field's whole purpose is to seed a RESTART-STABLE identity. A naive
    # value would be read as local time and shift the millisecond segment by the
    # host's offset, so the same bar would derive a different ID on a different
    # machine -- and the recovery path's premise is that it does not.
    if entry_bar_time.tzinfo is None or entry_bar_time.tzinfo.utcoffset(entry_bar_time) is None:
        raise ValueError(f"entry_bar_time must be timezone-aware, got naive {entry_bar_time!r}")


def _check_protective_quantity(quantity: Money, protective_quantity: Money | None) -> None:
    """``None`` (the legs rest for the whole quantity), or a quantity in ``(0, quantity]``."""
    if protective_quantity is None:
        return
    if protective_quantity <= 0:
        raise ValueError(f"protective_quantity must be > 0, got {protective_quantity}")
    if protective_quantity > quantity:
        raise ValueError(
            f"protective_quantity {protective_quantity} exceeds quantity {quantity}; a protective "
            "leg cannot rest for more than the entry bought"
        )


class OrderListEntry(_Frozen):
    """One leg as a ``v3_get_order_list`` read-back reports it: an identity only.

    **Three fields, because the endpoint returns three** -- MEASURED against a
    captured payload: ``{"symbol", "orderId", "clientOrderId"}`` and nothing
    else. No status, no quantity, no price. Q-C section 7's compare set
    (``status``, ``executedQty``, ``origQty``, legally-sendable prices) is
    therefore **not obtainable from a list read-back at all**; it needs a
    per-order query per leg.

    **It does not compete with :class:`~trading_bot.exchange.ids.
    ClientOrderIdParts`, and the rule that keeps it from doing so is that it
    carries the RAW ``client_order_id`` string and none of the parsed fields.**
    The two answer different questions: ``ClientOrderIdParts`` decomposes an ID
    *we generated* into ``(symbol, entry_bar_time, generation, leg)``; this
    records what the *venue* reports. You get the first by parsing the second.
    Duplicating ``leg`` or ``generation`` here would create a second source of
    truth for a fact the ID already carries.
    """

    symbol: str
    order_id: str
    client_order_id: str


class OrderList(_Frozen):
    """An order list as the ``v3_get_order_list`` read-back reports it.

    **Scoped to the READ-BACK, deliberately.** The placement response is a
    different shape and its leg array is UNMEASURED -- ``orderReports`` is a
    measured *absence* from this endpoint and an assumption about that one. The
    two are not unified here on the strength of a guess; a placement-response
    mapper is separate work behind a separate measurement.

    **What is carried is what Q-C section 7 compares**, and the omissions are
    decisions rather than gaps.

    ``contingencyType`` is **deliberately absent.** It reads ``"OTO"`` on every
    payload of *both* shapes and never once ``"OTOCO"`` (MEASURED), so its only
    measured property is that it is uninformative -- and a consumer that
    switched on it would read every OTOCO list as an OTO, seeing two legs where
    three exist. Section 7 fixes shape identification to **leg count or our own
    IDs**, and the leg suffix in a ``tb1-`` ID is what makes the second
    available. Carrying a field whose only use is a wrong one is an invitation;
    leaving it out makes the misuse unrepresentable.

    ``price`` and ``timeInForce`` on a stop-market leg are excluded from
    comparison for a different reason and are still present on :class:`Order`:
    section 3 forbids *sending* them, so the values returned are the venue's own
    defaults and there is nothing of ours to compare them against. That is a
    rule for whoever compares, not a reason to drop fields from the leg model.
    """

    order_list_id: str
    symbol: str
    #: **``None`` carries no meaning.** The placement response returns this as
    #: ``null`` deterministically when a list terminates in the same call, while
    #: the leg IDs in that same payload are correct (MEASURED, T1). Absence is a
    #: property of the response shape, not of the list -- which costs nothing,
    #: because the value is derived from seeds and we always know what we sent.
    list_client_order_id: str | None = None
    #: Carried as text, not an enum. Measured members exist (``EXEC_STARTED``,
    #: ``ALL_DONE``, ``EXECUTING``) but the full set is not established, and
    #: nothing branches on them yet -- so an enum here would ship members
    #: without writers and a default direction nobody had chosen.
    list_status_type: str | None = None
    list_order_status: str | None = None
    #: A tuple, because this model is frozen and a list would not be. Empty is a
    #: real state -- a payload with no leg array -- but on the measured read-back
    #: shape it is NOT the normal case: a captured three-leg list maps to three
    #: entries, and zero from a payload that has legs is the M5d-053 defect.
    orders: tuple[OrderListEntry, ...] = ()


class Fee(_Frozen):
    """A charge and the asset it is charged in, inseparable by construction.

    **THE PAIRING IS THE POINT, AND IT IS STRUCTURAL RATHER THAN DOCUMENTED.**
    ``CLAUDE.md`` rules that a money figure crosses a domain boundary only as an
    amount paired with its asset, never as a bare ``Decimal``, because
    ``Decimal`` encodes precision and not denomination -- subtracting a BNB fee
    from a USDT total succeeds silently and writes a plausible wrong number.
    Both fields are required with no default, so a charge whose denomination is
    unknown cannot be constructed at all.

    **``asset`` REFUSES THE EMPTY STRING, and that closes the loophole the
    other half would otherwise leave open.** A ``Fee`` carrying ``asset=""``
    satisfies "both fields present" while denominating nothing, which is
    precisely what the defaulted ``fee_asset`` it replaces did.

    **It is a ``str`` and NOT an enum, deliberately.** The venue chooses the
    commission asset, and MEASURED against a capture of 306 fills it uses at
    least two on one symbol. An enum would make an asset this tree has not seen
    unrepresentable, forcing a mapper to guess or drop it -- and what a fee is
    denominated in is the venue's fact to report, not ours to enumerate.

    **WHAT IT DOES NOT DO, said so it is not over-read.** It cannot check that
    its asset is the RIGHT one for a given subtraction. Enforcing
    ``fee.asset == quote_asset``, or routing through a converter, is a LEDGER
    obligation at the booking site. This type makes the denomination impossible
    to LOSE; it cannot make it impossible to misuse.
    """

    amount: Money
    asset: str = Field(min_length=1)


class CommissionRate(_Frozen):
    """The venue's taker commission rate for a symbol, as a fraction, and where it was read from.

    **M5o P170 (H4, R-OI (1)).** ``taker`` is the TOTAL taker rate: for the per-symbol endpoint the
    sum of the standard, tax and special taker rates, and for the account endpoint its
    ``commissionRates.taker``. It is a PREDICTION of the fee a taker fill will be charged, and the
    settled fill's own fee is the authority (R-OI (3), (6)): the BNB-discount object is therefore
    not applied here. It is a ``Money`` field because it is multiplied by money and the float guard
    must refuse it, and it is refused unless ``0 <= taker < 1``: a rate of one or more makes
    ``1 - rate`` non-positive, so netting a quantity by it would size a leg at nothing or below.

    ``symbol`` is ``None`` for the account endpoint, which answers for the account and not for a
    pair; the reader attaches the symbol it was asked about. Zero is a real answer: every rate on
    Testnet is ``0.00000000`` (``docs/RUN_LEDGER.md`` section 120).
    """

    symbol: str | None
    taker: Money
    source: CommissionSource

    @model_validator(mode="after")
    def _check_rate(self) -> CommissionRate:
        if not (Decimal(0) <= self.taker < Decimal(1)):
            raise ValueError(f"a commission rate must satisfy 0 <= rate < 1, got {self.taker}")
        return self


class Trade(_Frozen):
    """One venue fill, in domain terms. The port's unit of executed business.

    **ONE FILL, NOT ONE ORDER, AND THE MEASUREMENT DECIDED IT.** MEASURED
    against a capture whose SHA-256 is
    ``111d1c15a3c5fff56148f172bfbcbec85baf5aabe2128f34fb622cafe5463970``:
    11 of 215 distinct order ids carry more than one fill and the worst carries
    23 across 21 distinct prices. An aggregate would have to publish a weighted
    average price, and ``quote_quantity / quantity`` reaches the 28-digit
    context precision on 10 of those 11 -- a non-terminating division, silently
    rounded. Carrying fills whole means no division happens here at all, and
    any aggregate stays derivable by whoever owns the ledger.

    **``quote_quantity`` IS GROUND TRUTH AND ``price`` IS THE LOSSY ONE**, the
    same ordering :attr:`Order.filled_quote_quantity` and
    ``Portfolio.close_position`` already document. Both are carried exactly as
    the venue sent them, so neither is re-derived from the other.

    **``fee`` IS REQUIRED AND HAS NO DEFAULT.** It replaces a defaulted
    ``fee: Money = Decimal(0)`` beside a defaulted ``fee_asset: str = ""`` --
    two fields that had to agree, each able to drift and each able to default
    to a value that denominates nothing. ``CLAUDE.md`` forbids
    ``fee=Decimal(0)`` as an interim stub by name; collapsing the pair into
    :class:`Fee` makes the stub unrepresentable rather than merely discouraged.

    **``filled_at`` IS THE VENUE'S MATCHING-ENGINE TIME AND HAS NO DEFAULT.**
    It is ``myTrades.time``. The field it replaces defaulted to the LOCAL
    clock, which substitutes our instant for the venue's on a field whose whole
    value is that it is the venue's -- and does it plausibly, which is worse
    than doing it obviously. It is deliberately NOT named ``venue_time``: R3
    rules that name onto an ORDER RECORD's lifecycle timestamp, which is a
    different figure, and reusing it here would attach a name this tree has
    already ruled misleading to the one value it would be right about.

    ``order_list_id`` is ``None`` for a fill belonging to no list -- the wire's
    ``-1`` is a sentinel, not an identity.
    """

    trade_id: str
    order_id: str
    symbol: str
    side: OrderSide
    quantity: Money
    price: Money
    quote_quantity: Money
    fee: Fee
    filled_at: datetime
    order_list_id: str | None = None
    is_maker: bool = False


class ExitSettlement(_Frozen):
    """One exit order's fills, settled by the ledger: fee, quote total, quantity, time.

    **THE LEDGER AGGREGATES; THE PORT DOES NOT.** ``get_my_trades`` returns one
    :class:`Trade` per fill, and
    :func:`~trading_bot.core.portfolio.settle_exit` builds this from an order's
    fills by SUMMING -- no division, so every figure here is exact.

    ``fee`` is always in the quote asset: ``settle_exit`` refuses anything else,
    because there is no converter. ``filled_at`` is the LATEST ``myTrades.time``
    among the fills, the venue's matching-engine time -- the true fill time
    ``ExitFill.order_created_at`` is not.
    """

    order_id: str
    fee: Fee
    quote_quantity: Money
    quantity: Money
    filled_at: datetime
    fill_count: int = Field(ge=1)


class EntrySettlement(_Frozen):
    """One entry order's fills, settled: quantity, quote total, unit price and commissions.

    **THE ENTRY TWIN OF** :class:`ExitSettlement`, built by
    ``execution.settlement.derive_entry_settlement`` from the order's fills by
    SUMMING, and the type the P160 owner rulings R-OC and R-OE call for: every
    commission is recorded exactly, **each amount paired with its asset**, and
    never as a bare ``Decimal``. The money rule's denomination invariant is why
    :attr:`fees` is a tuple of :class:`Fee` and not a number.

    **``quote_quantity`` IS THE FIGURE A BOOKING USES and ``price`` is the
    quotient**, as on :class:`Trade`: the VWAP is ``quote_quantity / quantity``
    under a 28-digit context, rounded half-even, and says so. It is carried
    because ``Position.entry_fill_price`` is a unit price, and it is lossy at the
    28th digit for a non-terminating division; the exact quote total is what
    ``Portfolio.close_position`` subtracts.

    **``fees`` HOLDS ONE** :class:`Fee` **PER ASSET, SORTED BY ASSET**, summed over
    the fills by addition. A commission of zero is recorded as a zero in its
    asset (``0E-8 BTC``): the denomination is measured even when the amount is
    not, which is all Testnet can show (``docs/RUN_LEDGER.md`` section 84).

    **``unmeasured_fee_assets`` IS R-OC's MARK.** The assets among :attr:`fees`
    that are neither the symbol's base asset nor its quote asset. A non-empty
    tuple says this trade's net P&L is UNMEASURED: nothing here converts a
    commission in a third asset, and nothing subtracts one. The mark is derived
    from the fees and the two named assets, so it cannot disagree with them.

    **A BASE-ASSET COMMISSION IS NOT DEDUCTED FROM QUOTE P&L HERE OR ANYWHERE**
    (R-OE): it is reflected through the netted quantity, which is H4's.
    """

    order_id: str
    quantity: Money
    quote_quantity: Money
    price: Money
    fees: tuple[Fee, ...]
    unmeasured_fee_assets: tuple[str, ...] = ()
    filled_at: datetime
    fill_count: int = Field(ge=1)


class HeldExit(_Frozen):
    """An exit that FILLED and that this ledger cannot book, as ONE value. R2.

    Built by :func:`~trading_bot.core.portfolio.held_exit` from the fills
    ``settle_exit`` refused terminally: a fee in an asset other than the quote
    asset, or a fill that is not a sell. Waiting changes neither.

    **NEVER STORED ON A POSITION.** The mark is ``Position.settlement_hold``, a
    ``bool``, by the project owner's ruling PIN-1. This value exists so the one
    CRITICAL the hold emits is rendered from one object, and so every amount in
    it stays paired with its asset -- never a bare ``Decimal``.
    """

    order_id: str
    #: WHICH terminal refusal. Taken from the exception's TYPE, never
    #: re-derived from the fills, so ``settle_exit`` stays the single
    #: discriminator.
    cause: Literal["foreign_fee_asset", "non_sell_fill"]
    #: ``str(exc)``, as ``settle_exit`` worded it.
    reason: str = Field(min_length=1)
    #: What the venue charged across the order's fills, summed PER ASSET --
    #: amount paired with asset. Never empty: an empty fill list raises
    #: ``FeeFillsIncompleteError`` before it can reach here.
    fees: tuple[Fee, ...] = Field(min_length=1)


class SaleSettlement(_Frozen):
    """What reading a sale's own fills established: the fee, the fill time and the fill count. R-OG-1.

    **PRESENT ONLY ONCE THE SALE LEG IS MEASURED.** The fee is a :class:`Fee`, amount with
    asset, never a bare ``Decimal``; the quote total is NOT here, because it is the
    venue's own when the venue gave one and is carried on the booking beside its source.
    """

    fee: Fee
    filled_at: datetime
    fill_count: int = Field(ge=1)


class OrphanSale(_Frozen):
    """A filled SELL of ours that no record accounts for. R-OG-1 (b).

    What the venue said about the order, so an operator can enter the trade by hand: the
    symbol, the sale's venue order id and our client id, the executed quantity, the venue's
    quote total when it gave one, and the order's time. It is handed to the composition
    root, which persists it as an ``OrphanSaleRecord`` and holds it for the operator; the
    ledger is NOT touched, because a sale with no position has no cost basis to book
    against.
    """

    symbol: str
    order_id: str
    client_order_id: str
    quantity: Money
    quote_total: Money | None
    order_time: datetime


class FeeBlock(_Frozen):
    """A symbol whose entries are blocked because a fill was charged in a third asset. R-OI (6).

    *"The authority on fee mode is the settled fill's fee asset: the first third-asset fee blocks
    new entries on that symbol with one CRITICAL until the owner resolves the account setting."*
    ``asset`` is the fee's asset (BNB when the account pays commission in it) and
    ``entry_bar_time`` the bar of the entry whose settlement carried it, which is the best
    restart-stable instant the domain has (``Portfolio`` never reads a clock). **PERSISTED**
    (schema 12) and released only by the operator, so a restart cannot quietly clear it.
    """

    asset: str
    entry_bar_time: datetime


class DustClose(_Frozen):
    """A remainder the bot closed as DUST, handed to the composition root to be persisted. R-OH-1 (5).

    The position is deleted by the close and the store keeps no trade history, so this is the
    only durable record that base was left behind: the symbol and the entry bar that name the
    position, the ``quantity`` left unsold, the ``reason`` (the filter that made it dust), the
    ``realised`` figure the close booked (the exact remainder of the entry cost, negated) and
    when. H4's reconciliation of the account's base against the bot's records reads the list.
    """

    symbol: str
    entry_bar_time: datetime
    quantity: Money = Field(gt=0)
    reason: str
    realised: Money
    closed_at: datetime


class PendingPart(_Frozen):
    """One executed PART of a position's exit whose REALISED figure waits for the entry cost. R-OH-2 (1).

    **M5o P168 (H5c).** The owner's ruling: *"A part whose entry cost is unknown becomes a pending
    part-booking carrying the leg's fills; the remainder sale proceeds; the booking completes when
    the entry settles."* The part's cash and quantity are booked at once (the balance rose, and the
    remainder is what is left to sell); what waits is the share of the entry cost it is set
    against, which needs the cost. It carries the fills' own figures: the venue order id, the
    quantity executed and the NET proceeds (the total less the fee), so completing it later needs
    nothing the venue would have to be asked again. **PERSISTED** (schema 8): a restart that
    forgot one would drop a sold part from the books.
    """

    order_id: str
    quantity: Money = Field(gt=0)
    net_quote: Money = Field(gt=0)


class PendingBooking(_Frozen):
    """A SALE that happened and has not been booked, because a leg of it is not measured. R-OG, R-OG-1.

    **A BOOKING HAS TWO LEGS AND IS BOOKED ONLY WHEN BOTH ARE MEASURED.** The ENTRY leg is
    the position's cost basis, whose state lives where H1 put it, on
    ``Position.entry_settlement``, and whose order is addressed by its derivable client id
    (Q-C section 6) and so is not stored here. The SALE leg is this record's ``settlement``:
    ``None`` while the sale's own fills have not been read, a :class:`SaleSettlement` once
    they have. The sale's venue order id and executed quantity are known from the moment the
    sell answered, which is why a sale whose fills are unreadable can still be recorded
    (R-OG-1 (a)) instead of dropped.

    **``quote_total`` AND ``total_source`` ARE BOTH PRESENT OR BOTH ABSENT**, and say what the
    ledger will credit and whose figure it is, exactly as the booking line does: ``"venue"``
    is the order's ``cummulativeQuoteQty``, ``"fills"`` is the sum of its fills'
    ``quote_quantity``, taken only when the venue gave none. A measured settlement always has
    a total. Nothing is a quotient and nothing is a bare ``Decimal``.

    ``Portfolio.complete_sale_settlement`` is the one writer of the sale leg and
    ``Portfolio.complete_pending_booking`` books through ``close_position`` once both legs
    are measured; until then the position stays in the portfolio, counted, with ``UNKNOWN``
    protection, so entries are refused while a booking is owed. **PERSISTED** (schema 5), because
    a restart must not forget that a sale is unbooked.
    """

    #: The SALE's venue order id.
    order_id: str
    quantity: Money
    quote_total: Money | None = None
    total_source: Literal["venue", "fills"] | None = None
    #: The sale leg's measurement, or ``None`` while its fills have not been read.
    settlement: SaleSettlement | None = None
    #: The sell order's creation time, or ``None`` when the order read did not carry
    #: one. Carried for the booking line, not for the arithmetic.
    order_created_at: datetime | None = None

    @model_validator(mode="after")
    def _check_legs(self) -> PendingBooking:
        if (self.quote_total is None) != (self.total_source is None):
            raise ValueError("a booking carries a quote total and its source together, or neither")
        if self.settlement is not None and self.quote_total is None:
            raise ValueError("a measured sale carries the quote total it will be booked at")
        return self

    @property
    def measured(self) -> bool:
        """Whether the SALE leg is measured (its fills were read)."""
        return self.settlement is not None

    @property
    def fee(self) -> Fee:
        """The sale's fee. **Raises** while the sale leg is not measured."""
        return self._measured().fee

    @property
    def filled_at(self) -> datetime:
        """The sale's fill time. **Raises** while the sale leg is not measured."""
        return self._measured().filled_at

    @property
    def fill_count(self) -> int:
        """How many fills the sale had. **Raises** while the sale leg is not measured."""
        return self._measured().fill_count

    def figures(self) -> tuple[Decimal, Literal["venue", "fills"]]:
        """The quote total and its source. **Raises** while neither is known."""
        if self.quote_total is None or self.total_source is None:
            raise ValueError(f"the sale {self.order_id} has no quote total yet")
        return self.quote_total, self.total_source

    def _measured(self) -> SaleSettlement:
        if self.settlement is None:
            raise ValueError(f"the sale {self.order_id} is not measured yet")
        return self.settlement


class Position(BaseModel):
    """An open position and its protective levels. Mutable by design.

    ``validate_assignment`` is what makes the ``Money`` guard survive that
    mutability. Pydantic validates at construction only unless asked otherwise,
    so without it ``position.trailing_stop = 98.5`` stores a binary ``float`` in
    a ``Money`` field -- silently, and on the one model in the domain that is
    written to on every bar. The trailing stop is advanced from a NumPy-derived
    world, which is exactly the leak path ``_reject_float`` exists to close, so
    the guard has to cover the write and not just the birth.

    Note for anyone adding a cross-field validator here: with
    ``validate_assignment`` on, a ``model_validator(mode="after")`` re-runs on
    *every* assignment. ``RiskManager.advance_trailing_stop`` writes
    ``highest_price`` and ``trailing_stop`` in two separate statements, so such a
    validator would see the intermediate state between them. The fix is to
    collapse those writes into **one method on this class**, so the invariant
    holds at every point an outside caller can observe. Do *not* weaken the
    validator to tolerate partial state: an invariant that accepts the halfway
    position is not an invariant, and it would silently accept a trailing stop
    that had genuinely drifted away from its high-water mark.

    **Two timestamps, and they answer different questions.** ``opened_at`` is
    wall-clock: when this process created the object. ``entry_bar_time`` is the
    close time of the bar the entry was decided on, and it is what seeds a
    deterministic client order ID -- so it must survive a restart, which
    ``opened_at`` does not. Neither replaces the other.
    """

    model_config = ConfigDict(validate_assignment=True)

    symbol: str
    side: PositionSide
    quantity: Money
    #: What was REQUESTED: the marketable limit sent to the venue. **Not what
    #: the entry filled at** -- see :attr:`entry_fill_price`. Kept unchanged
    #: because the protective geometry was derived from it: a stop is below
    #: THIS number and a target above it, and the validators on
    #: :class:`ProtectiveLevels` check exactly that.
    entry_price: Money
    #: What the entry ACTUALLY filled at, or ``None``.
    #:
    #: **P&L is computed against this -- or, for a booked exit, against
    #: :attr:`entry_quote_total` when that is present -- and never against
    #: :attr:`entry_price`.** MEASURED: the requested limit over-stated the
    #: true fill by 76.65 and 2.09 per unit on the two positions of
    #: 2026-09-02 -- 1.81 and 1.59 USDT of cost the account never paid.
    #: Booking against the request would write that distortion into a durable
    #: ledger, where it is afterwards indistinguishable from a correct figure.
    #:
    #: **``None`` IS THREE DIFFERENT FACTS SHARING ONE VALUE, and a reader
    #: must not collapse them:**
    #:
    #: 1. **The query failed** -- a timeout, a transport error, or the venue
    #:    not answering. The entry may well have filled; we do not know at
    #:    what.
    #: 2. **The leg reported no fill** -- the working leg is ``LIMIT``+``FOK``,
    #:    so it either filled at once or expired. An expired one leaves a
    #:    position that should not exist; see the note at
    #:    ``OrderExecutor._open_position``.
    #: 3. **Nothing ever queried** -- a construction site that takes the
    #:    default. Every fixture, and every position built before the query
    #:    existed.
    #:
    #: They are not distinguished here and this field cannot distinguish
    #: them. What they share is the only thing a consumer may act on: **the
    #: cost basis is unknown**, so :meth:`unrealized_pnl` raises rather than
    #: substituting a number. Telling them apart needs the log line at the
    #: site that failed.
    entry_fill_price: Money | None = None
    #: **THE VENUE'S OWN QUOTE TOTAL FOR THE ENTRY** -- Binance's
    #: ``cummulativeQuoteQty`` for the working leg, as ``Order.filled_quote_quantity``
    #: carries it -- or ``None``. P-3h, the owner's P92-6.
    #:
    #: **Realised P&L is computed against THIS when it is present**, as
    #: ``exit total - entry total - exit fee``, and against
    #: ``entry_fill_price x quantity`` only when it is absent. The price is a
    #: QUOTIENT this codebase divided (``cummulativeQuoteQty / executedQty``),
    #: and an entry that filled across several price levels yields a 28-digit
    #: one: MEASURED, four bookings carried exponent -24 for exactly that
    #: reason, and the exponent then sticks to every running total
    #: ``Decimal`` addition touches (``M5l-209``, ``M5l-210``). The total is
    #: exact, so nothing is divided and nothing re-multiplied.
    #:
    #: **MEMORY ONLY, and recorded nowhere** -- the owner's R2 (P-3k) and the
    #: Q12 record in ``docs/NEXT_MILESTONE.md``: *"P-3h's entry quote total: a
    #: memory-only field on Position, set by the dispatch GET and the boot
    #: GET."* It is not in ``store.PositionRecord``; boot re-fetches it with the
    #: same GET that supplies :attr:`entry_fill_price`.
    #:
    #: **In production a price implies a total** (``to_order`` derives the one
    #: from the other), so ``None`` beside a present price is a position built
    #: without one -- a fixture, or a restored record whose GET gave none --
    #: and booking then takes the quotient, exactly as before this field.
    entry_quote_total: Money | None = None
    #: **M5o H1: whether this entry's fills have been read back.**
    #: :attr:`~EntrySettlementState.PENDING_SETTLEMENT` means the entry filled and
    #: the bounded retries could not read its fills, so :attr:`entry_fill_price`
    #: and :attr:`entry_quote_total` are ``None`` for that reason and not another;
    #: the reconciliation driver retries each pass and
    #: ``Portfolio.complete_entry_settlement`` is the one writer of the transition
    #: back. **The default is** :attr:`~EntrySettlementState.SETTLED`, the
    #: expensive direction in principle, for the reason written on the enum.
    #: **PERSISTED** (schema 3), unlike the two fields above it, because a
    #: restart must not forget that a settlement is still owed.
    entry_settlement: EntrySettlementState = EntrySettlementState.SETTLED
    #: How many settlement attempts have FAILED to read this entry's fills, by the
    #: executor's bounded retries and by every reconciliation pass since. Recorded
    #: so an operator can see it; at ``SETTLEMENT_RETRY_LIMIT`` the driver stops
    #: retrying and says so once at CRITICAL. **PERSISTED** (schema 3).
    entry_settlement_attempts: int = Field(default=0, ge=0)
    #: **THE AMOUNT THIS POSITION'S OPEN DEBIT WAS ESTIMATED AT, or ``None``.** Set
    #: only when ``_open_position`` debited the requested limit because the fill
    #: was unknown. ``Portfolio.complete_entry_settlement`` credits back the
    #: difference from the real quote total and clears it. **MEMORY ONLY**: a
    #: restored position was never debited -- the boot seeds ``free_quote`` from
    #: the venue, which already reflects what left the account -- so it carries
    #: ``None`` and a late settlement corrects nothing.
    entry_debit_estimate: Money | None = None
    #: **EVERY COMMISSION THIS ENTRY PAID, EACH AMOUNT BESIDE ITS ASSET (H3, R-OE), or ``None``.**
    #: Set from the entry's settlement (``EntrySettlement.fees``), at open when the fills were
    #: read and by ``Portfolio.complete_entry_settlement`` when they were read late. **``None`` IS
    #: AN EXPLICIT ABSENCE, NOT A ZERO**: the fees were never recorded (a position opened before
    #: this field, or restored from a record that predates it), and the position books GROSS of
    #: its entry fee, saying so on the booking line. An empty tuple would assert there was no
    #: commission, which is a measured fact only when the settlement measured it. Under R-OE a
    #: quote-asset fee is added to the entry cost (so realised P&L and the daily-loss input
    #: include it); a base-asset fee changes no figure here (it is H4's, through the netted
    #: quantity); a third-asset fee changes none and marks the trade's net P&L UNMEASURED
    #: (R-OC). **PERSISTED** (schema 9).
    entry_fees: tuple[Fee, ...] | None = None
    #: Close time of the bar this entry was decided on. Deterministic across a
    #: restart, unlike :attr:`opened_at`, which is why it -- not ``opened_at``
    #: -- seeds a derivable client order ID.
    entry_bar_time: datetime
    #: What is known about this position's protective orders. **Required and
    #: non-nullable on purpose:** the tempting default asserts "no protection is
    #: expected here", which switches the divergence detector off for this
    #: position, and a site that forgot the field would be one the reconciler
    #: had been told to ignore -- instructed by nobody.
    protection: ProtectionState
    #: Wall-clock creation time of this object. Not restart-stable; see
    #: :attr:`entry_bar_time`.
    opened_at: datetime = Field(default_factory=_utcnow)
    #: **OUR derived ``listClientOrderId`` -- ``tb1-BTCUSDT-<ms>-0-L`` -- and
    #: NOT the exchange's own identity.** This line read *"the exchange's
    #: order-list identity"* until M5h and was false: both writers pass
    #: :attr:`OrderList.list_client_order_id`, which is the id WE computed from
    #: Q-C section 6's seeds and sent, and the venue never issues one.
    #:
    #: **The two identifier spaces are distinct and conflating them has already
    #: cost this project a live defect.** ``classify_protection`` compared this
    #: field against the venue's numeric ``orderListId`` and read every
    #: correctly protected position as ``DIVERGED`` -- 28 consecutive false
    #: verdicts in run 1, fixed at ``3970968``. Both are ``str | None`` there,
    #: so no type could see it. Here they cannot be confused by type either:
    #: this is ``str`` and :attr:`venue_order_list_id` is ``int``.
    order_list_id: str | None = None
    #: **THE VENUE'S OWN numeric ``orderListId``** -- ``255471`` in the first
    #: live run -- as distinct from :attr:`order_list_id` directly above.
    #:
    #: It exists because the cancel endpoint takes THIS one. ``DELETE
    #: /api/v3/orderList`` is addressed by ``orderListId``, so a close path
    #: holding only our derived id cannot cancel the list it is closing, and
    #: would have to spend an extra enumeration to find the number.
    #:
    #: ``int`` rather than ``str``, and the type is doing work: it makes the two
    #: spaces **structurally** unconfusable, where two ``str`` fields would sit
    #: side by side inviting exactly the substitution that produced run 1's
    #: defect. The adapter already round-trips the value through ``int`` when it
    #: addresses a list by number, so nothing is lost.
    #:
    #: **``None`` covers TWO DIFFERENT FACTS and a reader must not collapse
    #: them.** *No list was identified* -- the ``PLACED_LIVE`` branch found
    #: several matches or none live, so it takes neither id and both fields are
    #: ``None`` together. Or *the construction site supplied none* -- a test, or
    #: a future caller. What it never means is "the venue issued no id": every
    #: :class:`OrderList` carries one, because ``to_order_list`` reads
    #: ``orderListId`` as a required key.
    venue_order_list_id: int | None = None
    #: When this position was last read back from the exchange. ``None`` means
    #: never, which is what a freshly opened position reports until the first
    #: reconciliation pass reaches it.
    last_reconciled_at: datetime | None = None
    #: ``True`` once an exit of this position FILLED and was refused as
    #: terminally unbookable -- R2, named by the project owner's ruling PIN-1 --
    #: **or, from M5l P93 (P-3b), once its settlement failed to read in
    #: ``SETTLEMENT_RETRY_LIMIT`` reconciliation passes** (:attr:`failed_settlement_passes`).
    #: ``False`` is true of every position at birth: an exit cannot precede its
    #: position. Set once, by :meth:`hold_settlement`, and never cleared; the
    #: mark is in memory only, so a restart releases it.
    #: (ANNOTATED AT M5l P82, C32b-1: the MARK is still released, but the hold
    #: is not. A restart re-settles the exit from the venue's fills at boot and
    #: keeps a held record with no position, the symbol blocked -- Q5(b).)
    #:
    #: Read by ``reconcile_open_positions`` (ruling A: a held position is not
    #: reconciled) and by ``OrderExecutor`` (Site B's skip, and ruling B's
    #: guard on a further ``CLOSE``), and by NOTHING on the risk path. A held
    #: position stays counted in committed risk because its protection is
    #: untrusted, not because of this field.
    settlement_hold: bool = False
    #: **P-3b: how many reconciliation passes have FAILED to read this position's
    #: exit settlement.** A transport failure and an incomplete fill list both
    #: count (the owner's P92-2). At ``bookability.SETTLEMENT_RETRY_LIMIT`` the
    #: driver calls :meth:`hold_settlement` and says so at ``CRITICAL``.
    #:
    #: **MEMORY ONLY, and recorded nowhere** -- the owner's R2 (P-3k) and the
    #: Q12 record in ``docs/NEXT_MILESTONE.md``: *"P-3b's retry count lives in
    #: memory and resets on restart."* The driver stays stateless (M5e); the
    #: count is on the position, beside the hold it leads to. It is not in
    #: ``store.PositionRecord`` and a restored position starts at zero. **A
    #: restart is the hold's only retry**: boot re-settles an exit from the
    #: persisted record, books it if the fills now read, and otherwise refuses.
    failed_settlement_passes: int = Field(default=0, ge=0)
    #: **M5o H2 (R-OG): THE SALE OF THIS POSITION, when it happened and the position's
    #: cost basis was unknown.** ``None`` is every position that has not been sold, and
    #: every one that was sold with a basis (those book at once and are deleted). Set
    #: by ``Portfolio.record_pending_booking``, which also writes ``UNKNOWN`` protection;
    #: cleared only by ``Portfolio.complete_pending_booking``, which deletes the position.
    #: **PERSISTED** (schema 4). A position carrying one is NOT reconciled for protection
    #: (its legs are cancelled and its base is sold) and a further ``CLOSE`` for it is
    #: refused, because the sale already happened.
    pending_booking: PendingBooking | None = None
    #: **WHETHER THE PENDING SALE'S PROCEEDS ARE ALREADY IN** ``Portfolio.free_quote``.
    #: ``False`` for a sale made by THIS process: the balance was seeded before it, so
    #: the proceeds are credited when the booking completes, and until then the position's
    #: mark value stands in for them in equity. ``True`` only for a position RESTORED at
    #: boot with a pending booking: ``free_quote`` was seeded from the venue after the
    #: sale, so the proceeds are in it already, equity must NOT also count the position,
    #: and the booking must be LEDGER-ONLY (as ``book_restored_exit`` is). **MEMORY
    #: ONLY**, set by the boot and derived from "this record was restored", so it is
    #: never persisted and cannot go stale on disk.
    pending_booking_in_balance: bool = False
    #: **R-OG-1 (a): HOW MANY READS OF THE SALE'S OWN FILLS HAVE FAILED** since the sale was
    #: recorded, the sale leg's counterpart of :attr:`entry_settlement_attempts`. The two legs
    #: are counted apart so one leg's failures never spend the other's ceiling. **PERSISTED**
    #: (schema 5), and restarted at zero by the boot, which is the operator's retry.
    sale_settlement_attempts: int = Field(default=0, ge=0)
    #: **M5o H5 (R-OH): HOW MUCH OF THIS POSITION'S BASE HAS ALREADY BEEN SOLD, in parts.** A
    #: partly executed exit (a protective leg that expired short, the bot's own sale that
    #: filled in part) books the part that executed and leaves the rest held; ``quantity``
    #: falls by each part and this is what fell. ``Decimal(0)`` is every position that has
    #: not been partly exited, which is every position at birth. **Never negative, and
    #: always strictly less than the quantity requested** (``quantity + exited_quantity``),
    #: because the part that empties a position is a close and not a part. **PERSISTED**
    #: (schema 6): a restart must not forget that part of a position is sold, or the part
    #: would be sold again and its proceeds booked twice.
    exited_quantity: Money = Decimal(0)
    #: **WHAT THE PARTS BROUGHT IN, NET OF THEIR FEES, in the quote asset, by ADDITION.** The
    #: cash the parts credited to ``free_quote``, kept as a record of it. **ANNOTATED AT M5o
    #: P167 (R-OH-1 (1)): IT NO LONGER FEEDS THE REALISED FIGURE.** P166 accumulated the cost
    #: basis (``docs/M5O_CHARTER_DRAFT.md`` section 16, reading 4) and booked the realised
    #: figure once, at the last exit, as ``final total - final fee + exited_net_quote - entry
    #: total``; the owner ruled allocation instead, so each part realises its own figure when
    #: it is booked and the last exit takes the exact remainder of the entry cost
    #: (:attr:`exited_cost`). What survives: the field, its addition, and that it is not
    #: realised P&L. **PERSISTED** (schema 6), with :attr:`exited_quantity`.
    exited_net_quote: Money = Decimal(0)
    #: **THE ENTRY COST ALREADY ALLOCATED TO THE PARTS, in the quote asset, by ADDITION**
    #: (M5o P167, R-OH-1 (1)). Each part's share is ``entry cost x part quantity / quantity
    #: bought``, quantised UP to the ledger's ``1E-8`` (the one quotient the owner admitted),
    #: and the LAST exit takes ``entry cost - exited_cost`` exactly, so the parts and the last
    #: exit sum to the whole trade to the last digit. ``Decimal(0)`` for every position that
    #: has sold no part. **PERSISTED** (schema 7): a restart that forgot it would allocate the
    #: whole cost to the remainder and book the parts' cost twice.
    exited_cost: Money = Decimal(0)
    #: **THE PARTS WHOSE REALISED FIGURE IS NOT BOOKED YET** (M5o P168, R-OH-2 (1)): parts sold
    #: while the entry cost was unknown. Their cash is in ``free_quote``, their quantity is out of
    #: :attr:`quantity` and their net proceeds are in :attr:`exited_net_quote`; only the share of
    #: the entry cost is owed, so :attr:`exited_cost` does NOT yet include them. Empty for every
    #: position that never sold a part with an unknown cost. **PERSISTED** (schema 8).
    pending_parts: tuple[PendingPart, ...] = ()
    #: The venue order ids already booked as parts, so a part is booked ONCE however many
    #: passes read the same expired leg. **PERSISTED** (schema 6).
    booked_exit_order_ids: tuple[str, ...] = ()
    #: **HOW MANY SALES OF THE REMAINDER HAVE BEEN SENT** (R-OH (2)), counted when each is sent
    #: so an attempt whose outcome is unknown still counts. At ``REMAINDER_ATTEMPT_LIMIT`` the
    #: position is held and one ``CRITICAL`` says so (R-OH (4)). **MEMORY ONLY**, like
    #: :attr:`failed_settlement_passes` and for the same reason: a restart is the operator's
    #: retry, and a persisted count would carry one process's failures into the next.
    remainder_attempts: int = Field(default=0, ge=0)
    #: **M5o P170 (H4, R-OI (2)): THE QUANTITY THE PROTECTIVE LEGS WERE PLACED FOR**, when it is
    #: less than :attr:`quantity` (what was bought) because the entry's commission is taken in the
    #: base asset. ``None`` means the legs rest for the whole :attr:`quantity`, as every position
    #: before this field. It is what the live classifier compares a resting leg with, so a leg
    #: resting for the whole quantity against a requested netted one is ``DIVERGED``. A requested
    #: value like :attr:`stop_loss`: set once at the placement and persisted, never derived.
    protective_quantity: Money | None = None
    #: **M5o P171 (H4 step 3(d), R-OI-1 (4)): WHAT THE ACCOUNT HELD OF THIS ENTRY, step-aligned,
    #: once its commission was taken in the base asset** (:func:`~trading_bot.core.held.derive_held`):
    #: ``floor_to_step(bought - base fee)``, BEFORE any part is sold. ``None`` means not derived
    #: (an entry still pending settlement, or a position built by a path that never derived it),
    #: which :attr:`sellable_quantity` reads as today's behaviour: sell :attr:`quantity`. **MEMORY
    #: ONLY**: it is re-derived at every boot from the persisted ``quantity``, ``entry_fees`` and
    #: the symbol's lot step, so a stored copy could only go stale.
    entry_held: Money | None = None
    #: **The residue: what is held beyond what the protective legs cover** (``max(0, held -
    #: protective)``), R-OI-1 (4). PERSISTED (schema 11), so H4's base reconciliation (step 3(e))
    #: can compare the venue's balance with held plus this. Zero when the legs rest for the whole
    #: entry, which is every position at a zero rate.
    entry_dust: Money = Decimal(0)
    #: **M5o P172 (step 3(b), R-OI-2 (2)): THE BASE THE LOT STEP LEFT BEHIND when the entry's
    #: commission was taken in the base asset** (:attr:`~trading_bot.core.held.HeldFigures.substep`).
    #: Held on the account, sellable by no order. **MEMORY ONLY**, re-derived at every boot from the
    #: persisted ``entry_fees``; it is persisted as DUST on the closed record when the position
    #: closes (``Portfolio.closed_dust``), which is where the ruling puts it.
    entry_substep: Money = Decimal(0)
    #: **M5o P172 (step 3(a), R-OI-1 (5)): WHAT A FORCED CLOSE SENT WHILE HELD WAS UNKNOWN.** A
    #: close whose entry is still pending settlement sells ``min(bought, floor(free base))``; that
    #: figure is the quantity the sale was TO FILL, and a sale that filled it is complete even
    #: though it is below :attr:`quantity`. ``None`` otherwise. **MEMORY ONLY**, written by
    #: :meth:`record_sale_intent` and cleared when the entry settles and held becomes known, at
    #: which point :attr:`sellable_quantity` is the figure again.
    sale_intent: Money | None = None
    stop_loss: Money | None = None
    take_profit: Money | None = None
    trailing_stop: Money | None = None
    highest_price: Money | None = None  # for trailing-stop bookkeeping (long)
    lowest_price: Money | None = None  # for trailing-stop bookkeeping (short)

    @property
    def completeness_quantity(self) -> Decimal:
        """What a sale must have executed to be COMPLETE: :attr:`sale_intent`, else held less sold.

        **THE ONE FIGURE ``classify_bookability`` COMPARES A FILL WITH.** Where held is unknown a
        forced close's own quantity stands in for it, so a sale of everything the venue let it
        sell is a COMPLETE sale and waits for the entry as a pending booking (R-OG), instead of
        reading PARTIAL against the bought quantity and stalling. Once the entry settles the
        intent is cleared and this is :attr:`sellable_quantity`. Equal to it at every position
        that never forced a close.
        """
        if self.sale_intent is not None and self.entry_held is None:
            return self.sale_intent
        return self.sellable_quantity

    def record_sale_intent(self, quantity: Decimal) -> None:
        """Note the quantity a forced close with held unknown is about to send. The one writer."""
        self.sale_intent = quantity

    @property
    def sellable_quantity(self) -> Decimal:
        """What a SELL of this position may ask for: held less sold, else :attr:`quantity`.

        **M5o P171 (R-OI-1 (4)): EVERY SELL SITE READS THIS.** When :attr:`entry_held` is set the
        sale is what the account holds of the entry less the parts already sold; when it is not
        (pending settlement, or a path that never derived it) it is :attr:`quantity`, which is
        exactly what every site read before. At a zero base fee the two are equal.
        """
        if self.entry_held is None:
            return self.quantity
        return max(Decimal(0), self.entry_held - self.exited_quantity)

    def record_held(self, held: Decimal, residue: Decimal, substep: Decimal = Decimal(0)) -> None:
        """Set :attr:`entry_held`, :attr:`entry_dust` and :attr:`entry_substep` together.

        The ONE writer of all three: figures from one derivation, so a method rather than
        assignments a caller could make apart. ``substep`` is zero unless a base fee was taken.
        """
        self.entry_held = held
        self.entry_dust = residue
        self.entry_substep = substep
        # Held is known now, so a forced close's stand-in for it is spent (M5o P172).
        self.sale_intent = None

    @property
    def is_open(self) -> bool:
        return self.side is not PositionSide.FLAT and self.quantity > 0

    def unrealized_pnl(self, price: Decimal) -> Decimal:
        """Mark-to-market P&L at ``price`` (quote currency).

        **Computed against :attr:`entry_fill_price`, never
        :attr:`entry_price`.** The requested limit is not what the account
        paid, and this figure reaches a durable ledger through
        ``Portfolio.close_position``.

        :raises ValueError: :attr:`entry_fill_price` is ``None``.

        **FAIL CLOSED, and the alternative was rejected on its error
        direction.** Falling back to ``entry_price`` would always produce a
        number, and that number is wrong by a MEASURED amount in a direction
        that over-states a loss -- conservative for the daily-loss limit, and
        permanent once written. A raise costs a refused booking, which is
        visible and recoverable; a silent fallback corrupts a file that
        survives every restart and cannot be told apart from a correct one
        afterwards.

        ``ValueError`` rather than a ``TradingBotError``, following
        ``_require_positive`` in ``risk/rules.py`` and the twenty-five sites
        in this module: those types are venue and config conditions a caller
        catches and acts on, where this is an invariant violation -- an
        unpriceable position reached a pricing call, which is a defect in the
        caller, not a market state.
        """
        if self.entry_fill_price is None:
            raise ValueError(
                f"{self.symbol} has no entry_fill_price, so its cost basis is unknown and "
                "P&L cannot be computed. This is one of three states -- the fill query "
                "failed, the working leg reported no fill, or nothing ever queried -- and "
                "the requested entry_price is NOT a substitute: it is measured wrong by up "
                "to 76.65 per unit and would write a permanent distortion into the ledger"
            )
        if self.side is PositionSide.LONG:
            return (price - self.entry_fill_price) * self.quantity
        if self.side is PositionSide.SHORT:
            return (self.entry_fill_price - price) * self.quantity
        return Decimal(0)

    def record_reconciliation(self, *, protection: ProtectionState, at: datetime) -> None:
        """Record what a reconciliation pass found, and when.

        **One method rather than two assignments**, which is what this class's
        note above prescribes for every multi-field write: with
        ``validate_assignment`` on, two statements are observable between each
        other, and collapsing them is the prerequisite for any cross-field
        invariant this model might later carry.

        **``protection`` first, the stamp LAST, and the order is the point.** A
        write interrupted between them leaves the position reading *never
        reconciled* rather than *reconciled but stale* -- and the stamp is what
        the staleness refusal trusts, so a stamp landing ahead of the state it
        summarises would claim currency for a fact not yet written. Erring
        toward "never" costs a re-read; erring toward "current" costs the
        refusal that would have caught it.

        **This ordering is UNPROVABLE by mutation, and is done for the reason
        above rather than because a test demands it.** Both assignments succeed,
        the final state is identical either way, and no fixture can observe the
        instant between two plain assignments without patching the model itself.
        A proof that cannot fail is not a proof, so none is claimed.

        :raises ValueError: ``at`` is naive. A naive value would be read as
            local time and move every staleness comparison by the host's offset.
        """
        if at.tzinfo is None or at.tzinfo.utcoffset(at) is None:
            raise ValueError(f"record_reconciliation requires an aware datetime, got {at!r}")
        self.protection = protection
        self.last_reconciled_at = at

    def record_partial_reconciliation(self, *, protection: ProtectionState) -> None:
        """Record what was learned, and DELIBERATELY not the stamp.

        **This is the first deliberate use of the ordering ruled unprovable
        above.** That ruling prefers "never reconciled" to "reconciled but
        stale" for a write interrupted between the two fields. For a position
        never stamped, this method produces exactly that state, on purpose and
        durably, when its protective legs could not all be resolved. The state
        the ordering was chosen to favour therefore becomes observable -- and
        testable -- for the first time. For a position stamped before, it
        leaves the earlier stamp, which can only understate how current the
        new ``protection`` is.

        Note precisely what that does and does not buy, because the tempting
        over-statement is one notch stronger than the truth: the *ordering*
        remains unprovable, since swapping the two assignments inside
        :meth:`record_reconciliation` is still unobservable. What is now
        observable is the *state*, not the sequence that reaches it.

        **A sibling method rather than a flag on the other one.** A boolean
        parameter that silently changes which fields a method writes is a
        second meaning hidden inside one name; a caller reading
        ``record_reconciliation(..., stamp=False)`` learns nothing about why.
        This name says what happened, and greps as the deliberate case.

        **The consequence is the point, not a side effect, and it depends on
        whether the position was ever stamped** (``M5l-076``).
        - A position never stamped keeps ``None``. It is maximally stale by
          every reader of ``last_reconciled_at``, always due, and sorted
          first, so the next pass visits it before anything else and the
          reservation fires early enough to leave a query for it.
        - A position stamped by an earlier pass keeps that stamp, and it goes
          on ageing. It is due again once older than the dedup interval, and
          it sorts by that old stamp: ahead of every position a pass has since
          refreshed, but behind any unstamped one. The staleness guard reads
          it as stale once it is older than the bound.

        The stamp is the state; nothing else has to remember.
        """
        self.protection = protection

    def hold_settlement(self) -> None:
        """Mark this position's exit terminal and unbookable. R2, PIN-5, and P-3b.

        Called for a fee this ledger cannot subtract or a fill that is not a
        sell (R2), and, from M5l P93, when an exit's settlement has failed to
        read ``SETTLEMENT_RETRY_LIMIT`` times (P-3b): the driver counts, this
        marks.

        **One method rather than two assignments**, for the reason
        :meth:`record_reconciliation` gives: with ``validate_assignment`` on,
        two statements are observable between each other.

        **Protection FIRST, the mark LAST.** An interrupted write leaves an
        untrusted, UNHELD position -- which is reconciled and retried -- never
        a held one whose protection still reads trusted. Like
        :meth:`record_reconciliation`'s ordering, this is UNPROVABLE by
        mutation and is done for that reason rather than because a test
        demands it; that the protection write HAPPENS is pinned, the order of
        the two writes is not.
        """
        self.protection = ProtectionState.UNKNOWN
        self.settlement_hold = True

    def record_partial_exit(
        self, *, order_id: str, quantity: Decimal, net_quote: Decimal, cost: Decimal
    ) -> None:
        """Take one executed part out of this position: its quantity, proceeds, cost share and order id. R-OH (1).

        **ANNOTATED AT M5o P167 (R-OH-1 (1)): ``cost`` IS THE ENTRY COST ALLOCATED TO THIS PART**,
        computed by ``Portfolio.book_partial_exit`` and added to :attr:`exited_cost` with the rest.

        **One method rather than six assignments**, for the reason
        :meth:`record_reconciliation` gives: with ``validate_assignment`` on, separate
        statements are observable between each other. ``quantity`` is written LAST, so a write
        that stopped early would leave the part recorded against a position still claiming
        its whole quantity -- over-stated, which is the direction the ledger checks catch -- and
        never a position that had lost base it had not recorded selling. All six writes are
        plain assignments of values the caller built, so nothing here can raise on a
        ``Decimal``; the ordering is stated, not demonstrated.

        **Protection is written ``UNKNOWN`` FIRST.** The part executed because the legs
        triggered or were cancelled, so nothing rests for the remainder, and an untrusted
        position refuses every entry portfolio-wide until it is closed. Like
        :meth:`hold_settlement`'s, this ordering is UNPROVABLE by mutation: both orders end in
        the same state.

        This method checks nothing: the guards (a quantity strictly between zero and the
        position's, a quote-asset fee, an order id not yet booked) live in
        ``Portfolio.book_partial_exit``, the one caller, which runs them before it writes.
        """
        self.protection = ProtectionState.UNKNOWN
        self.exited_quantity = self.exited_quantity + quantity
        self.exited_net_quote = self.exited_net_quote + net_quote
        self.exited_cost = self.exited_cost + cost
        self.booked_exit_order_ids = (*self.booked_exit_order_ids, order_id)
        self.quantity = self.quantity - quantity

    def record_pending_part(self, *, order_id: str, quantity: Decimal, net_quote: Decimal) -> None:
        """Take one executed part out of this position WITHOUT its cost share. R-OH-2 (1).

        The pending twin of :meth:`record_partial_exit`: the same writes (``UNKNOWN``
        protection, the quantity out, the proceeds and the order id in) and, in place of
        ``exited_cost``, the part appended to :attr:`pending_parts` until
        :meth:`complete_part` gives it a cost. One method for the reason
        :meth:`record_partial_exit` gives, and ``quantity`` is written last.
        """
        self.protection = ProtectionState.UNKNOWN
        self.exited_quantity = self.exited_quantity + quantity
        self.exited_net_quote = self.exited_net_quote + net_quote
        self.booked_exit_order_ids = (*self.booked_exit_order_ids, order_id)
        self.pending_parts = (
            *self.pending_parts,
            PendingPart(order_id=order_id, quantity=quantity, net_quote=net_quote),
        )
        self.quantity = self.quantity - quantity

    def complete_part(self, *, order_id: str, cost: Decimal) -> None:
        """Give the pending part ``order_id`` its cost share and take it off the pending list.

        Two plain assignments of values the caller built, so nothing here can raise on a
        ``Decimal``; the cost goes first so that an interrupted write could never drop a part
        from the list that was not costed. ``order_id`` must be pending; the guard is the
        caller's (``Portfolio._complete_parts`` iterates the list itself).
        """
        self.exited_cost = self.exited_cost + cost
        self.pending_parts = tuple(p for p in self.pending_parts if p.order_id != order_id)

    def record_remainder_attempt(self) -> int:
        """Count one sale of the remainder as SENT and return the new count. R-OH (2) and (4).

        **One write**, so the count is never observable between a read and its increment under
        ``validate_assignment``. The caller compares the result with
        ``execution.remainder.REMAINDER_ATTEMPT_LIMIT``; this object holds no limit.
        """
        self.remainder_attempts += 1
        return self.remainder_attempts

    def record_failed_settlement(self) -> int:
        """Count one failed settlement pass and return the new count. P-3b.

        **One write**, so the count is never observable between a read and its
        increment under ``validate_assignment``. The caller compares the result
        with ``SETTLEMENT_RETRY_LIMIT``; this object holds no limit.
        """
        self.failed_settlement_passes += 1
        return self.failed_settlement_passes


class SizingDecision(_Frozen):
    """How much to trade -- or, when the answer is nothing, why.

    Returned by :meth:`trading_bot.core.interfaces.RiskManager.size_position`.

    A quantity of zero is a **normal, expected** outcome, not an error: an
    account too small to clear a symbol's ``min_notional`` produces one on every
    signal, and raising there would turn a routine condition into exception
    control flow in the hot path. Returning a bare ``Decimal(0)`` instead would
    be silent -- arithmetic carries it forward happily. Wrapping the number is
    what makes zero safe: a caller cannot reach ``quantity`` without also seeing
    ``reason``, and cannot hand this object to an ``OrderRequest`` by accident.

    ``requested_quantity`` is the size the configured method asked for, before
    the ``max_position_size_percent`` cap and before lot rounding. It is what
    answers an operator's first question -- "how close were we?" -- numerically,
    rather than by parsing it back out of ``reason``.
    """

    symbol: str
    quantity: Money  # exchange-compliant; Decimal(0) means "do not trade"
    requested_quantity: Money  # pre-cap, pre-rounding size, for diagnostics
    reason: str

    @property
    def is_tradeable(self) -> bool:
        """``True`` when this decision authorises a non-zero order."""
        return self.quantity > 0

    @model_validator(mode="after")
    def _check_invariants(self) -> SizingDecision:
        """Enforce the three things a caller is entitled to assume.

        The last one is the load-bearing check: sizing may cap and may round,
        and both only ever *reduce*. Asserting ``quantity <= requested_quantity``
        here makes "sizing never rounds up" a property of the type rather than a
        claim in a docstring -- a rounding bug that inflated an order would fail
        at construction instead of at the exchange.
        """
        if self.quantity < 0:
            raise ValueError(f"quantity must not be negative, got {self.quantity}")
        if self.requested_quantity < 0:
            raise ValueError(
                f"requested_quantity must not be negative, got {self.requested_quantity}"
            )
        if not self.reason:
            raise ValueError("reason must explain the decision, including a zero quantity")
        if self.quantity > self.requested_quantity:
            raise ValueError(
                f"quantity {self.quantity} exceeds requested {self.requested_quantity}; "
                "sizing may cap and round down, never up"
            )
        return self


class ProtectiveLevels(_Frozen):
    """The stop-loss and take-profit computed for a position at entry.

    ``None`` for either level is a legitimate, expected outcome (the rule is
    disabled in config), representable rather than smuggled as a sentinel price.
    The ``Money`` field types mean no level can be built from a ``float``.
    """

    symbol: str
    side: PositionSide
    entry_price: Money
    stop_loss: Money | None = None
    take_profit: Money | None = None
    #: Realized (post-rounding) ``|entry - stop_loss|``; what an ``rr`` take-profit
    #: and ``risk_per_trade`` sizing must both use. ``None`` iff no stop.
    stop_distance: Money | None = None
    basis: str

    @model_validator(mode="after")
    def _check_sides(self) -> ProtectiveLevels:
        """Make "levels sit on the correct side of entry" a property of the type.

        **``entry_price`` HERE IS THE REQUESTED LIMIT AND MUST STAY THAT WAY.**
        This type carries its own ``entry_price`` and has no fill price; the
        one :class:`Position` gained at M5h is a different field on a
        different type. Substituting a fill price would be wrong even if one
        were available: these levels were DERIVED from the request, so a stop
        placed correctly below the requested limit could fail this check
        merely because the entry filled lower than it.
        """
        if self.side is PositionSide.LONG:
            if self.stop_loss is not None and not self.stop_loss < self.entry_price:
                raise ValueError(
                    f"long stop_loss {self.stop_loss} must be below entry {self.entry_price}"
                )
            if self.take_profit is not None and not self.take_profit > self.entry_price:
                raise ValueError(
                    f"long take_profit {self.take_profit} must be above entry {self.entry_price}"
                )
        elif self.side is PositionSide.SHORT:
            if self.stop_loss is not None and not self.stop_loss > self.entry_price:
                raise ValueError(
                    f"short stop_loss {self.stop_loss} must be above entry {self.entry_price}"
                )
            if self.take_profit is not None and not self.take_profit < self.entry_price:
                raise ValueError(
                    f"short take_profit {self.take_profit} must be below entry {self.entry_price}"
                )
        else:
            raise ValueError("ProtectiveLevels requires an open long or short position")

        if (self.stop_loss is None) != (self.stop_distance is None):
            raise ValueError("stop_loss and stop_distance must both be set or both be None")
        if self.stop_loss is not None and self.stop_distance is not None:
            expected = abs(self.entry_price - self.stop_loss)
            if self.stop_distance != expected:
                raise ValueError(f"stop_distance {self.stop_distance} != |entry - stop| {expected}")
        return self


class RiskDecision(_Frozen):
    """Whether acting on a signal respects the configured risk limits -- and if
    not, which rule refused it.

    Carried on :attr:`~trading_bot.core.assessment.RiskAssessment.decision`,
    reached through
    :meth:`~trading_bot.core.interfaces.RiskManager.evaluate`. The limit check
    returned a bare ``bool`` until Phase 5 M3. The change applies the same rule
    :class:`SizingDecision` and ``ProtectiveLevels`` already follow: "no trade"
    is a frozen value object carrying its reason, never a bare sentinel. A
    ``False`` tells an operator that the bot will not enter; it cannot tell them
    the account is halted for the day rather than merely at its position cap,
    and those two demand completely different responses.

    ``rule`` is set on refusal and ``None`` on approval, so the two fields
    cannot drift: a rejection always names the rule that fired, enforced below
    rather than asserted in a docstring.
    """

    symbol: str
    approved: bool
    reason: str
    rule: RiskRule | None = None

    @model_validator(mode="after")
    def _check_invariants(self) -> RiskDecision:
        if not self.reason:
            raise ValueError("reason must explain the decision, including an approval")
        if self.approved != (self.rule is None):
            raise ValueError(
                f"approved={self.approved} contradicts rule={self.rule!r}; a refusal "
                "must name the rule that fired and an approval must name none"
            )
        return self


class Signal(_Frozen):
    """A strategy's decision for one symbol on one candle."""

    symbol: str
    action: SignalAction
    timestamp: datetime = Field(default_factory=_utcnow)
    price: Money | None = None  # reference price at signal time
    strength: float = 1.0  # 0..1 confidence, strategy-defined
    reason: str = ""  # human-readable explanation for logs
    metadata: Metadata = Field(default_factory=dict)
