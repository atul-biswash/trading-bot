"""Tests for :class:`BinanceClient` using an injected async mock.

No network: the underlying ``AsyncClient`` is replaced with an ``AsyncMock`` so
we can assert exactly which method is called with which parameters, that
responses are mapped to domain models, that symbol info is cached, that the
forming last candle is flagged, and that the retry policy behaves differently
for idempotent reads versus order placement.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import pytest
from binance.exceptions import BinanceAPIException
from freezegun import freeze_time

from trading_bot.core.enums import OrderSide, OrderStatus, OrderType
from trading_bot.core.exceptions import (
    ExchangeAPIError,
    ExchangeConnectionError,
    FilterRejectedError,
    InsufficientBalanceError,
    OrderError,
    SymbolInfoNotPrimedError,
)
from trading_bot.core.interfaces import ExchangeClient
from trading_bot.core.models import (
    OcoOrderListRequest,
    OrderRequest,
    OtocoOrderListRequest,
    OtoOrderListRequest,
    Trade,
)
from trading_bot.exchange import models as m
from trading_bot.exchange.binance_client import BinanceClient
from trading_bot.exchange.ids import OrderListLeg, parse_client_order_id

# --------------------------------------------------------------------------
# Recorded payloads (trimmed to fields the mappers read)
# --------------------------------------------------------------------------
ACCOUNT = {
    "balances": [
        {"asset": "BTC", "free": "0.00150000", "locked": "0.00000000"},
        {"asset": "USDT", "free": "1000.00000000", "locked": "0.00000000"},
    ]
}
TICKER = {
    "symbol": "BTCUSDT",
    "lastPrice": "65000.50000000",
    "bidPrice": "65000.00000000",
    "askPrice": "65001.00000000",
    "closeTime": 1_700_000_000_123,
}
SYMBOL = {  # step/minQty equal; minNotional 5
    "symbol": "BTCUSDT",
    "baseAsset": "BTC",
    "quoteAsset": "USDT",
    "filters": [
        {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
        {"filterType": "LOT_SIZE", "stepSize": "0.00001000", "minQty": "0.00001000"},
        {"filterType": "NOTIONAL", "minNotional": "5.00000000"},
    ],
}
SYMBOL_HIGH_MINQTY = {  # minQty (0.001) larger than step (0.00001)
    "symbol": "BTCUSDT",
    "baseAsset": "BTC",
    "quoteAsset": "USDT",
    "filters": [
        {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
        {"filterType": "LOT_SIZE", "stepSize": "0.00001000", "minQty": "0.00100000"},
        {"filterType": "NOTIONAL", "minNotional": "0.00000000"},
    ],
}
SYMBOL_COARSE_MARKET_STEP = {  # MARKET_LOT_SIZE step (0.001) coarser than LOT_SIZE (0.00001)
    "symbol": "BTCUSDT",
    "baseAsset": "BTC",
    "quoteAsset": "USDT",
    "filters": [
        {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
        {"filterType": "LOT_SIZE", "stepSize": "0.00001000", "minQty": "0.00001000"},
        {
            "filterType": "MARKET_LOT_SIZE",
            "minQty": "0.00001000",
            "maxQty": "100.00000000",
            "stepSize": "0.00100000",
        },
        {"filterType": "NOTIONAL", "minNotional": "0.00000000"},
    ],
}
SYMBOL_HIGH_MARKET_MINQTY = {  # MARKET_LOT_SIZE minQty (0.001) above LOT_SIZE's (0.00001)
    "symbol": "BTCUSDT",
    "baseAsset": "BTC",
    "quoteAsset": "USDT",
    "filters": [
        {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
        {"filterType": "LOT_SIZE", "stepSize": "0.00001000", "minQty": "0.00001000"},
        {
            "filterType": "MARKET_LOT_SIZE",
            "minQty": "0.00100000",
            "maxQty": "100.00000000",
            "stepSize": "0.00001000",
        },
        {"filterType": "NOTIONAL", "minNotional": "0.00000000"},
    ],
}
# Binance kline arrays are positional, and these fixtures deliberately keep that
# raw shape rather than being built by a helper: the mapper under test is what
# turns position into meaning, so a fixture that already knew the field names
# would be testing the helper instead of the mapper. Row 1 is
# open_time / open / high / low / close / volume; row 2 is
# close_time / quote_volume / trades / taker_base / taker_quote / ignore.
# fmt: off
KLINE_1 = [
    1_700_000_000_000, "65000.00", "65100.00", "64950.00", "65050.00", "12.5",
    1_700_000_059_999, "0", 100, "0", "0", "0",
]
KLINE_2 = [
    1_700_000_060_000, "65050.00", "65200.00", "65000.00", "65180.00", "9.1",
    1_700_000_119_999, "0", 80, "0", "0", "0",
]
# fmt: on
ORDER_LIMIT_NEW = {
    "symbol": "BTCUSDT",
    "orderId": 123456,
    "clientOrderId": "myclient-1",
    "transactTime": 1_700_000_000_123,
    "price": "64000.00000000",
    "origQty": "0.00100000",
    "executedQty": "0.00000000",
    "cummulativeQuoteQty": "0.00000000",
    "status": "NEW",
    "type": "LIMIT",
    "side": "BUY",
}
# CAPTURED VERBATIM from M5e's probe 2: `DELETE /api/v3/order` via
# `cancel_order`, Binance Spot TESTNET, symbol BTCUSDT, orderId 3219508,
# 2026-08-15. A plain LIMIT/GTC/BUY placed 40% under the best bid so it could
# not cross, then cancelled from `NEW`; nothing filled. Untrimmed -- all
# sixteen keys, in wire order.
#
# This replaces a COMPOSED fixture, `{**ORDER_LIMIT_NEW, "status": "CANCELED"}`,
# which was a CREATE payload with one key overwritten. It carried no
# `origClientOrderId` at all, so no assertion written against it could have
# failed on the substitution below -- the fixture was unpinnable, not merely
# unpinned.
#
# Fenced because the LAYOUT is the correspondence: `origClientOrderId` second
# carrying OURS, against `clientOrderId` fifth carrying a fresh venue-generated
# value. Regrouping the keys for readability would destroy the one thing this
# fixture exists to show.
# fmt: off
ORDER_CANCELED = {
    "symbol":                  "BTCUSDT",
    "origClientOrderId":       "tb1-BTCUSDT-1786764420000-0-W",
    "orderId":                 3219508,
    "orderListId":             -1,
    "clientOrderId":           "CfM1Bg0XtkHHVaJQAE7J14",
    "transactTime":            1786764481669,
    "price":                   "37863.05000000",
    "origQty":                 "0.00020000",
    "executedQty":             "0.00000000",
    "origQuoteOrderQty":       "0.00000000",
    "cummulativeQuoteQty":     "0.00000000",
    "status":                  "CANCELED",
    "timeInForce":             "GTC",
    "type":                    "LIMIT",
    "side":                    "BUY",
    "selfTradePreventionMode": "EXPIRE_MAKER",
}
# fmt: on
OPEN_ORDER = {
    "symbol": "BTCUSDT",
    "orderId": 111,
    "clientOrderId": "resting-1",
    "price": "64000.00000000",
    "origQty": "0.00200000",
    "executedQty": "0.00000000",
    "cummulativeQuoteQty": "0.00000000",
    "status": "NEW",
    "type": "LIMIT",
    "side": "BUY",
    "time": 1_700_000_000_000,
    "updateTime": 1_700_000_000_000,
}


async def _no_sleep(_seconds: float) -> None:
    """Injectable sleep that makes retries instantaneous."""


def _rate_limit_error() -> BinanceAPIException:
    exc = BinanceAPIException.__new__(BinanceAPIException)
    exc.code = -1003
    exc.status_code = 429
    exc.message = "Too many requests"
    return exc


def _insufficient_balance_error() -> BinanceAPIException:
    exc = BinanceAPIException.__new__(BinanceAPIException)
    exc.code = -2010
    exc.status_code = 400
    exc.message = "Account has insufficient balance for requested action."
    return exc


def _make(client: AsyncMock, **kwargs: Any) -> BinanceClient:
    kwargs.setdefault("sleep", _no_sleep)
    return BinanceClient(client, **kwargs)


async def _make_primed(client: AsyncMock, **kwargs: Any) -> BinanceClient:
    """``_make``, then prime the symbol-info cache, which dispatch now requires.

    Every filter-enforcing path reads the cache and refuses on a miss rather
    than fetching (``M5e-016``), so a test that dispatches must state that the
    cache is warm instead of relying on fetch-on-miss to fill it as a side
    effect. That reliance was invisible: the tests set the *library* mock's
    return value and the fetch happened inside the call under test.

    Priming goes through the public :meth:`get_symbol_info`, so it uses the
    same mock the test already configured and needs no reach into the private
    cache. It costs one extra ``client.get_symbol_info`` await -- harmless
    here, because the only two tests asserting on that mock's call count are
    the cache-behaviour tests, and neither dispatches.

    ``BTCUSDT`` is the only symbol any dispatching test in this file uses.
    """
    bc = _make(client, **kwargs)
    await bc.get_symbol_info("BTCUSDT")
    return bc


def _limit_req() -> OrderRequest:
    return OrderRequest(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        quantity=Decimal("0.001"),
        price=Decimal("64000.00"),
        client_order_id="myclient-1",
    )


# --------------------------------------------------------------------------
# Account / market data
# --------------------------------------------------------------------------
async def test_get_balances_calls_get_account_and_maps() -> None:
    client = AsyncMock()
    client.get_account.return_value = ACCOUNT
    bc = _make(client)

    balances = await bc.get_balances()

    client.get_account.assert_awaited_once_with(recvWindow=5000)
    assert balances[1].asset == "USDT"
    assert balances[1].free == Decimal("1000.00000000")


async def test_get_balances_carries_a_per_call_timeout_and_an_attempt_bound() -> None:
    """M5o P171 (R-OI-1 (5)): the forced close's free-base read is bounded like the other reads.

    The timeout rides `requests_params` through `_with_call_timeout`, and `attempts=1` stops the
    retry loop at one try (a second read would spend what the budget refused). FAILS ON: accepting
    `timeout_s` and dropping it; ignoring `attempts`.
    """
    client = AsyncMock()
    client.get_account.side_effect = [ConnectionError("reset"), ACCOUNT]
    bc = _make(client)

    with pytest.raises(ExchangeConnectionError):
        await bc.get_balances(timeout_s=2.5, attempts=1)

    client.get_account.assert_awaited_once_with(recvWindow=5000, requests_params={"timeout": 2.5})


async def test_get_ticker_passes_symbol_and_maps() -> None:
    client = AsyncMock()
    client.get_ticker.return_value = TICKER
    bc = _make(client)

    ticker = await bc.get_ticker("BTCUSDT")

    client.get_ticker.assert_awaited_once_with(symbol="BTCUSDT")
    assert ticker.last == Decimal("65000.50")


@freeze_time("2023-11-15 00:00:00")  # after both candles have closed
async def test_get_klines_passes_params_and_all_candles_closed() -> None:
    client = AsyncMock()
    client.get_klines.return_value = [KLINE_1, KLINE_2]
    bc = _make(client)

    candles = await bc.get_klines("BTCUSDT", "1m", limit=2)

    client.get_klines.assert_awaited_once_with(symbol="BTCUSDT", interval="1m", limit=2)
    assert [c.is_closed for c in candles] == [True, True]


@freeze_time("2023-11-14 22:15:00")  # inside the final candle's interval
async def test_get_klines_flags_forming_last_candle() -> None:
    client = AsyncMock()
    client.get_klines.return_value = [KLINE_1, KLINE_2]
    bc = _make(client)

    candles = await bc.get_klines("BTCUSDT", "1m", limit=2)

    assert candles[0].is_closed is True
    assert candles[-1].is_closed is False  # close_time is in the future


@freeze_time("2023-11-15 00:00:00")
async def test_get_klines_sends_a_range_as_exact_integer_milliseconds() -> None:
    """``startTime`` and ``endTime`` reach the library as ints, floored to the millisecond.

    The end carries 1500 microseconds, so a float round trip (``timestamp() * 1000``)
    has room to land one millisecond off; floor division of two timedeltas does not.

    MUTATION: ``int(moment.timestamp() * 1000)`` -- the float form -- or sending the
    seconds, fails the exact values.
    """
    client = AsyncMock()
    client.get_klines.return_value = [KLINE_1]
    bc = _make(client)
    start = datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc)
    end = datetime(2023, 11, 14, 22, 15, 20, 1500, tzinfo=timezone.utc)

    await bc.get_klines("BTCUSDT", "1m", limit=2, start_time=start, end_time=end)

    client.get_klines.assert_awaited_once_with(
        symbol="BTCUSDT",
        interval="1m",
        limit=2,
        startTime=1_700_000_000_000,
        endTime=1_700_000_120_001,
    )


@freeze_time("2023-11-15 00:00:00")
async def test_get_klines_sends_only_the_bound_it_was_given() -> None:
    """A lone ``start_time`` adds ``startTime`` and no ``endTime``, and the reverse.

    MUTATION: send both keys always (a ``None`` ``endTime``) -- the exact-call
    assertion fails on the extra key.
    """
    client = AsyncMock()
    client.get_klines.return_value = [KLINE_1]
    bc = _make(client)
    start = datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc)

    await bc.get_klines("BTCUSDT", "1m", limit=1, start_time=start)
    await bc.get_klines("BTCUSDT", "1m", limit=1, end_time=start)

    assert [call.kwargs for call in client.get_klines.await_args_list] == [
        {"symbol": "BTCUSDT", "interval": "1m", "limit": 1, "startTime": 1_700_000_000_000},
        {"symbol": "BTCUSDT", "interval": "1m", "limit": 1, "endTime": 1_700_000_000_000},
    ]


async def test_get_klines_refuses_a_naive_range_before_any_call() -> None:
    """A naive ``datetime`` would be read as local time and shift the range by the offset."""
    client = AsyncMock()
    bc = _make(client)

    with pytest.raises(ValueError, match="start_time must be timezone-aware"):
        await bc.get_klines("BTCUSDT", "1m", start_time=datetime(2023, 11, 14, 22, 13, 20))
    with pytest.raises(ValueError, match="end_time must be timezone-aware"):
        await bc.get_klines("BTCUSDT", "1m", end_time=datetime(2023, 11, 14, 22, 13, 20))

    client.get_klines.assert_not_awaited()


@freeze_time("2023-11-15 00:00:00")
async def test_get_klines_bounds_one_call_and_its_attempts() -> None:
    """``timeout_s`` rides ``requests_params`` and ``attempts`` caps the retries.

    A read that keeps failing makes exactly ``attempts`` calls however many the client
    was configured with, and every one carries the per-call timeout.

    MUTATION: drop ``attempts=attempts`` (the client's four apply) or drop the
    ``_with_call_timeout`` merge -- the call count or the kwargs fail.
    """
    client = AsyncMock()
    client.get_klines.side_effect = ConnectionError("down")
    bc = _make(client, retry_attempts=4)

    with pytest.raises(ExchangeConnectionError):
        await bc.get_klines("BTCUSDT", "1m", limit=2, timeout_s=1.5, attempts=2)

    assert client.get_klines.await_count == 2
    assert all(
        call.kwargs
        == {"symbol": "BTCUSDT", "interval": "1m", "limit": 2, "requests_params": {"timeout": 1.5}}
        for call in client.get_klines.await_args_list
    )


# --------------------------------------------------------------------------
# Symbol-info cache
# --------------------------------------------------------------------------
async def test_symbol_info_is_cached_after_first_fetch() -> None:
    client = AsyncMock()
    client.get_symbol_info.return_value = SYMBOL
    bc = _make(client)

    first = await bc.get_symbol_info("BTCUSDT")
    second = await bc.get_symbol_info("BTCUSDT")

    assert first == second
    client.get_symbol_info.assert_awaited_once_with("BTCUSDT")


async def test_refresh_symbol_info_refetches() -> None:
    client = AsyncMock()
    client.get_symbol_info.return_value = SYMBOL
    bc = _make(client)

    await bc.get_symbol_info("BTCUSDT")
    await bc.refresh_symbol_info("BTCUSDT")

    assert client.get_symbol_info.await_count == 2


async def test_unknown_symbol_raises() -> None:
    client = AsyncMock()
    client.get_symbol_info.return_value = None
    bc = _make(client)

    with pytest.raises(ExchangeAPIError):
        await bc.get_symbol_info("NOPEUSDT")


# --------------------------------------------------------------------------
# The timed-path cache assertion — M5e-016, docs/NEXT_MILESTONE.md item 9
# --------------------------------------------------------------------------
async def test_get_symbol_info_still_fetches_on_a_miss() -> None:
    """The ruling scopes the refusal to the timed paths, NOT to the accessor.

    Stated as its own test because it is the half most easily lost: it would
    be tempting to make ``get_symbol_info`` itself refuse, which would break
    the boot -- ``_prime_pairs`` populates the cache BY calling it, so a
    refusing accessor could never be primed at all.
    """
    client = AsyncMock()
    client.get_symbol_info.return_value = SYMBOL
    bc = _make(client)

    info = await bc.get_symbol_info("BTCUSDT")

    assert info.symbol == "BTCUSDT"
    client.get_symbol_info.assert_awaited_once_with("BTCUSDT")


async def test_the_cached_lookup_refuses_a_cold_cache_and_performs_no_io() -> None:
    """A miss is a programming or config error, so it raises rather than fetching.

    Both halves are asserted: the type, AND that the library mock was never
    awaited. Asserting only the type would still pass under an implementation
    that fetched, failed, and re-raised -- which is the behaviour this exists
    to forbid.
    """
    client = AsyncMock()
    client.get_symbol_info.return_value = SYMBOL
    bc = _make(client)

    with pytest.raises(SymbolInfoNotPrimedError, match="not in the symbol-info cache"):
        bc._cached_symbol_info("BTCUSDT")

    client.get_symbol_info.assert_not_awaited()


async def test_the_cached_lookup_returns_the_primed_value_without_io() -> None:
    client = AsyncMock()
    client.get_symbol_info.return_value = SYMBOL
    bc = await _make_primed(client)
    client.get_symbol_info.reset_mock()

    info = bc._cached_symbol_info("BTCUSDT")

    assert info.symbol == "BTCUSDT"
    client.get_symbol_info.assert_not_awaited()


async def test_create_order_refuses_a_cold_cache_without_dispatching() -> None:
    """The assertion is pre-dispatch: the endpoint must never be reached.

    ``create_order`` is one of the two callers item 9's arming condition
    names.
    """
    client = AsyncMock()
    client.get_symbol_info.return_value = SYMBOL
    bc = _make(client, enforce_filters=True)

    with pytest.raises(SymbolInfoNotPrimedError):
        await bc.create_order(_limit_req())

    client.create_order.assert_not_awaited()


async def test_an_otoco_placement_refuses_a_cold_cache_without_dispatching() -> None:
    """``_prepare_otoco`` is the other caller item 9's arming condition names."""
    client = _list_client()
    bc = _make(client)

    with pytest.raises(SymbolInfoNotPrimedError):
        await bc.create_otoco_order_list(_otoco_request())

    client.v3_post_order_list_otoco.assert_not_awaited()


async def test_an_oto_placement_refuses_a_cold_cache_without_dispatching() -> None:
    """``_prepare_oto`` carries its own lookup line and needs its own test.

    Written after noticing, while planning this commit's mutation survey, that
    a mutation reverting ``_prepare_oto`` alone would have failed nothing --
    the OTOCO test cannot express it, because the two methods share no code.
    """
    client = _list_client()
    bc = _make(client)

    with pytest.raises(SymbolInfoNotPrimedError):
        await bc.create_oto_order_list(_oto_request())

    client.v3_post_order_list_oto.assert_not_awaited()


async def test_a_cold_cache_is_not_refused_when_enforcement_is_off() -> None:
    """The lookup sits INSIDE the enforcement branch, so the escape hatch is free.

    It used to sit ahead of the branch, which was invisible while the lookup
    was a silent fetch-on-miss and became a spurious refusal the moment it
    could refuse. Found by this commit's own test run, not by reading:
    ``create_order`` gates enforcement at the call site while ``_prepare_*``
    gated inside, and that asymmetry was assumed away.
    """
    client = _list_client()
    bc = _make(client, enforce_filters=False)

    await bc.create_otoco_order_list(_otoco_request())

    client.v3_post_order_list_otoco.assert_awaited_once()
    client.get_symbol_info.assert_not_awaited()


async def test_an_oto_cold_cache_is_not_refused_when_enforcement_is_off() -> None:
    """The OTO half of the branch-position rule, and it was UNCOVERED.

    Written from a mutation that failed nothing: moving ``_prepare_oto``'s
    lookup ahead of its enforcement branch passed the whole suite. The OTOCO
    side had two tests covering that position -- one deliberate, one incidental
    -- and the OTO side had none, because the two methods share no code.
    """
    client = _list_client()
    bc = _make(client, enforce_filters=False)

    await bc.create_oto_order_list(_oto_request())

    client.v3_post_order_list_oto.assert_awaited_once()
    client.get_symbol_info.assert_not_awaited()


# --------------------------------------------------------------------------
# Orders — happy path and filter enforcement
# --------------------------------------------------------------------------
async def test_create_order_sends_expected_params_and_maps() -> None:
    client = AsyncMock()
    client.create_order.return_value = ORDER_LIMIT_NEW
    bc = _make(client, enforce_filters=False)

    order = await bc.create_order(_limit_req())

    kwargs = client.create_order.await_args.kwargs
    assert kwargs["symbol"] == "BTCUSDT"
    assert kwargs["side"] == "BUY"
    assert kwargs["type"] == "LIMIT"
    assert kwargs["quantity"] == "0.001"
    assert kwargs["price"] == "64000.00"
    assert kwargs["timeInForce"] == "GTC"
    assert kwargs["newClientOrderId"] == "myclient-1"
    assert kwargs["recvWindow"] == 5000
    assert order.order_id == "123456"
    assert order.status is OrderStatus.NEW


async def test_create_order_rounds_to_filters() -> None:
    client = AsyncMock()
    client.get_symbol_info.return_value = SYMBOL
    client.create_order.return_value = ORDER_LIMIT_NEW
    bc = await _make_primed(client, enforce_filters=True)

    req = OrderRequest(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        quantity=Decimal("0.0012345"),
        price=Decimal("64000.017"),
    )
    await bc.create_order(req)

    # Values are rounded DOWN to the filter's precision. Binance's stepSize /
    # tickSize strings carry 8 decimals, so the emitted params carry that exact
    # scale (never more precision than the filter permits).
    kwargs = client.create_order.await_args.kwargs
    assert kwargs["quantity"] == "0.00123000"  # step 0.00001000, floored
    assert kwargs["price"] == "64000.01000000"  # tick 0.01000000, floored
    assert Decimal(kwargs["quantity"]) == Decimal("0.00123")
    assert Decimal(kwargs["price"]) == Decimal("64000.01")


async def test_create_order_rejects_below_min_notional_without_dispatch() -> None:
    client = AsyncMock()
    client.get_symbol_info.return_value = SYMBOL  # minNotional 5
    bc = await _make_primed(client, enforce_filters=True)

    req = OrderRequest(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        quantity=Decimal("0.00001"),
        price=Decimal("100.00"),  # notional 0.001
    )
    with pytest.raises(OrderError):
        await bc.create_order(req)

    client.create_order.assert_not_awaited()


async def test_create_order_rejects_below_min_qty_without_dispatch() -> None:
    client = AsyncMock()
    client.get_symbol_info.return_value = SYMBOL_HIGH_MINQTY  # minQty 0.001
    bc = await _make_primed(client, enforce_filters=True)

    req = OrderRequest(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        quantity=Decimal("0.0005"),
        price=Decimal("64000.00"),
    )
    with pytest.raises(OrderError):
        await bc.create_order(req)

    client.create_order.assert_not_awaited()


async def test_create_order_rejects_an_off_tick_stop_price_without_dispatch() -> None:
    """``stop_price`` is REJECTED where ``price`` is rounded, and the asymmetry
    is the point. ``price`` is derived here; ``stop_price`` arrives from
    ``risk.rules`` already tick-rounded by contract, so an off-tick trigger is
    an upstream contract violation, not a market state.

    Rounding it instead would be worse than leaving the gap: ``ROUND_DOWN`` on a
    long's stop moves it *away* from entry, silently widening the risk past the
    configured budget -- through the component that exists to catch that.
    """
    client = AsyncMock()
    client.get_symbol_info.return_value = SYMBOL  # tickSize 0.01
    bc = await _make_primed(client, enforce_filters=True)

    req = OrderRequest(
        symbol="BTCUSDT",
        side=OrderSide.SELL,
        type=OrderType.STOP_LOSS,
        quantity=Decimal("0.001"),
        stop_price=Decimal("63700.0049"),  # not a multiple of 0.01
    )
    with pytest.raises(FilterRejectedError) as excinfo:
        await bc.create_order(req)

    # The venue would have named this filter too; the local refusal and the
    # remote one must read as the same condition.
    assert excinfo.value.filter_name == "PRICE_FILTER"
    client.create_order.assert_not_awaited()


async def test_create_order_accepts_an_on_tick_stop_price_untouched() -> None:
    """The guard must fire only on a genuine violation. Every request from a
    correct upstream is an exact multiple and passes through unchanged -- so
    tightening this check into rejecting valid requests turns this red.
    """
    client = AsyncMock()
    client.get_symbol_info.return_value = SYMBOL  # tickSize 0.01
    client.create_order.return_value = ORDER_LIMIT_NEW
    bc = await _make_primed(client, enforce_filters=True)

    req = OrderRequest(
        symbol="BTCUSDT",
        side=OrderSide.SELL,
        type=OrderType.STOP_LOSS,
        quantity=Decimal("0.001"),
        stop_price=Decimal("63700.00"),  # exactly on tick
    )
    await bc.create_order(req)

    assert client.create_order.await_args.kwargs["stopPrice"] == "63700.00"


async def test_create_order_rejects_a_stop_market_below_min_notional() -> None:
    """The exchange evaluates ``stopPrice * quantity`` for a stop-type order,
    and a stop resting below the entry carries the *smaller* notional -- so it
    is the leg rejected first. Skipping the check whenever ``price`` was absent
    sent every stop-type order out unchecked.
    """
    client = AsyncMock()
    client.get_symbol_info.return_value = SYMBOL  # minNotional 5
    bc = await _make_primed(client, enforce_filters=True)

    req = OrderRequest(
        symbol="BTCUSDT",
        side=OrderSide.SELL,
        type=OrderType.STOP_LOSS,
        quantity=Decimal("0.00001"),
        stop_price=Decimal("100.00"),  # notional 0.001, far below 5
    )
    with pytest.raises(OrderError, match="below min_notional"):
        await bc.create_order(req)

    client.create_order.assert_not_awaited()


async def test_create_order_allows_a_stop_market_that_clears_min_notional() -> None:
    client = AsyncMock()
    client.get_symbol_info.return_value = SYMBOL  # minNotional 5
    client.create_order.return_value = ORDER_LIMIT_NEW
    bc = await _make_primed(client, enforce_filters=True)

    req = OrderRequest(
        symbol="BTCUSDT",
        side=OrderSide.SELL,
        type=OrderType.STOP_LOSS,
        quantity=Decimal("0.001"),
        stop_price=Decimal("64000.00"),  # notional 64, clears 5
    )
    await bc.create_order(req)

    client.create_order.assert_awaited_once()


async def test_a_plain_market_order_is_still_not_notional_checked() -> None:
    """Documented limit, not an oversight. A ``MARKET`` order has no
    client-side price to multiply, and the exchange judges it against a
    5-minute average this method never fetches -- so the check cannot run here
    even though ``NOTIONAL.applyMinToMarket`` is true on both configured
    symbols. It can therefore still be rejected at the venue.
    """
    client = AsyncMock()
    client.get_symbol_info.return_value = SYMBOL  # minNotional 5
    client.create_order.return_value = ORDER_LIMIT_NEW
    bc = await _make_primed(client, enforce_filters=True)

    req = OrderRequest(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        type=OrderType.MARKET,
        quantity=Decimal("0.00001"),  # worth far less than 5 at any real price
    )
    await bc.create_order(req)

    client.create_order.assert_awaited_once()


async def test_create_order_rounds_to_the_effective_step_not_the_raw_lot_step() -> None:
    """``_enforce`` is the last line of defence in front of sizing, so it must
    not be *weaker* than the sizing it re-checks. Sizing rounds to
    ``effective_step_size`` -- the coarser of ``LOT_SIZE`` and
    ``MARKET_LOT_SIZE`` -- and reading the raw step here let a quantity through
    that the sizer would have refused.
    """
    client = AsyncMock()
    client.get_symbol_info.return_value = SYMBOL_COARSE_MARKET_STEP
    client.create_order.return_value = ORDER_LIMIT_NEW
    bc = await _make_primed(client, enforce_filters=True)

    req = OrderRequest(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        quantity=Decimal("0.0012345"),
        price=Decimal("64000.00"),
    )
    await bc.create_order(req)

    # Raw LOT_SIZE would floor this to 0.00123; the market step floors it to 0.001.
    assert client.create_order.await_args.kwargs["quantity"] == "0.00100000"


async def test_create_order_rejects_below_the_effective_min_qty() -> None:
    """Same divergence, the other filter: 0.0005 clears ``LOT_SIZE``'s 0.00001
    minimum and is refused by ``MARKET_LOT_SIZE``'s 0.001. The lot steps are
    equal here on purpose, so the rounding guard cannot fire first and claim
    the credit.
    """
    client = AsyncMock()
    client.get_symbol_info.return_value = SYMBOL_HIGH_MARKET_MINQTY
    bc = await _make_primed(client, enforce_filters=True)

    req = OrderRequest(
        symbol="BTCUSDT",
        side=OrderSide.BUY,
        type=OrderType.LIMIT,
        quantity=Decimal("0.0005"),
        price=Decimal("64000.00"),
    )
    with pytest.raises(OrderError, match="below min_qty"):
        await bc.create_order(req)

    client.create_order.assert_not_awaited()


async def test_validate_order_uses_test_endpoint_only() -> None:
    client = AsyncMock()
    client.create_test_order.return_value = {}
    bc = _make(client, enforce_filters=False)

    await bc.validate_order(_limit_req())

    client.create_test_order.assert_awaited_once()
    client.create_order.assert_not_awaited()


async def test_cancel_order_sends_integer_order_id() -> None:
    client = AsyncMock()
    client.cancel_order.return_value = ORDER_CANCELED
    bc = _make(client)

    order = await bc.cancel_order("BTCUSDT", "123456")

    client.cancel_order.assert_awaited_once_with(symbol="BTCUSDT", orderId=123456, recvWindow=5000)
    assert order.status is OrderStatus.CANCELED


async def test_a_cancelled_order_carries_our_id_not_the_venues() -> None:
    """MEASURED on BOTH cancel endpoints: a cancel response reports OUR id in
    `origClientOrderId` and a FRESH VENUE-GENERATED value in `clientOrderId`.

    Reading `clientOrderId` alone hands the caller an identifier it never sent,
    on the one response that confirms the cancel -- and reconciliation is keyed
    off what was REQUESTED, by our own ID, so that is precisely the response it
    cannot afford to mismatch.

    **This is the assertion the previous fixture could not carry.** It was
    `{**ORDER_LIMIT_NEW, "status": "CANCELED"}` -- a create payload with no
    `origClientOrderId` -- so the substitution was not merely unasserted, it was
    unrepresentable. The test above still abstains on it by asserting only
    `status`; this one is what bites.
    """
    client = AsyncMock()
    client.cancel_order.return_value = ORDER_CANCELED
    bc = _make(client)

    order = await bc.cancel_order("BTCUSDT", "3219508")

    assert order.client_order_id == "tb1-BTCUSDT-1786764420000-0-W"
    # Named explicitly rather than left to the equality above: the failure this
    # pins is the venue's id arriving in its place, not merely a wrong string.
    assert order.client_order_id != ORDER_CANCELED["clientOrderId"]


async def test_get_open_orders_without_symbol_omits_symbol_param() -> None:
    client = AsyncMock()
    client.get_open_orders.return_value = [OPEN_ORDER]
    bc = _make(client)

    orders = await bc.get_open_orders()

    client.get_open_orders.assert_awaited_once_with(recvWindow=5000)
    assert orders[0].order_id == "111"


async def test_get_open_orders_with_symbol_includes_symbol_param() -> None:
    client = AsyncMock()
    client.get_open_orders.return_value = []
    bc = _make(client)

    await bc.get_open_orders("BTCUSDT")

    client.get_open_orders.assert_awaited_once_with(recvWindow=5000, symbol="BTCUSDT")


async def test_close_and_context_manager() -> None:
    client = AsyncMock()
    bc = _make(client)

    async with bc as entered:
        assert entered is bc

    client.close_connection.assert_awaited_once()


async def test_close_translates_a_transport_failure() -> None:
    """A transport failure at close arrives classified, not raw.

    ``close()`` is reached from ``live_system``'s unconditional ``finally``
    (``engine/modes.py:635``), so a raw ``aiohttp.ClientError`` here propagates
    over the boot error that caused the teardown -- the masking the nested
    teardown exists to prevent. Four of the five ``close()`` call sites sit in a
    ``finally`` or a failure path, so this is the ordinary case rather than a
    corner.

    ``aiohttp.ClientConnectionError`` rather than a bare ``ConnectionError``
    deliberately: it is the family the defect was recorded against, and the one
    ``translate_binance_error`` is measured on elsewhere in this suite.
    """
    client = AsyncMock()
    client.close_connection.side_effect = aiohttp.ClientConnectionError("session gone")
    bc = _make(client)

    with pytest.raises(ExchangeConnectionError):
        await bc.close()

    # One attempt, not four: `idempotent=False` keeps `ExchangeConnectionError`
    # out of the retry predicate, so no backoff is spent inside a teardown.
    assert client.close_connection.await_count == 1


async def test_close_is_safe_to_call_twice() -> None:
    """A regression guard on our own future code, not on the adapter today.

    ``close()``'s idempotence is **inherited**, not implemented: it rests
    entirely on ``AsyncClient.close_connection()`` tolerating a second call,
    which ``engine/modes.py:69-70`` asserts and whose nested teardown depends
    on -- and **nothing in the unit suite pins it**. This test does, so a
    ``close()`` that later grows state cannot break teardown silently.

    It deliberately does **not** bite on the ``_call`` routing: an ``AsyncMock``
    neither raises nor is routed differently, so it abstains on that mutation by
    construction. That is stated rather than discovered, per the rule that a
    test absent from every mutation's failure set is abstaining, not passing.
    """
    client = AsyncMock()
    bc = _make(client)

    await bc.close()
    await bc.close()  # must not raise

    # Passed through both times: the idempotence is the underlying client's, and
    # papering over it with a "did I already close?" flag would be a second
    # source of truth for a fact that object already owns.
    assert client.close_connection.await_count == 2


# --------------------------------------------------------------------------
# Retry policy
# --------------------------------------------------------------------------
async def test_read_retries_on_connection_error_then_succeeds() -> None:
    client = AsyncMock()
    client.get_ticker.side_effect = [
        ConnectionError("reset"),
        ConnectionError("reset"),
        TICKER,
    ]
    bc = _make(client)  # default 4 attempts

    ticker = await bc.get_ticker("BTCUSDT")

    assert client.get_ticker.await_count == 3
    assert ticker.last == Decimal("65000.50")


async def test_read_exhausts_retries_and_raises_connection_error() -> None:
    client = AsyncMock()
    client.get_ticker.side_effect = ConnectionError("down")
    bc = _make(client, retry_attempts=2)

    with pytest.raises(ExchangeConnectionError):
        await bc.get_ticker("BTCUSDT")

    assert client.get_ticker.await_count == 2


async def test_create_order_retries_on_rate_limit() -> None:
    client = AsyncMock()
    client.create_order.side_effect = [_rate_limit_error(), ORDER_LIMIT_NEW]
    bc = _make(client, enforce_filters=False)

    order = await bc.create_order(_limit_req())

    assert client.create_order.await_count == 2  # retried after 429
    assert order.order_id == "123456"


async def test_create_order_does_not_retry_on_connection_error() -> None:
    client = AsyncMock()
    client.create_order.side_effect = ConnectionError("reset")
    bc = _make(client, enforce_filters=False)

    with pytest.raises(ExchangeConnectionError):
        await bc.create_order(_limit_req())

    # Non-idempotent: a timeout might have landed, so it must NOT be resent.
    assert client.create_order.await_count == 1


async def test_create_order_translates_insufficient_balance() -> None:
    client = AsyncMock()
    client.create_order.side_effect = _insufficient_balance_error()
    bc = _make(client, enforce_filters=False)

    with pytest.raises(InsufficientBalanceError):
        await bc.create_order(_limit_req())

    assert client.create_order.await_count == 1


# --------------------------------------------------------------------------
# Order-list placement
# --------------------------------------------------------------------------
# CAPTURED VERBATIM from M5d's probe 2: `POST /api/v3/orderList/otoco` via
# `v3_post_order_list_otoco`, Binance Spot TESTNET, 2026-08-14, order list
# 91590, placed and cancelled within seconds. Trimmed only by dropping the two
# pending `orderReports` entries, which this mapper does not read -- the
# `orders` array and every list-level field are exactly as returned.
#
# It carries BOTH `orders` (identity triples) and `orderReports` (full orders),
# which is what M5d-066 measured and what makes `to_order_list` -- keyed on
# `orders` -- correct for the placement response as well as the read-back.
# fmt: off
ORDER_LIST_PLACED = {
    "orderListId":       91590,
    "contingencyType":   "OTO",
    "listStatusType":    "EXEC_STARTED",
    "listOrderStatus":   "EXECUTING",
    "listClientOrderId": "tb1-BTCUSDT-1786693560000-0-L",
    "transactionTime":   1786693572160,
    "symbol":            "BTCUSDT",
    "orders": [
        {"symbol": "BTCUSDT", "orderId": 2950175,
         "clientOrderId": "tb1-BTCUSDT-1786693560000-0-W"},
        {"symbol": "BTCUSDT", "orderId": 2950176,
         "clientOrderId": "tb1-BTCUSDT-1786693560000-0-SL"},
        {"symbol": "BTCUSDT", "orderId": 2950177,
         "clientOrderId": "tb1-BTCUSDT-1786693560000-0-TP"},
    ],
    "orderReports": [
        {"symbol": "BTCUSDT", "orderId": 2950175, "orderListId": 91590,
         "clientOrderId": "tb1-BTCUSDT-1786693560000-0-W",
         "transactTime": 1786693572160, "price": "47268.31000000",
         "origQty": "0.00100000", "executedQty": "0.00000000",
         "cummulativeQuoteQty": "0.00000000", "status": "NEW",
         "timeInForce": "GTC", "type": "LIMIT", "side": "BUY",
         "workingTime": 1786693572160, "selfTradePreventionMode": "EXPIRE_MAKER"},
    ],
}
# fmt: on

LIST_BAR = datetime(2026, 8, 14, 12, 0, tzinfo=timezone.utc)


def _otoco_request(**overrides: object) -> OtocoOrderListRequest:
    kwargs: dict[str, object] = {
        "symbol": "BTCUSDT",
        "quantity": Decimal("0.001"),
        "entry_limit": Decimal("47268.31"),
        "stop_price": Decimal("44117.09"),
        "take_profit": Decimal("50419.53"),
        "entry_bar_time": LIST_BAR,
    }
    kwargs.update(overrides)
    return OtocoOrderListRequest(**kwargs)  # type: ignore[arg-type]


def _oto_request(**overrides: object) -> OtoOrderListRequest:
    kwargs: dict[str, object] = {
        "symbol": "BTCUSDT",
        "quantity": Decimal("0.001"),
        "entry_limit": Decimal("47268.31"),
        "stop_price": Decimal("44117.09"),
        "entry_bar_time": LIST_BAR,
    }
    kwargs.update(overrides)
    return OtoOrderListRequest(**kwargs)  # type: ignore[arg-type]


def _list_client(**mock_kwargs: object) -> AsyncMock:
    client = AsyncMock()
    client.get_symbol_info.return_value = SYMBOL
    client.v3_post_order_list_otoco.return_value = ORDER_LIST_PLACED
    client.v3_post_order_list_oto.return_value = ORDER_LIST_PLACED
    client.v3_post_order_list_oco.return_value = ORDER_LIST_PLACED
    for name, value in mock_kwargs.items():
        getattr(client, name).side_effect = value
    return client


async def test_creating_an_otoco_list_posts_the_mapped_params() -> None:
    """The whole M5d chain in one call: request -> enforcement -> mapper ->
    endpoint. The parameter set is section 3's sixteen plus ``recvWindow``."""
    client = _list_client()
    bc = await _make_primed(client)

    await bc.create_otoco_order_list(_otoco_request())

    sent = client.v3_post_order_list_otoco.await_args.kwargs
    assert sent["workingType"] == "LIMIT"
    assert sent["workingTimeInForce"] == "FOK"
    assert sent["workingPrice"] == "47268.31"
    assert sent["pendingAboveStopPrice"] == "50419.53"
    assert sent["pendingBelowStopPrice"] == "44117.09"
    assert sent["recvWindow"] == 5000
    assert len(sent) == 17  # section 3's sixteen, plus recvWindow


async def test_creating_an_oto_list_posts_the_plain_pending_prefix() -> None:
    client = _list_client()
    bc = await _make_primed(client)

    await bc.create_oto_order_list(_oto_request())

    sent = client.v3_post_order_list_oto.await_args.kwargs
    assert sent["pendingType"] == "STOP_LOSS"
    assert sent["pendingStopPrice"] == "44117.09"
    assert not any(k.startswith(("pendingAbove", "pendingBelow")) for k in sent)
    assert len(sent) == 14  # section 3's thirteen, plus recvWindow


def _oco_request(**overrides: object) -> OcoOrderListRequest:
    kwargs: dict[str, object] = {
        "symbol": "BTCUSDT",
        "quantity": Decimal("0.001"),
        "stop_price": Decimal("44117.09"),
        "take_profit": Decimal("50419.53"),
        "entry_bar_time": LIST_BAR,
        "generation": 1,
    }
    kwargs.update(overrides)
    return OcoOrderListRequest(**kwargs)  # type: ignore[arg-type]


async def test_creating_an_oco_list_posts_the_documented_set_to_its_own_endpoint() -> None:
    """M5o P171 (R-OI-1 (6)). **UNMEASURED ON THE WIRE**: this pins what the adapter sends, the
    ten documented keys plus ``recvWindow``, and that nothing reaches another list endpoint.

    FAILS ON: sending to the OTOCO endpoint; dropping a key; sending the working-leg keys.
    """
    client = _list_client()
    bc = await _make_primed(client)

    await bc.create_oco_order_list(_oco_request())

    sent = client.v3_post_order_list_oco.await_args.kwargs
    assert sent["side"] == "SELL"
    assert Decimal(sent["quantity"]) == Decimal("0.001")
    assert (sent["aboveType"], sent["aboveStopPrice"]) == ("TAKE_PROFIT", "50419.53")
    assert (sent["belowType"], sent["belowStopPrice"]) == ("STOP_LOSS", "44117.09")
    assert sent["listClientOrderId"].endswith("-1-L")
    assert sent["recvWindow"] == 5000
    assert len(sent) == 11
    assert not any(key.startswith(("working", "pending")) for key in sent)
    assert client.v3_post_order_list_otoco.await_count == 0
    assert client.v3_post_order_list_oto.await_count == 0


async def test_an_oco_placement_is_not_retried_on_a_connection_error() -> None:
    """A WRITE: a connection timeout may have landed, so it is never resent (only a 429 is).

    FAILS ON: passing `idempotent=True`, which would send it twice.
    """
    client = _list_client(v3_post_order_list_oco=[ConnectionError("reset"), ORDER_LIST_PLACED])
    bc = await _make_primed(client)

    with pytest.raises(ExchangeConnectionError):
        await bc.create_oco_order_list(_oco_request())

    assert client.v3_post_order_list_oco.await_count == 1


async def test_an_oco_placement_carries_its_bounds_to_the_transport() -> None:
    """The per-call timeout rides ``requests_params``; ``attempts`` bounds the retry loop.

    FAILS ON: accepting `timeout_s` and dropping it.
    """
    client = _list_client()
    bc = await _make_primed(client)

    await bc.create_oco_order_list(_oco_request(), timeout_s=2.5, attempts=1)

    assert client.v3_post_order_list_oco.await_args.kwargs["requests_params"] == {"timeout": 2.5}


async def test_an_oco_placement_refuses_on_a_cold_symbol_cache_before_any_wire_call() -> None:
    client = _list_client()
    bc = _make(client)

    with pytest.raises(SymbolInfoNotPrimedError):
        await bc.create_oco_order_list(_oco_request())

    assert client.v3_post_order_list_oco.await_count == 0


async def test_each_shape_posts_only_to_its_own_endpoint() -> None:
    """ENDPOINT SELECTION, and there is no branch to get it wrong: two methods
    mirroring the two mappers, so the caller chooses by choosing the request
    type. A single method over a union would need an ``else`` that cannot
    occur."""
    client = _list_client()
    bc = await _make_primed(client)

    await bc.create_otoco_order_list(_otoco_request())
    assert client.v3_post_order_list_otoco.await_count == 1
    assert client.v3_post_order_list_oto.await_count == 0

    await bc.create_oto_order_list(_oto_request())
    assert client.v3_post_order_list_otoco.await_count == 1
    assert client.v3_post_order_list_oto.await_count == 1


@pytest.mark.parametrize(
    ("endpoint", "call"),
    [
        ("v3_post_order_list_otoco", lambda bc: bc.create_otoco_order_list(_otoco_request())),
        ("v3_post_order_list_oto", lambda bc: bc.create_oto_order_list(_oto_request())),
    ],
    ids=["otoco", "oto"],
)
async def test_a_list_placement_is_not_retried_on_a_connection_error(
    endpoint: str, call: object
) -> None:
    """``idempotent=False``, and this is the write the rule exists for. A
    connection timeout MAY HAVE LANDED, so resending could open a second
    position; the recovery is to QUERY the IDs we would have sent, which Q-C
    section 6 makes derivable without persistence."""
    client = _list_client(**{endpoint: ConnectionError("reset")})
    bc = await _make_primed(client)

    with pytest.raises(ExchangeConnectionError):
        await call(bc)  # type: ignore[operator]

    assert getattr(client, endpoint).await_count == 1


async def test_a_list_placement_is_retried_on_a_rate_limit() -> None:
    """A 429 is rejected BEFORE acceptance, so nothing landed and resending is
    safe -- the one exception ``_NON_IDEMPOTENT_RETRY`` admits."""
    client = _list_client()
    client.v3_post_order_list_otoco.side_effect = [_rate_limit_error(), ORDER_LIST_PLACED]
    bc = await _make_primed(client)

    await bc.create_otoco_order_list(_otoco_request())

    assert client.v3_post_order_list_otoco.await_count == 2


async def test_filters_are_enforced_before_any_network_call() -> None:
    """An off-tick price is REJECTED, not rounded, and the assertion that earns
    its place is that the endpoint was never reached: enforcement is a
    pre-dispatch gate, not a post-hoc complaint."""
    client = _list_client()
    bc = await _make_primed(client)

    with pytest.raises(FilterRejectedError):
        await bc.create_otoco_order_list(_otoco_request(entry_limit=Decimal("47268.315")))

    assert client.v3_post_order_list_otoco.await_count == 0


async def test_the_quantity_is_sized_before_sending() -> None:
    """Enforcement rounds the quantity DOWN to the step and the SENT value is
    the rounded one -- so the wire never carries a quantity the sizer refused."""
    client = _list_client()
    bc = await _make_primed(client)

    await bc.create_otoco_order_list(_otoco_request(quantity=Decimal("0.0012345678")))

    sent = client.v3_post_order_list_otoco.await_args.kwargs
    # The step's exponent survives the rounding, so the wire carries
    # "0.00123000" rather than "0.00123". Both are the same number; the literal
    # is asserted because it is what the venue actually receives.
    assert sent["workingQuantity"] == "0.00123000"
    assert sent["pendingQuantity"] == "0.00123000"


async def test_the_placement_response_maps_to_an_order_list() -> None:
    """MEASURED at M5d probe 2: the placement response carries both ``orders``
    and ``orderReports``, and its ``orders`` entries are the same identity
    triples the read-back returns -- which is what makes ``to_order_list``
    correct here without a second mapper."""
    client = _list_client()
    bc = await _make_primed(client)

    result = await bc.create_otoco_order_list(_otoco_request())

    assert result.order_list_id == "91590"
    assert result.list_order_status == "EXECUTING"
    assert [e.client_order_id for e in result.orders] == [
        "tb1-BTCUSDT-1786693560000-0-W",
        "tb1-BTCUSDT-1786693560000-0-SL",
        "tb1-BTCUSDT-1786693560000-0-TP",
    ]


async def test_enforcement_can_be_disabled_and_then_nothing_is_checked() -> None:
    """``enforce_filters=False`` is the injected-adapter escape hatch the other
    order paths already have; an off-tick price then reaches the wire."""
    client = _list_client()
    bc = _make(client, enforce_filters=False)

    await bc.create_otoco_order_list(_otoco_request(entry_limit=Decimal("47268.315")))

    assert client.v3_post_order_list_otoco.await_args.kwargs["workingPrice"] == "47268.315"


# --------------------------------------------------------------------------
# Order-list reads: the list read-back and the prefix enumeration
# --------------------------------------------------------------------------
# CAPTURED from M5d probe 1: `v3_get_order_list(orderListId=72321)`, TESTNET,
# 2026-08-14. Identity triples, no compare set -- which is why enumeration uses
# `get_open_orders` instead.
# fmt: off
LIST_READBACK = {
    "orderListId":       72321,
    "contingencyType":   "OTO",
    "listStatusType":    "ALL_DONE",
    "listOrderStatus":   "ALL_DONE",
    "listClientOrderId": "tb1-BTCUSDT-1786534736813-0-L",
    "transactionTime":   1786534737092,
    "symbol":            "BTCUSDT",
    "orders": [
        {"symbol": "BTCUSDT", "orderId": 2089800,
         "clientOrderId": "tb1-BTCUSDT-1786534736813-0-W"},
    ],
}

# One of ours, one a human's, one PREFIXED BUT UNPARSEABLE. The third is what
# separates a raw `startswith("tb1-")` filter from a parsing one.
OPEN_ORDERS_MIXED = [
    {**OPEN_ORDER, "orderId": 2950175,
     "clientOrderId": "tb1-BTCUSDT-1786693560000-0-W"},
    {**OPEN_ORDER, "orderId": 999001,
     "clientOrderId": "someHumanOrder"},
    {**OPEN_ORDER, "orderId": 999002,
     "clientOrderId": "tb1-garbage"},
]
# fmt: on


async def test_get_order_list_queries_by_the_venue_id() -> None:
    client = AsyncMock()
    client.v3_get_order_list.return_value = LIST_READBACK
    bc = _make(client)

    result = await bc.get_order_list(order_list_id="72321")

    client.v3_get_order_list.assert_awaited_once_with(recvWindow=5000, orderListId=72321)
    assert result.order_list_id == "72321"
    assert result.list_order_status == "ALL_DONE"


async def test_get_order_list_queries_by_our_derived_id() -> None:
    """The recovery path holds OUR id, derived from seeds, and never the
    venue's -- so querying by `origClientOrderId` is the branch it uses."""
    client = AsyncMock()
    client.v3_get_order_list.return_value = LIST_READBACK
    bc = _make(client)

    await bc.get_order_list(list_client_order_id="tb1-BTCUSDT-1786534736813-0-L")

    client.v3_get_order_list.assert_awaited_once_with(
        recvWindow=5000, origClientOrderId="tb1-BTCUSDT-1786534736813-0-L"
    )


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"order_list_id": "72321", "list_client_order_id": "tb1-x"}],
    ids=["neither", "both"],
)
async def test_get_order_list_requires_exactly_one_identifier(kwargs: dict[str, str]) -> None:
    """The venue accepts either and we do not guess which was meant. Both
    directions are refused, because "both" is as ambiguous as "neither"."""
    client = AsyncMock()
    bc = _make(client)

    with pytest.raises(ValueError, match="exactly one"):
        await bc.get_order_list(**kwargs)

    assert client.v3_get_order_list.await_count == 0


