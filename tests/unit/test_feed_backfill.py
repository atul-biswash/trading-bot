"""H6: the REST repair of a feed hole (R-OF).

No network and no real time. The venue is a ``RangeClient``: a scripted client that
serves the seed from one list and answers a ranged read from the venue's full series
the way the real endpoint does (oldest first, bars OPENING inside the range, at most
``limit``), or raises, hangs or answers with something wrong, as each test scripts.
Live bars are delivered through ``FakeMarketDataStream.emit``, the stream's own
handler call, except in the reconnect test, which drives the real
``BinanceMarketDataStream`` through a scripted drop.

Index ``n`` is the bar opening ``n`` timeframes after a fixed base, so "bars 6 and 7
are missing" is a sentence a test can say. Every record is selected by logger name
and event, never by position.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

import pandas as pd
import pytest

from tests.unit.test_market_data import FakeExchangeClient, FakeMarketDataStream
from tests.unit.test_websocket_client import FakeSocket, FakeSocketSource
from trading_bot.core.enums import SignalAction
from trading_bot.core.interfaces import Strategy
from trading_bot.core.models import Candle, Signal
from trading_bot.data.market_data import BufferedMarketDataProvider
from trading_bot.engine.live_engine import TradingEngine
from trading_bot.exchange.models import to_candle
from trading_bot.exchange.websocket_client import BinanceMarketDataStream

_LOGGER = "trading_bot.data.market_data"
_BASE_OPEN_MS = 1_700_000_000_000
_STEP_MS = {"1m": 60_000, "5m": 300_000}
_BTC = ("BTCUSDT", "1m")
_ETH = ("ETHUSDT", "5m")

_Key = tuple[str, str]


def bar(
    index: int,
    *,
    symbol: str = "BTCUSDT",
    timeframe: str = "1m",
    close: str = "65050.12345678",
    offset_ms: int = 0,
    closed: bool = True,
) -> Candle:
    """The closed bar ``index`` timeframes after the base, through the real REST mapper."""
    step = _STEP_MS[timeframe]
    open_ms = _BASE_OPEN_MS + index * step + offset_ms
    candle = to_candle(
        [open_ms, "65000.0", "65100.0", "64900.0", close, "12.5", open_ms + step - 1],
        symbol=symbol,
        timeframe=timeframe,
    )
    return candle if closed else candle.model_copy(update={"is_closed": False})


def ws_event(index: int) -> dict[str, Any]:
    """The same bar as a WebSocket kline event, for the real stream."""
    open_ms = _BASE_OPEN_MS + index * 60_000
    return {
        "e": "kline",
        "E": open_ms + 60_000,
        "s": "BTCUSDT",
        "k": {
            "t": open_ms,
            "T": open_ms + 59_999,
            "s": "BTCUSDT",
            "i": "1m",
            "o": "65000.0",
            "c": "65050.12345678",
            "h": "65100.0",
            "l": "64900.0",
            "v": "12.5",
            "n": 100,
            "x": True,
        },
    }


class RangeClient(FakeExchangeClient):
    """Serves the seed once per pair, then answers reads from ``venue`` or as scripted.

    Every read after the seed is recorded in ``reads`` with the arguments it carried, so
    a test can assert the call count, the range and the bound. A ranged read answers
    like the venue: oldest first, bars opening inside ``[start_time, end_time]``, at
    most ``limit``. An unranged read after the seed (a reseed) answers the latest
    ``limit`` bars of the venue's series.
    """

    def __init__(
        self,
        seed: dict[_Key, list[Candle]],
        venue: dict[_Key, list[Candle]],
        *,
        respond: Callable[[dict[str, Any]], list[Candle]] | None = None,
        errors: dict[_Key, Exception] | None = None,
        hang: bool = False,
    ) -> None:
        super().__init__(seed)
        self.venue = venue
        self.errors = errors or {}
        self._respond = respond
        self._hang = hang
        self._seeded: set[_Key] = set()
        self.reads: list[dict[str, Any]] = []
        self.on_read: Callable[[], None] | None = None

    async def get_klines(
        self,
        symbol: str,
        timeframe: str,
        *,
        limit: int = 500,
        start_time: Any = None,
        end_time: Any = None,
        timeout_s: float | None = None,
        attempts: int | None = None,
    ) -> list[Candle]:
        key = (symbol, timeframe)
        if key not in self._seeded and start_time is None and end_time is None:
            self._seeded.add(key)
            return await super().get_klines(symbol, timeframe, limit=limit)
        read = {
            "symbol": symbol,
            "timeframe": timeframe,
            "limit": limit,
            "start_time": start_time,
            "end_time": end_time,
            "timeout_s": timeout_s,
            "attempts": attempts,
        }
        self.reads.append(read)
        if self.on_read is not None:
            self.on_read()
        if key in self.errors:
            raise self.errors[key]
        if self._hang:
            await asyncio.Event().wait()
        if self._respond is not None:
            return self._respond(read)
        series = self.venue.get(key, [])
        if start_time is None and end_time is None:
            return list(series[-limit:])
        inside = [
            c
            for c in series
            if (start_time is None or c.open_time >= start_time)
            and (end_time is None or c.open_time <= end_time)
        ]
        return inside[:limit]


def full(count: int, *, pair: _Key = _BTC, closes: dict[int, str] | None = None) -> list[Candle]:
    """Bars ``0..count-1`` of ``pair``, with the closes in ``closes`` where given."""
    symbol, timeframe = pair
    return [
        bar(
            i,
            symbol=symbol,
            timeframe=timeframe,
            **({"close": closes[i]} if closes and i in closes else {}),
        )
        for i in range(count)
    ]


def make(
    *,
    seed_count: int = 5,
    venue_count: int = 40,
    pairs: tuple[_Key, ...] = (_BTC,),
    history_limit: int = 500,
    buffer_size: int = 1000,
    deadline_s: float = 4.0,
    backfill: bool = True,
    venue: dict[_Key, list[Candle]] | None = None,
    **client_kwargs: Any,
) -> tuple[BufferedMarketDataProvider, RangeClient, FakeMarketDataStream]:
    """A provider over a ``RangeClient``: bars ``0..seed_count-1`` seeded, the venue holding more."""
    seed = {pair: full(seed_count, pair=pair) for pair in pairs}
    series = venue if venue is not None else {pair: full(venue_count, pair=pair) for pair in pairs}
    client = RangeClient(seed, series, **client_kwargs)
    stream = FakeMarketDataStream()
    provider = BufferedMarketDataProvider(
        client,
        stream,
        history_limit=history_limit,
        buffer_size=buffer_size,
        backfill_deadline_s=deadline_s,
        backfill=backfill,
    )
    for symbol, timeframe in pairs:
        provider.track(symbol, timeframe)
    return provider, client, stream


def indices(provider: BufferedMarketDataProvider, pair: _Key = _BTC) -> list[int]:
    """The bar indices the pair's buffer holds, oldest first."""
    step = _STEP_MS[pair[1]]
    frame = provider.get_dataframe(*pair)
    return [int((ts.timestamp() * 1000 - _BASE_OPEN_MS) // step) for ts in frame.index]


def index_of(candle: Candle) -> int:
    step = _STEP_MS[candle.timeframe]
    return int((candle.open_time.timestamp() * 1000 - _BASE_OPEN_MS) // step)


def lines(caplog: pytest.LogCaptureFixture, event: str) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == _LOGGER and vars(record).get("event") == event
    ]


class Hooks:
    """What the provider's subscribers and chain observers saw, by bar index."""

    def __init__(self, provider: BufferedMarketDataProvider) -> None:
        self.notified: list[int] = []
        self.observed: list[int] = []

        async def on_candle(candle: Candle) -> None:
            self.notified.append(index_of(candle))

        def observe(candle: Candle, _started: float, _finished: float) -> None:
            self.observed.append(index_of(candle))

        provider.on_candle(on_candle)
        provider.observe_chain(observe)


async def started(
    **kwargs: Any,
) -> tuple[BufferedMarketDataProvider, RangeClient, FakeMarketDataStream, Hooks]:
    provider, client, stream = make(**kwargs)
    hooks = Hooks(provider)
    await provider.start()
    return provider, client, stream, hooks


# --------------------------------------------------------------------------
# A hole is repaired, and the repair reaches nobody
# --------------------------------------------------------------------------
async def test_a_one_bar_hole_is_repaired_by_one_ranged_read(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Bar 6 never arrives; bar 7 reveals it.

    MUTATION: do not call the repair from the handler -- no read, a gap line, a short buffer.
    """
    provider, client, stream, hooks = await started()
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await stream.emit(*_BTC, bar(5))
        await stream.emit(*_BTC, bar(7))

    assert indices(provider) == [0, 1, 2, 3, 4, 5, 6, 7]
    assert provider.bars_since_gap(*_BTC) is None
    assert lines(caplog, "bars_gap_detected") == []
    assert len(client.reads) == 1
    read = client.reads[0]
    assert (read["limit"], read["start_time"], read["end_time"]) == (
        1,
        bar(6).open_time,
        bar(6).open_time,
    )
    done = lines(caplog, "feed_backfilled")
    assert len(done) == 1
    fields = vars(done[0])
    assert fields.get("symbol") == "BTCUSDT"
    assert fields.get("timeframe") == "1m"
    assert fields.get("from") == bar(6).open_time.isoformat()
    assert fields.get("to") == bar(6).open_time.isoformat()
    assert fields.get("bars") == 1
    assert fields.get("mode") == "insert"
    assert fields.get("still_missing") == 0
    assert lines(caplog, "feed_backfill_failed") == []
    assert hooks.notified == [5]  # bar 7 revealed the hole and is withheld (R-OF-1)
    assert hooks.observed == [5, 7]


async def test_a_two_bar_hole_is_repaired_by_one_ranged_read(
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider, client, stream, hooks = await started()
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await stream.emit(*_BTC, bar(5))
        await stream.emit(*_BTC, bar(8))

    assert indices(provider) == list(range(9))
    assert lines(caplog, "bars_gap_detected") == []
    assert len(client.reads) == 1
    assert (client.reads[0]["limit"], client.reads[0]["start_time"]) == (2, bar(6).open_time)
    assert client.reads[0]["end_time"] == bar(7).open_time
    done = lines(caplog, "feed_backfilled")
    assert len(done) == 1
    assert vars(done[0]).get("bars") == 2
    assert hooks.notified == [5]  # bar 8 revealed the hole and is withheld (R-OF-1)
    assert hooks.observed == [5, 8]


async def test_the_repaired_buffer_reads_as_one_gap_free_frame() -> None:
    """The point of the repair: the frame a strategy reads has no missing row.

    MUTATION: insert the bars out of order, or skip the frame invalidation -- the index
    steps are not all one minute, or the memoised frame still lacks the repaired rows.
    """
    provider, _client, stream, _hooks = await started()
    provider.get_dataframe(*_BTC)  # memoise the frame the repair must invalidate
    await stream.emit(*_BTC, bar(5))
    await stream.emit(*_BTC, bar(9))

    steps = provider.get_dataframe(*_BTC).index.to_series().diff().dropna()
    assert len(steps) == 9
    assert (steps.dt.total_seconds() == 60.0).all()
    assert provider.candle_count(*_BTC) == 10


async def test_neither_a_repaired_bar_nor_the_bar_that_revealed_the_hole_reaches_a_subscriber() -> (
    None
):
    """R-OF and R-OF-1: bars 6 and 7 were repaired, bar 8 revealed the hole, and none of the
    three is notified; bar 9 is the first. The chain observers still see every LIVE bar.

    MUTATION: route the repaired bars through ``_notify`` or the observers -- bars 6 and 7
    appear in the lists; or notify the revealing bar -- 8 appears in ``notified``.
    """
    provider, _client, stream, hooks = await started()
    await stream.emit(*_BTC, bar(5))
    await stream.emit(*_BTC, bar(8))
    await stream.emit(*_BTC, bar(9))

    assert hooks.notified == [5, 9]
    assert hooks.observed == [5, 8, 9]
    assert indices(provider) == list(range(10))


async def test_the_repair_precedes_the_append_of_the_bar_that_revealed_the_hole() -> None:
    """The read happens while the buffer still ends at bar 5: once bar 8 is appended, the
    bars before it would be dropped as stale.

    MUTATION: repair after ``_append`` -- the buffer already ends at 8 when the read runs.
    """
    provider, client, stream, hooks = await started()
    seen_at_read: list[tuple[int | None, list[int]]] = []

    def on_read() -> None:
        last = provider.last_candle(*_BTC)
        seen_at_read.append((None if last is None else index_of(last), list(hooks.notified)))

    client.on_read = on_read
    await stream.emit(*_BTC, bar(5))
    await stream.emit(*_BTC, bar(8))

    assert seen_at_read == [(5, [5])]


async def test_a_hole_after_a_real_reconnect_is_repaired_by_the_first_bar_back(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Through the real ``BinanceMarketDataStream``: bar 5, a drop, a fresh socket, bar 9.

    The stream has no reconnect hook and needs none: the first bar after the reconnect is
    what shows the hole.
    """
    seed = {_BTC: full(5)}
    client = RangeClient(seed, {_BTC: full(40)})
    source = FakeSocketSource(
        [
            FakeSocket([ws_event(5), RuntimeError("connection reset")]),
            FakeSocket([ws_event(9)], park_when_empty=True),
        ]
    )
    sleeps: list[float] = []

    async def sleep(delay: float) -> None:
        sleeps.append(delay)

    stream = BinanceMarketDataStream(source, sleep=sleep, random_fn=lambda: 1.0)
    provider = BufferedMarketDataProvider(client, stream, history_limit=500, buffer_size=1000)
    provider.track(*_BTC)
    hooks = Hooks(provider)
    done = asyncio.Event()

    def finished(candle: Candle, _started: float, _finished: float) -> None:
        # Bar 9 revealed the hole and is withheld from the subscribers (R-OF-1), so the
        # test waits on the chain observers, which still see it.
        if index_of(candle) == 9:
            done.set()

    provider.observe_chain(finished)
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await provider.start()
        try:
            try:
                await asyncio.wait_for(done.wait(), timeout=2.0)
            except TimeoutError:
                pytest.fail("the chain observers never saw bar 9 within two seconds")
        finally:
            await provider.stop()

    assert len(source.multiplex_calls) == 2
    assert len(sleeps) == 1
    assert indices(provider) == list(range(10))
    assert hooks.notified == [5]
    assert hooks.observed == [5, 9]
    assert len(client.reads) == 1
    assert (client.reads[0]["limit"], client.reads[0]["start_time"]) == (3, bar(6).open_time)
    assert lines(caplog, "bars_gap_detected") == []


# --------------------------------------------------------------------------
# R-OF-1: the bar that revealed a repaired hole is buffered and not dispatched
# --------------------------------------------------------------------------
async def test_the_withheld_bar_is_in_the_buffer_and_is_logged_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The revealing bar is a real, closed bar: it is buffered, so the next frame is
    contiguous with it, and one INFO line names it.

    MUTATION: do not append it, or log it on every bar -- the buffer or the count differs.
    """
    provider, _client, stream, hooks = await started()
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await stream.emit(*_BTC, bar(5))
        await stream.emit(*_BTC, bar(8))
        await stream.emit(*_BTC, bar(9))

    assert indices(provider)[-2:] == [8, 9]
    withheld = lines(caplog, "feed_bar_withheld")
    assert len(withheld) == 1
    fields = vars(withheld[0])
    assert fields.get("symbol") == "BTCUSDT"
    assert fields.get("timeframe") == "1m"
    assert fields.get("open_time") == bar(8).open_time.isoformat()
    assert hooks.notified == [5, 9]


async def test_a_partial_repair_withholds_the_revealing_bar_too(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A partial insert repaired the buffer as far as the venue allowed, so the repair ran
    and the revealing bar is withheld; the bar still missing stays a guarded gap.

    MUTATION: withhold only on a COMPLETE repair -- bar 8 is notified.
    """
    venue = {_BTC: [b for b in full(40) if index_of(b) != 7]}
    provider, _client, stream, hooks = await started(venue=venue)
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await stream.emit(*_BTC, bar(5))
        await stream.emit(*_BTC, bar(8))

    assert hooks.notified == [5]
    assert hooks.observed == [5, 8]
    assert len(lines(caplog, "feed_bar_withheld")) == 1
    assert provider.bars_since_gap(*_BTC) == 1


async def test_a_failed_repair_dispatches_the_revealing_bar_and_logs_no_withheld_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R-OF's failure clause: a repair that repaired nothing withholds nothing.

    MUTATION: withhold whenever a hole was seen, repaired or not -- bar 8 is not notified
    and a withheld line is logged.
    """
    _provider, _client, stream, hooks = await started(errors={_BTC: ConnectionError("down")})
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await stream.emit(*_BTC, bar(5))
        await stream.emit(*_BTC, bar(8))

    assert hooks.notified == [5, 8]
    assert lines(caplog, "feed_bar_withheld") == []


async def test_a_reseed_withholds_the_revealing_bar(caplog: pytest.LogCaptureFixture) -> None:
    """A reseed is a repair: the buffer is rebuilt and the bar that showed the hole is
    withheld.

    MUTATION: report a reseed as not repaired -- bar 11 is notified.
    """
    _provider, _client, stream, hooks = await started(
        history_limit=3, buffer_size=5, venue_count=12
    )
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await stream.emit(*_BTC, bar(5))
        await stream.emit(*_BTC, bar(11))

    assert hooks.notified == [5]
    assert hooks.observed == [5, 11]
    assert len(lines(caplog, "feed_bar_withheld")) == 1


async def test_a_second_hole_withholds_its_own_revealing_bar_and_not_the_next(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Each hole costs ONE bar's signal: the bar after a withheld one is dispatched, and a
    later hole withholds only its own revealing bar.

    MUTATION: remember a withheld state across bars -- bar 9 or bar 13 is not notified.
    """
    _provider, _client, stream, hooks = await started()
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        for index in (5, 8, 9, 12, 13):
            await stream.emit(*_BTC, bar(index))

    assert hooks.notified == [5, 9, 13]
    assert hooks.observed == [5, 8, 9, 12, 13]
    assert len(lines(caplog, "feed_bar_withheld")) == 2


# --------------------------------------------------------------------------
# A hole too long to insert is repaired by a reseed
# --------------------------------------------------------------------------
async def test_a_hole_as_long_as_the_buffer_is_repaired_by_a_reseed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Buffer 5, history 3, five bars missing: nothing before the hole could survive an
    insert, so the buffer is rebuilt from the latest ``history_limit`` bars.

    MUTATION: insert instead of reseeding (drop the ``>=`` threshold) -- a ranged read.
    """
    provider, client, stream, hooks = await started(history_limit=3, buffer_size=5, venue_count=12)
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await stream.emit(*_BTC, bar(5))
        await stream.emit(*_BTC, bar(11))  # 6..10 missing: five bars, the buffer's size

    assert len(client.reads) == 1
    read = client.reads[0]
    assert (read["limit"], read["start_time"], read["end_time"]) == (3, None, None)
    assert indices(provider) == [9, 10, 11]  # the latest three; bar 11 replaced in place
    assert provider.bars_since_gap(*_BTC) is None
    done = lines(caplog, "feed_backfilled")
    assert len(done) == 1
    assert vars(done[0]).get("mode") == "reseed"
    assert vars(done[0]).get("bars") == 3
    assert hooks.notified == [5]  # bar 11 revealed the reseeded hole and is withheld


async def test_a_hole_one_bar_short_of_the_buffer_is_still_inserted() -> None:
    """Four missing against a buffer of five: the insert still fits, so it is a ranged read.

    MUTATION: reseed when ``missing >= buffer_size - 1`` -- this reseeds.
    """
    provider, client, stream, _hooks = await started(history_limit=3, buffer_size=5)
    await stream.emit(*_BTC, bar(5))
    await stream.emit(*_BTC, bar(10))  # 6..9 missing: four bars

    assert [(r["limit"], r["start_time"] is not None) for r in client.reads] == [(4, True)]
    assert indices(provider) == [5, 6, 7, 8, 9, 10][-5:]


async def test_a_hole_longer_than_one_rest_page_is_a_reseed_not_a_huge_insert() -> None:
    """A buffer of 1500 could hold 1200 repaired bars, but one request returns at most 1000.

    MUTATION: threshold on ``buffer_size`` alone -- a 1200-bar ranged read.
    """
    provider, client, stream, _hooks = await started(
        history_limit=500, buffer_size=1500, venue_count=1207
    )
    await stream.emit(*_BTC, bar(5))
    await stream.emit(*_BTC, bar(1206))  # 6..1205 missing: 1200 bars

    assert [(r["limit"], r["start_time"], r["end_time"]) for r in client.reads] == [
        (500, None, None)
    ]
    assert provider.candle_count(*_BTC) == 500
    assert indices(provider)[0] == 707  # the latest 500, ending at the live bar


async def test_a_failed_reseed_leaves_the_buffer_the_gap_and_the_frame_as_they_were() -> None:
    """The fetch precedes the swap. A fetch that raises changes nothing.

    The first hole fails too, so a gap is on record when the long hole's reseed is tried.

    MUTATION: swap the buffer before fetching -- the old bars are gone when the fetch fails.
    """
    provider, _client, stream, _hooks = await started(
        history_limit=3, buffer_size=5, errors={_BTC: ConnectionError("down")}
    )
    await stream.emit(*_BTC, bar(7))  # 5 and 6 missing, unrepairable: a gap is on record
    before = provider.get_dataframe(*_BTC)
    since = provider.bars_since_gap(*_BTC)
    assert since == 1

    await provider._repair_hole(_BTC, bar(20))  # nothing is appended: only the repair runs

    pd.testing.assert_frame_equal(provider.get_dataframe(*_BTC), before)
    assert provider.bars_since_gap(*_BTC) == since


async def test_an_empty_reseed_answer_leaves_the_old_buffer_and_its_gap_record() -> None:
    """MUTATION: accept an empty reseed -- the buffer is replaced by nothing."""
    provider, _client, stream, _hooks = await started(
        history_limit=3, buffer_size=5, respond=lambda _read: []
    )
    await stream.emit(*_BTC, bar(7))  # an empty answer: a gap is on record
    before = provider.get_dataframe(*_BTC)
    since = provider.bars_since_gap(*_BTC)
    assert since == 1

    await provider._repair_hole(_BTC, bar(20))

    pd.testing.assert_frame_equal(provider.get_dataframe(*_BTC), before)
    assert provider.bars_since_gap(*_BTC) == since


async def test_a_reseed_clears_an_older_gap_record() -> None:
    """The rebuilt buffer has no gap in it, so the record of the old one goes.

    MUTATION: keep the old record -- ``bars_since_gap`` still counts from a vanished gap.
    """
    provider, client, stream, _hooks = await started(
        history_limit=3, buffer_size=5, venue_count=26, errors={_BTC: ConnectionError("down")}
    )
    await stream.emit(*_BTC, bar(7))  # unrepairable: a gap is on record
    assert provider.bars_since_gap(*_BTC) == 1
    client.errors.clear()

    await stream.emit(*_BTC, bar(25))  # 8..24 missing: longer than the buffer, so a reseed

    assert indices(provider) == [23, 24, 25]
    assert provider.bars_since_gap(*_BTC) is None


# --------------------------------------------------------------------------
# A repair that fails leaves the guard standing, exactly as it stood before
# --------------------------------------------------------------------------
def _assert_the_guard_stands(
    provider: BufferedMarketDataProvider, caplog: pytest.LogCaptureFixture
) -> None:
    """The result ``e10e86c`` gave: the live bar appended after the hole, one gap on record."""
    assert indices(provider) == [0, 1, 2, 3, 4, 5, 8]
    assert provider.bars_since_gap(*_BTC) == 1
    assert len(lines(caplog, "bars_gap_detected")) == 1
    assert vars(lines(caplog, "bars_gap_detected")[0]).get("missing_bars") == 2
    assert lines(caplog, "feed_backfilled") == []


async def test_a_failed_read_leaves_the_gap_guard_unchanged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R-OF: if backfill fails, the existing gap guard stands unchanged.

    MUTATION: let the repair's exception escape -- the live bar is lost, nothing is appended.
    """
    provider, _client, stream, hooks = await started(errors={_BTC: ConnectionError("down")})
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await stream.emit(*_BTC, bar(5))
        await stream.emit(*_BTC, bar(8))

    _assert_the_guard_stands(provider, caplog)
    failed = lines(caplog, "feed_backfill_failed")
    assert len(failed) == 1
    fields = vars(failed[0])
    assert fields.get("reason") == "fetch_failed"
    assert fields.get("error_type") == "ConnectionError"
    assert fields.get("error") == "down"
    assert fields.get("missing_bars") == 2
    assert fields.get("from") == bar(6).open_time.isoformat()
    assert fields.get("to") == bar(7).open_time.isoformat()
    assert hooks.notified == [5, 8]  # the live bar still reached its subscribers


async def test_a_read_that_never_returns_is_cut_off_at_the_deadline(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The handler returns within the deadline even though the read never does.

    The test's own limit is `pytest.fail`, so a handler that does not return is an
    unmet assertion and not a ``TimeoutError`` escaping the test body (a crash).

    MUTATION: drop the outer ``wait_for`` -- the handler never returns and the test
    fails at its own two-second limit.
    """
    provider, _client, stream, _hooks = await started(hang=True, deadline_s=0.05)
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await stream.emit(*_BTC, bar(5))
        try:
            await asyncio.wait_for(stream.emit(*_BTC, bar(8)), timeout=2.0)
        except TimeoutError:
            pytest.fail("the handler did not return within the deadline")

    _assert_the_guard_stands(provider, caplog)
    failed = lines(caplog, "feed_backfill_failed")
    assert len(failed) == 1
    assert vars(failed[0]).get("reason") == "deadline"


async def test_an_empty_answer_is_a_failure(caplog: pytest.LogCaptureFixture) -> None:
    provider, _client, stream, _hooks = await started(respond=lambda _read: [])
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await stream.emit(*_BTC, bar(5))
        await stream.emit(*_BTC, bar(8))

    _assert_the_guard_stands(provider, caplog)
    failed = lines(caplog, "feed_backfill_failed")
    assert len(failed) == 1
    assert vars(failed[0]).get("reason") == "empty"


_BAD_ANSWERS: dict[str, tuple[str, Callable[[], list[Candle]]]] = {
    "a bar repeated": ("duplicate_bar", lambda: [bar(6), bar(6), bar(7)]),
    "the newest bar already buffered": ("duplicate_bar", lambda: [bar(5), bar(6), bar(7)]),
    "the live bar itself": ("duplicate_bar", lambda: [bar(6), bar(7), bar(8)]),
    "descending order": ("out_of_order", lambda: [bar(7), bar(6)]),
    "an off-grid open time": ("off_grid", lambda: [bar(6), bar(7, offset_ms=30_000)]),
    "a bar before the range": ("out_of_range", lambda: [bar(4), bar(6), bar(7)]),
    "a bar after the range": ("out_of_range", lambda: [bar(6), bar(7), bar(9)]),
    "a forming bar": ("forming_bar", lambda: [bar(6), bar(7, closed=False)]),
    "another symbol's bar": ("wrong_series", lambda: [bar(6), bar(7, symbol="ETHUSDT")]),
}


@pytest.mark.parametrize("name", list(_BAD_ANSWERS))
async def test_an_answer_with_any_defect_is_refused_whole(
    name: str, caplog: pytest.LogCaptureFixture
) -> None:
    """One defect refuses the whole response: the sound bars in it are not inserted either.

    Each variant has exactly one defect and expects its own reason, so a refusal that fires
    for the wrong rule fails here.

    MUTATION: drop one rule from ``_refusal_reason`` -- that variant is inserted.
    """
    reason, answer = _BAD_ANSWERS[name]
    provider, _client, stream, _hooks = await started(respond=lambda _read: answer())
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await stream.emit(*_BTC, bar(5))
        await stream.emit(*_BTC, bar(8))

    _assert_the_guard_stands(provider, caplog)
    failed = lines(caplog, "feed_backfill_failed")
    assert len(failed) == 1
    assert vars(failed[0]).get("reason") == reason


@pytest.mark.parametrize(("absent", "since_gap"), [(7, 1), (6, 2)])
async def test_a_partial_answer_is_inserted_and_the_rest_stays_a_gap(
    absent: int, since_gap: int, caplog: pytest.LogCaptureFixture
) -> None:
    """The venue holds one of the two missing bars. It is inserted; the other is a smaller gap.

    ``absent`` 7: the gap is the bar before 8, so the count starts at 8. ``absent`` 6: the gap
    is right after bar 5 and the count starts at the inserted bar 7.

    MUTATION: refuse a partial answer -- nothing is inserted and the gap is two bars.
    """
    venue = {_BTC: [b for b in full(40) if index_of(b) != absent]}
    provider, _client, stream, _hooks = await started(venue=venue)
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await stream.emit(*_BTC, bar(5))
        await stream.emit(*_BTC, bar(8))

    assert indices(provider) == [0, 1, 2, 3, 4, 5, 13 - absent, 8]
    assert provider.bars_since_gap(*_BTC) == since_gap
    gap = lines(caplog, "bars_gap_detected")
    assert [vars(r).get("missing_bars") for r in gap] == [1]
    done = lines(caplog, "feed_backfilled")
    assert len(done) == 1
    assert vars(done[0]).get("bars") == 1
    assert vars(done[0]).get("still_missing") == 1
    assert lines(caplog, "feed_backfill_failed") == []


async def test_the_read_is_bounded_per_call_and_in_attempts() -> None:
    """The repair runs on the candle pipeline, so it carries its own bound.

    MUTATION: raise either constant -- the pinned values differ.
    """
    _provider, client, stream, _hooks = await started()
    await stream.emit(*_BTC, bar(5))
    await stream.emit(*_BTC, bar(7))

    assert len(client.reads) == 1
    assert (client.reads[0]["timeout_s"], client.reads[0]["attempts"]) == (1.5, 2)


async def test_a_provider_built_without_backfill_leaves_every_hole_alone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The backtest root's setting: no read, no line, the gap exactly as before H6.

    The seam to the root (``backtest_system`` passes ``backfill=False``) is held by
    ``test_n4_trade_counts``, whose scan counts the backtest's log records: a root that
    forgot the flag would add one failure line per hole and move that count.

    MUTATION: ignore the flag -- a read is made and a failure line is logged.
    """
    provider, client, stream, _hooks = await started(backfill=False)
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await stream.emit(*_BTC, bar(5))
        await stream.emit(*_BTC, bar(8))

    _assert_the_guard_stands(provider, caplog)
    assert client.reads == []
    assert lines(caplog, "feed_backfill_failed") == []


def test_the_deadline_must_be_positive() -> None:
    with pytest.raises(ValueError, match="backfill_deadline_s"):
        make(deadline_s=0.0)


# --------------------------------------------------------------------------
# Where the repair does nothing at all
# --------------------------------------------------------------------------
async def test_contiguous_bars_make_no_read() -> None:
    _provider, client, stream, _hooks = await started()
    for index in (5, 6, 7):
        await stream.emit(*_BTC, bar(index))

    assert client.reads == []


async def test_a_stale_or_repeated_bar_makes_no_read() -> None:
    """A bar at or before the buffer's newest is not the far side of a hole.

    MUTATION: compare with ``!=`` instead of ``>`` -- a stale bar reads as a negative hole.
    """
    _provider, client, stream, _hooks = await started()
    await stream.emit(*_BTC, bar(5))
    await stream.emit(*_BTC, bar(5, close="1"))
    await stream.emit(*_BTC, bar(2))

    assert client.reads == []


async def test_an_empty_buffer_makes_no_read() -> None:
    """With nothing buffered there is no bar to measure a hole from."""
    provider, client, stream, _hooks = await started(seed_count=0)
    await stream.emit(*_BTC, bar(8))

    assert client.reads == []
    assert indices(provider) == [8]


async def test_a_forming_bar_makes_no_read() -> None:
    _provider, client, stream, _hooks = await started()
    await stream.emit(*_BTC, bar(9, closed=False))

    assert client.reads == []


async def test_an_off_grid_live_bar_is_not_repaired(caplog: pytest.LogCaptureFixture) -> None:
    """A live bar that is not a whole number of timeframes after the buffer's newest has
    no grid to fetch against: no read, a failure line, and the gap guard as before."""
    provider, client, stream, _hooks = await started()
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await stream.emit(*_BTC, bar(5))
        await stream.emit(*_BTC, bar(8, offset_ms=30_000))

    assert client.reads == []
    failed = lines(caplog, "feed_backfill_failed")
    assert [vars(r).get("reason") for r in failed] == ["off_grid"]
    assert len(lines(caplog, "bars_gap_detected")) == 1
    assert provider.bars_since_gap(*_BTC) == 1


# --------------------------------------------------------------------------
# Two pairs, two timeframes
# --------------------------------------------------------------------------
async def test_each_pair_is_repaired_on_its_own_grid_and_one_failure_spares_the_other(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """BTCUSDT 1m loses bar 6; ETHUSDT 5m loses bars 6 and 7 and its read fails.

    MUTATION: share one gap record or one step between pairs -- the ETH read asks for
    one-minute bars, or the BTC repair is lost with the ETH failure.
    """
    provider, client, stream, hooks = await started(
        pairs=(_BTC, _ETH), errors={_ETH: ConnectionError("down")}
    )
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await stream.emit(*_BTC, bar(5))
        await stream.emit(*_ETH, bar(5, symbol="ETHUSDT", timeframe="5m"))
        await stream.emit(*_BTC, bar(7))
        await stream.emit(*_ETH, bar(8, symbol="ETHUSDT", timeframe="5m"))

    assert indices(provider, _BTC) == list(range(8))
    assert indices(provider, _ETH) == [0, 1, 2, 3, 4, 5, 8]
    assert provider.bars_since_gap(*_BTC) is None
    assert provider.bars_since_gap(*_ETH) == 1
    assert len(client.reads) == 2
    by_pair = {(r["symbol"], r["timeframe"]): r for r in client.reads}
    assert set(by_pair) == {_BTC, _ETH}
    assert by_pair[_BTC]["start_time"] == bar(6).open_time
    assert by_pair[_ETH]["start_time"] == bar(6, symbol="ETHUSDT", timeframe="5m").open_time
    assert by_pair[_ETH]["end_time"] == bar(7, symbol="ETHUSDT", timeframe="5m").open_time
    assert [vars(r).get("symbol") for r in lines(caplog, "feed_backfilled")] == ["BTCUSDT"]
    assert [vars(r).get("symbol") for r in lines(caplog, "feed_backfill_failed")] == ["ETHUSDT"]
    # BTC's bar 7 revealed a repaired hole and is withheld (R-OF-1); ETH's repair FAILED,
    # so its bar 8 is dispatched as ever.
    assert hooks.notified == [5, 5, 8]


@pytest.mark.parametrize("pair", [_BTC, _ETH])
async def test_a_one_bar_hole_asks_for_exactly_that_bar_on_either_timeframe(pair: _Key) -> None:
    """The range is one timeframe wide at both ends, whatever the timeframe.

    MUTATION: a fixed one-minute step -- the 5m request starts a minute after the last bar.
    """
    symbol, timeframe = pair
    provider, client, stream, _hooks = await started(pairs=(pair,))
    await stream.emit(symbol, timeframe, bar(5, symbol=symbol, timeframe=timeframe))
    await stream.emit(symbol, timeframe, bar(7, symbol=symbol, timeframe=timeframe))

    want = bar(6, symbol=symbol, timeframe=timeframe).open_time
    assert [(r["start_time"], r["end_time"], r["limit"]) for r in client.reads] == [(want, want, 1)]
    assert indices(provider, pair) == list(range(8))


# --------------------------------------------------------------------------
# The engine: a repaired bar is not a signal, and the next live bar is a bar
# --------------------------------------------------------------------------
class EdgeStrategy(Strategy):
    """Buys on the bar whose close crosses above 100 from at or below it."""

    name = "edge"

    def __init__(self) -> None:
        self.seen: list[int] = []
        self.frames: list[pd.DataFrame] = []

    @property
    def warmup_period(self) -> int:
        return 3

    def generate_signal(
        self, symbol: str, candles: pd.DataFrame, *, last_candle: Candle
    ) -> Signal | None:
        self.seen.append(index_of(last_candle))
        self.frames.append(candles)
        closes = candles["close"]
        if len(closes) >= 2 and closes.iloc[-1] > 100 >= closes.iloc[-2]:
            return Signal(symbol=symbol, action=SignalAction.BUY, reason="cross")
        return None


class AlwaysBuy(EdgeStrategy):
    def generate_signal(
        self, symbol: str, candles: pd.DataFrame, *, last_candle: Candle
    ) -> Signal | None:
        self.seen.append(index_of(last_candle))
        return Signal(symbol=symbol, action=SignalAction.BUY, reason="always")


_CROSSING = dict.fromkeys(range(6), "90") | dict.fromkeys(range(6, 40), "110")


async def _run_engine(
    strategy: Strategy, emitted: list[int], **kwargs: Any
) -> tuple[BufferedMarketDataProvider, list[Signal]]:
    seed = {_BTC: [bar(i, close="90") for i in range(5)]}
    venue = {_BTC: [bar(i, close=_CROSSING[i]) for i in range(40)]}
    client = RangeClient(seed, venue, **kwargs)
    stream = FakeMarketDataStream()
    provider = BufferedMarketDataProvider(client, stream, history_limit=500, buffer_size=1000)
    provider.track(*_BTC)
    engine = TradingEngine(provider, {_BTC: strategy})
    signals: list[Signal] = []

    async def collect(signal: Signal, _candle: Candle) -> None:
        signals.append(signal)

    engine.on_signal(collect)
    await engine.start()
    try:
        for index in emitted:
            await stream.emit(*_BTC, bar(index, close=_CROSSING[index]))
    finally:
        await engine.stop()
    return provider, signals


async def test_a_backfilled_bar_that_would_have_crossed_gives_no_signal(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The cross is IN the hole (bar 6 closes at 110 after 90). The repair fills it and the
    strategy is never asked about it; bar 7, which revealed the hole, is withheld too
    (R-OF-1), and bar 8 is the first evaluated, on a gap-free frame, where the cross is
    behind it and, being edge-triggered, says nothing.

    MUTATION: notify the repaired bars -- the strategy sees bar 6 and buys on the cross.
    """
    strategy = EdgeStrategy()
    with caplog.at_level(logging.INFO):
        _provider, signals = await _run_engine(strategy, [5, 7, 8])

    assert strategy.seen == [5, 8]
    assert signals == []
    assert [r for r in caplog.records if vars(r).get("event") == "buy_refused_bars_gap"] == []
    steps = strategy.frames[-1].index.to_series().diff().dropna()
    assert len(steps) == 8
    assert (steps.dt.total_seconds() == 60.0).all()


async def test_the_same_script_without_a_repair_is_refused_by_the_guard(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The control arm: the hole stays, the cross is computed across it, and the engine's
    BUY guard refuses it. This is what the test above would show if the repair did nothing,
    so the two together say the repair is what changed the outcome."""
    strategy = EdgeStrategy()
    with caplog.at_level(logging.INFO):
        _provider, signals = await _run_engine(
            strategy, [5, 7], errors={_BTC: ConnectionError("x")}
        )

    assert strategy.seen == [5, 7]
    assert signals == []
    refused = [r for r in caplog.records if vars(r).get("event") == "buy_refused_bars_gap"]
    assert len(refused) == 1


async def test_the_next_live_bar_after_a_repair_is_evaluated_normally(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """After the hole closes the guard has nothing to refuse: every DISPATCHED live bar
    yields its BUY. Bar 8 revealed the hole and is withheld (R-OF-1); bar 9 is the first
    dispatched after it, and is bought.

    MUTATION: leave the gap on record after a repair -- bar 9 is refused.
    """
    strategy = AlwaysBuy()
    with caplog.at_level(logging.INFO):
        _provider, signals = await _run_engine(strategy, [5, 8, 9])

    assert strategy.seen == [5, 9]
    assert len(signals) == 2
    assert [r for r in caplog.records if vars(r).get("event") == "buy_refused_bars_gap"] == []


async def test_the_same_script_without_a_repair_refuses_the_bars_after_the_hole(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The control arm of the test above: the first bar is bought and the two after the hole
    are refused (a three-bar window spans it for two bars)."""
    strategy = AlwaysBuy()
    with caplog.at_level(logging.INFO):
        _provider, signals = await _run_engine(
            strategy, [5, 8, 9], errors={_BTC: ConnectionError("x")}
        )

    assert strategy.seen == [5, 8, 9]
    assert len(signals) == 1
    refused = [r for r in caplog.records if vars(r).get("event") == "buy_refused_bars_gap"]
    assert len(refused) == 2
