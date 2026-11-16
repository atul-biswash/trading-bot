"""M5o P170 (H4, R-OI (1)): the commission-rate reader, its mappers, its adapter and its book.

Every figure is worked by hand on INVENTED non-zero rates, because every rate Testnet reports is
zero (``docs/RUN_LEDGER.md`` section 120). Fixtures F1 to F9 are section 128's.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from trading_bot.core.enums import CommissionSource
from trading_bot.core.exceptions import (
    CommissionRateUnavailableError,
    ExchangeAPIError,
    ExchangeConnectionError,
)
from trading_bot.core.models import CommissionRate
from trading_bot.exchange.binance_client import BinanceClient
from trading_bot.exchange.models import to_account_commission_rate, to_commission_rate
from trading_bot.execution.commission import (
    COMMISSION_ACCOUNT_WEIGHT,
    COMMISSION_REFRESH_INTERVAL,
    COMMISSION_SYMBOL_WEIGHT,
    CommissionRateBook,
)
from trading_bot.execution.dispatch_budget import CallBounds

D = Decimal
_BOOK_LOGGER = "trading_bot.execution.commission"
BTC, ETH = "BTCUSDT", "ETHUSDT"
START = datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc)
BOUNDS = CallBounds(timeout_s=3.0, attempts=1)

#: What Testnet answered for BTCUSDT on 2026-11-10 (section 120): every rate zero.
ZERO_PAYLOAD: dict[str, Any] = {
    "symbol": BTC,
    "standardCommission": {"maker": "0.00000000", "taker": "0.00000000",
                           "buyer": "0.00000000", "seller": "0.00000000"},
    "specialCommission": {"maker": "0.00000000", "taker": "0.00000000",
                          "buyer": "0.00000000", "seller": "0.00000000"},
    "taxCommission": {"maker": "0.00000000", "taker": "0.00000000",
                      "buyer": "0.00000000", "seller": "0.00000000"},
    "discount": {"enabledForAccount": True, "enabledForSymbol": True,
                 "discountAsset": None, "discount": "0.00000000"},
}  # fmt: skip


def _paying_payload() -> dict[str, Any]:
    """INVENTED: maker differs from taker in every section, so reading the wrong key is visible.

    taker: 0.00075000 + 0.00010000 + 0.00005000 = **0.00090000**. The maker figures sum to
    0.00060000 + 0.00020000 + 0.00030000 = 0.00110000.
    """
    return {
        "symbol": BTC,
        "standardCommission": {"maker": "0.00060000", "taker": "0.00075000",
                               "buyer": "0.00000000", "seller": "0.00000000"},
        "taxCommission": {"maker": "0.00020000", "taker": "0.00010000",
                          "buyer": "0.00000000", "seller": "0.00000000"},
        "specialCommission": {"maker": "0.00030000", "taker": "0.00005000",
                              "buyer": "0.00000000", "seller": "0.00000000"},
        "discount": {"enabledForAccount": True, "enabledForSymbol": True,
                     "discountAsset": "BNB", "discount": "0.75000000"},
    }  # fmt: skip


def _account_payload(taker: str = "0.00100000") -> dict[str, Any]:
    """The part of ``GET /api/v3/account`` the fallback reads (section 120's sixteen keys, trimmed)."""
    return {
        "makerCommission": 10,
        "takerCommission": 10,
        "commissionRates": {"maker": "0.00200000", "taker": taker,
                            "buyer": "0.00000000", "seller": "0.00000000"},
        "balances": [],
    }  # fmt: skip


# --------------------------------------------------------------------------
# The domain value
# --------------------------------------------------------------------------
class TestTheRateValue:
    def test_zero_is_a_real_rate(self) -> None:
        rate = CommissionRate(symbol=BTC, taker=D("0"), source=CommissionSource.SYMBOL_ENDPOINT)

        assert rate.taker == D("0")

    def test_a_rate_of_one_is_refused(self) -> None:
        """`1 - rate` would be zero, and a netted quantity would be nothing.

        MUTATION: accept `<= 1` (the boundary).
        """
        with pytest.raises(ValidationError, match="0 <= rate < 1"):
            CommissionRate(symbol=BTC, taker=D("1"), source=CommissionSource.SYMBOL_ENDPOINT)

    def test_a_negative_rate_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="0 <= rate < 1"):
            CommissionRate(symbol=BTC, taker=D("-0.001"), source=CommissionSource.SYMBOL_ENDPOINT)

    def test_a_float_rate_is_refused_by_the_money_guard(self) -> None:
        with pytest.raises(ValidationError):
            CommissionRate(symbol=BTC, taker=0.001, source=CommissionSource.SYMBOL_ENDPOINT)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# The mappers