async def test_a_list_read_is_retried_on_a_connection_error() -> None:
    """IDEMPOTENT -- the opposite classification from the placement methods, and
    deliberately so: re-reading cannot create anything, so a connection error is
    retried under `_IDEMPOTENT_RETRY`."""
    client = AsyncMock()
    client.v3_get_order_list.side_effect = [ConnectionError("reset"), LIST_READBACK]
    bc = _make(client)

    await bc.get_order_list(order_list_id="72321")

    assert client.v3_get_order_list.await_count == 2


async def test_the_enumeration_uses_get_open_orders_not_the_list_endpoint() -> None:
    """ENDPOINT SELECTION, settled by measurement: only `get_open_orders`
    returns full order objects carrying section 7's compare set. The list
    read-back returns identity triples (M5d-052) and cannot supply it."""
    client = AsyncMock()
    client.get_open_orders.return_value = OPEN_ORDERS_MIXED
    bc = _make(client)

    await bc.get_own_open_orders("BTCUSDT")

    client.get_open_orders.assert_awaited_once_with(symbol="BTCUSDT", recvWindow=5000)
    assert client.v3_get_order_list.await_count == 0


async def test_the_enumeration_returns_only_our_orders() -> None:
    """Section 6's whole purpose: `get_open_orders` returns EVERY order on the
    symbol, ours and otherwise, and only the prefix distinguishes them."""
    client = AsyncMock()
    client.get_open_orders.return_value = OPEN_ORDERS_MIXED
    bc = _make(client)

    found = await bc.get_own_open_orders("BTCUSDT")

    assert [order.order_id for order in found] == ["2950175"]


