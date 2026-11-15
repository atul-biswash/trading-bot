"""Tests for :class:`BufferedMarketDataProvider` using scripted fakes.

No network and no real time. The REST client is a ``FakeExchangeClient`` with
scripted ``get_klines`` responses, and the stream is a ``FakeMarketDataStream``
that hands the test the handler the provider registered, so live candles are
delivered by calling it directly.

Candles are built by running **recorded Binance payloads** through the real
mappers (``to_candle`` for REST, ``ws_kline_to_candle`` for the socket) rather
than constructed by hand, so the fixtures exercise the same Decimal parsing the
production path uses.
"""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from typing import Any

import numpy as np
import pandas as pd
import pytest

from trading_bot.config.models import DataConfig
from trading_bot.core.exceptions import DataError
from trading_bot.core.interfaces import CandleHandler, ExchangeClient, MarketDataStream
from trading_bot.core.models import (
    Balance,
    Candle,
    CommissionRate,
    OcoOrderListRequest,
    Order,
    OrderList,
    OrderRequest,
    OtocoOrderListRequest,
    OtoOrderListRequest,
    SymbolInfo,
    Ticker,
    Trade,
)
from trading_bot.data.market_data import BufferedMarketDataProvider
from trading_bot.exchange.models import to_candle, ws_kline_to_candle

# --------------------------------------------------------------------------
# Recorded payloads
# --------------------------------------------------------------------------
_MINUTE_MS = 60_000
_BASE_OPEN_MS = 1_700_000_000_000  # 2023-11-14T22:13:20Z, a 1m bar boundary

# Values with more precision than float64 can hold, so the Decimal->float
# boundary is measurable rather than assumed.
_OPEN = "65000.12345678"
_CLOSE = "65050.87654321"


def _rest_kline(index: int, *, close: str = _CLOSE) -> list[Any]:
    """One Binance REST kline array (index layout: t,o,h,l,c,v,T)."""
    open_ms = _BASE_OPEN_MS + index * _MINUTE_MS
    return [
        open_ms,
        _OPEN,
        "65100.10000000",
        "64900.90000000",
        close,
        "12.50000000",
        open_ms + _MINUTE_MS - 1,
    ]


def _ws_kline_event(
    index: int,
    *,
    close: str = _CLOSE,
    is_closed: bool = True,
    symbol: str = "BTCUSDT",
    interval: str = "1m",
) -> dict[str, Any]:
    """One Binance WebSocket kline event (single-letter codes; ``x`` is finality)."""
    open_ms = _BASE_OPEN_MS + index * _MINUTE_MS
    return {
        "e": "kline",
        "E": open_ms + _MINUTE_MS,
        "s": symbol,
        "k": {
            "t": open_ms,
            "T": open_ms + _MINUTE_MS - 1,
            "s": symbol,
            "i": interval,
            "o": _OPEN,
            "c": close,
            "h": "65100.10000000",
            "l": "64900.90000000",
            "v": "12.50000000",
            "n": 100,
            "x": is_closed,
        },
    }


def rest_candle(
    index: int, *, close: str = _CLOSE, symbol: str = "BTCUSDT", timeframe: str = "1m"
) -> Candle:
    return to_candle(_rest_kline(index, close=close), symbol=symbol, timeframe=timeframe)


def ws_candle(index: int, **kwargs: Any) -> Candle:
    return ws_kline_to_candle(_ws_kline_event(index, **kwargs))


