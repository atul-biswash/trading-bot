"""Custom exception hierarchy.

A single base (:class:`TradingBotError`) lets callers catch everything the bot
raises while still allowing narrow ``except`` clauses for specific failures.
"""

from __future__ import annotations


class TradingBotError(Exception):
    """Base class for every error raised by the bot."""


# --- Configuration ----------------------------------------------------------
class ConfigError(TradingBotError):
    """Invalid, missing, or contradictory configuration."""


class LiveTradingBlockedError(TradingBotError):
    """A mode that trades real money was resolved while live trading is blocked.

    **Deliberately NOT a :class:`ConfigError`.** Entry points already catch
    ``ConfigError`` and report it as a mistake to correct --
    ``scripts/check_testnet.py`` with exit 2 and a "Configuration error"
    prefix. This is not a mistake in ``config.yaml``; it is CLAUDE.md's
    live-trading block, and every entry point translates it to ``SystemExit``
    carrying the ruled message, with its clause placed AHEAD of its generic
    handler.

    It still subclasses :class:`TradingBotError`, so a caller catching the base
    still stops on it rather than letting it escape as a traceback.
    """


class FeeUnresolvableError(TradingBotError):
    """An exit's fee cannot be booked, and the ledger refuses rather than guesses.

    Raised by :func:`~trading_bot.core.portfolio.settle_exit` and by
    ``Portfolio.close_position``'s denomination guard: a fee charged in an asset
    other than the portfolio's quote asset, or a fill that is not a sell. There
    is no converter, by the project owner's ruling, so such a fee is refused.

    **Deliberately NOT an :class:`ExchangeError`.** The venue answered; it is
    the LEDGER that cannot use the answer. A caller catching the exchange
    family around a fetch must not swallow this by accident.
    """


class FeeFillsIncompleteError(FeeUnresolvableError):
    """The venue reported no fills for the order, or fewer than it executed.

    A separate type because it is the one refusal that WAITING can cure: a
    ``myTrades`` list the venue has not finished indexing looks exactly like
    this, and how long that takes is UNMEASURED. Callers retry it under a
    bound; a fee in the wrong asset does not change by waiting and is not
    retried.
    """


class FeeAssetUnresolvableError(FeeUnresolvableError):
    """A fill of the exit is charged in an asset other than the quote asset.

    TERMINAL: waiting cannot change it. A separate type so the ledger's
    refusal carries its cause as a TYPE, and a hold names it without
    re-deriving it from the fills -- ``settle_exit`` stays the single
    discriminator.
    """


class NonSellFillError(FeeUnresolvableError):
    """A fill of the exit order is not a sell. TERMINAL: waiting cannot change it.

    A separate type for :class:`FeeAssetUnresolvableError`'s reason.
    """


class EntryFillsIncompleteError(TradingBotError):
    """An entry order's fills do not yet account for what the order executed. M5o H1.

    **WAITING CAN CURE IT**, which is what makes it the retried kind: no fills
    for the order, or fills summing to less than its executed quantity. A fill
    list the venue has not finished indexing looks exactly like this (the delay
    is UNMEASURED, ``docs/NEXT_MILESTONE.md`` N3). The entry twin of
    :class:`FeeFillsIncompleteError`, and deliberately not a subclass of
    :class:`FeeUnresolvableError`: that family is about a fee this ledger cannot
    subtract, and an entry's fee is recorded, not subtracted (R-OE).
    """


class EntryFillsInconsistentError(TradingBotError):
    """An entry order's fills contradict themselves or the order. TERMINAL. M5o H1.

    Fills summing to MORE than the order executed, or one trade id appearing
    twice. Neither is a state the venue produces and neither is cured by
    waiting, so the settlement does not retry it: it is reported and left
    pending for an operator, rather than booked on a figure that cannot be right.
    """