async def test_a_prefixed_but_unparseable_id_is_not_ours() -> None:
    """THE TEST THAT SEPARATES THE TWO FILTERS. `tb1-garbage` passes a raw
    `startswith("tb1-")` and fails the parser. Treating a human's order as ours
    is the failure section 6 exists to prevent, and parsing is strictly narrower
    than the prefix it replaces.
    """
    client = AsyncMock()
    client.get_open_orders.return_value = [
        {**OPEN_ORDER, "orderId": 999002, "clientOrderId": "tb1-garbage"}
    ]
    bc = _make(client)

    assert await bc.get_own_open_orders("BTCUSDT") == []


async def test_the_raw_id_survives_so_a_caller_can_re_parse() -> None:
    """WHAT THE NARROWED RETURN TYPE COSTS, AND WHAT IT DOES NOT.

    This method used to hand back each order paired with its parsed identity,
    and section 6's generation recovery -- "take the highest seen" -- was part
    of why it parsed at all. It now returns orders alone, so nobody receives the
    parsed generation.

    The ABILITY survives, which is what this pins: the raw `client_order_id`
    rides on every `Order`, so a caller re-parses and gets the same answer.
    Parsing twice is the price of a port type `core/` can express.
    """
    client = AsyncMock()
    client.get_open_orders.return_value = OPEN_ORDERS_MIXED
    bc = _make(client)

    found = await bc.get_own_open_orders("BTCUSDT")

    assert found[0].client_order_id == "tb1-BTCUSDT-1786693560000-0-W"
    parts = parse_client_order_id(found[0].client_order_id or "")
    assert parts is not None
    assert parts.symbol == "BTCUSDT"
    assert parts.generation == 0
    assert parts.leg is OrderListLeg.WORKING