# --------------------------------------------------------------------------
class TestTheMappers:
    def test_zero_rates_read_as_zero_from_the_symbol_endpoint(self) -> None:
        """F1: what Testnet really answers."""
        rate = to_commission_rate(ZERO_PAYLOAD)

        assert rate.taker == D("0")
        assert rate.symbol == BTC
        assert rate.source is CommissionSource.SYMBOL_ENDPOINT

    def test_the_taker_total_is_standard_plus_tax_plus_special(self) -> None:
        """F2: exactly 0.00090000, never the maker total, never a sum missing a section.

        MUTATION: drop the tax section; read `maker` for `taker`.
        """
        rate = to_commission_rate(_paying_payload())

        assert rate.taker == D("0.00090000")
        assert rate.taker != D("0.00110000")
        assert rate.taker != D("0.00080000")

    def test_the_discount_object_is_not_applied(self) -> None:
        """R-OI (6): the settled fill's asset is the authority, so the 0.75 multiplier is ignored."""
        assert to_commission_rate(_paying_payload()).taker == D("0.00090000")

    @pytest.mark.parametrize(
        "section", ["standardCommission", "taxCommission", "specialCommission"]
    )
    def test_a_missing_section_refuses_and_never_defaults_to_zero(self, section: str) -> None:
        payload = _paying_payload()
        del payload[section]

        with pytest.raises(ExchangeAPIError, match=f"missing {section}.taker"):
            to_commission_rate(payload)

    def test_a_section_without_a_taker_refuses(self) -> None:
        payload = _paying_payload()
        payload["taxCommission"] = {"maker": "0.00020000"}

        with pytest.raises(ExchangeAPIError, match=r"missing taxCommission\.taker"):
            to_commission_rate(payload)

    def test_a_missing_symbol_refuses(self) -> None:
        payload = _paying_payload()
        del payload["symbol"]

        with pytest.raises(ExchangeAPIError, match="missing symbol"):
            to_commission_rate(payload)

    def test_a_float_on_the_wire_is_refused_not_converted(self) -> None:
        """The raw string reaches the guard: a float must not slip through a `Decimal(str(x))`."""
        payload = _paying_payload()
        payload["standardCommission"]["taker"] = 0.00075

        with pytest.raises(ExchangeAPIError, match="Malformed commission record"):
            to_commission_rate(payload)

    def test_a_total_of_one_or_more_is_refused(self) -> None:
        """MUTATION: accept the total `1`."""
        payload = _paying_payload()
        payload["standardCommission"]["taker"] = "0.99990000"

        with pytest.raises(ExchangeAPIError, match="0 <= rate < 1"):
            to_commission_rate(payload)

    def test_the_account_endpoint_maps_its_commission_rates_taker(self) -> None:
        rate = to_account_commission_rate(_account_payload("0.00100000"))

        assert rate.taker == D("0.00100000")
        assert rate.symbol is None
        assert rate.source is CommissionSource.ACCOUNT_ENDPOINT

    def test_an_account_answer_without_commission_rates_refuses(self) -> None:
        with pytest.raises(ExchangeAPIError, match=r"missing commissionRates\.taker"):
            to_account_commission_rate({"balances": []})


# --------------------------------------------------------------------------
# The adapter
# --------------------------------------------------------------------------
async def _no_sleep(_seconds: float) -> None:
    return None


def _adapter(client: AsyncMock) -> BinanceClient:
    return BinanceClient(client, sleep=_no_sleep)


