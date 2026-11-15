"""Does the account hold the base the bot's own books say it holds? Read-only, and never an action.

**M5o P172 (H4 step 3(e), R-OI (5)).** The owner's ruling, verbatim: *"Hourly and after each exit,
compare the venue's BTC and ETH balances with held quantities plus persisted dust; a mismatch is a
WARNING, and a CRITICAL if it persists, and the bot never acts on it."* And step 3(e)'s prompt:
*"WARNING on a mismatch, CRITICAL if it persists for 3 consecutive checks, never an action."*

**WHAT IT COMPARES.** Per base asset, the venue's ``total`` (free plus locked, because a protective
leg locks base and the bot still owns it) against what the books account for:

* ``sellable_quantity`` of every open position in that asset (held less sold),
* plus each position's ``entry_substep`` (the base the lot step left behind, held and unsellable),
* plus every persisted CLOSED dust of the asset (the remainders the bot closed as dust, and the
  sub-step of every position it has closed), which is what the store's ``dust_closes`` holds,
* plus the base the bot found at boot and never adopted (``Portfolio.unmanaged_holdings``), which is
  on the account and is nobody's mistake.

``entry_dust`` (the residue over the protective quantity) is NOT added: it is part of held, and
adding it would count it twice (``M5o-372``).

**A MISMATCH IS REPORTED, NEVER REPAIRED.** This class holds a ``get_balances`` call and no write
method; the test client refuses every write by raising. A mismatch can be a manual trade, a
withdrawal, a transfer, an unbooked fill or a bug, and the bot cannot tell which, so it says so and
leaves the account to a human.

**A CHECK THAT CANNOT BE TRUSTED IS SKIPPED, NOT FAILED.** An asset is skipped when any of its
symbols has a position whose held is unknown (the entry is pending settlement), is held for an
operator, or owes a booking, or has a record in flight (a sale or a placement whose books have not
caught up with the balance). A skip changes no count: it is neither a match nor a mismatch, and it is
logged at ``INFO`` with its reason so a quiet hour is distinguishable from a skipped one.

**IT RUNS OFF EVERY DISPATCH PATH.** :meth:`request` only SETS an event; the timer task awaits
:meth:`wait` and calls :meth:`check`. ``Portfolio`` notifies on every exit, so a booking never waits
for a balance read (the principle of R-OI-1 (2)).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Final, Literal, Protocol

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import Callable, Collection, Iterable, Mapping

    from trading_bot.core.interfaces import ExchangeClient
    from trading_bot.core.portfolio import Portfolio

__all__ = [
    "BASE_MISMATCH_CRITICAL_AFTER",
    "BASE_RECONCILE_INTERVAL_S",
    "BaseCheck",
    "BaseReconciler",
    "expected_base",
]

_log = logging.getLogger(__name__)

#: R-OI (5): hourly. Seconds, because the timer task sleeps in seconds.
BASE_RECONCILE_INTERVAL_S: Final = 3600.0
#: Step 3(e): *"CRITICAL if it persists for 3 consecutive checks"*.
BASE_MISMATCH_CRITICAL_AFTER: Final = 3

_EVENT_CHECK = "base_check"
_EVENT_MISMATCH = "base_mismatch"
_EVENT_PERSISTENT = "base_mismatch_persistent"
_EVENT_SKIPPED = "base_check_skipped"
_EVENT_UNREADABLE = "base_check_unreadable"

_ZERO = Decimal(0)

Outcome = Literal["match", "mismatch", "skipped"]


class _DustLike(Protocol):
    """A closed dust: the store's ``DustCloseRecord`` and the domain's ``DustClose``."""

    @property
    def symbol(self) -> str: ...

    @property
    def quantity(self) -> Decimal: ...


@dataclass(frozen=True, slots=True)
class BaseCheck:
    """One asset's verdict. ``difference`` is balance minus expected, ``None`` when skipped."""

    asset: str
    outcome: Outcome
    balance: Decimal | None
    expected: Decimal | None
    difference: Decimal | None
    #: Why a check was skipped; ``""`` otherwise.
    reason: str = ""


def _base_of(symbol: str, quote_asset: str) -> str | None:
    """The base asset of ``symbol``, or ``None`` when it does not end in the quote asset."""
    if symbol.endswith(quote_asset) and symbol != quote_asset:
        return symbol.removesuffix(quote_asset)
    return None


def expected_base(
    portfolio: Portfolio, dust: Iterable[_DustLike], asset: str
) -> tuple[Decimal | None, str]:
    """What the books account for in ``asset``, or ``(None, reason)`` when they cannot say.

    PURE: reads the portfolio and the dust it is handed and nothing else. ``None`` is returned, with
    the reason, when a position in the asset has held unknown, is held for an operator or owes a
    booking: its base is accounted for by something this sum cannot see.
    """
    quote = portfolio.quote_asset
    total = _ZERO
    for position in portfolio.positions.values():
        if _base_of(position.symbol, quote) != asset:
            continue
        if position.entry_held is None:
            return None, f"{position.symbol}'s held quantity is unknown (entry not settled)"
        if position.settlement_hold:
            return None, f"{position.symbol} is held for an operator"
        if position.pending_booking is not None:
            return None, f"{position.symbol} owes a booking"
        total += position.sellable_quantity + position.entry_substep
    for record in dust:
        if _base_of(record.symbol, quote) == asset:
            total += record.quantity
    for symbol, quantity in portfolio.unmanaged_holdings.items():
        if _base_of(symbol, quote) == asset:
            total += quantity
    return total, ""