async def test_an_empty_book_enumerates_to_nothing() -> None:
    """Zero of ours is a state, not an error -- and it is what the recovery path
    reads as "nothing rests"."""
    client = AsyncMock()
    client.get_open_orders.return_value = []
    bc = _make(client)

    assert await bc.get_own_open_orders("BTCUSDT") == []


# --------------------------------------------------------------------------
# The per-call transport bound -- pinned against the REAL library
# --------------------------------------------------------------------------
# These four exercise `python-binance`'s own `_request` and
# `_get_request_kwargs`, with only the aiohttp session replaced. That is
# deliberate and is the point of them: the per-call timeout rides a PRIVATE
# library channel -- `data["requests_params"]` merged into the transport
# kwargs -- which no public API promises. `python-binance` is pinned `==`
# because a pin here encodes a VERIFIED version, and these tests are what make
# that verification real: a version that stopped honouring the channel would
# silently unbound every deadline the executor sets, and instead turns the gate
# red.
#
# No network. `AsyncClient.__init__` and `BaseClient.__init__` were read and do
# no I/O; the real session they build is closed in a `finally`.


class _FakeResponse:
    """The narrow slice of `aiohttp.ClientResponse` that `_handle_response` uses."""

    status = 200

    async def text(self) -> str:
        return "{}"

    async def json(self) -> dict[str, Any]:
        return {}

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _RecordingSession:
    """Stands in for the aiohttp session, capturing what `_request` hands it."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def _record(self, method: str):  # type: ignore[no-untyped-def]
        def call(url: object, **kwargs: Any) -> _FakeResponse:
            self.calls.append({"method": method, "url": str(url), **kwargs})
            return _FakeResponse()

        return call

    def __getattr__(self, name: str):  # type: ignore[no-untyped-def]
        return self._record(name)


async def _library_client(**client_kwargs: Any):  # type: ignore[no-untyped-def]
    """A real `AsyncClient` with a recording session. Caller closes the real one."""
    from binance import AsyncClient

    client = AsyncClient(api_key="k", api_secret="s", testnet=True, **client_kwargs)
    real_session = client.session
    recorder = _RecordingSession()
    client.session = recorder  # type: ignore[assignment]
    return client, recorder, real_session


async def test_a_per_call_timeout_reaches_the_transport() -> None:
    """The channel works end to end through the library's own `_request`."""
    client, recorder, real_session = await _library_client()
    try:
        await client.get_open_orders(symbol="BTCUSDT", requests_params={"timeout": 2.5})
    finally:
        await real_session.close()

    assert len(recorder.calls) == 1
    assert recorder.calls[0]["timeout"] == 2.5