class TestTheAdapter:
    async def test_the_symbol_rate_is_a_signed_get_with_the_bound_and_the_summed_total(
        self,
    ) -> None:
        """F2 at the adapter, F8 at the transport.

        MUTATION: drop the tax section; read `maker`; omit the per-call timeout.
        """
        client = AsyncMock()
        client.v3_get_account_commission.return_value = _paying_payload()

        rate = await _adapter(client).get_commission_rate(BTC, timeout_s=3.0, attempts=1)

        client.v3_get_account_commission.assert_awaited_once_with(
            symbol=BTC, recvWindow=5000, requests_params={"timeout": 3.0}
        )
        assert rate.taker == D("0.00090000")
        assert rate.source is CommissionSource.SYMBOL_ENDPOINT

    async def test_an_unbounded_symbol_read_sends_no_timeout_key(self) -> None:
        client = AsyncMock()
        client.v3_get_account_commission.return_value = ZERO_PAYLOAD

        await _adapter(client).get_commission_rate(BTC)

        client.v3_get_account_commission.assert_awaited_once_with(symbol=BTC, recvWindow=5000)

    async def test_the_account_rate_is_the_account_endpoint_with_the_bound(self) -> None:
        client = AsyncMock()
        client.get_account.return_value = _account_payload("0.00100000")

        rate = await _adapter(client).get_account_commission_rate(timeout_s=3.0, attempts=1)

        client.get_account.assert_awaited_once_with(
            recvWindow=5000, requests_params={"timeout": 3.0}
        )
        assert rate.taker == D("0.00100000")
        assert rate.source is CommissionSource.ACCOUNT_ENDPOINT

    async def test_the_replay_client_refuses_both_by_name(self) -> None:
        from trading_bot.backtesting.replay import ReplayClient, ReplayUnsupportedError

        client = ReplayClient.__new__(ReplayClient)

        with pytest.raises(ReplayUnsupportedError, match="get_commission_rate"):
            await client.get_commission_rate(BTC)
        with pytest.raises(ReplayUnsupportedError, match="get_account_commission_rate"):
            await client.get_account_commission_rate()


# --------------------------------------------------------------------------
# The book
# --------------------------------------------------------------------------
class _Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


class _RateClient:
    """Scripted rates, mutable between reads, with every call recorded."""

    def __init__(
        self,
        takers: dict[str, Decimal] | None = None,
        *,
        symbol_errors: dict[str, Exception] | None = None,
        account_taker: Decimal | None = None,
        account_error: Exception | None = None,
    ) -> None:
        self.takers = dict(takers) if takers is not None else {}
        self.symbol_errors = dict(symbol_errors) if symbol_errors is not None else {}
        self.account_taker = account_taker if account_taker is not None else D("0.00100000")
        self.account_error = account_error
        self.calls: list[tuple[str, str | None, float | None, int | None]] = []

    async def get_commission_rate(
        self, symbol: str, *, timeout_s: float | None = None, attempts: int | None = None
    ) -> CommissionRate:
        self.calls.append(("symbol", symbol, timeout_s, attempts))
        error = self.symbol_errors.get(symbol)
        if error is not None:
            raise error
        return CommissionRate(
            symbol=symbol,
            taker=self.takers.get(symbol, D("0")),
            source=CommissionSource.SYMBOL_ENDPOINT,
        )

    async def get_account_commission_rate(
        self, *, timeout_s: float | None = None, attempts: int | None = None
    ) -> CommissionRate:
        self.calls.append(("account", None, timeout_s, attempts))
        if self.account_error is not None:
            raise self.account_error
        return CommissionRate(
            symbol=None, taker=self.account_taker, source=CommissionSource.ACCOUNT_ENDPOINT
        )


def _book(
    client: _RateClient, clock: _Clock | None = None, symbols: tuple[str, ...] = (BTC, ETH)
) -> CommissionRateBook:
    return CommissionRateBook(
        client=client,  # type: ignore[arg-type]  # a scripted fake, deliberately partial
        symbols=symbols,
        bounds=BOUNDS,
        clock=clock if clock is not None else _Clock(),
    )