class NonBuyFillError(TradingBotError):
    """A fill under an entry order is not a buy. TERMINAL. M5o H1.

    The entry twin of :class:`NonSellFillError`. An entry settles buys only; a
    sell under the working leg's order id means the id is not the entry's.
    """


class PositionNotHeldError(TradingBotError):
    """The ledger was asked to book the close of a symbol it does not hold. P-3e.

    Raised by ``Portfolio.close_position``, which used to return ``Decimal(0)``
    here and so let a caller report a booking nothing had written (``M5k-073``).
    **Not an ``ExchangeError``**, and not a refusal to be retried: no booking
    path in ``src/`` can reach it with a position it holds, so reaching it means
    something removed the position first -- a bug to be reported, which the
    caller's existing ``except Exception`` and its ``CRITICAL`` do.
    """


# --- Exchange ---------------------------------------------------------------
class ExchangeError(TradingBotError):
    """Base class for exchange-related failures."""


class ExchangeConnectionError(ExchangeError):
    """Network/transport failure talking to the exchange."""


class CommissionRateUnavailableError(ExchangeError):
    """No commission rate is known for a symbol: neither venue source answered, or none was read.

    **M5o P170 (H4, R-OI (1)).** Raised by ``CommissionRateBook.read_all`` at boot, naming the
    symbols for which NEITHER the per-symbol endpoint nor the account endpoint answered, and by
    ``CommissionRateBook.rate_for`` for a symbol the book holds no rate for. **Deliberately not a
    :class:`ConfigError`**: nothing is wrong with ``config.yaml``, and pointing an operator at it
    would send them to the wrong file. It refuses rather than assumes, because a rate of zero is a
    real answer on Testnet and an unknown rate read as zero would size every protective leg at the
    whole entry.
    """


class ClientRefusalError(TradingBotError):
    """Marker: this refusal was computed HERE; no request left the process.

    **The discriminator a caller needs to tell "we refused this" from "the venue
    refused this"**, and the second may have landed. ``code`` cannot supply it:
    three states share ``code=None`` -- a client-side refusal, a venue error
    whose body carried no ``code`` key, and a 2xx whose body would not parse --
    so a caller reading ``.code`` cannot separate "never sent" from "answered".

    **Why a marker rather than a field.** The same class arrives from BOTH
    sides: ``FilterRejectedError`` is raised locally by filter enforcement and
    by the venue on ``-1013``; ``OrderError`` and ``ContractViolationError``
    likewise. So the fact cannot live on the class every instance shares, and a
    mixin on those classes would mark venue responses too. It lives on
    narrower classes raised only at client-side sites.

    **THE ERROR DIRECTION DECIDED THE SHAPE.** A client-side raise that forgets
    the marker looks VENUE-side: the caller keeps a pending record and spends
    one resolver call discovering nothing rests. Cheap, and self-correcting. The
    alternative -- a field on the base defaulting to client-side -- fails the
    other way: a classifier route that forgot to set it would present a venue
    error as client-side, and a caller would skip recovery on a placement that
    MAY HAVE LANDED. ``CLAUDE.md``: *"A default should be the value most likely
    to be NOTICED when wrong; this is the value least likely to be."*

    **Not every client-side refusal is a "never reached the venue" refusal**,
    and three sites in ``src/`` are deliberately NOT marked: an unknown symbol
    after ``get_symbol_info`` returned, a malformed ``exchangeInfo`` payload,
    and an unparseable client order id on an order the venue sent us. In all
    three the venue ANSWERED and we refused what it said. The marker means *no
    request left this process*, which is the question a dispatch recovery asks.

    **A ``TradingBotError`` rather than a bare mixin**, so ``except
    ClientRefusalError`` catches every client-side refusal as a class -- the same
    reason M5c made ``ContractViolationError`` a real parent, in its words:
    *"nothing could catch 'our bug' as a class at all"*. A plain mixin would
    also be rejected by ``pytest.raises``, which is a fair warning that a
    non-exception marker is awkward to use.

    Carries no state and defines no members, so it cannot collide with an
    exception's own attributes and adds nothing to ``__init__``.
    """