async def test_nothing_but_timeout_is_injected_into_the_transport_call() -> None:
    """The merge is `kwargs.update()` over EVERY key, so the helper's restraint
    is the only thing standing between us and arbitrary aiohttp arguments. This
    pins the whole keyword set, not just `timeout`'s presence."""
    client, recorder, real_session = await _library_client()
    try:
        await client.get_open_orders(symbol="BTCUSDT", requests_params={"timeout": 2.5})
    finally:
        await real_session.close()

    assert set(recorder.calls[0]) == {"method", "url", "proxy", "headers", "data", "timeout"}


async def test_a_per_call_timeout_overrides_the_client_wide_one() -> None:
    """`exchange.requests_timeout_s` is merged first; the per-call value wins."""
    client, recorder, real_session = await _library_client(requests_params={"timeout": 10})
    try:
        await client.get_open_orders(symbol="BTCUSDT", requests_params={"timeout": 1.5})
        await client.get_open_orders(symbol="BTCUSDT")
    finally:
        await real_session.close()

    assert recorder.calls[0]["timeout"] == 1.5
    assert recorder.calls[1]["timeout"] == 10


async def test_the_per_call_timeout_is_removed_before_the_signature_is_computed() -> None:
    """If `requests_params` survived into the signed payload the signature would
    cover it, and every request carrying a deadline would be rejected. Pinned by
    recomputing the signature over the params WITHOUT it and matching."""
    client, recorder, real_session = await _library_client()
    try:
        await client.get_open_orders(symbol="BTCUSDT", requests_params={"timeout": 2.5})
    finally:
        await real_session.close()

    query = recorder.calls[0]["url"].split("?", 1)[1]
    sent = dict(pair.split("=", 1) for pair in query.split("&"))
    assert "requests_params" not in query
    signature = sent.pop("signature")
    assert signature == client._generate_signature(sent)


# --------------------------------------------------------------------------
# The helper, and the per-call attempt bound
# --------------------------------------------------------------------------
def test_the_timeout_helper_emits_exactly_one_key() -> None:
    """A second key would be forwarded verbatim to aiohttp and fail there with a
    `TypeError` rather than as a domain error."""
    out = BinanceClient._with_call_timeout({"symbol": "BTCUSDT"}, 2.5)

    assert out["requests_params"] == {"timeout": 2.5}
    assert out == {"symbol": "BTCUSDT", "requests_params": {"timeout": 2.5}}


def test_the_timeout_helper_never_hands_back_the_caller_s_dict() -> None:
    """`_get_request_kwargs` deletes `requests_params` from what it is given, so
    a shared or reused mapping would be mutated under its owner."""
    original = {"symbol": "BTCUSDT"}

    bounded = BinanceClient._with_call_timeout(original, 2.5)
    unbounded = BinanceClient._with_call_timeout(original, None)

    assert original == {"symbol": "BTCUSDT"}
    assert bounded is not original
    assert unbounded is not original
    assert unbounded == original


async def test_a_per_call_attempt_bound_changes_the_attempt_count() -> None:
    """The per-call half of the retry budget: a caller on a deadline spends
    fewer attempts than the client's default, without a second client."""
    client = AsyncMock()
    client.get_open_orders.side_effect = ConnectionError("down")
    bc = _make(client)  # client default is 4 attempts

    with pytest.raises(ExchangeConnectionError):
        await bc.get_own_open_orders("BTCUSDT", attempts=2)

    assert client.get_open_orders.await_count == 2