# --------------------------------------------------------------------------
# Scripted fakes
# --------------------------------------------------------------------------
class FakeExchangeClient(ExchangeClient):
    """Serves scripted kline history and records how it was called."""

    def __init__(
        self,
        history: dict[tuple[str, str], list[Candle]] | None = None,
        journal: list[str] | None = None,
    ) -> None:
        self._history = history or {}
        self._journal = journal if journal is not None else []
        self.kline_calls: list[tuple[str, str, int]] = []
        self.close_calls = 0

    async def get_klines(
        self,
        symbol: str,
        timeframe: str,
        *,
        limit: int = 500,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> list[Candle]:
        """Serves the scripted history for ANY request, ranged or not.

        It does not honour a range: a ranged request is answered with the seeded
        bars, which lie outside it. The H6 repair refuses such a response whole, so
        the gap tests below that predate the repair run through its failure path.
        """
        self.kline_calls.append((symbol, timeframe, limit))
        self._journal.append(f"seed:{symbol}/{timeframe}")
        return list(self._history.get((symbol, timeframe), []))

    async def close(self) -> None:
        self.close_calls += 1
        self._journal.append("close_client")

    # Unused by the provider; present to satisfy the port.
    async def get_balances(self) -> list[Balance]:  # pragma: no cover - not exercised
        raise NotImplementedError

    async def get_symbol_info(self, symbol: str) -> SymbolInfo:  # pragma: no cover
        raise NotImplementedError

    async def get_ticker(self, symbol: str) -> Ticker:  # pragma: no cover
        raise NotImplementedError

    async def create_order(self, request: OrderRequest) -> Order:  # pragma: no cover
        raise NotImplementedError

    async def cancel_order(self, symbol: str, order_id: str) -> Order:  # pragma: no cover
        raise NotImplementedError

    async def get_open_orders(self, symbol: str | None = None) -> list[Order]:  # pragma: no cover
        raise NotImplementedError

    async def get_own_open_orders(  # pragma: no cover
        self,
        symbol: str,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> list[Order]:
        raise NotImplementedError

    async def get_order(  # pragma: no cover
        self,
        symbol: str,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> Order:
        raise NotImplementedError

    async def get_all_order_lists(  # pragma: no cover
        self,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> list[OrderList]:
        raise NotImplementedError

    async def get_commission_rate(  # pragma: no cover
        self, symbol: str, **_kwargs: object
    ) -> CommissionRate:
        # M5o P170 (H4): the port method is abstract, so a double that is not asked for it refuses.
        raise NotImplementedError

    async def get_account_commission_rate(  # pragma: no cover
        self, **_kwargs: object
    ) -> CommissionRate:
        raise NotImplementedError

    async def get_all_orders(  # pragma: no cover
        self, symbol: str, **_kwargs: object
    ) -> list[Order]:
        # R-OG-2 (e): the port method is abstract, so a double that is not asked for it refuses.
        raise NotImplementedError

    async def create_otoco_order_list(  # pragma: no cover
        self,
        request: OtocoOrderListRequest,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        raise NotImplementedError

    async def create_oto_order_list(  # pragma: no cover
        self,
        request: OtoOrderListRequest,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        raise NotImplementedError

    async def create_oco_order_list(  # pragma: no cover
        self,
        request: OcoOrderListRequest,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        raise NotImplementedError

    async def cancel_order_list(  # pragma: no cover
        self,
        symbol: str,
        order_list_id: int,
        *,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> OrderList:
        """Raises. **A WRITE, and nothing in this file may reach one.**

        Present only because ``ExchangeClient`` is an ABC and an unimplemented
        abstract method makes this fake unconstructible. The raise is the point:
        a data-layer test that somehow cancelled a list would fail loudly rather
        than pass quietly.
        """
        raise NotImplementedError

    async def get_my_trades(  # pragma: no cover
        self,
        symbol: str,
        *,
        order_id: str | None = None,
        limit: int | None = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> list[Trade]:
        """Raises. **A FEE QUERY, and nothing in this file may reach one.**

        Present only because ``ExchangeClient`` is an ABC and an unimplemented
        abstract method makes this fake unconstructible -- the same reason
        ``cancel_order_list`` above exists. mypy would not have caught the
        omission: it flags a missing abstract method only at a CONSTRUCTION
        site, and every construction site for this fake is under ``tests/``,
        which ``files = ["src/trading_bot", "scripts"]`` excludes.
        """
        raise NotImplementedError


class FakeMarketDataStream(MarketDataStream):
    """Captures subscriptions so the test can drive handlers directly."""

    def __init__(self, journal: list[str] | None = None) -> None:
        self._journal = journal if journal is not None else []
        self.handlers: dict[tuple[str, str], CandleHandler] = {}
        self.subscriptions: list[tuple[str, str]] = []
        self.start_calls = 0
        self.stop_calls = 0

    def subscribe(self, symbol: str, timeframe: str, handler: CandleHandler) -> None:
        self.subscriptions.append((symbol, timeframe))
        self.handlers[(symbol, timeframe)] = handler
        self._journal.append(f"subscribe:{symbol}/{timeframe}")

    async def start(self) -> None:
        self.start_calls += 1
        self._journal.append("stream_start")

    async def stop(self) -> None:
        self.stop_calls += 1
        self._journal.append("stream_stop")

    async def emit(self, symbol: str, timeframe: str, candle: Candle) -> None:
        """Deliver ``candle`` as if it arrived on the wire."""
        await self.handlers[(symbol, timeframe)](candle)


def build_provider(
    history: dict[tuple[str, str], list[Candle]] | None = None,
    *,
    pairs: tuple[tuple[str, str], ...] = (("BTCUSDT", "1m"),),
    history_limit: int = 500,
    buffer_size: int = 1000,
    owns_client: bool = False,
    journal: list[str] | None = None,
    clock: Any = None,
) -> tuple[BufferedMarketDataProvider, FakeExchangeClient, FakeMarketDataStream]:
    """Assemble a provider over fakes. ``journal`` records the call order."""
    client = FakeExchangeClient(history, journal)
    stream = FakeMarketDataStream(journal)
    provider = BufferedMarketDataProvider(
        client,
        stream,
        history_limit=history_limit,
        buffer_size=buffer_size,
        owns_client=owns_client,
        **({} if clock is None else {"clock": clock}),
    )
    for symbol, timeframe in pairs:
        provider.track(symbol, timeframe)
    return provider, client, stream


# --------------------------------------------------------------------------
# Construction & configuration
# --------------------------------------------------------------------------
def test_rejects_buffer_smaller_than_history() -> None:
    with pytest.raises(ValueError, match="buffer_size"):
        BufferedMarketDataProvider(
            FakeExchangeClient(), FakeMarketDataStream(), history_limit=500, buffer_size=100
        )


def test_rejects_non_positive_history_limit() -> None:
    with pytest.raises(ValueError, match="history_limit"):
        BufferedMarketDataProvider(
            FakeExchangeClient(), FakeMarketDataStream(), history_limit=0, buffer_size=100
        )


def test_data_config_defaults() -> None:
    config = DataConfig()
    assert config.history_limit == 500
    assert config.buffer_size == 1000


def test_data_config_rejects_history_above_binance_cap() -> None:
    with pytest.raises(ValueError):
        DataConfig(history_limit=1001)


def test_data_config_rejects_buffer_below_history() -> None:
    with pytest.raises(ValueError, match="buffer_size"):
        DataConfig(history_limit=800, buffer_size=500)


def test_app_config_parses_data_block(tmp_path: Any) -> None:
    from trading_bot.config.settings import get_settings

    path = tmp_path / "config.yaml"
    path.write_text(
        "mode: testnet\n"
        "data:\n  history_limit: 300\n  buffer_size: 750\n"
        "strategy:\n  name: sma_crossover\n"
        "backtesting:\n  start_date: '2024-01-01'\n  end_date: '2024-02-01'\n",
        encoding="utf-8",
    )
    settings = get_settings(str(path))
    assert settings.config.data.history_limit == 300
    assert settings.config.data.buffer_size == 750


def test_app_config_data_block_is_optional(config_path: Any) -> None:
    """A config.yaml predating this milestone still loads, with defaults."""
    from trading_bot.config.settings import get_settings

    settings = get_settings(str(config_path))
    assert settings.config.data.history_limit == 500


# --------------------------------------------------------------------------
# Seeding
# --------------------------------------------------------------------------
async def test_start_seeds_history_with_configured_limit() -> None:
    history = {("BTCUSDT", "1m"): [rest_candle(i) for i in range(5)]}
    provider, client, _ = build_provider(history, history_limit=250, buffer_size=250)

    await provider.start()

    assert client.kline_calls == [("BTCUSDT", "1m", 250)]
    assert provider.candle_count("BTCUSDT", "1m") == 5


async def test_start_seeds_every_tracked_pair() -> None:
    history = {
        ("BTCUSDT", "1m"): [rest_candle(i) for i in range(3)],
        ("ETHUSDT", "5m"): [rest_candle(i, symbol="ETHUSDT", timeframe="5m") for i in range(2)],
    }
    provider, client, stream = build_provider(history, pairs=(("BTCUSDT", "1m"), ("ETHUSDT", "5m")))

    await provider.start()

    assert {call[:2] for call in client.kline_calls} == {("BTCUSDT", "1m"), ("ETHUSDT", "5m")}
    assert provider.candle_count("BTCUSDT", "1m") == 3
    assert provider.candle_count("ETHUSDT", "5m") == 2
    assert set(stream.subscriptions) == {("BTCUSDT", "1m"), ("ETHUSDT", "5m")}


async def test_seeding_drops_a_still_forming_final_candle() -> None:
    """REST history can end on an open bar; a strategy must not see it as final."""
    closed = [rest_candle(i) for i in range(3)]
    forming = rest_candle(3).model_copy(update={"is_closed": False})
    provider, _, _ = build_provider({("BTCUSDT", "1m"): [*closed, forming]})

    await provider.start()

    assert provider.candle_count("BTCUSDT", "1m") == 3
    last = provider.last_candle("BTCUSDT", "1m")
    assert last is not None
    assert last.open_time == closed[-1].open_time


async def test_seeding_does_not_warn_about_a_forming_final_candle(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The routine case must stay quiet, or startup cries wolf on every run."""
    closed = [rest_candle(i) for i in range(3)]
    forming = rest_candle(3).model_copy(update={"is_closed": False})
    provider, _, _ = build_provider({("BTCUSDT", "1m"): [*closed, forming]})

    with caplog.at_level(logging.WARNING):
        await provider.start()

    assert caplog.records == []


async def test_seeding_warns_about_genuinely_out_of_order_history(
    caplog: pytest.LogCaptureFixture,
) -> None:
    scrambled = [rest_candle(0), rest_candle(5), rest_candle(2)]
    provider, _, _ = build_provider({("BTCUSDT", "1m"): scrambled})

    with caplog.at_level(logging.WARNING):
        await provider.start()

    assert "dropped 1 out-of-order candle" in caplog.text


async def test_seeding_drops_out_of_order_history() -> None:
    scrambled = [rest_candle(0), rest_candle(5), rest_candle(2)]
    provider, _, _ = build_provider({("BTCUSDT", "1m"): scrambled})

    await provider.start()

    assert provider.candle_count("BTCUSDT", "1m") == 2
    frame = provider.get_dataframe("BTCUSDT", "1m")
    assert frame.index.is_monotonic_increasing


async def test_start_seeds_then_subscribes_then_goes_live() -> None:
    """No live candle can race ahead of the history it belongs after.

    Every pair must be seeded before *any* subscription exists, and the stream
    must only go live once all handlers are wired.
    """
    journal: list[str] = []
    provider, _, _ = build_provider(
        {
            ("BTCUSDT", "1m"): [rest_candle(i) for i in range(3)],
            ("ETHUSDT", "5m"): [rest_candle(0, symbol="ETHUSDT", timeframe="5m")],
        },
        pairs=(("BTCUSDT", "1m"), ("ETHUSDT", "5m")),
        journal=journal,
    )

    await provider.start()

    assert journal == [
        "seed:BTCUSDT/1m",
        "seed:ETHUSDT/5m",
        "subscribe:BTCUSDT/1m",
        "subscribe:ETHUSDT/5m",
        "stream_start",
    ]


async def test_start_is_idempotent() -> None:
    provider, client, stream = build_provider({("BTCUSDT", "1m"): [rest_candle(0)]})

    await provider.start()
    await provider.start()

    assert len(client.kline_calls) == 1
    assert stream.start_calls == 1


async def test_start_without_tracked_pairs_raises() -> None:
    provider = BufferedMarketDataProvider(FakeExchangeClient(), FakeMarketDataStream())
    with pytest.raises(ValueError, match="no tracked pairs"):
        await provider.start()


async def test_track_after_start_raises() -> None:
    provider, _, _ = build_provider({("BTCUSDT", "1m"): [rest_candle(0)]})
    await provider.start()
    with pytest.raises(RuntimeError, match="before start"):
        provider.track("ETHUSDT", "1m")


# --------------------------------------------------------------------------
# Live appends, ordering and eviction
# --------------------------------------------------------------------------
async def test_live_closed_candle_is_appended() -> None:
    provider, _, stream = build_provider({("BTCUSDT", "1m"): [rest_candle(0)]})
    await provider.start()

    await stream.emit("BTCUSDT", "1m", ws_candle(1))

    assert provider.candle_count("BTCUSDT", "1m") == 2
    last = provider.last_candle("BTCUSDT", "1m")
    assert last is not None
    assert last.open_time == ws_candle(1).open_time


async def test_forming_candle_is_ignored() -> None:
    provider, _, stream = build_provider({("BTCUSDT", "1m"): [rest_candle(0)]})
    await provider.start()

    await stream.emit("BTCUSDT", "1m", ws_candle(1, is_closed=False))

    assert provider.candle_count("BTCUSDT", "1m") == 1


async def test_duplicate_open_time_replaces_in_place() -> None:
    """A re-delivered bar corrects the existing one instead of duplicating it."""
    provider, _, stream = build_provider({("BTCUSDT", "1m"): [rest_candle(0), rest_candle(1)]})
    await provider.start()

    await stream.emit("BTCUSDT", "1m", ws_candle(1, close="66000.00000000"))

    assert provider.candle_count("BTCUSDT", "1m") == 2
    last = provider.last_candle("BTCUSDT", "1m")
    assert last is not None
    assert last.close == Decimal("66000.00000000")


async def test_stale_candle_is_dropped() -> None:
    """Binance replays recent bars after a reconnect; older bars must not rewind."""
    provider, _, stream = build_provider(
        {("BTCUSDT", "1m"): [rest_candle(0), rest_candle(1), rest_candle(2)]}
    )
    await provider.start()

    await stream.emit("BTCUSDT", "1m", ws_candle(1, close="99999.00000000"))

    assert provider.candle_count("BTCUSDT", "1m") == 3
    last = provider.last_candle("BTCUSDT", "1m")
    assert last is not None
    assert last.open_time == rest_candle(2).open_time
    assert last.close == Decimal(_CLOSE)


async def test_buffer_evicts_oldest_at_capacity() -> None:
    provider, _, stream = build_provider(
        {("BTCUSDT", "1m"): [rest_candle(i) for i in range(3)]},
        history_limit=3,
        buffer_size=3,
    )
    await provider.start()

    await stream.emit("BTCUSDT", "1m", ws_candle(3))

    assert provider.candle_count("BTCUSDT", "1m") == 3
    frame = provider.get_dataframe("BTCUSDT", "1m")
    assert frame.index[0] == rest_candle(1).open_time
    assert frame.index[-1] == ws_candle(3).open_time


async def test_symbol_case_is_normalised() -> None:
    provider, _, _ = build_provider({("BTCUSDT", "1m"): [rest_candle(0)]}, pairs=())
    provider.track("btcusdt", "1m")
    await provider.start()

    assert provider.candle_count("btcusdt", "1m") == 1
    assert provider.candle_count("BTCUSDT", "1m") == 1


# --------------------------------------------------------------------------
# DataFrame contract
# --------------------------------------------------------------------------
async def test_dataframe_shape_dtypes_and_index() -> None:
    provider, _, _ = build_provider({("BTCUSDT", "1m"): [rest_candle(i) for i in range(4)]})
    await provider.start()

    frame = provider.get_dataframe("BTCUSDT", "1m")

    assert list(frame.columns) == ["open", "high", "low", "close", "volume"]
    assert len(frame) == 4
    assert all(dtype == np.float64 for dtype in frame.dtypes)
    assert isinstance(frame.index, pd.DatetimeIndex)
    assert frame.index.name == "open_time"
    assert str(frame.index.tz) == "UTC"
    assert frame.index.is_monotonic_increasing


async def test_empty_dataframe_still_honours_the_contract() -> None:
    """A tracked pair with no candles yet is valid, and must be typed the same."""
    provider, _, _ = build_provider({("BTCUSDT", "1m"): []})
    await provider.start()

    frame = provider.get_dataframe("BTCUSDT", "1m")

    assert len(frame) == 0
    assert list(frame.columns) == ["open", "high", "low", "close", "volume"]
    assert all(dtype == np.float64 for dtype in frame.dtypes)
    assert isinstance(frame.index, pd.DatetimeIndex)
    assert str(frame.index.tz) == "UTC"


async def test_decimal_to_float_conversion_is_exact_at_the_boundary() -> None:
    provider, _, _ = build_provider({("BTCUSDT", "1m"): [rest_candle(0)]})
    await provider.start()

    frame = provider.get_dataframe("BTCUSDT", "1m")

    assert frame["open"].iloc[0] == float(Decimal(_OPEN))
    assert frame["close"].iloc[0] == float(Decimal(_CLOSE))
    # ...and the buffer kept the precision the float lost.
    last = provider.last_candle("BTCUSDT", "1m")
    assert last is not None
    assert last.open == Decimal(_OPEN)


async def test_dataframe_is_a_copy_per_call() -> None:
    """A strategy adding an indicator column must not corrupt other consumers."""
    provider, _, _ = build_provider({("BTCUSDT", "1m"): [rest_candle(i) for i in range(3)]})
    await provider.start()

    first = provider.get_dataframe("BTCUSDT", "1m")
    first["sma"] = 1.0
    first.iloc[0, 0] = -1.0

    second = provider.get_dataframe("BTCUSDT", "1m")
    assert "sma" not in second.columns
    assert second["open"].iloc[0] == float(Decimal(_OPEN))


async def test_dataframe_refreshes_after_a_new_candle() -> None:
    """The memoised frame must be invalidated by an append, not served stale."""
    provider, _, stream = build_provider({("BTCUSDT", "1m"): [rest_candle(0)]})
    await provider.start()

    assert len(provider.get_dataframe("BTCUSDT", "1m")) == 1
    await stream.emit("BTCUSDT", "1m", ws_candle(1))
    assert len(provider.get_dataframe("BTCUSDT", "1m")) == 2


async def test_dataframe_refreshes_after_an_in_place_correction() -> None:
    provider, _, stream = build_provider({("BTCUSDT", "1m"): [rest_candle(0)]})
    await provider.start()

    provider.get_dataframe("BTCUSDT", "1m")  # populate the memo
    await stream.emit("BTCUSDT", "1m", ws_candle(0, close="66000.00000000"))

    frame = provider.get_dataframe("BTCUSDT", "1m")
    assert frame["close"].iloc[-1] == 66000.0


def test_untracked_pair_raises_data_error() -> None:
    provider, _, _ = build_provider({("BTCUSDT", "1m"): []})
    with pytest.raises(DataError, match="not tracked"):
        provider.get_dataframe("DOGEUSDT", "1m")


# --------------------------------------------------------------------------
# Readiness
# --------------------------------------------------------------------------
async def test_is_ready_tracks_warmup_period() -> None:
    provider, _, stream = build_provider({("BTCUSDT", "1m"): [rest_candle(i) for i in range(3)]})
    await provider.start()

    assert provider.is_ready("BTCUSDT", "1m", 3) is True
    assert provider.is_ready("BTCUSDT", "1m", 4) is False

    await stream.emit("BTCUSDT", "1m", ws_candle(3))
    assert provider.is_ready("BTCUSDT", "1m", 4) is True


async def test_is_ready_is_false_for_an_empty_buffer() -> None:
    """A zero warmup must still require at least one candle."""
    provider, _, _ = build_provider({("BTCUSDT", "1m"): []})
    await provider.start()

    assert provider.candle_count("BTCUSDT", "1m") == 0
    assert provider.is_ready("BTCUSDT", "1m", 0) is False


async def test_last_candle_is_none_when_empty() -> None:
    provider, _, _ = build_provider({("BTCUSDT", "1m"): []})
    await provider.start()
    assert provider.last_candle("BTCUSDT", "1m") is None


# --------------------------------------------------------------------------
# Candle hook
# --------------------------------------------------------------------------
async def test_on_candle_fires_for_accepted_candles_only() -> None:
    provider, _, stream = build_provider({("BTCUSDT", "1m"): [rest_candle(0)]})
    seen: list[Candle] = []

    async def record(candle: Candle) -> None:
        seen.append(candle)

    provider.on_candle(record)
    await provider.start()

    await stream.emit("BTCUSDT", "1m", ws_candle(1))
    await stream.emit("BTCUSDT", "1m", ws_candle(1, is_closed=False))  # forming
    await stream.emit("BTCUSDT", "1m", ws_candle(0))  # stale

    assert len(seen) == 1
    assert seen[0].open_time == ws_candle(1).open_time


async def test_seeding_does_not_fire_the_candle_hook() -> None:
    """Seeding is history, not news; the engine should not trade 500 old bars."""
    provider, _, _ = build_provider({("BTCUSDT", "1m"): [rest_candle(i) for i in range(5)]})
    seen: list[Candle] = []

    async def record(candle: Candle) -> None:
        seen.append(candle)

    provider.on_candle(record)
    await provider.start()

    assert seen == []


async def test_failing_hook_does_not_break_the_feed() -> None:
    provider, _, stream = build_provider({("BTCUSDT", "1m"): [rest_candle(0)]})
    survivors: list[Candle] = []

    async def boom(candle: Candle) -> None:
        raise RuntimeError("strategy blew up")

    async def record(candle: Candle) -> None:
        survivors.append(candle)

    provider.on_candle(boom)
    provider.on_candle(record)
    await provider.start()

    await stream.emit("BTCUSDT", "1m", ws_candle(1))

    assert len(survivors) == 1
    assert provider.candle_count("BTCUSDT", "1m") == 2


async def test_handlers_run_in_registration_order() -> None:
    """DOCUMENTED ON `on_candle` AND ASSERTED NOWHERE UNTIL NOW, and something
    now depends on it: the composition root registers the reconciliation driver
    before `TradingEngine.start` registers its own hook, so that the same bar's
    evaluation reads a ledger the pass has just refreshed. That guarantee is
    this ordering plus that registration order, and neither was pinned.

    Note what this does NOT pin -- that a handler has finished its work before
    the next begins. `_notify` awaits each in turn, so it holds, but a handler
    that merely SCHEDULED its work would satisfy this test and break the
    guarantee. `test_modes.py` carries the behavioural test for that.
    """
    provider, _, stream = build_provider({("BTCUSDT", "1m"): [rest_candle(0)]})
    order: list[str] = []

    async def first(candle: Candle) -> None:
        order.append("first")

    async def second(candle: Candle) -> None:
        order.append("second")

    provider.on_candle(first)
    provider.on_candle(second)
    await provider.start()

    await stream.emit("BTCUSDT", "1m", ws_candle(1))

    assert order == ["first", "second"]


# --------------------------------------------------------------------------
# Shutdown
# --------------------------------------------------------------------------
async def test_stop_stops_the_stream_and_leaves_an_injected_client_open() -> None:
    provider, client, stream = build_provider({("BTCUSDT", "1m"): [rest_candle(0)]})
    await provider.start()

    await provider.stop()

    assert stream.stop_calls == 1
    assert client.close_calls == 0  # not ours to close


async def test_stop_stops_the_stream_before_closing_the_client() -> None:
    """Closing the REST pool while the feed is still up would be backwards."""
    journal: list[str] = []
    provider, _, _ = build_provider(
        {("BTCUSDT", "1m"): [rest_candle(0)]}, owns_client=True, journal=journal
    )
    await provider.start()

    await provider.stop()

    assert journal[-2:] == ["stream_stop", "close_client"]


async def test_stop_closes_a_client_the_provider_owns() -> None:
    provider, client, _ = build_provider({("BTCUSDT", "1m"): [rest_candle(0)]}, owns_client=True)
    await provider.start()

    await provider.stop()

    assert client.close_calls == 1


async def test_stop_is_safe_before_start() -> None:
    """A provider built and never started STILL stops its stream.

    Not a courtesy: ``_BinanceSocketSource.create`` opens the stream's own
    ``AsyncClient`` at construction, so this call is the only thing that
    releases it. This is why :meth:`stop` cannot key on ``_started`` the way
    ``TradingEngine.stop`` does -- MEASURED, that predicate fails this test.
    """
    provider, _, stream = build_provider({("BTCUSDT", "1m"): []})
    await provider.stop()
    assert stream.stop_calls == 1


async def test_stop_twice_does_the_work_once() -> None:
    """THE DEFECT (`M5g-090`). Catches the idempotence guard being removed.

    **The observable is a call count, not a log line, and that is the whole
    reason this sibling outlived ``TradingEngine.stop``'s.** That method logged
    twice on every teardown, so a supervised run surfaced it in one evening.
    This one logs nothing at all, so no run could ever have shown it: it was
    found by reading the family, not by watching the bot.
    """
    provider, client, stream = build_provider(
        {("BTCUSDT", "1m"): [rest_candle(0)]}, owns_client=True
    )
    await provider.start()

    await provider.stop()
    await provider.stop()

    assert stream.stop_calls == 1
    assert client.close_calls == 1


async def test_stop_twice_before_start_does_the_work_once() -> None:
    """Catches a guard that keys on ``_started`` instead of ``_stopped``.

    The never-started path is the one where the two predicates disagree: it
    must still stop the stream (once), which ``_started`` would skip entirely
    and a correct guard performs exactly once.
    """
    provider, _, stream = build_provider({("BTCUSDT", "1m"): []})

    await provider.stop()
    await provider.stop()

    assert stream.stop_calls == 1


# --------------------------------------------------------------------------
# P-3l: gap detection in the append gate
# --------------------------------------------------------------------------
_PROVIDER_LOGGER = "trading_bot.data.market_data"


def _gap_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The gap lines, selected by logger name and event and never by position."""
    return [
        record
        for record in caplog.records
        if record.name == _PROVIDER_LOGGER and vars(record).get("event") == "bars_gap_detected"
    ]


async def _started_provider(
    last_seeded: int = 4, **kwargs: Any
) -> tuple[BufferedMarketDataProvider, FakeMarketDataStream]:
    """A provider seeded with bars 0..``last_seeded``, started, ready for live bars."""
    history = {("BTCUSDT", "1m"): [rest_candle(i) for i in range(last_seeded + 1)]}
    provider, _, stream = build_provider(history, **kwargs)
    await provider.start()
    return provider, stream


async def test_a_missing_bar_records_one_gap_and_logs_it_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Bars 6 and 7 never arrive, so bar 8 follows bar 5 with two missing.

    The line is emitted at detection and not again while the bars that follow are
    consecutive, so it is asserted by COUNT after four more bars have landed.

    MUTATION: detect on every append (the early return refuses nothing) -- every
    bar logs a gap and this fails on the count.
    """
    _provider, stream = await _started_provider()
    with caplog.at_level(logging.INFO, logger=_PROVIDER_LOGGER):
        await stream.emit("BTCUSDT", "1m", ws_candle(5))
        await stream.emit("BTCUSDT", "1m", ws_candle(8))
        for index in (9, 10, 11, 12):
            await stream.emit("BTCUSDT", "1m", ws_candle(index))

    lines = _gap_lines(caplog)
    assert len(lines) == 1
    fields = vars(lines[0])
    assert fields.get("symbol") == "BTCUSDT"
    assert fields.get("timeframe") == "1m"
    assert fields.get("missing_bars") == 2
    assert fields.get("from") == rest_candle(5).open_time.isoformat()
    assert fields.get("to") == rest_candle(8).open_time.isoformat()


async def test_bars_since_gap_counts_the_first_bar_after_it_as_one() -> None:
    provider, stream = await _started_provider()
    assert provider.bars_since_gap("BTCUSDT", "1m") is None

    await stream.emit("BTCUSDT", "1m", ws_candle(8))
    assert provider.bars_since_gap("BTCUSDT", "1m") == 1
    await stream.emit("BTCUSDT", "1m", ws_candle(9))
    await stream.emit("BTCUSDT", "1m", ws_candle(10))
    assert provider.bars_since_gap("BTCUSDT", "1m") == 3


async def test_contiguous_bars_record_no_gap(caplog: pytest.LogCaptureFixture) -> None:
    provider, stream = await _started_provider()
    with caplog.at_level(logging.INFO, logger=_PROVIDER_LOGGER):
        for index in (5, 6, 7):
            await stream.emit("BTCUSDT", "1m", ws_candle(index))

    assert _gap_lines(caplog) == []
    assert provider.bars_since_gap("BTCUSDT", "1m") is None


async def test_a_redelivered_or_stale_bar_is_not_a_gap(caplog: pytest.LogCaptureFixture) -> None:
    """A bar delivered twice replaces in place and a stale one is dropped; neither
    is APPENDED, so neither can open a gap."""
    provider, stream = await _started_provider()
    with caplog.at_level(logging.INFO, logger=_PROVIDER_LOGGER):
        await stream.emit("BTCUSDT", "1m", ws_candle(5))
        await stream.emit("BTCUSDT", "1m", ws_candle(5, close="1"))
        await stream.emit("BTCUSDT", "1m", ws_candle(2))
        await stream.emit("BTCUSDT", "1m", ws_candle(6))

    assert _gap_lines(caplog) == []
    assert provider.bars_since_gap("BTCUSDT", "1m") is None


async def test_a_second_gap_replaces_the_first_and_logs_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The count restarts at the second gap, because the window spans it too."""
    provider, stream = await _started_provider()
    with caplog.at_level(logging.INFO, logger=_PROVIDER_LOGGER):
        await stream.emit("BTCUSDT", "1m", ws_candle(7))
        await stream.emit("BTCUSDT", "1m", ws_candle(8))
        await stream.emit("BTCUSDT", "1m", ws_candle(9))
        assert provider.bars_since_gap("BTCUSDT", "1m") == 3
        await stream.emit("BTCUSDT", "1m", ws_candle(12))

    assert [vars(r).get("missing_bars") for r in _gap_lines(caplog)] == [2, 2]
    assert provider.bars_since_gap("BTCUSDT", "1m") == 1


async def test_bars_since_gap_survives_the_buffer_evicting_old_rows() -> None:
    """The count is read off timestamps, not the deque's length.

    A buffer of 5 rows holds nothing from before the gap after enough bars, and
    the count must still say how many consecutive bars have followed it.
    """
    provider, stream = await _started_provider(history_limit=3, buffer_size=5)
    await stream.emit("BTCUSDT", "1m", ws_candle(8))
    for index in range(9, 16):
        await stream.emit("BTCUSDT", "1m", ws_candle(index))

    assert provider.candle_count("BTCUSDT", "1m") == 5
    assert provider.bars_since_gap("BTCUSDT", "1m") == 8


async def test_a_gap_inside_seeded_history_is_recorded() -> None:
    """Seeding goes through the same gate: an indicator spans a REST gap too."""
    history = {("BTCUSDT", "1m"): [rest_candle(0), rest_candle(1), rest_candle(4), rest_candle(5)]}
    provider, _, _ = build_provider(history)
    await provider.start()

    assert provider.bars_since_gap("BTCUSDT", "1m") == 2


def test_the_untracked_pair_still_raises_for_bars_since_gap() -> None:
    provider, _, _ = build_provider()
    with pytest.raises(DataError):
        provider.bars_since_gap("ETHUSDT", "1m")


# --------------------------------------------------------------------------
# P-3l: the chain observer the watchdog is fed by
# --------------------------------------------------------------------------
async def test_the_chain_observer_is_called_once_per_accepted_bar_with_the_chain_times() -> None:
    """Started when the bar is accepted, finished when every subscriber has returned.

    A stale bar is dropped before any subscriber runs, so it is not observed.
    """
    ticks = iter([10.0, 12.5, 70.0, 70.4])
    provider, _, stream = build_provider(
        {("BTCUSDT", "1m"): [rest_candle(0)]}, clock=lambda: next(ticks)
    )
    seen: list[tuple[int, float, float]] = []
    provider.observe_chain(
        lambda candle, start, end: seen.append((candle.timeframe == "1m", start, end))
    )  # type: ignore[arg-type]
    await provider.start()

    await stream.emit("BTCUSDT", "1m", ws_candle(1))
    await stream.emit("BTCUSDT", "1m", ws_candle(0))  # stale: dropped
    await stream.emit("BTCUSDT", "1m", ws_candle(2))

    assert seen == [(True, 10.0, 12.5), (True, 70.0, 70.4)]


async def test_a_failing_chain_observer_does_not_stop_the_feed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An observer reports and never decides: its failure is logged and the bar stands."""
    provider, _, stream = build_provider({("BTCUSDT", "1m"): [rest_candle(0)]})

    def boom(*_args: object) -> None:
        raise RuntimeError("observer exploded")

    later: list[int] = []
    provider.observe_chain(boom)
    provider.observe_chain(lambda *_args: later.append(1))
    await provider.start()

    with caplog.at_level(logging.ERROR, logger=_PROVIDER_LOGGER):
        await stream.emit("BTCUSDT", "1m", ws_candle(1))

    assert provider.candle_count("BTCUSDT", "1m") == 2
    assert later == [1]
    assert any("Chain observer failed" in r.getMessage() for r in caplog.records)