class SymbolInfoNotPrimedError(ClientRefusalError, ExchangeError):
    """A dispatch path needed a symbol's filters and the cache does not hold them.

    **Our bug or our configuration, never a market condition or a transient.**
    The composition root primes every configured symbol at boot -- one
    ``get_symbol_info`` per distinct symbol in ``_prime_pairs`` -- and nothing
    in ``src/`` refreshes or evicts, so on the intended path this cannot happen:
    a signal for an unprimed symbol is already refused upstream with
    ``RefusalStage.UNKNOWN_PAIR``. Reaching here means the primed set and the
    dispatched set have diverged. The three ways they can, in decreasing
    likelihood: the dispatching code was handed a **different client instance**
    than the one the boot primed (the cache is per instance); a
    ``RiskManager`` was built with pairs the client never saw; or a caller
    reached the adapter without passing the risk layer at all.

    **Why refusing beats fetching**, which is the whole of M5e's ruling
    (``docs/NEXT_MILESTONE.md`` item 9, ``M5e-016``). ``get_symbol_info``
    cannot carry the per-call timeout channel -- the underlying library method
    takes an explicit ``symbol`` rather than ``**params`` -- so a fetch here is
    an **unbounded** round trip inside a sequence the dispatch budget has
    bounded. ``CLAUDE.md``: *"A budget may refuse to BEGIN work. It must never
    abandon a write in flight."* A refusal is the first of those; spending an
    ungranted round trip and then being cut off mid-placement is the second.

    The error direction decides it rather than a measurement, per
    ``CLAUDE.md``'s *"WHERE A CONSTRAINT IS UNMEASURED, TAKE THE READING WHOSE
    WRONG ANSWER IS REVERSIBLE"*: a spurious refusal costs one missed trade and
    is reversible, while an ambiguous write is not un-placed by any later edit.

    Not an :class:`ExchangeAPIError`: nothing came from the exchange, so there
    is no code to carry. It is also raised **before** ``_call``, so it never
    reaches the retry machinery -- which is correct, since retrying a cold
    cache would fetch exactly the unbounded payload this refuses.
    """