async def test_omitting_the_attempt_bound_keeps_the_client_default() -> None:
    """`None` means "the client's policy", which is what every call site uses
    today -- so nothing changed behaviour when the parameter was added."""
    client = AsyncMock()
    client.get_open_orders.side_effect = ConnectionError("down")
    bc = _make(client)

    with pytest.raises(ExchangeConnectionError):
        await bc.get_own_open_orders("BTCUSDT")

    assert client.get_open_orders.await_count == 4


# --------------------------------------------------------------------------
# The seam between the two: that an adapter method actually USES the helper
# --------------------------------------------------------------------------
# These two exist because a mutation prediction was WRONG. Mutating the helper
# to emit a second key was predicted to fail both the helper test above and the
# transport test above it; it failed only the helper test. The transport tests
# build `requests_params` inline against the library client, so they are not
# downstream of the helper at all -- an expressiveness miss, caught only by the
# prediction being checked against the observation.
#
# The hole that miss exposed is real and is what these close: the helper was
# pinned in isolation, the library channel was pinned in isolation, and NOTHING
# pinned that a call site joins them. A method that quietly stopped calling
# `_with_call_timeout` would have failed no test.


async def test_an_adapter_method_routes_its_timeout_through_the_helper() -> None:
    """The per-call deadline reaches the wire as the channel, from a call site."""
    client = AsyncMock()
    client.get_open_orders.return_value = []
    bc = _make(client)

    await bc.get_own_open_orders("BTCUSDT", timeout_s=2.5)

    client.get_open_orders.assert_awaited_once_with(
        symbol="BTCUSDT", recvWindow=5000, requests_params={"timeout": 2.5}
    )


async def test_an_adapter_method_sends_no_channel_when_it_has_no_deadline() -> None:
    """The other direction: a caller without a deadline must not have one
    injected, or every call would carry a bound nobody chose."""
    client = AsyncMock()
    client.get_open_orders.return_value = []
    bc = _make(client)

    await bc.get_own_open_orders("BTCUSDT")

    client.get_open_orders.assert_awaited_once_with(symbol="BTCUSDT", recvWindow=5000)


# --------------------------------------------------------------------------
# The read surface R13 and the classifier need -- point query and list history
# --------------------------------------------------------------------------
# CAPTURED VERBATIM from M5e's probe 2: `GET /api/v3/order` via `v3_get_order`,
# Binance Spot TESTNET, symbol BTCUSDT, orderId 3219508, 2026-08-15, read
# IMMEDIATELY AFTER the cancel. Untrimmed -- all twenty keys, in wire order.
#
# It is here to pin the asymmetry the reconciler's classifier turns on: the same
# order is ABSENT from `get_open_orders` at this moment and PRESENT here with
# `status` CANCELED. Note `clientOrderId` carries OUR id -- the substitution is
# a property of the cancel RESPONSE, not of the order, so a query is where our
# identifier survives.
#
# `isWorking` is `true` on a cancelled order. It is kept because the wire sent
# it; nothing reads it, and it does not report liveness.
# fmt: off
ORDER_QUERY_CANCELED = {
    "symbol":                  "BTCUSDT",
    "orderId":                 3219508,
    "orderListId":             -1,
    "clientOrderId":           "tb1-BTCUSDT-1786764420000-0-W",
    "price":                   "37863.05000000",
    "origQty":                 "0.00020000",
    "executedQty":             "0.00000000",
    "cummulativeQuoteQty":     "0.00000000",
    "status":                  "CANCELED",
    "timeInForce":             "GTC",
    "type":                    "LIMIT",
    "side":                    "BUY",
    "stopPrice":               "0.00000000",
    "icebergQty":              "0.00000000",
    "time":                    1786764478581,
    "updateTime":              1786764481669,
    "isWorking":               True,
    "workingTime":             1786764478581,
    "origQuoteOrderQty":       "0.00000000",
    "selfTradePreventionMode": "EXPIRE_MAKER",
}
# fmt: on

# CAPTURED VERBATIM from M5e's probe 1: `GET /api/v3/allOrderList` via
# `v3_get_all_order_list`, Binance Spot TESTNET, symbol BTCUSDT, 2026-08-14.
# UNTRIMMED -- all five lists the account held, in wire order, including two
# from M5c's duplicate-order-list probe whose leg ids are its control arms.
#
# Kept whole rather than reduced to the one list under test, per the precedent
# that a fixture trimmed to what the mapper consumes cannot show what the mapper
# ignores. The point it exists to make needs the whole set anyway: list 94177 is
# LIVE, `EXEC_STARTED`/`EXECUTING`, sitting among four `ALL_DONE` ones -- which
# is what lets R13's recovery tell "placed and still working" from "placed and
# already gone" without trusting a point query on a reusable id.
# fmt: off
ALL_ORDER_LISTS = [
    {
        "orderListId":       72324,
        "contingencyType":   "OTO",
        "listStatusType":    "ALL_DONE",
        "listOrderStatus":   "ALL_DONE",
        "listClientOrderId": "tb1-BTCUSDT-1786534736813-0-L",
        "transactionTime":   1786534738385,
        "symbol":            "BTCUSDT",
        "orders": [
            {"symbol": "BTCUSDT", "orderId": 2089811,
             "clientOrderId": "tb1-BTCUSDT-1786534736813-0-W9"},
            {"symbol": "BTCUSDT", "orderId": 2089812,
             "clientOrderId": "tb1-BTCUSDT-1786534736813-0-SL9"},
            {"symbol": "BTCUSDT", "orderId": 2089813,
             "clientOrderId": "tb1-BTCUSDT-1786534736813-0-TP9"},
        ],
    },
    {
        "orderListId":       72325,
        "contingencyType":   "OTO",
        "listStatusType":    "ALL_DONE",
        "listOrderStatus":   "ALL_DONE",
        "listClientOrderId": "tb1-BTCUSDT-1786534736813-0-Lz36",
        "transactionTime":   1786534738568,
        "symbol":            "BTCUSDT",
        "orders": [
            {"symbol": "BTCUSDT", "orderId": 2089814,
             "clientOrderId": "tb1-ovl-xxxxxxxxxxxxxxxxxxxxxxxxxxxx"},
            {"symbol": "BTCUSDT", "orderId": 2089815,
             "clientOrderId": "tb1-BTCUSDT-1786534736813-0-SLz36"},
            {"symbol": "BTCUSDT", "orderId": 2089816,
             "clientOrderId": "tb1-BTCUSDT-1786534736813-0-TPz36"},
        ],
    },
    {
        "orderListId":       72432,
        "contingencyType":   "OTO",
        "listStatusType":    "ALL_DONE",
        "listOrderStatus":   "ALL_DONE",
        "listClientOrderId": "tb1-BTCUSDT-1786535515318-0-L",
        "transactionTime":   1786535515573,
        "symbol":            "BTCUSDT",
        "orders": [
            {"symbol": "BTCUSDT", "orderId": 2093412,
             "clientOrderId": "tb1-BTCUSDT-1786535515318-0-W"},
            {"symbol": "BTCUSDT", "orderId": 2093413,
             "clientOrderId": "tb1-BTCUSDT-1786535515318-0-SL"},
            {"symbol": "BTCUSDT", "orderId": 2093414,
             "clientOrderId": "tb1-BTCUSDT-1786535515318-0-TP"},
        ],
    },
    {
        "orderListId":       91590,
        "contingencyType":   "OTO",
        "listStatusType":    "ALL_DONE",
        "listOrderStatus":   "ALL_DONE",
        "listClientOrderId": "tb1-BTCUSDT-1786693560000-0-L",
        "transactionTime":   1786693572160,
        "symbol":            "BTCUSDT",
        "orders": [
            {"symbol": "BTCUSDT", "orderId": 2950175,
             "clientOrderId": "tb1-BTCUSDT-1786693560000-0-W"},
            {"symbol": "BTCUSDT", "orderId": 2950176,
             "clientOrderId": "tb1-BTCUSDT-1786693560000-0-SL"},
            {"symbol": "BTCUSDT", "orderId": 2950177,
             "clientOrderId": "tb1-BTCUSDT-1786693560000-0-TP"},
        ],
    },
    {
        "orderListId":       94177,
        "contingencyType":   "OTO",
        "listStatusType":    "EXEC_STARTED",
        "listOrderStatus":   "EXECUTING",
        "listClientOrderId": "tb1-BTCUSDT-1786714260000-0-L",
        "transactionTime":   1786714265455,
        "symbol":            "BTCUSDT",
        "orders": [
            {"symbol": "BTCUSDT", "orderId": 3028164,
             "clientOrderId": "tb1-BTCUSDT-1786714260000-0-W"},
            {"symbol": "BTCUSDT", "orderId": 3028165,
             "clientOrderId": "tb1-BTCUSDT-1786714260000-0-SL"},
            {"symbol": "BTCUSDT", "orderId": 3028166,
             "clientOrderId": "tb1-BTCUSDT-1786714260000-0-TP"},
        ],
    },
]
# fmt: on


async def test_get_order_queries_by_the_venue_id() -> None:
    client = AsyncMock()
    client.v3_get_order.return_value = ORDER_QUERY_CANCELED
    bc = _make(client)

    order = await bc.get_order("BTCUSDT", order_id="3219508")

    client.v3_get_order.assert_awaited_once_with(symbol="BTCUSDT", orderId=3219508, recvWindow=5000)
    assert order.order_id == "3219508"


async def test_get_order_queries_by_our_client_order_id() -> None:
    """Our id goes out as `origClientOrderId`, exactly as the list read-back's
    does -- the venue's spelling for "the id the order was created with"."""
    client = AsyncMock()
    client.v3_get_order.return_value = ORDER_QUERY_CANCELED
    bc = _make(client)

    await bc.get_order("BTCUSDT", client_order_id="tb1-BTCUSDT-1786764420000-0-W")

    client.v3_get_order.assert_awaited_once_with(
        symbol="BTCUSDT",
        origClientOrderId="tb1-BTCUSDT-1786764420000-0-W",
        recvWindow=5000,
    )


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"order_id": "3219508", "client_order_id": "tb1-x"}],
    ids=["neither", "both"],
)
async def test_get_order_requires_exactly_one_identifier(kwargs: dict[str, str]) -> None:
    client = AsyncMock()
    bc = _make(client)

    with pytest.raises(ValueError, match="exactly one"):
        await bc.get_order("BTCUSDT", **kwargs)

    assert client.v3_get_order.await_count == 0


async def test_a_point_query_resolves_an_order_enumeration_cannot_see() -> None:
    """The asymmetry the classifier turns on, pinned. `get_open_orders` returned
    `[]` for this very order at this very moment; the point query reports it
    CANCELED, under OUR id."""
    client = AsyncMock()
    client.v3_get_order.return_value = ORDER_QUERY_CANCELED
    bc = _make(client)

    order = await bc.get_order("BTCUSDT", order_id="3219508")

    assert order.status is OrderStatus.CANCELED
    assert order.client_order_id == "tb1-BTCUSDT-1786764420000-0-W"
    assert order.order_list_id is None  # `orderListId` -1 is a sentinel


async def test_get_order_carries_a_per_call_timeout() -> None:
    client = AsyncMock()
    client.v3_get_order.return_value = ORDER_QUERY_CANCELED
    bc = _make(client)

    await bc.get_order("BTCUSDT", order_id="3219508", timeout_s=2.5)

    client.v3_get_order.assert_awaited_once_with(
        symbol="BTCUSDT",
        orderId=3219508,
        recvWindow=5000,
        requests_params={"timeout": 2.5},
    )


async def test_get_all_order_lists_maps_every_list() -> None:
    client = AsyncMock()
    client.v3_get_all_order_list.return_value = ALL_ORDER_LISTS
    bc = _make(client)

    lists = await bc.get_all_order_lists()

    client.v3_get_all_order_list.assert_awaited_once_with(recvWindow=5000)
    assert [x.order_list_id for x in lists] == ["72324", "72325", "72432", "91590", "94177"]
    assert all(len(x.orders) == 3 for x in lists)


async def test_a_live_list_is_distinguishable_from_terminal_ones() -> None:
    """R13's whole purpose: tell "placed and still working" from "placed and
    already gone", without a point query on an id that may have been reused."""
    client = AsyncMock()
    client.v3_get_all_order_list.return_value = ALL_ORDER_LISTS
    bc = _make(client)

    lists = await bc.get_all_order_lists()

    live = [x for x in lists if x.list_order_status == "EXECUTING"]
    assert [x.order_list_id for x in live] == ["94177"]
    assert live[0].list_client_order_id == "tb1-BTCUSDT-1786714260000-0-L"
    assert {x.list_order_status for x in lists if x.order_list_id != "94177"} == {"ALL_DONE"}


