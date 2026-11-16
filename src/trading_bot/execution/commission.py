"""The commission-rate reader: the venue's predicted taker fee, per symbol, read hourly.

**M5o P170 (H4, R-OI (1)).** The owner's ruling, verbatim: *"Rate: GET
/api/v3/account/commission per symbol, read at boot and hourly; the predicted rate is the taker
total (standard + tax + special)."* This module READS and HOLDS a rate. **Nothing here multiplies
by it**: the protective quantity (R-OI (2)) and the affordability allowance (R-OI (7)) are later
steps, so at this commit no order, no quantity and no balance check changes.

**TWO SOURCES, AND THE BOOT REFUSES ONLY WHEN NEITHER ANSWERS** (reading 3 of
``docs/M5O_CHARTER_DRAFT.md`` section 20). The per-symbol endpoint is the first source. When it
fails, for any reason, the account endpoint's ``commissionRates.taker`` is the second, **read at
most once per pass and shared by every symbol that needs it**. A symbol for which both fail makes
:meth:`CommissionRateBook.read_all` raise :class:`CommissionRateUnavailableError`, naming it.

**NO RATE IS EVER ASSUMED.** :meth:`CommissionRateBook.rate_for` raises for a symbol it holds none
for. Zero is a REAL answer on Testnet (``docs/RUN_LEDGER.md`` section 120), so an unknown rate
read as zero would size every protective leg at the whole entry and look like Testnet doing it.

**"HOURLY" IS A CANDLE, NOT A TIMER** (reading 4). The bot has no timer for this
(``_watermark_loop`` is the only one, and M5l deferred timer-driven reconciliation), so
:meth:`CommissionRateBook.refresh_if_due` is called from every candle and acts on the first one at
least an hour after the last read. **The ATTEMPT restarts the hour, not the success** (``M5o-319``):
a failing endpoint costs one burst of calls an hour, not one a minute. A symbol whose refresh fails
keeps its last good rate with a WARNING, and the method never raises.

**ANNOTATED AT M5o P171 (R-OI-1 (2) AND (3)): *"IS CALLED FROM EVERY CANDLE"* IS NO LONGER TRUE.**
The owner ruled that the refresh *"runs only on the timer task, off every dispatch path, so it
needs no coherence-validator term; any dispatch path awaiting it is a defect"*. It is called from
the root's timer task (``_commission_refresh_loop``) and from nowhere on the candle pipeline, and
the reconciliation driver holds no book. **What survives:** the ATTEMPT restarts the hour, a
failing symbol keeps its last good rate with a WARNING, and the method never raises. **What is
added (3):** :meth:`CommissionRateBook._check_stale` logs ONE ``CRITICAL`` when a symbol's rate has
gone 24 hours without a successful refresh, re-armed only when every symbol has succeeded.

**ANNOTATED AT M5o P171 (the second prompt of that number; H7 preparation): *"NO RATE IS EVER
ASSUMED"* HAS ONE CONFIGURED EXCEPTION, AND *"A symbol for which both fail makes ``read_all``
raise"* IS NOT TRUE UNDER IT.** ``exchange.testnet_commission_rate_override`` is an operator's
stated rate, never a default, and with it set :class:`CommissionRateBook` holds that rate for every
symbol it was given, makes **no venue call at all** at boot or on refresh, and logs one ``WARNING``
carrying the value. The root refuses the key under any mode but ``testnet``, so a real venue's
rate can never be replaced by one. **What survives:** an unknown symbol still raises, a zero is
still never assumed for one, and without the key everything above is as written.

**THE WEIGHT IS RECORDED.** Both endpoints are DOCUMENTED at IP weight 20 per call
(``docs/RUN_LEDGER.md`` section 120; nothing measured it), as :data:`COMMISSION_SYMBOL_WEIGHT` and
:data:`COMMISSION_ACCOUNT_WEIGHT`. A failed call is counted, because the venue charges the request
and not the answer. Every ``commission_rate_read`` line carries the ``weight`` its call spent, the
summary line carries the pass's total, and :attr:`CommissionRateBook.weight_spent` accumulates.

**EVERY CALL IS BOUNDED** by the :class:`CallBounds` it is given, which the root builds from
``reconcile_deadline_s`` at one attempt, as for the settlement fetch. The refresh is NOT a term in
the coherence validator: at most ``2 x 3.0 s`` on one candle an hour for the shipped two pairs,
charged to the candle pipeline (the owner's ``M5o-073`` question, asked again in section 128).
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Final

from trading_bot.core.enums import CommissionSource
from trading_bot.core.exceptions import CommissionRateUnavailableError
from trading_bot.core.models import CommissionRate
from trading_bot.utils.helpers import utc_now
from trading_bot.utils.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import datetime
    from decimal import Decimal

    from trading_bot.core.interfaces import ExchangeClient
    from trading_bot.execution.dispatch_budget import CallBounds

__all__ = [
    "COMMISSION_ACCOUNT_WEIGHT",
    "COMMISSION_REFRESH_INTERVAL",
    "COMMISSION_STALE_AFTER",
    "COMMISSION_SYMBOL_WEIGHT",
    "CommissionRateBook",
]

_log = get_logger(__name__)

#: ``GET /api/v3/account/commission``, IP weight per call. DOCUMENTED, not measured (section 120).
COMMISSION_SYMBOL_WEIGHT: Final = 20
#: ``GET /api/v3/account``, IP weight per call. DOCUMENTED, not measured (section 120).
COMMISSION_ACCOUNT_WEIGHT: Final = 20
#: How long a read stands before the next candle re-reads it (R-OI (1): "hourly").
COMMISSION_REFRESH_INTERVAL: Final = timedelta(hours=1)
#: R-OI-1 (3): how long a rate may go unrefreshed before one CRITICAL says so.
COMMISSION_STALE_AFTER: Final = timedelta(hours=24)
_EVENT_STALE: Final = "commission_rates_stale"

_EVENT_READ: Final = "commission_rate_read"
_EVENT_READ_SUMMARY: Final = "commission_rates_read"
_EVENT_SOURCE_FAILED: Final = "commission_rate_source_failed"
_EVENT_CHANGED: Final = "commission_rate_changed"
_EVENT_REFRESH_FAILED: Final = "commission_rate_refresh_failed"
#: The ``WARNING`` logged once at boot when the rates are the config's override and not the venue's.
_EVENT_OVERRIDE: Final = "commission_rate_override"
_PHASE_BOOT: Final = "boot"
_PHASE_REFRESH: Final = "refresh"


class CommissionRateBook:
    """The taker commission rate of each enabled symbol, read at boot and re-read hourly.

    Single-threaded like the rest of the bot: it is called from the candle pipeline and from the
    root's boot, never concurrently.
    """

    def __init__(
        self,
        *,
        client: ExchangeClient,
        symbols: Sequence[str],
        bounds: CallBounds,
        clock: Callable[[], datetime] = utc_now,
        interval: timedelta = COMMISSION_REFRESH_INTERVAL,
        override: Decimal | None = None,
    ) -> None:
        """``override`` is ``exchange.testnet_commission_rate_override`` (M5o P171, H7 preparation).

        **The book does not know the mode and does not check it**: the root refuses the key under
        any mode but ``testnet`` before this is built, and passes it here only after that. With
        one set the book holds it for every symbol and reads the venue for nothing.
        """
        self._client = client
        self._override = override
        #: De-duplicated, order kept: a symbol on two timeframes is one symbol.
        self._symbols = tuple(dict.fromkeys(symbols))
        self._bounds = bounds
        self._clock = clock
        self._interval = interval
        self._rates: dict[str, CommissionRate] = {}
        self._last_read_at: datetime | None = None
        #: R-OI-1 (3): when each symbol's rate was last read SUCCESSFULLY (the boot read counts),
        #: the instant the 24-hour alarm measures from; and the first attempt, which stands in for
        #: a symbol that has never succeeded.
        self._last_success: dict[str, datetime] = {}
        self._first_read_at: datetime | None = None
        self._stale_alarmed = False
        self._weight_spent = 0

    # -- what it holds -------------------------------------------------------
    @property
    def symbols(self) -> tuple[str, ...]:
        """The symbols it reads, de-duplicated, in the order it was given them."""
        return self._symbols

    @property
    def last_read_at(self) -> datetime | None:
        """When the last read was ATTEMPTED (success or not), or ``None`` before the first."""
        return self._last_read_at

    @property
    def override(self) -> Decimal | None:
        """The configured Testnet override this book holds in place of the venue's rates, or ``None``."""
        return self._override

    @property
    def weight_spent(self) -> int:
        """IP weight spent by every call this book has made, failed calls included. DOCUMENTED figures."""
        return self._weight_spent

    def rate_for(self, symbol: str) -> Decimal:
        """The held taker rate for ``symbol``.

        :raises CommissionRateUnavailableError: it holds none. **Never zero for an unknown
            symbol**: zero is a real Testnet answer and must not stand for "not read".
        """
        rate = self._rates.get(symbol)
        if rate is None:
            raise CommissionRateUnavailableError(
                f"no commission rate is held for {symbol!r}: it was not read, or neither the "
                "symbol endpoint nor the account endpoint answered for it"
            )
        return rate.taker

    def source_for(self, symbol: str) -> CommissionSource:
        """Which endpoint the held rate for ``symbol`` came from.

        :raises CommissionRateUnavailableError: it holds none.
        """
        rate = self._rates.get(symbol)
        if rate is None:
            raise CommissionRateUnavailableError(f"no commission rate is held for {symbol!r}")
        return rate.source

    # -- the boot read -------------------------------------------------------
    async def read_all(self) -> None:
        """Read every symbol's rate once. The boot's read: it REFUSES only when no source answers.

        :raises CommissionRateUnavailableError: for one or more symbols NEITHER source answered,
            naming them. Every rate read before the refusal is held.
        """
        self._last_read_at = self._clock()
        self._first_read_at = self._last_read_at
        if self._override is not None:
            self._hold_override(self._override, now=self._last_read_at)
            return
        weight_before = self._weight_spent
        found, missing = await self._read_symbols()
        self._rates.update(found)
        for symbol in found:
            self._last_success[symbol] = self._last_read_at
        self._log_summary(_PHASE_BOOT, found=found, missing=missing, weight_before=weight_before)
        if missing:
            raise CommissionRateUnavailableError(
                "no commission rate source answered for "
                + ", ".join(missing)
                + ": neither GET /api/v3/account/commission nor the account's commissionRates. "
                "The bot will not size a protective quantity on a rate it does not know"
            )

    def _hold_override(self, override: Decimal, *, now: datetime) -> None:
        """Hold ``override`` for every symbol, spend no weight, and say so ONCE at WARNING."""
        for symbol in self._symbols:
            self._rates[symbol] = CommissionRate(
                symbol=symbol, taker=override, source=CommissionSource.CONFIG_OVERRIDE
            )
            self._last_success[symbol] = now
        _log.warning(
            "The commission rate is the CONFIG OVERRIDE %s for %s, not the venue's: no rate is "
            "read from the venue (exchange.testnet_commission_rate_override, Testnet only)",
            override,
            ", ".join(self._symbols),
            extra={
                "event": _EVENT_OVERRIDE,
                "rate": override,
                "symbols": ",".join(self._symbols),
                "source": CommissionSource.CONFIG_OVERRIDE.value,
            },
        )
        self._log_summary(
            _PHASE_BOOT, found=dict(self._rates), missing=(), weight_before=self._weight_spent
        )

    # -- the hourly refresh --------------------------------------------------
    async def refresh_if_due(self) -> None:
        """Re-read every rate when an hour has passed since the last attempt. **Never raises.**

        The ATTEMPT restarts the hour. A symbol whose refresh fails keeps its last good rate with
        a WARNING; a rate that changed logs one WARNING carrying the old and the new. **Under a
        configured override it returns at once**: there is no venue rate to refresh, so it makes
        no call, writes no line and raises no 24-hour alarm for a rate nobody reads.
        """
        if self._override is not None:
            return
        try:
            now = self._clock()
            if self._last_read_at is not None and now - self._last_read_at < self._interval:
                return
            self._last_read_at = now
            if self._first_read_at is None:
                self._first_read_at = now
            weight_before = self._weight_spent
            found, missing = await self._read_symbols()
            for symbol, rate in found.items():
                previous = self._rates.get(symbol)
                self._rates[symbol] = rate
                self._last_success[symbol] = now
                if previous is not None and previous.taker != rate.taker:
                    _log.warning(
                        "%s: the commission rate changed from %s to %s",
                        symbol,
                        previous.taker,
                        rate.taker,
                        extra={
                            "event": _EVENT_CHANGED,
                            "symbol": symbol,
                            "previous": previous.taker,
                            "rate": rate.taker,
                            "source": rate.source.value,
                        },
                    )
            for symbol in missing:
                held = self._rates.get(symbol)
                _log.warning(
                    "%s: the commission rate could not be refreshed; %s",
                    symbol,
                    "the last good rate is kept" if held is not None else "no rate is held",
                    extra={
                        "event": _EVENT_REFRESH_FAILED,
                        "symbol": symbol,
                        "kept_rate": None if held is None else held.taker,
                    },
                )
            self._log_summary(
                _PHASE_REFRESH, found=found, missing=missing, weight_before=weight_before
            )
            self._check_stale(now)
        except Exception as exc:  # a refresh must never stop the timer task
            _log.error(
                "The commission-rate refresh failed unexpectedly; the held rates are kept",
                extra={
                    "event": _EVENT_REFRESH_FAILED,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )

    # -- the 24-hour alarm ---------------------------------------------------
    def _check_stale(self, now: datetime) -> None:
        """ONE ``CRITICAL`` when a symbol's rate has not been refreshed for 24 hours. R-OI-1 (3).

        The ruling: *"A failed refresh restarts the hour, logs a WARNING, and logs one CRITICAL if
        no refresh has succeeded for 24 hours."* Read per book (a book with one dead symbol still
        sizes the others) and per symbol for the message: the alarm names every symbol whose last
        success is 24 hours old or more, **once**, and is re-armed only when every symbol has
        succeeded since. A symbol that never succeeded is measured from the first attempt.
        """
        stale = tuple(
            symbol
            for symbol in self._symbols
            if self._first_read_at is not None
            and now - self._last_success.get(symbol, self._first_read_at) >= COMMISSION_STALE_AFTER
        )
        if not stale:
            self._stale_alarmed = False
            return
        if self._stale_alarmed:
            return
        self._stale_alarmed = True
        _log.critical(
            "No commission rate has been refreshed for %s for 24 hours or more; the held rates "
            "are STALE and still size the protective quantity",
            ", ".join(stale),
            extra={
                "event": _EVENT_STALE,
                "symbols": ",".join(stale),
                "stale_after_s": COMMISSION_STALE_AFTER.total_seconds(),
            },
        )

    # -- one read of every symbol -------------------------------------------
    async def _read_symbols(self) -> tuple[dict[str, CommissionRate], tuple[str, ...]]:
        """Each symbol from its own endpoint, else from the account's, which is read at most once."""
        found: dict[str, CommissionRate] = {}
        missing: list[str] = []
        account: CommissionRate | None = None
        account_tried = False
        for symbol in self._symbols:
            rate = await self._try_symbol(symbol)
            if rate is None:
                account_weight = 0
                if not account_tried:
                    account_tried = True
                    account = await self._try_account()
                    account_weight = COMMISSION_ACCOUNT_WEIGHT
                if account is None:
                    missing.append(symbol)
                    continue
                rate = CommissionRate(
                    symbol=symbol, taker=account.taker, source=CommissionSource.ACCOUNT_ENDPOINT
                )
                # The weight is spent by the call that supplied it; a symbol that reuses an
                # answer already read spent none of its own.
                self._log_read(rate, weight=account_weight)
            else:
                self._log_read(rate, weight=COMMISSION_SYMBOL_WEIGHT)
            found[symbol] = rate
        return found, tuple(missing)

    async def _try_symbol(self, symbol: str) -> CommissionRate | None:
        self._weight_spent += COMMISSION_SYMBOL_WEIGHT
        try:
            return await self._client.get_commission_rate(
                symbol, timeout_s=self._bounds.timeout_s, attempts=self._bounds.attempts
            )
        except Exception as exc:
            self._log_source_failed(
                symbol, CommissionSource.SYMBOL_ENDPOINT, COMMISSION_SYMBOL_WEIGHT, exc
            )
            return None

    async def _try_account(self) -> CommissionRate | None:
        self._weight_spent += COMMISSION_ACCOUNT_WEIGHT
        try:
            return await self._client.get_account_commission_rate(
                timeout_s=self._bounds.timeout_s, attempts=self._bounds.attempts
            )
        except Exception as exc:
            self._log_source_failed(
                None, CommissionSource.ACCOUNT_ENDPOINT, COMMISSION_ACCOUNT_WEIGHT, exc
            )
            return None

    # -- the lines -----------------------------------------------------------
    @staticmethod
    def _log_read(rate: CommissionRate, *, weight: int) -> None:
        _log.info(
            "%s: commission rate %s from the %s",
            rate.symbol,
            rate.taker,
            rate.source.value,
            extra={
                "event": _EVENT_READ,
                "symbol": rate.symbol,
                "rate": rate.taker,
                "source": rate.source.value,
                "weight": weight,
            },
        )

    @staticmethod
    def _log_source_failed(
        symbol: str | None, source: CommissionSource, weight: int, exc: Exception
    ) -> None:
        _log.warning(
            "A commission-rate source failed",
            extra={
                "event": _EVENT_SOURCE_FAILED,
                "symbol": symbol,
                "source": source.value,
                "weight": weight,
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
        )

    def _log_summary(
        self,
        phase: str,
        *,
        found: dict[str, CommissionRate],
        missing: tuple[str, ...],
        weight_before: int,
    ) -> None:
        _log.info(
            "Commission rates read: %d held, %d missing",
            len(found),
            len(missing),
            extra={
                "event": _EVENT_READ_SUMMARY,
                "phase": phase,
                "read": len(found),
                "missing": len(missing),
                "weight": self._weight_spent - weight_before,
                "weight_total": self._weight_spent,
            },
        )