def _lines(caplog: pytest.LogCaptureFixture, event: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == _BOOK_LOGGER and vars(r).get("event") == event]


class TestTheBootRead:
    async def test_zero_rates_read_as_zero_and_each_line_records_its_weight(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """F1 and F7 at the book. Testnet: zero everywhere, one symbol call per symbol."""
        client = _RateClient()
        book = _book(client)

        with caplog.at_level(logging.INFO, logger=_BOOK_LOGGER):
            await book.read_all()

        assert book.rate_for(BTC) == D("0")
        assert book.rate_for(ETH) == D("0")
        assert book.source_for(BTC) is CommissionSource.SYMBOL_ENDPOINT
        reads = _lines(caplog, "commission_rate_read")
        assert len(reads) == 2
        assert [vars(r).get("symbol") for r in reads] == [BTC, ETH]
        assert [vars(r).get("weight") for r in reads] == [20, 20]
        assert [vars(r).get("rate") for r in reads] == [D("0"), D("0")]

    async def test_non_zero_rates_are_held_exactly_per_symbol(self) -> None:
        """F2 at the book: the held figure is the reported one, per symbol, not a shared one."""
        client = _RateClient({BTC: D("0.00090000"), ETH: D("0.00075000")})
        book = _book(client)

        await book.read_all()

        assert book.rate_for(BTC) == D("0.00090000")
        assert book.rate_for(ETH) == D("0.00075000")

    async def test_the_weight_of_a_boot_of_two_symbols_is_forty(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """F7: 20 per call, DOCUMENTED. The summary line carries the pass's total.

        MUTATION: never sum `weight_spent`.
        """
        assert COMMISSION_SYMBOL_WEIGHT == 20
        assert COMMISSION_ACCOUNT_WEIGHT == 20
        book = _book(_RateClient())

        with caplog.at_level(logging.INFO, logger=_BOOK_LOGGER):
            await book.read_all()

        assert book.weight_spent == 40
        (summary,) = _lines(caplog, "commission_rates_read")[:1]
        assert vars(summary).get("phase") == "boot"
        assert vars(summary).get("weight") == 40
        assert vars(summary).get("read") == 2
        assert vars(summary).get("missing") == 0

    async def test_every_call_carries_the_bounds(self) -> None:
        """F8: the settlement fetch's bound, at one attempt, on both endpoints.

        MUTATION: omit `timeout_s` and `attempts` from the calls.
        """
        client = _RateClient(symbol_errors={BTC: ExchangeConnectionError("down")})
        book = _book(client)

        await book.read_all()

        assert [call[0] for call in client.calls] == ["symbol", "account", "symbol"]
        assert {(call[2], call[3]) for call in client.calls} == {(3.0, 1)}

    async def test_a_failing_symbol_endpoint_falls_back_to_the_account_rate(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """F3: the account's `commissionRates.taker` stands in, and the source says so.

        MUTATION: re-raise when the symbol endpoint fails.
        """
        client = _RateClient(
            {ETH: D("0.00090000")}, symbol_errors={BTC: ExchangeConnectionError("x")}
        )
        book = _book(client)

        with caplog.at_level(logging.INFO, logger=_BOOK_LOGGER):
            await book.read_all()

        assert book.rate_for(BTC) == D("0.00100000")
        assert book.source_for(BTC) is CommissionSource.ACCOUNT_ENDPOINT
        assert book.rate_for(ETH) == D("0.00090000")
        assert book.source_for(ETH) is CommissionSource.SYMBOL_ENDPOINT
        failed = _lines(caplog, "commission_rate_source_failed")
        assert len(failed) == 1
        assert vars(failed[0]).get("symbol") == BTC
        assert vars(failed[0]).get("source") == "symbol_endpoint"
        assert vars(failed[0]).get("error_type") == "ExchangeConnectionError"

    async def test_one_account_call_serves_every_symbol_that_needs_it(self) -> None:
        """F3 and F7: two failing symbols, ONE account call, 40 + 20 = 60 of weight."""
        client = _RateClient(
            symbol_errors={BTC: ExchangeConnectionError("x"), ETH: ExchangeConnectionError("y")}
        )
        book = _book(client)

        await book.read_all()

        assert [call[0] for call in client.calls].count("account") == 1
        assert book.rate_for(BTC) == D("0.00100000")
        assert book.rate_for(ETH) == D("0.00100000")
        assert book.weight_spent == 60

    async def test_one_fallback_among_two_symbols_costs_sixty(self) -> None:
        """F7: BTC fails (20) + account (20) + ETH ok (20)."""
        client = _RateClient(symbol_errors={BTC: ExchangeConnectionError("x")})
        book = _book(client)

        await book.read_all()

        assert book.weight_spent == 60

    async def test_neither_source_answering_refuses_naming_only_that_symbol(self) -> None:
        """F4: `read_all` raises for ETH alone; BTC's rate, read before it, is held.

        MUTATION: return instead of raising.
        """
        client = _RateClient(
            symbol_errors={ETH: ExchangeConnectionError("x")},
            account_error=ExchangeConnectionError("account down"),
        )
        book = _book(client)

        with pytest.raises(CommissionRateUnavailableError) as raised:
            await book.read_all()

        assert ETH in str(raised.value)
        assert BTC not in str(raised.value)
        assert book.rate_for(BTC) == D("0")

    async def test_a_failed_account_read_is_not_retried_for_the_next_symbol(self) -> None:
        """One account call per pass, even when it fails: the second symbol does not ask again."""
        client = _RateClient(
            symbol_errors={BTC: ExchangeConnectionError("x"), ETH: ExchangeConnectionError("y")},
            account_error=ExchangeConnectionError("account down"),
        )
        book = _book(client)

        with pytest.raises(CommissionRateUnavailableError) as raised:
            await book.read_all()

        assert [call[0] for call in client.calls].count("account") == 1
        assert BTC in str(raised.value) and ETH in str(raised.value)

    async def test_a_symbol_on_two_timeframes_is_read_once(self) -> None:
        client = _RateClient()
        book = _book(client, symbols=(BTC, BTC))

        await book.read_all()

        assert [call[1] for call in client.calls] == [BTC]
        assert book.symbols == (BTC,)


class TestAnUnknownSymbol:
    async def test_rate_for_raises_and_never_returns_zero(self) -> None:
        """F9: zero is a real Testnet answer, so "not read" must not look like it.

        MUTATION: return `0` for a symbol the book was not built over.
        """
        book = _book(_RateClient())
        await book.read_all()

        with pytest.raises(CommissionRateUnavailableError, match="SOLUSDT"):
            book.rate_for("SOLUSDT")
        with pytest.raises(CommissionRateUnavailableError, match="SOLUSDT"):
            book.source_for("SOLUSDT")

    def test_a_book_that_has_not_read_holds_nothing(self) -> None:
        book = _book(_RateClient())

        with pytest.raises(CommissionRateUnavailableError):
            book.rate_for(BTC)


class TestTheHourlyRefresh:
    async def test_it_waits_for_the_hour_and_acts_at_exactly_the_hour(self) -> None:
        """F5: 3599 s makes no call; 3600 s reads. The boundary is `>=`.

        MUTATION: `>` (the hour is not enough).
        """
        assert timedelta(seconds=3600) == COMMISSION_REFRESH_INTERVAL
        clock = _Clock()
        client = _RateClient()
        book = _book(client, clock)
        await book.read_all()
        before = len(client.calls)

        clock.advance(3599)
        await book.refresh_if_due()
        assert len(client.calls) == before

        clock.advance(1)
        await book.refresh_if_due()
        assert len(client.calls) == before + 2

    async def test_a_changed_rate_is_held_and_announced_with_both_figures(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """F5: between two entries the rate moves from 0 to 0.00090000.

        MUTATION: drop the changed-rate warning; keep the old rate.
        """
        clock = _Clock()
        client = _RateClient()
        book = _book(client, clock)
        await book.read_all()
        assert book.rate_for(BTC) == D("0")
        client.takers[BTC] = D("0.00090000")

        clock.advance(3600)
        with caplog.at_level(logging.INFO, logger=_BOOK_LOGGER):
            await book.refresh_if_due()

        assert book.rate_for(BTC) == D("0.00090000")
        assert book.rate_for(ETH) == D("0")
        changed = _lines(caplog, "commission_rate_changed")
        assert len(changed) == 1
        assert changed[0].levelno == logging.WARNING
        assert vars(changed[0]).get("symbol") == BTC
        assert vars(changed[0]).get("previous") == D("0")
        assert vars(changed[0]).get("rate") == D("0.00090000")

    async def test_an_unchanged_rate_is_silent(self, caplog: pytest.LogCaptureFixture) -> None:
        clock = _Clock()
        book = _book(_RateClient(), clock)
        await book.read_all()

        clock.advance(3600)
        with caplog.at_level(logging.INFO, logger=_BOOK_LOGGER):
            await book.refresh_if_due()

        assert _lines(caplog, "commission_rate_changed") == []

    async def test_a_refresh_adds_forty_of_weight(self) -> None:
        """F7: two symbols, 20 each."""
        clock = _Clock()
        book = _book(_RateClient(), clock)
        await book.read_all()

        clock.advance(3600)
        await book.refresh_if_due()

        assert book.weight_spent == 80

    async def test_a_failed_refresh_keeps_the_last_good_rate_and_waits_another_hour(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """F6: both sources down at the hour. The held rate stays; the next MINUTE makes no call.

        MUTATION: move `last_read_at` only on success (it would retry at once); delete the held
        rate on failure.
        """
        clock = _Clock()
        client = _RateClient({BTC: D("0.00090000")})
        book = _book(client, clock)
        await book.read_all()
        client.symbol_errors = {
            BTC: ExchangeConnectionError("x"),
            ETH: ExchangeConnectionError("y"),
        }
        client.account_error = ExchangeConnectionError("account down")
        calls_before = len(client.calls)

        clock.advance(3600)
        with caplog.at_level(logging.INFO, logger=_BOOK_LOGGER):
            await book.refresh_if_due()
        calls_after_failure = len(client.calls)
        clock.advance(60)
        await book.refresh_if_due()

        assert book.rate_for(BTC) == D("0.00090000")
        assert calls_after_failure > calls_before
        assert len(client.calls) == calls_after_failure
        failed = _lines(caplog, "commission_rate_refresh_failed")
        assert {vars(r).get("symbol") for r in failed} == {BTC, ETH}
        assert all(r.levelno == logging.WARNING for r in failed)
        assert vars(failed[0]).get("kept_rate") == D("0.00090000")

        client.symbol_errors = {}
        clock.advance(3600)
        await book.refresh_if_due()
        assert len(client.calls) > calls_after_failure

    async def test_a_refresh_never_raises_even_when_the_clock_does(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        class _Boom(_Clock):
            def __call__(self) -> datetime:
                raise RuntimeError("clock exploded")

        book = _book(_RateClient(), _Boom())

        with caplog.at_level(logging.INFO, logger=_BOOK_LOGGER):
            await book.refresh_if_due()

        assert len(_lines(caplog, "commission_rate_refresh_failed")) == 1

    async def test_the_first_call_of_a_book_that_never_read_is_due(self) -> None:
        client = _RateClient()
        book = _book(client)

        await book.refresh_if_due()

        assert len(client.calls) == 2
        assert book.rate_for(BTC) == D("0")


def _down(client: _RateClient, *symbols: str) -> None:
    """Both sources fail for ``symbols``: the symbol endpoint and the account endpoint."""
    client.symbol_errors = {symbol: ExchangeConnectionError("down") for symbol in symbols}
    client.account_error = ExchangeConnectionError("account down")


async def _hours(book: CommissionRateBook, clock: _Clock, hours: int) -> None:
    """``hours`` hourly refresh attempts, each an hour after the last."""
    for _ in range(hours):
        clock.advance(3600)
        await book.refresh_if_due()


class TestTheTwentyFourHourAlarm:
    """R-OI-1 (3): *"A failed refresh restarts the hour, logs a WARNING, and logs one CRITICAL if
    no refresh has succeeded for 24 hours."*"""

    async def test_no_critical_at_twenty_three_hours_and_one_at_twenty_four(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """MUTATION: never log it; log it at 23 hours; measure from the last ATTEMPT."""
        clock = _Clock()
        client = _RateClient()
        book = _book(client, clock)
        await book.read_all()
        _down(client, BTC, ETH)

        with caplog.at_level(logging.INFO, logger=_BOOK_LOGGER):
            await _hours(book, clock, 23)
            assert _lines(caplog, "commission_rates_stale") == []
            await _hours(book, clock, 1)

        alarms = _lines(caplog, "commission_rates_stale")
        assert len(alarms) == 1
        assert alarms[0].levelno == logging.CRITICAL
        assert vars(alarms[0]).get("symbols") == f"{BTC},{ETH}"
        assert vars(alarms[0]).get("stale_after_s") == 86400.0

    async def test_it_is_logged_once_and_not_on_every_later_refresh(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """MUTATION: log on every refresh after 24 hours."""
        clock = _Clock()
        client = _RateClient()
        book = _book(client, clock)
        await book.read_all()
        _down(client, BTC, ETH)

        with caplog.at_level(logging.INFO, logger=_BOOK_LOGGER):
            await _hours(book, clock, 30)

        assert len(_lines(caplog, "commission_rates_stale")) == 1

    async def test_each_failed_refresh_still_warns_before_the_alarm(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        clock = _Clock()
        client = _RateClient()
        book = _book(client, clock)
        await book.read_all()
        _down(client, BTC, ETH)

        with caplog.at_level(logging.INFO, logger=_BOOK_LOGGER):
            await _hours(book, clock, 3)

        failed = _lines(caplog, "commission_rate_refresh_failed")
        assert len(failed) == 6  # two symbols, three attempts
        assert {r.levelno for r in failed} == {logging.WARNING}

    async def test_a_success_within_the_day_postpones_the_alarm(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Ten hours down, one success, then twenty-three more hours down: 33 hours since the
        boot read but 23 since the last SUCCESS, so no alarm. MUTATION: measure from the boot."""
        clock = _Clock()
        client = _RateClient()
        book = _book(client, clock)
        await book.read_all()
        _down(client, BTC, ETH)
        await _hours(book, clock, 10)
        client.symbol_errors = {}
        client.account_error = None
        await _hours(book, clock, 1)
        _down(client, BTC, ETH)

        with caplog.at_level(logging.INFO, logger=_BOOK_LOGGER):
            await _hours(book, clock, 23)

        assert _lines(caplog, "commission_rates_stale") == []

    async def test_only_the_stale_symbols_are_named(self, caplog: pytest.LogCaptureFixture) -> None:
        """A book with one dead symbol still sizes the others: the alarm names ETH alone."""
        clock = _Clock()
        client = _RateClient()
        book = _book(client, clock)
        await book.read_all()
        _down(client, ETH)
        client.symbol_errors = {ETH: ExchangeConnectionError("down")}

        with caplog.at_level(logging.INFO, logger=_BOOK_LOGGER):
            await _hours(book, clock, 24)

        alarms = _lines(caplog, "commission_rates_stale")
        assert [vars(r).get("symbols") for r in alarms] == [ETH]

    async def test_the_alarm_is_re_armed_by_a_success_and_fires_again_after_another_day(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """MUTATION: never clear the flag (the second outage would go unreported)."""
        clock = _Clock()
        client = _RateClient()
        book = _book(client, clock)
        await book.read_all()
        _down(client, BTC, ETH)
        with caplog.at_level(logging.INFO, logger=_BOOK_LOGGER):
            await _hours(book, clock, 24)
            assert len(_lines(caplog, "commission_rates_stale")) == 1
            client.symbol_errors = {}
            client.account_error = None
            await _hours(book, clock, 1)
            _down(client, BTC, ETH)
            await _hours(book, clock, 24)

        assert len(_lines(caplog, "commission_rates_stale")) == 2

    async def test_the_boot_read_counts_as_a_success(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Twenty-four hours after the BOOT read, not after the first refresh."""
        clock = _Clock()
        client = _RateClient()
        book = _book(client, clock)
        await book.read_all()
        _down(client, BTC, ETH)

        with caplog.at_level(logging.INFO, logger=_BOOK_LOGGER):
            await _hours(book, clock, 23)
            await _hours(book, clock, 1)

        assert len(_lines(caplog, "commission_rates_stale")) == 1


# --------------------------------------------------------------------------
# M5o P171 (the second prompt of that number; H7 preparation): the Testnet override
# --------------------------------------------------------------------------
OVERRIDE = D("0.001")


def _overridden_book(client: _RateClient, clock: _Clock | None = None) -> CommissionRateBook:
    """A book given the Testnet override, over a client that would answer ZERO if it were asked."""
    return CommissionRateBook(
        client=client,  # type: ignore[arg-type]  # a scripted fake, deliberately partial
        symbols=(BTC, ETH),
        bounds=BOUNDS,
        clock=clock if clock is not None else _Clock(),
        override=OVERRIDE,
    )


class TestTheTestnetOverride:
    async def test_o1_the_override_is_held_for_every_symbol_with_its_own_source(self) -> None:
        """O1: both symbols answer the configured rate, from `CONFIG_OVERRIDE`, and the venue is
        asked for NOTHING (the fake would have answered zero, which is what Testnet says).

        MUTATIONS: `read_all` takes the venue path; the source is the symbol endpoint's.
        """
        client = _RateClient()
        book = _overridden_book(client)

        await book.read_all()

        assert book.rate_for(BTC) == OVERRIDE
        assert book.rate_for(ETH) == OVERRIDE
        assert book.source_for(BTC) is CommissionSource.CONFIG_OVERRIDE
        assert book.source_for(ETH) is CommissionSource.CONFIG_OVERRIDE
        assert book.override == OVERRIDE
        assert client.calls == []
        assert book.weight_spent == 0

    async def test_o2_a_refresh_under_the_override_makes_no_call_and_writes_no_line(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """O2: an hour on, and two, there is nothing at the venue to refresh.

        MUTATION: `refresh_if_due` does not return early under an override.
        """
        clock = _Clock()
        client = _RateClient()
        book = _overridden_book(client, clock)
        await book.read_all()
        caplog.clear()  # the boot's own WARNING is O3's; this test reads only what the refresh writes

        with caplog.at_level(logging.INFO, logger=_BOOK_LOGGER):
            for _ in range(2):
                clock.advance(COMMISSION_REFRESH_INTERVAL.total_seconds())
                await book.refresh_if_due()

        assert client.calls == []
        assert [r for r in caplog.records if r.name == _BOOK_LOGGER] == []
        assert book.rate_for(BTC) == OVERRIDE

    async def test_o3_the_override_is_logged_once_with_its_value(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """O3: one WARNING, the rate and both symbols on it.

        MUTATION: the line is not written.
        """
        book = _overridden_book(_RateClient())

        with caplog.at_level(logging.INFO, logger=_BOOK_LOGGER):
            await book.read_all()

        lines = _lines(caplog, "commission_rate_override")
        assert len(lines) == 1
        assert lines[0].levelno == logging.WARNING
        assert vars(lines[0]).get("rate") == OVERRIDE
        assert vars(lines[0]).get("symbols") == f"{BTC},{ETH}"
        assert vars(lines[0]).get("source") == "config_override"
        assert _lines(caplog, "commission_rate_read") == []

    async def test_an_overridden_book_still_refuses_a_symbol_it_was_not_given(self) -> None:
        """The override covers the symbols the book reads and no others: zero is never assumed."""
        book = _overridden_book(_RateClient())
        await book.read_all()

        with pytest.raises(CommissionRateUnavailableError):
            book.rate_for("SOLUSDT")

    async def test_without_an_override_the_book_reads_the_venue_exactly_as_before(self) -> None:
        """The default is unchanged: an absent override means two symbol calls and zero rates."""
        client = _RateClient()
        book = _book(client)

        await book.read_all()

        assert book.override is None
        assert [call[0] for call in client.calls] == ["symbol", "symbol"]
        assert book.source_for(BTC) is CommissionSource.SYMBOL_ENDPOINT