async def test_get_all_order_lists_honours_a_per_call_attempt_bound() -> None:
    client = AsyncMock()
    client.v3_get_all_order_list.side_effect = ConnectionError("down")
    bc = _make(client)  # client default is 4 attempts

    with pytest.raises(ExchangeConnectionError):
        await bc.get_all_order_lists(attempts=2)

    assert client.v3_get_all_order_list.await_count == 2


async def test_get_all_order_lists_carries_a_per_call_timeout() -> None:
    client = AsyncMock()
    client.v3_get_all_order_list.return_value = []
    bc = _make(client)

    await bc.get_all_order_lists(timeout_s=2.5)

    client.v3_get_all_order_list.assert_awaited_once_with(
        recvWindow=5000, requests_params={"timeout": 2.5}
    )


#: One record copied VERBATIM out of the read-only ``myTrades`` capture whose
#: SHA-256 is
#: ``111d1c15a3c5fff56148f172bfbcbec85baf5aabe2128f34fb622cafe5463970``
#: -- the SELL leg of order list 171948. These tests assert what reaches the
#: library rather than what comes back, so one real record is enough; the
#: mapper's own field-for-field acceptance test lives beside the mapper.
MY_TRADE = {
    "symbol": "BTCUSDT",
    "id": 1129443,
    "orderId": 3612839,
    "orderListId": 171948,
    "price": "80906.00000000",
    "qty": "0.02308000",
    "quoteQty": "1867.31048000",
    "commission": "0.00000000",
    "commissionAsset": "USDT",
    "time": 1789744858864,
    "isBuyer": False,
    "isMaker": False,
    "isBestMatch": True,
}


async def test_get_my_trades_carries_a_per_call_timeout() -> None:
    """THE BOUND REACHES THE TRANSPORT, which is what `get_balances` cannot do.

    `get_balances` accepts no bounds at all, so a budgeted caller has nowhere
    to put one -- the defect this method's shape exists to avoid. Asserting the
    awaited kwargs is what separates a method that routes its deadline through
    `_with_call_timeout` from one that accepts `timeout_s` and drops it.

    FAILS ON: passing `**params` directly and ignoring `timeout_s`; or emitting
    a second key into `requests_params`, which `python-binance` forwards
    verbatim into aiohttp.
    """
    client = AsyncMock()
    client.get_my_trades.return_value = [MY_TRADE]
    bc = _make(client)

    fills = await bc.get_my_trades("BTCUSDT", limit=50, timeout_s=2.5)

    client.get_my_trades.assert_awaited_once_with(
        symbol="BTCUSDT", recvWindow=5000, limit=50, requests_params={"timeout": 2.5}
    )
    assert [f.trade_id for f in fills] == ["1129443"]


async def test_a_my_trades_read_is_retried_on_a_connection_error() -> None:
    """IDEMPOTENT -- the opposite classification from the placement methods.

    Re-reading fills cannot create anything, so a connection error is retried
    under `_IDEMPOTENT_RETRY`. A write is narrowed to `RateLimitError` because
    a timed-out write may have landed; that reasoning does not reach a read.

    EXPRESSIVENESS, both halves: the fake raises once then succeeds, so the
    input can express the mutation, AND the assertion reads `await_count`,
    which is the thing the classification moves. An assertion reading only the
    returned value would abstain.

    FAILS ON: passing `idempotent=False`, which leaves the connection error
    unretried and the await count at 1.
    """
    client = AsyncMock()
    client.get_my_trades.side_effect = [ConnectionError("reset"), [MY_TRADE]]
    bc = _make(client)

    fills = await bc.get_my_trades("BTCUSDT")

    assert client.get_my_trades.await_count == 2
    assert len(fills) == 1


async def test_get_my_trades_omits_limit_when_the_caller_states_none() -> None:
    """AN UNSTATED BOUND SENDS NOTHING, rather than sending `None`.

    `_with_call_timeout`'s own docstring records that the params mapping is
    forwarded to the transport wholesale -- "an arbitrary keyword-argument
    injection into aiohttp, not a timeout parameter" -- so a `None` riding
    along is not harmless; it reaches the venue as a parameter.

    FAILS ON: assigning `params["limit"] = limit` unconditionally, which sends
    `limit=None` on every unbounded read.
    """
    client = AsyncMock()
    client.get_my_trades.return_value = []
    bc = _make(client)

    await bc.get_my_trades("BTCUSDT")

    client.get_my_trades.assert_awaited_once_with(symbol="BTCUSDT", recvWindow=5000)


async def test_get_my_trades_sends_from_id_as_an_integer_beside_an_order_id() -> None:
    """`from_id` is the paging cursor of M5o H1: an integer on the wire, with `orderId`.

    The domain carries trade and order ids as `str`; the wire takes numbers, as
    `orderId` already does. The venue lists `symbol` + `orderId` + `fromId` as a
    supported combination, so both ride together.

    FAILS ON: sending `fromId` as the string, which a strict venue reads as a
    malformed parameter; dropping it, which makes every page the first; or
    sending it as `fromId=None` when it is not stated (the next test).
    """
    client = AsyncMock()
    client.get_my_trades.return_value = [MY_TRADE]
    bc = _make(client)

    await bc.get_my_trades("BTCUSDT", order_id="3612839", from_id="0", limit=3)

    client.get_my_trades.assert_awaited_once_with(
        symbol="BTCUSDT", recvWindow=5000, orderId=3612839, limit=3, fromId=0
    )


async def test_get_my_trades_omits_from_id_when_the_caller_states_none() -> None:
    """AN UNSTATED CURSOR SENDS NOTHING: the venue then returns the MOST RECENT trades.

    That default is the one thing a cursor must never be allowed to hide: `None`
    riding along as `fromId=None` would reach the venue as a parameter, and
    `fromId=0` sent for `None` would silently change which trades come back.

    FAILS ON: assigning `params["fromId"]` unconditionally, or defaulting it to 0.
    """
    client = AsyncMock()
    client.get_my_trades.return_value = []
    bc = _make(client)

    await bc.get_my_trades("BTCUSDT", order_id="3612839")

    client.get_my_trades.assert_awaited_once_with(
        symbol="BTCUSDT", recvWindow=5000, orderId=3612839
    )


_ALL_ORDERS_START = datetime(2026, 11, 1, 6, 0, tzinfo=timezone.utc)
_ALL_ORDERS_END = datetime(2026, 11, 2, 6, 0, tzinfo=timezone.utc)


async def test_get_all_orders_sends_the_window_as_integer_milliseconds_with_a_bound() -> None:
    """R-OG-1 (b): `GET /api/v3/allOrders` with `startTime`, `endTime`, `limit` and the call bound.

    The window rides as integer milliseconds (exact, no float), `limit` only when stated, and
    the per-call timeout through `_with_call_timeout`. FAILS ON: sending datetimes; dropping
    `endTime` (the venue then lists an open-ended range); losing the timeout; sending
    `limit=None`.
    """
    client = AsyncMock()
    client.get_all_orders.return_value = [OPEN_ORDER]
    bc = _make(client)

    orders = await bc.get_all_orders(
        "BTCUSDT",
        start_time=_ALL_ORDERS_START,
        end_time=_ALL_ORDERS_END,
        limit=1000,
        timeout_s=3.0,
    )

    client.get_all_orders.assert_awaited_once_with(
        symbol="BTCUSDT",
        startTime=1_793_512_800_000,
        endTime=1_793_599_200_000,
        recvWindow=5000,
        limit=1000,
        requests_params={"timeout": 3.0},
    )
    assert [order.order_id for order in orders] == ["111"]


async def test_get_all_orders_omits_limit_when_none_is_stated() -> None:
    """AN UNSTATED BOUND SENDS NOTHING. FAILS ON: `params["limit"] = limit` unconditionally."""
    client = AsyncMock()
    client.get_all_orders.return_value = []
    bc = _make(client)

    await bc.get_all_orders("BTCUSDT", start_time=_ALL_ORDERS_START, end_time=_ALL_ORDERS_END)

    client.get_all_orders.assert_awaited_once_with(
        symbol="BTCUSDT", startTime=1_793_512_800_000, endTime=1_793_599_200_000, recvWindow=5000
    )


async def test_get_all_orders_returns_foreign_orders_too_and_filters_nothing() -> None:
    """The one caller recognises ours by PARSING, so the adapter must not drop the rest.

    FAILS ON: filtering by `parse_client_order_id` as `get_own_open_orders` does, which would
    hide a foreign SELL from the boot's census and make "ignored by design" unobservable.
    """
    client = AsyncMock()
    client.get_all_orders.return_value = [
        OPEN_ORDER,
        {**OPEN_ORDER, "orderId": 112, "clientOrderId": "tb1-garbage"},
    ]
    bc = _make(client)

    orders = await bc.get_all_orders(
        "BTCUSDT", start_time=_ALL_ORDERS_START, end_time=_ALL_ORDERS_END
    )

    assert [order.client_order_id for order in orders] == ["resting-1", "tb1-garbage"]


async def test_get_all_orders_refuses_a_naive_window_before_any_call() -> None:
    """A naive `datetime` would be read as local time and shift the window by the offset."""
    client = AsyncMock()
    bc = _make(client)

    with pytest.raises(ValueError, match="timezone-aware"):
        await bc.get_all_orders(
            "BTCUSDT", start_time=datetime(2026, 11, 1), end_time=_ALL_ORDERS_END
        )

    client.get_all_orders.assert_not_awaited()


async def test_a_get_all_orders_read_is_retried_on_a_connection_error() -> None:
    """IDEMPOTENT, like every read: a connection error is retried (await count 2).

    FAILS ON: `idempotent=False`, which leaves the first reset unretried and the count at 1.
    """
    client = AsyncMock()
    client.get_all_orders.side_effect = [ConnectionError("reset"), [OPEN_ORDER]]
    bc = _make(client)

    orders = await bc.get_all_orders(
        "BTCUSDT", start_time=_ALL_ORDERS_START, end_time=_ALL_ORDERS_END
    )

    assert client.get_all_orders.await_count == 2
    assert len(orders) == 1


def test_get_all_orders_is_abstract_on_the_port() -> None:
    """R-OG-2 (e): the method is abstract, so a client that does not define it cannot be built.

    **OVERTURNED BY R-OG-2 (e) (M5o P165), quoted.** The P164 test was
    `test_the_port_default_for_get_all_orders_raises_and_never_answers_no_orders`, whose first
    assertion was `assert "get_all_orders" not in ExchangeClient.__abstractmethods__` and whose
    second called the port's raising default. The ruling makes the method abstract, so the first
    assertion inverts and the second has no default to call. The subject, that no client ever
    answers "no orders" for a listing it cannot serve, is kept by the explicit refusal below and
    by the census. FAILS ON: restoring a default body (the method then leaves
    `__abstractmethods__`).
    """
    assert "get_all_orders" in ExchangeClient.__abstractmethods__


def test_a_client_missing_only_get_all_orders_cannot_be_instantiated_and_the_error_names_it() -> (
    None
):
    """The type check catches a missing method: the instance cannot be built, and the error says which.

    The double defines EVERY other abstract method, so `get_all_orders` is the only name the
    error can carry. FAILS ON: a default body on the port (the instance then builds).
    """

    async def _stub(*_args: object, **_kwargs: object) -> None:
        return None

    others = dict.fromkeys(ExchangeClient.__abstractmethods__ - {"get_all_orders"}, _stub)
    almost = type("AlmostAClient", (ExchangeClient,), others)

    with pytest.raises(TypeError, match="get_all_orders") as caught:
        almost()  # type: ignore[abstract]

    assert "get_all_order_lists" not in str(caught.value).replace("get_all_orders", "")


def test_every_concrete_adapter_defines_get_all_orders_itself() -> None:
    """A census over every concrete `ExchangeClient` the package ships: none inherits a stub.

    Imported by name so the subclasses exist when `__subclasses__` is read. A subclass of the
    port in `src` that is concrete and whose `get_all_orders` is the port's own would be a
    default that answers; the method is abstract, so that cannot be built, and this pins that
    each real adapter carries its own. FAILS ON: a new adapter that satisfies the port by
    inheriting a body.
    """
    import importlib

    importlib.import_module("trading_bot.backtesting.replay")

    def _walk(cls: type) -> list[type]:
        found: list[type] = []
        for sub in cls.__subclasses__():
            found.append(sub)
            found.extend(_walk(sub))
        return found

    concrete = [
        cls
        for cls in _walk(ExchangeClient)
        if cls.__module__.startswith("trading_bot.")
        and not getattr(cls, "__abstractmethods__", None)
    ]
    assert {cls.__name__ for cls in concrete} >= {"BinanceClient", "ReplayClient"}
    for cls in concrete:
        assert cls.get_all_orders is not ExchangeClient.get_all_orders, cls.__name__