class ExchangeAPIError(ExchangeError):
    """The exchange returned an error response, and it carries the exchange's
    own identifier for it.

    **This is the base of every classified venue error**, which is one principle
    rather than a convenience: if the exchange told us something, the thing it
    told us has a code, and a classification that discards the code leaves an
    operator holding our vocabulary instead of Binance's. Before M5c's hierarchy
    pass, six of seven classified outcomes dropped it -- so the *better* we
    classified, the less machine-readable identity survived, which is backwards.

    **``code`` is ``int | None``, and "carries the code" is weaker than it
    reads.** Two ``src/`` sites raise this with **no** code --
    ``BinanceClient._fetch_symbol_info`` on an unknown symbol, and
    ``to_symbol_info`` on a malformed payload -- because both are *client-side*
    refusals where no venue response exists. **A caller reading ``.code`` must
    therefore handle ``None``**, and the field is deliberately not tightened to
    ``int``: doing so would require splitting those two off into a separate
    type, which would assert a distinction neither of them needs.

    :param message: human-readable description.
    :param code: exchange-specific error code, or ``None`` for a client-side
        refusal that never reached the venue.
    """

    def __init__(self, message: str, *, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class RateLimitError(ExchangeAPIError):
    """A rate limit or IP ban was hit; back off before retrying."""


class OrderError(ExchangeAPIError):
    """An order was rejected or could not be created/canceled."""


class InsufficientBalanceError(OrderError):
    """Not enough free balance to place the requested order.

    **Placed under :class:`OrderError` at M5c's hierarchy follow-on, by the
    discriminator that decided every other family rather than on its own
    merits.** That test is whether the venue is refusing a *trade* -- something a
    caller may reasonably handle -- or refusing to *parse*, where nothing can be
    done. Insufficient balance is the most handleable rejection there is: resize,
    skip the signal, or halt entries. It is account state, not our bug.

    **The placement it replaces was inherited, not argued** -- the third instance
    of that shape in this milestone, after ``-1111`` and the reject set. It sat
    directly under :class:`ExchangeError` from the scaffold, and the hierarchy
    pass moved it to :class:`ExchangeAPIError` only as a side effect of giving
    every classified error its code.

    **It also removes a real incoherence in ``-2010``.** That code carries two
    measured meanings separated only by message text, and until this change they
    landed in two different branches: an ``except OrderError`` caught the
    duplicate and not the balance failure, for a reason nobody recorded. They are
    now siblings under one parent -- one code, two meanings, both order
    rejections -- which is what the tree should have said all along.

    ``code`` survives the move: :class:`OrderError` is itself an
    :class:`ExchangeAPIError`, so the hierarchy pass's principle holds through
    its own first follow-on.
    """


class ContractViolationError(ExchangeAPIError):
    """The request is structurally wrong for this endpoint. **Our bug, not a
    market condition.**

    Three measured codes, and the *conditions* are recorded here because the
    exchange's message text for them was never captured -- this prose is the
    only record of what each row means:

    * ``-1106`` -- a forbidden field was sent. Measured on the OTOCO/OTO
      endpoints for ``pendingAbovePrice``, ``pendingAboveTimeInForce``,
      ``pendingBelowPrice`` and ``pendingBelowTimeInForce``
      (``docs/QC_PROTECTIVE_ORDERS.md`` section 3).
    * ``-1159`` -- ``MARKET`` refused as a working type (section 3).
    * ``-1158`` -- ``LIMIT`` refused in the pending-above slot (section 3).

    **This is the PARENT of :class:`MalformedRequestError`, decided at M5c's
    hierarchy pass.** C5 landed the two as a nephew and an uncle and observed
    only that they resembled each other; seeing all six families together showed
    the cost -- their nearest common ancestor was :class:`ExchangeError`, which
    also catches rate limits and order rejections, so **there was no way to catch
    "our bug" as a class at all.** ``except ContractViolationError`` now does.

    ``-1100`` is a contract violation that happens to name a parameter, so the
    payload difference is an argument *for* the relation rather than against it:
    a child adding ``parameter`` to a parent's ``code`` is what subclassing is
    for. Two resembling siblings would have been right only if neither
    generalised the other, and this one does.

    Neither belongs under :class:`OrderError`: there is no market state to
    respond to and nothing a caller can do but stop.

    It derives from :class:`ExchangeAPIError` so that it carries ``code`` -- the
    only identity these errors have, absent their text.

    **No dedicated catcher yet**, and the reclassification changes nothing:
    measured, there is no ``except ExchangeAPIError`` anywhere in ``src/``.
    """


class MalformedRequestError(ContractViolationError):
    """The exchange could not parse the request. **This is our bug, not a market
    condition.**

    Binance returns ``-1100`` for a request whose parameters are ill-formed. The
    measured instance is an over-long client order ID::

        Illegal characters found in parameter 'workingClientOrderId';
        legal range is '^[a-zA-Z0-9-_]{1,36}$'.

    **The message MISLABELS its own cause, and that is measured**: 36 characters
    are accepted and 37 rejected, so a *length* violation is reported as
    "Illegal characters found". Anyone debugging it goes looking for a bad
    character. The embedded regex is the only part of the text that discloses
    the real rule, and it discloses both the length and the character class.

    **It sits outside :class:`OrderError`, and it is the one family in the
    classifier that does.** Every other refinement is the venue refusing a
    *trade*, which a caller may reasonably handle -- retry, skip the signal, log
    and continue. This is the venue refusing to *parse*, and there is nothing a
    caller can do about it except stop. Under ``OrderError`` an
    ``except OrderError`` written for routine rejections would swallow it, which
    is precisely the failure Q-C section 8's "raise loudly" exists to prevent;
    "loud" and "catchable as an ordinary order rejection" are contradictory.

    **It sits under :class:`ContractViolationError` as of M5c's hierarchy
    pass**, not directly under :class:`ExchangeError` as C4 landed it. It is a
    contract violation that happens to name a parameter, so it specialises that
    class rather than resembling it, and it inherits ``code`` in the process --
    which C4's placement discarded. It remains under :class:`ExchangeError`
    transitively, so ``main.py``'s top-level ``except TradingBotError`` still
    reports it as a message rather than a bare traceback.

    ``parameter`` carries the offending parameter name as the exchange spelled
    it, so a caller need not parse the message to know which field was wrong.

    :param message: human-readable description.
    :param parameter: the exchange's parameter name, e.g. ``"workingClientOrderId"``.
    """

    def __init__(self, message: str, *, parameter: str, code: int | None = None) -> None:
        super().__init__(message, code=code)
        self.parameter = parameter


class OrderNotFoundError(OrderError):
    """The exchange has no record of the order this request named.

    Binance returns ``-2011 'Unknown order sent.'``. Measured at M5c on a real
    OTO teardown: cancelling the working leg **auto-cancelled both pending
    legs**, and the follow-up cancels for those two each returned this.

    (ANNOTATED AT M5l P82, C32b-3a: ``-2011`` is the answer to a CANCEL. The
    answer to a point QUERY of an order the venue has no record of is
    ``-2013 'Order does not exist.'``, MEASURED on Testnet on 2026-10-01, and
    from this commit it classifies here too. Until it did, ``get_order``
    raised a bare ``ExchangeAPIError`` for it, and a catcher of this class
    never saw a venue-absent order. What survives: everything below.)

    (ANNOTATED AT M5l P85, C35, ``M5l-161``: the answer to cancelling an ORDER
    LIST the venue no longer works is ``-2011 'Unknown order list sent.'``,
    MEASURED on Testnet on 2026-10-01 for list 401075, an ``ALL_DONE`` list. It
    is a different text from the leg's ``'Unknown order sent.'`` quoted above
    and classified to a bare ``OrderError`` until C35, so a catcher of this
    class never saw it. From C35 it classifies here too. What survives:
    everything else in this docstring.)

    **Benign is a property of the CALL SITE, not of this class, which is why it
    subclasses ``OrderError`` rather than sitting outside the order hierarchy.**
    On a cancel path it is the expected result of a list that already collapsed
    -- ``docs/QC_PROTECTIVE_ORDERS.md`` section 8 says "benign ... *on cancel
    paths*", and the qualifier is load-bearing. On a **query** path it is the
    opposite: a reconciler that asks for a tracked order by ID and is told no
    such order exists has found a divergence, not a non-event. Same code, same
    message, opposite significance.

    Encoding "benign" in the hierarchy would bake one caller's reading into the
    type and mislead the other, so the class states what the venue reported --
    the order was not found -- and leaves the significance to whoever asked.
    That is the same principle :class:`DuplicateOrderError` is named under.

    Subclassing :class:`OrderError` also keeps this a **refinement**: ``-2011``
    already classified as an ``OrderError``, so no existing catcher changes
    behaviour.

    **No dedicated catcher yet**, deliberately: the cancel path that reads it as
    routine is M5e's. It is raised by a live classifier branch and caught today
    by ``except TradingBotError`` in ``main.py`` -- latent, not dead.
    """


class DuplicateOrderError(OrderError):
    """The exchange reported that this order or order list was already sent.

    Binance returns ``-2010 'Duplicate order sent.'`` when a submission reuses a
    client order ID that is still attached to a **live** order -- measured for a
    single order and for an order list alike, and measured *not* to fire once
    the original has reached a terminal state, because a terminal order's ID is
    released (see ``docs/QC_PROTECTIVE_ORDERS.md`` sections 6 and 8).

    **Named for what the venue reported, not for how a caller reads it.** The
    timed-out-write recovery path treats this as its *success* signal -- a
    re-place that collides proves the original landed and is still working -- but
    that is an interpretation made by the caller. What this class asserts is only
    that the exchange refused a duplicate.

    A subclass of :class:`OrderError` rather than a sibling, for the reason
    :class:`FilterRejectedError` is: the venue did reject an order, so every
    existing ``except OrderError`` keeps catching it and this commit refines a
    classification rather than moving one.

    **It has no dedicated catcher yet**, and that is deliberate rather than
    overlooked: it is raised by a live classifier branch on every matching venue
    response and is caught today by ``except TradingBotError`` in ``main.py``, so
    it is *latent*, not dead. The recovery path that reads it as success arrives
    with M5e.
    """


class FilterRejectedError(OrderError):
    """An order violates a named exchange filter.

    A subclass of :class:`OrderError` rather than a sibling, so every existing
    ``except OrderError`` keeps catching it: a filter rejection *is* an order
    rejection, with the filter named.

    ``filter_name`` carries the exchange's own spelling -- ``PRICE_FILTER``,
    ``LOT_SIZE``, ``NOTIONAL`` -- so a refusal raised locally before dispatch
    and one parsed out of a venue rejection are legible as the same condition.
    A caller must be able to read "which filter" without parsing the message.

    :param message: human-readable description.
    :param filter_name: the exchange's filter name, e.g. ``"PRICE_FILTER"``.
    """

    def __init__(self, message: str, *, filter_name: str, code: int | None = None) -> None:
        super().__init__(message, code=code)
        self.filter_name = filter_name


class ClientOrderError(ClientRefusalError, OrderError):
    """An ``OrderError`` this process computed, without asking the venue."""


class ClientFilterRejectedError(ClientRefusalError, FilterRejectedError):
    """A filter rejection this process computed from cached symbol filters."""


class ClientContractViolationError(ClientRefusalError, ContractViolationError):
    """A contract violation this process detected in its own request."""


# --- Data -------------------------------------------------------------------
class DataError(TradingBotError):
    """Missing, malformed, or insufficient market data."""


# --- Strategy ---------------------------------------------------------------
class StrategyError(TradingBotError):
    """A strategy failed to load or produced an invalid signal."""


class StrategyNotFoundError(StrategyError):
    """No strategy is registered under the requested name."""


class StrategyConfigError(StrategyError):
    """A strategy's configured parameters do not match its constructor.

    Raised for wrong parameter *names* (a typo in ``config.yaml``). Wrong
    *values* under correct names raise ``ValueError`` from the strategy itself,
    where the message can be specific about the constraint that failed.
    """


# --- Risk -------------------------------------------------------------------
# There is deliberately no risk exception. A risk outcome is a *value* in this
# system -- SizingDecision, ProtectiveLevels, RiskDecision, RiskAssessment --
# never a raise, because "too small to trade", "no placeable stop this bar" and
# "the daily-loss cap is hit" are routine answers that must carry their reason to
# an operator. `RiskError` / `RiskLimitExceeded` existed here from the scaffold
# until Phase 5 M3 and never acquired a caller; a class whose docstring read
# "risk-management rejections" named precisely the thing M1-M3 decided must not
# be an exception, so keeping it would have invited the pattern back.
#
# Genuinely incoherent *inputs* to the risk rules (non-positive price, non-finite
# ATR) still raise, as bare `ValueError` -- the same convention `indicators/`
# documents: ValueError for invalid parameters, DataError for malformed data.
# Re-add a risk exception only alongside a caller that catches it.


# --- Notifications ----------------------------------------------------------
class NotificationError(TradingBotError):
    """A notification channel failed to deliver a message."""
