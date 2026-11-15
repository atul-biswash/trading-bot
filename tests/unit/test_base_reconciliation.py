"""M5o P172 step 3(e), R-OI (5): the read-only comparison of the venue's base with the books.

Fixtures C1 to C6 of ``docs/RUN_LEDGER.md`` section 134. BTCUSDT held 0.01227 (sellable) plus a
sub-step of 0.000005, a closed dust of 0.00001, so the books account for **0.012285** of BTC. Every
figure is INVENTED; no capture holds a non-zero commission.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import pytest

from trading_bot.core.enums import PositionSide, ProtectionState
from trading_bot.core.exceptions import ExchangeConnectionError
from trading_bot.core.models import (
    Balance,
    DustClose,
    Fee,
    PendingBooking,
    Position,
    SaleSettlement,
)
from trading_bot.core.portfolio import Portfolio
from trading_bot.engine.modes import _base_reconcile_loop
from trading_bot.execution.base_reconciliation import (
    BASE_MISMATCH_CRITICAL_AFTER,
    BaseReconciler,
    expected_base,
)

D = Decimal
BAR = datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc)
NOW = datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc)
_LOGGER = "trading_bot.execution.base_reconciliation"
HELD = D("0.01227000")
SUBSTEP = D("0.00000500")
CLOSED = D("0.00001000")
EXPECTED = HELD + SUBSTEP + CLOSED


class _ReadOnlyClient:
    """Answers `get_balances` and REFUSES everything else by raising, so a write cannot happen
    quietly. `balances` is what the venue reports; an exception is raised instead."""

    def __init__(self, balances: list[Balance] | Exception) -> None:
        self.balances = balances
        self.reads = 0

    async def get_balances(
        self, *, timeout_s: float | None = None, attempts: int | None = None
    ) -> list[Balance]:
        self.reads += 1
        if isinstance(self.balances, Exception):
            raise self.balances
        return list(self.balances)

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the base reconciliation called {name}, which it must never do")


NONE_LOCKED = D("0")


def _btc(total: Decimal, *, locked: Decimal = NONE_LOCKED) -> list[Balance]:
    return [
        Balance(asset="BTC", free=total - locked, locked=locked),
        Balance(asset="ETH", free=D("0"), locked=D("0")),
        Balance(asset="USDT", free=D("5000"), locked=D("0")),
    ]


def _position(symbol: str = "BTCUSDT", *, held: bool = True) -> Position:
    position = Position(
        symbol=symbol,
        side=PositionSide.LONG,
        quantity=D("0.01230000"),
        entry_price=D("80000"),
        entry_fill_price=D("80000"),
        entry_quote_total=D("984"),
        entry_bar_time=BAR,
        protection=ProtectionState.UNKNOWN,
    )
    if held:
        position.record_held(HELD, D("0"), SUBSTEP)
    return position


def _dust(quantity: Decimal = CLOSED, symbol: str = "BTCUSDT") -> DustClose:
    return DustClose(
        symbol=symbol,
        entry_bar_time=BAR,
        quantity=quantity,
        reason="entry_fee_sub_step",
        realised=D("0"),
        closed_at=NOW,
    )


def _reconciler(
    client: _ReadOnlyClient,
    portfolio: Portfolio | None = None,
    *,
    dust: list[DustClose] | None = None,
    in_flight: set[str] | None = None,
) -> BaseReconciler:
    book = portfolio if portfolio is not None else Portfolio(free_quote=D("5000"))
    if portfolio is None:
        book.positions["BTCUSDT"] = _position()
    records = [_dust()] if dust is None else dust
    return BaseReconciler(
        client=client,  # type: ignore[arg-type]
        portfolio=book,
        assets={"BTC", "ETH"},
        dust=lambda: records,
        in_flight=lambda: in_flight or set(),
    )


def _loud(
    caplog: pytest.LogCaptureFixture, level: int = logging.WARNING
) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == _LOGGER and r.levelno >= level]


# --------------------------------------------------------------------------
# The expected figure
# --------------------------------------------------------------------------
class TestWhatTheBooksAccountFor:
    def test_it_is_sellable_plus_substep_plus_closed_dust(self) -> None:
        """MUTATION: leave the sub-step out (survey `k1`); leave the closed dust out (`k2`)."""
        portfolio = Portfolio(free_quote=D("5000"), positions={"BTCUSDT": _position()})

        expected, reason = expected_base(portfolio, [_dust()], "BTC")

        assert (expected, reason) == (EXPECTED, "")

    def test_the_residue_is_not_added_because_it_is_part_of_held(self) -> None:
        """`entry_dust` is held beyond the legs; adding it would count it twice (`M5o-372`).

        MUTATION: add `entry_dust` (survey `k3`)."""
        position = _position()
        position.record_held(HELD, D("0.00001"), SUBSTEP)
        portfolio = Portfolio(free_quote=D("5000"), positions={"BTCUSDT": position})

        expected, _ = expected_base(portfolio, [], "BTC")

        assert expected == HELD + SUBSTEP

    def test_a_part_already_sold_comes_off(self) -> None:
        position = _position()
        position.exited_quantity = D("0.01")
        portfolio = Portfolio(free_quote=D("5000"), positions={"BTCUSDT": position})

        expected, _ = expected_base(portfolio, [], "BTC")

        assert expected == HELD - D("0.01") + SUBSTEP

    def test_the_boots_unmanaged_holding_is_counted(self) -> None:
        """Base the bot found and never adopted is on the account and is nobody's mistake.

        MUTATION: ignore `unmanaged_holdings` (survey `k4`)."""
        portfolio = Portfolio(free_quote=D("5000"), unmanaged_holdings={"ETHUSDT": D("2")})

        expected, _ = expected_base(portfolio, [], "ETH")

        assert expected == D("2")

    def test_another_assets_dust_is_not_counted(self) -> None:
        portfolio = Portfolio(free_quote=D("5000"))

        expected, _ = expected_base(portfolio, [_dust(symbol="ETHUSDT")], "BTC")

        assert expected == D("0")

    @pytest.mark.parametrize("state", ["unsettled", "held-for-operator", "owes-a-booking"])
    def test_a_position_the_books_cannot_account_for_gives_no_figure(self, state: str) -> None:
        position = _position(held=state != "unsettled")
        if state == "held-for-operator":
            position.hold_settlement()
        if state == "owes-a-booking":
            position.pending_booking = PendingBooking(
                order_id="9",
                quantity=HELD,
                quote_total=D("990"),
                total_source="venue",
                settlement=SaleSettlement(
                    fee=Fee(amount=D("0"), asset="USDT"), filled_at=NOW, fill_count=1
                ),
            )
        portfolio = Portfolio(free_quote=D("5000"), positions={"BTCUSDT": position})

        expected, reason = expected_base(portfolio, [], "BTC")

        assert expected is None and reason


# --------------------------------------------------------------------------
# The checks
# --------------------------------------------------------------------------
class TestTheChecks:
    async def test_c1_an_exact_match_is_quiet(self, caplog: pytest.LogCaptureFixture) -> None:
        client = _ReadOnlyClient(_btc(EXPECTED))
        reconciler = _reconciler(client)

        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            results = await reconciler.check("hourly")

        assert {r.asset: r.outcome for r in results} == {"BTC": "match", "ETH": "match"}
        assert _loud(caplog) == []
        assert reconciler.streak("BTC") == 0

    async def test_c2_a_transient_mismatch_warns_once_and_clears(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """MUTATION: a match leaves the count standing (survey `k5`)."""
        client = _ReadOnlyClient(_btc(EXPECTED + D("0.001")))
        reconciler = _reconciler(client)

        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            await reconciler.check("hourly")
            assert reconciler.streak("BTC") == 1
            client.balances = _btc(EXPECTED)
            await reconciler.check("hourly")

        loud = _loud(caplog)
        assert [vars(r).get("event") for r in loud] == ["base_mismatch"]
        assert vars(loud[0]).get("difference") == D("0.001")
        assert reconciler.streak("BTC") == 0

    async def test_c3_a_persistent_mismatch_is_critical_on_the_third_check_once(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Two WARNINGs, then ONE CRITICAL, then WARNINGs again, and a match re-arms it.

        MUTATION: CRITICAL at two (survey `k6`) or four (`k7`); CRITICAL on every check after the
        third (`k8`)."""
        assert BASE_MISMATCH_CRITICAL_AFTER == 3
        client = _ReadOnlyClient(_btc(EXPECTED + D("0.001")))
        reconciler = _reconciler(client)

        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            for _ in range(4):
                await reconciler.check("hourly")

        events = [vars(r).get("event") for r in _loud(caplog)]
        assert events == [
            "base_mismatch",
            "base_mismatch",
            "base_mismatch_persistent",
            "base_mismatch",
        ]
        assert [r.levelno for r in _loud(caplog)] == [
            logging.WARNING,
            logging.WARNING,
            logging.CRITICAL,
            logging.WARNING,
        ]
        caplog.clear()
        client.balances = _btc(EXPECTED)
        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            await reconciler.check("hourly")
            client.balances = _btc(EXPECTED + D("0.001"))
            for _ in range(3):
                await reconciler.check("hourly")
        assert [r.levelno for r in _loud(caplog)][-1] == logging.CRITICAL

    async def test_c4_persisted_dust_explains_a_difference_and_its_absence_does_not(self) -> None:
        """MUTATION: ignore the closed dust (survey `k2`)."""
        client = _ReadOnlyClient(_btc(EXPECTED))

        with_dust = await _reconciler(client).check("hourly")
        without = await _reconciler(client, dust=[]).check("hourly")

        assert {r.asset: r.outcome for r in with_dust}["BTC"] == "match"
        btc = next(r for r in without if r.asset == "BTC")
        assert btc.outcome == "mismatch"
        assert btc.difference == CLOSED

    async def test_c5_an_open_position_mid_exit_is_skipped_not_compared(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A sale in flight has moved the balance before the books: not a mismatch.

        MUTATION: compare it anyway (survey `k9`)."""
        client = _ReadOnlyClient(_btc(D("0")))
        reconciler = _reconciler(client, in_flight={"BTCUSDT"})

        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            results = await reconciler.check("exit")

        btc = next(r for r in results if r.asset == "BTC")
        assert (btc.outcome, btc.balance, btc.difference) == ("skipped", None, None)
        assert "in flight" in btc.reason
        assert _loud(caplog) == []
        assert reconciler.streak("BTC") == 0
        skips = [r for r in caplog.records if vars(r).get("event") == "base_check_skipped"]
        assert [vars(r).get("asset") for r in skips] == ["BTC"]

    async def test_a_skip_neither_counts_nor_clears(self) -> None:
        client = _ReadOnlyClient(_btc(EXPECTED + D("0.001")))
        busy: set[str] = set()
        reconciler = _reconciler(client, in_flight=busy)
        await reconciler.check("hourly")
        busy.add("BTCUSDT")
        await reconciler.check("hourly")

        assert reconciler.streak("BTC") == 1

    async def test_locked_base_counts_because_a_protective_leg_locks_it(self) -> None:
        """MUTATION: compare `free` alone (survey `k10`)."""
        client = _ReadOnlyClient(_btc(EXPECTED, locked=HELD))

        results = await _reconciler(client).check("hourly")

        assert {r.asset: r.outcome for r in results}["BTC"] == "match"

    async def test_an_asset_the_account_does_not_list_holds_zero(self) -> None:
        client = _ReadOnlyClient([Balance(asset="USDT", free=D("5000"), locked=D("0"))])
        portfolio = Portfolio(free_quote=D("5000"))

        results = await _reconciler(client, portfolio, dust=[]).check("hourly")

        assert {r.outcome for r in results} == {"match"}

    async def test_c6_it_never_acts_it_only_reads(self, caplog: pytest.LogCaptureFixture) -> None:
        """The client refuses every method but `get_balances`; a persistent mismatch still
        completes. MUTATION: add a corrective call (survey `k11`)."""
        client = _ReadOnlyClient(_btc(EXPECTED + D("5")))
        reconciler = _reconciler(client)

        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            for _ in range(5):
                await reconciler.check("hourly")

        assert client.reads == 5
        assert reconciler.streak("BTC") == 5

    async def test_an_unreadable_balance_is_reported_and_changes_no_count(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = _ReadOnlyClient(_btc(EXPECTED + D("0.001")))
        reconciler = _reconciler(client)
        await reconciler.check("hourly")
        caplog.clear()
        client.balances = ExchangeConnectionError("reset")

        with caplog.at_level(logging.DEBUG, logger=_LOGGER):
            results = await reconciler.check("hourly")

        assert results == ()
        assert [vars(r).get("event") for r in _loud(caplog)] == ["base_check_unreadable"]
        assert reconciler.streak("BTC") == 1


# --------------------------------------------------------------------------
# The trigger and the loop
# --------------------------------------------------------------------------
class TestTheTrigger:
    async def test_a_request_wakes_the_wait_as_an_exit(self) -> None:
        reconciler = _reconciler(_ReadOnlyClient(_btc(EXPECTED)))
        reconciler.request()

        assert await reconciler.wait(1000.0) == "exit"

    async def test_no_request_waits_out_the_hour(self) -> None:
        reconciler = _reconciler(_ReadOnlyClient(_btc(EXPECTED)))

        assert await reconciler.wait(0.01) == "hourly"

    async def test_a_request_is_consumed_by_the_wait_that_answers_it(self) -> None:
        reconciler = _reconciler(_ReadOnlyClient(_btc(EXPECTED)))
        reconciler.request()
        await reconciler.wait(1000.0)

        assert await reconciler.wait(0.01) == "hourly"

    async def test_a_booking_asks_for_a_check_and_a_part_does_too(self) -> None:
        """Through the real ledger: a whole close and a part each set the flag; no booking does not.

        MUTATION: the portfolio never notifies (survey `k12`); only whole closes notify (`k13`)."""
        reconciler = _reconciler(_ReadOnlyClient(_btc(EXPECTED)))
        portfolio = Portfolio(free_quote=D("5000"), positions={"BTCUSDT": _position()})
        portfolio.exit_listeners.append(reconciler.request)
        assert await reconciler.wait(0.01) == "hourly"

        portfolio.book_partial_exit(
            "BTCUSDT",
            order_id="1",
            quantity=D("0.005"),
            quote_total=D("400"),
            fee=Fee(amount=D("0.4"), asset="USDT"),
            now=NOW,
        )
        assert await reconciler.wait(0.01) == "exit"

        portfolio.close_position(
            "BTCUSDT", exit_quote_total=D("590"), now=NOW, fee=Fee(amount=D("0.59"), asset="USDT")
        )
        assert await reconciler.wait(0.01) == "exit"

    async def test_a_listener_that_raises_cannot_undo_a_booking(self) -> None:
        portfolio = Portfolio(free_quote=D("5000"), positions={"BTCUSDT": _position()})

        def broken() -> None:
            raise RuntimeError("a listener must not raise, and if it does the booking stands")

        portfolio.exit_listeners.append(broken)

        portfolio.close_position(
            "BTCUSDT", exit_quote_total=D("990"), now=NOW, fee=Fee(amount=D("0.99"), asset="USDT")
        )

        assert "BTCUSDT" not in portfolio.positions


class _ScriptedReconciler:
    """Stands in for the reconciler in the loop: scripted triggers, a recorded check list."""

    def __init__(self, triggers: list[str], *, fail_first: bool = False) -> None:
        self._triggers = list(triggers)
        self.checked: list[str] = []
        self._fail_first = fail_first

    async def wait(self, interval_s: float) -> str:
        if not self._triggers:
            raise asyncio.CancelledError
        return self._triggers.pop(0)

    async def check(self, trigger: str) -> tuple[()]:
        self.checked.append(trigger)
        if self._fail_first and len(self.checked) == 1:
            raise RuntimeError("one bad check")
        return ()


class TestTheLoop:
    async def test_it_checks_on_every_trigger_and_survives_a_failed_check(self) -> None:
        """MUTATION: drop the `try` (survey `k14`): one failed check ends the comparison for good."""
        scripted = _ScriptedReconciler(["hourly", "exit", "hourly"], fail_first=True)

        with pytest.raises(asyncio.CancelledError):
            await _base_reconcile_loop(scripted, interval_s=1.0)  # type: ignore[arg-type]

        assert scripted.checked == ["hourly", "exit", "hourly"]