async def test_the_replay_client_refuses_get_all_orders_by_name() -> None:
    """R-OG-2 (e): an adapter that cannot serve the method implements an explicit refusal.

    FAILS ON: returning `[]`, which would make a backtest's boot scan report a clean census;
    raising without naming the method.
    """
    from trading_bot.backtesting.replay import ReplayClient, ReplayUnsupportedError

    client = ReplayClient.__new__(ReplayClient)

    with pytest.raises(ReplayUnsupportedError, match="get_all_orders"):
        await client.get_all_orders(
            "BTCUSDT", start_time=_ALL_ORDERS_START, end_time=_ALL_ORDERS_END
        )


async def test_get_all_orders_continues_from_an_order_id_with_no_times() -> None:
    """R-OG-2 (c): a continuation sends `orderId` as an integer and NO `startTime` or `endTime`.

    The combination with a window is not documented as supported, so the second form carries
    none. FAILS ON: sending the window beside the id; sending the id as a string.
    """
    client = AsyncMock()
    client.get_all_orders.return_value = [OPEN_ORDER]
    bc = _make(client)

    orders = await bc.get_all_orders("BTCUSDT", from_order_id="112", limit=1000, timeout_s=3.0)

    client.get_all_orders.assert_awaited_once_with(
        symbol="BTCUSDT",
        recvWindow=5000,
        orderId=112,
        limit=1000,
        requests_params={"timeout": 3.0},
    )
    assert [order.order_id for order in orders] == ["111"]


@pytest.mark.parametrize(
    ("kwargs", "why"),
    [
        (
            {"start_time": _ALL_ORDERS_START, "end_time": _ALL_ORDERS_END, "from_order_id": "5"},
            "both forms",
        ),
        ({"start_time": _ALL_ORDERS_START, "from_order_id": "5"}, "a window end and an id"),
        ({}, "neither form"),
        ({"start_time": _ALL_ORDERS_START}, "a window with no end"),
        ({"end_time": _ALL_ORDERS_END}, "a window with no start"),
    ],
    ids=["both", "half_window_and_id", "neither", "no_end", "no_start"],
)
async def test_get_all_orders_refuses_any_combination_the_venue_is_not_documented_to_take(
    kwargs: dict[str, object], why: str
) -> None:
    """R-OG-2 (c): exactly one form, checked BEFORE any call (M5o-146).

    MUTATION: drop the combined-form check (the unmeasured request is sent); drop the
    neither-form check (a call with no bound is sent). The venue's reply to a combination
    cannot be read here, so the port refuses to ask.
    """
    client = AsyncMock()
    bc = _make(client)

    with pytest.raises(ValueError):
        await bc.get_all_orders("BTCUSDT", **kwargs)  # type: ignore[arg-type]

    client.get_all_orders.assert_not_awaited(), why


#: The BUY leg of order list 171948, copied VERBATIM out of the same capture as
#: ``MY_TRADE`` above. It is the CROSS-DENOMINATION record: its fee is named in
#: the BASE asset, which MEASURED is what the venue does on every buy.
MY_TRADE_BUY = {
    "symbol": "BTCUSDT",
    "id": 1117403,
    "orderId": 3612837,
    "orderListId": 171948,
    "price": "78175.06000000",
    "qty": "0.02308000",
    "quoteQty": "1804.28038480",
    "commission": "0.00000000",
    "commissionAsset": "BTC",
    "time": 1789738140594,
    "isBuyer": True,
    "isMaker": False,
    "isBestMatch": True,
}


def test_the_translation_maps_a_captured_fill_faithfully() -> None:
    """THE ACCEPTANCE TEST for the wire-to-domain translation.

    MEASURED against the capture whose SHA-256 is
    `111d1c15a3c5fff56148f172bfbcbec85baf5aabe2128f34fb622cafe5463970`.

    It asserts the whole `Trade`, field by field, because the translation's
    failure mode is a single field sourced from the wrong place -- which every
    narrower test would step over.

    FAILS ON: mapping any field from the wrong key; dropping one; or letting
    `order_list_id` cross as an `int`.
    """
    trade = m.to_trade(m.to_venue_fill(MY_TRADE))

    assert trade.trade_id == "1129443"
    assert trade.order_id == "3612839"
    assert trade.order_list_id == "171948"
    assert trade.symbol == "BTCUSDT"
    assert trade.side is OrderSide.SELL
    assert trade.quantity == Decimal("0.02308000")
    assert trade.price == Decimal("80906.00000000")
    assert trade.quote_quantity == Decimal("1867.31048000")
    assert trade.fee.asset == "USDT"
    assert trade.is_maker is False
    assert trade.filled_at == datetime(2026, 9, 18, 15, 20, 58, 864000, tzinfo=timezone.utc)


def test_the_translation_carries_a_base_denominated_fee() -> None:
    """THE HAZARD RECORD, carried faithfully rather than judged.

    MEASURED against the capture
    `111d1c15a3c5fff56148f172bfbcbec85baf5aabe2128f34fb622cafe5463970`: the
    venue denominates a fee in the asset RECEIVED, so this entry leg's fee is
    named in `BTC` while the symbol's quote asset is `USDT`. Every entry this
    bot places is a BUY, so this is the ordinary case rather than an edge.

    **THE MAPPER CARRIES IT; IT DOES NOT REFUSE IT.** Refusing a
    cross-denominated fee is a LEDGER behaviour at the booking site. A mapper
    that refused here would discard the very state the ledger must refuse, and
    the ledger could then never see it.

    FAILS ON: substituting the symbol's quote asset for the reported one --
    the change that would make the hazard invisible while every other
    assertion still passed.
    """
    trade = m.to_trade(m.to_venue_fill(MY_TRADE_BUY))

    assert trade.fee.asset == "BTC"
    assert trade.symbol == "BTCUSDT"
    assert trade.side is OrderSide.BUY


def test_the_fee_amount_is_read_and_not_defaulted() -> None:
    """THE CAPTURE CANNOT PIN THIS BY VALUE, AND MEASURING FIRST IS WHY THIS TEST EXISTS.

    MEASURED over the capture
    `111d1c15a3c5fff56148f172bfbcbec85baf5aabe2128f34fb622cafe5463970`: every
    one of the 306 commissions is the single value `"0.00000000"`, and
    `Decimal("0.00000000") == Decimal(0)` is `True`. **So a mutant that
    hardcodes `amount=Decimal(0)` and never reads `fill.commission` passes
    every value assertion a captured record can make.**

    Two assertions close it. SCALE discriminates where value cannot: the
    parsed amount carries exponent -8 and `Decimal(0)` carries 0. And the
    plumbing is pinned with a captured record whose `commission` is ALTERED to
    a non-zero value -- **fabricated, and stated as fabricated, because
    Binance Spot Testnet charged no commission on any fill in the capture and
    no read of this account could supply one.**

    FAILS ON: hardcoding the amount, which dies on both; or reading
    `commissionAsset` into the amount, which dies on the second.
    """
    trade = m.to_trade(m.to_venue_fill(MY_TRADE))

    assert trade.fee.amount == Decimal(0)
    assert trade.fee.amount.as_tuple().exponent == -8
    assert Decimal(0).as_tuple().exponent == 0

    charged = dict(MY_TRADE)
    charged["commission"] = "0.00012345"
    assert m.to_trade(m.to_venue_fill(charged)).fee.amount == Decimal("0.00012345")


def test_the_side_is_translated_from_is_buyer_in_both_directions() -> None:
    """BOTH DIRECTIONS, because one cannot catch an inverted ternary.

    A test asserting only the SELL leg passes under
    `OrderSide.SELL if fill.is_buyer else OrderSide.BUY`. Asserting the pair is
    what makes the inversion fail.

    FAILS ON: inverting the ternary; or hardcoding either side.
    """
    assert m.to_trade(m.to_venue_fill(MY_TRADE)).side is OrderSide.SELL
    assert m.to_trade(m.to_venue_fill(MY_TRADE_BUY)).side is OrderSide.BUY


def test_no_money_figure_is_re_derived_in_the_translation() -> None:
    """THE TOTAL IS CARRIED WHOLE, and only SCALE can prove it.

    MEASURED over the capture
    `111d1c15a3c5fff56148f172bfbcbec85baf5aabe2128f34fb622cafe5463970`:
    `quoteQty == price * qty` BY VALUE on 306 of 306 records, so `!=` would
    assert something false and this test would fail rather than bite. What
    separates them is scale -- the wire reports 8 decimal places and the
    product carries 16 -- and the string forms differ on all 306.

    This is the second commit running in which measuring a fixture before
    writing its assertion caught a planned assertion that could not have held.

    FAILS ON: computing `price * quantity` for `quote_quantity`, which moves
    the exponent from -8 to -16.
    """
    trade = m.to_trade(m.to_venue_fill(MY_TRADE))
    product = trade.price * trade.quantity

    assert trade.quote_quantity == product
    assert trade.quote_quantity.as_tuple().exponent == -8
    assert product.as_tuple().exponent == -16
    assert str(trade.quote_quantity) != str(product)


async def test_the_adapter_returns_domain_trades_not_wire_fills() -> None:
    """ROUTE 2's WHOLE POINT: the port's type crosses, the wire type does not.

    The adapter is the only layer that can see both `VenueFill` and `Trade`,
    so it is the only layer where this can go wrong -- and returning the wire
    type would satisfy every field assertion above, since the two carry the
    same figures under different names.

    `type(...) is Trade` rather than `isinstance`: an ancestry assertion would
    keep passing if `VenueFill` ever gained `Trade` as a base, which is
    exactly the sideways move `CLAUDE.md` records ancestry checks are blind to.

    FAILS ON: returning `to_venue_fills(raw)` from `get_my_trades`.
    """
    client = AsyncMock()
    client.get_my_trades.return_value = [MY_TRADE_BUY, MY_TRADE]
    bc = _make(client)

    fills = await bc.get_my_trades("BTCUSDT")

    assert [type(f) is Trade for f in fills] == [True, True]
    assert [f.trade_id for f in fills] == ["1117403", "1129443"]
    assert [f.fee.asset for f in fills] == ["BTC", "USDT"]


def test_the_adapter_satisfies_the_widened_port() -> None:
    """THE CONFORMANCE PIN, and it says which instrument proves what.

    `BinanceClient.__abstractmethods__` being empty is the RUNTIME claim: the
    ABC would refuse to instantiate it otherwise. That is the same enforcement
    that would break every test double, and it fires at CONSTRUCTION rather
    than at definition.

    **mypy proves a different thing and does not prove this one.** MEASURED: a
    wrong return type or a wrong signature is an `[override]` error, so mypy
    covers the adapter's shape -- but a class that simply OMITS an abstract
    method is flagged only at a construction site, and every construction site
    for this port's test doubles is under `tests/`, which mypy's
    `files = ["src/trading_bot", "scripts"]` excludes. **The fakes are proved
    constructible by pytest running their 89 existing construction sites, not
    by any static check.**

    FAILS ON: declaring `get_my_trades` on the port and not implementing it
    here, which leaves it in `__abstractmethods__`.
    """
    assert BinanceClient.__abstractmethods__ == frozenset()
    assert "get_my_trades" in ExchangeClient.__abstractmethods__


async def test_get_my_trades_sends_order_id_as_an_integer() -> None:
    """R-e: the domain's `str` id crosses the wire as the integer `orderId`.

    FAILS ON: sending the string, omitting it, or naming it `order_id`. Its
    absence when unstated is pinned by the exact kwargs of
    `test_get_my_trades_omits_limit_when_the_caller_states_none`.
    """
    client = AsyncMock()
    client.get_my_trades.return_value = [MY_TRADE]
    bc = _make(client)

    trades = await bc.get_my_trades("BTCUSDT", order_id="3612839")

    client.get_my_trades.assert_awaited_once_with(
        symbol="BTCUSDT", orderId=3612839, recvWindow=5000
    )
    assert [t.order_id for t in trades] == ["3612839"]