class BaseReconciler:
    """The hourly and after-exit comparison of the venue's base with the books. Read-only.

    ``assets`` is the set of base assets to check (the enabled pairs'); ``dust`` returns every
    persisted closed dust (live, so a close this process just made is in it); ``in_flight`` returns
    the symbols with a record in flight. Each is a callable so the root can hand it live state
    without this class importing the executor or the store.
    """

    def __init__(
        self,
        *,
        client: ExchangeClient,
        portfolio: Portfolio,
        assets: Collection[str],
        dust: Callable[[], Iterable[_DustLike]],
        in_flight: Callable[[], Collection[str]],
        critical_after: int = BASE_MISMATCH_CRITICAL_AFTER,
        timeout_s: float | None = None,
        attempts: int | None = 1,
    ) -> None:
        self._client = client
        self._portfolio = portfolio
        self._assets = tuple(sorted(assets))
        self._dust = dust
        self._in_flight = in_flight
        self._critical_after = critical_after
        self._timeout_s = timeout_s
        self._attempts = attempts
        self._streak: dict[str, int] = {}
        self._critical_logged: set[str] = set()
        self._event = asyncio.Event()

    # -- the trigger ------------------------------------------------------------
    def request(self) -> None:
        """Ask for a check soon. Sets an event and does nothing else, so it can be called from
        anywhere, including a booking, without awaiting or performing I/O."""
        self._event.set()

    async def wait(self, interval_s: float) -> str:
        """Wait for a request or the interval; ``"exit"`` for a request, ``"hourly"`` otherwise."""
        try:
            await asyncio.wait_for(self._event.wait(), timeout=interval_s)
        except TimeoutError:
            return "hourly"
        self._event.clear()
        return "exit"

    # -- the comparison ---------------------------------------------------------
    def streak(self, asset: str) -> int:
        """Consecutive mismatched checks of ``asset`` (zero after a match; unchanged by a skip)."""
        return self._streak.get(asset, 0)

    async def check(self, trigger: str) -> tuple[BaseCheck, ...]:
        """Compare every asset once; log; never raise on a venue failure and never write."""
        try:
            balances = await self._client.get_balances(
                timeout_s=self._timeout_s, attempts=self._attempts
            )
        except Exception as exc:
            _log.warning(
                "Base reconciliation could not read the balances; nothing was compared",
                extra={
                    "event": _EVENT_UNREADABLE,
                    "trigger": trigger,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
            )
            return ()
        totals: Mapping[str, Decimal] = {b.asset: b.free + b.locked for b in balances}
        dust = tuple(self._dust())
        busy = set(self._in_flight())
        results = tuple(
            self._check_asset(asset, totals, dust, busy, trigger) for asset in self._assets
        )
        _log.info(
            "Base reconciliation: %d matched, %d mismatched, %d skipped",
            sum(1 for r in results if r.outcome == "match"),
            sum(1 for r in results if r.outcome == "mismatch"),
            sum(1 for r in results if r.outcome == "skipped"),
            extra={
                "event": _EVENT_CHECK,
                "trigger": trigger,
                "assets": ",".join(self._assets),
            },
        )
        return results

    def _check_asset(
        self,
        asset: str,
        totals: Mapping[str, Decimal],
        dust: tuple[_DustLike, ...],
        busy: set[str],
        trigger: str,
    ) -> BaseCheck:
        quote = self._portfolio.quote_asset
        in_flight = sorted(s for s in busy if _base_of(s, quote) == asset)
        if in_flight:
            return self._skipped(asset, trigger, f"{', '.join(in_flight)} has a record in flight")
        expected, reason = expected_base(self._portfolio, dust, asset)
        if expected is None:
            return self._skipped(asset, trigger, reason)
        balance = totals.get(asset, _ZERO)
        difference = balance - expected
        if difference == 0:
            self._streak[asset] = 0
            self._critical_logged.discard(asset)
            return BaseCheck(asset, "match", balance, expected, difference)
        streak = self._streak.get(asset, 0) + 1
        self._streak[asset] = streak
        fields: dict[str, object] = {
            "asset": asset,
            "balance": balance,
            "expected": expected,
            "difference": difference,
            "consecutive": streak,
            "trigger": trigger,
        }
        if streak >= self._critical_after and asset not in self._critical_logged:
            self._critical_logged.add(asset)
            _log.critical(
                "The account's %s has differed from the bot's books for %d consecutive checks",
                asset,
                streak,
                extra={"event": _EVENT_PERSISTENT, **fields},
            )
        else:
            _log.warning(
                "The account's %s differs from the bot's books by %s",
                asset,
                difference,
                extra={"event": _EVENT_MISMATCH, **fields},
            )
        return BaseCheck(asset, "mismatch", balance, expected, difference)

    @staticmethod
    def _skipped(asset: str, trigger: str, reason: str) -> BaseCheck:
        _log.info(
            "Base reconciliation skipped %s: %s",
            asset,
            reason,
            extra={"event": _EVENT_SKIPPED, "asset": asset, "reason": reason, "trigger": trigger},
        )
        return BaseCheck(asset, "skipped", None, None, None, reason)
