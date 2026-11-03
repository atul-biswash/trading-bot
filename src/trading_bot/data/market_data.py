"""Market-data provider: REST history + live stream -> rolling OHLCV frames.

:class:`BufferedMarketDataProvider` implements
:class:`trading_bot.core.interfaces.MarketDataProvider`. It seeds a bounded
in-memory buffer of closed candles per ``(symbol, timeframe)`` from the REST
client, keeps it current from the WebSocket stream, and materialises it as the
``pandas`` DataFrame strategies consume.

The Decimal -> float boundary
-----------------------------
Money is :class:`~decimal.Decimal` everywhere in the domain. Indicator maths,
however, runs on NumPy, which has no Decimal fast path. This module is the one
place in the system where that conversion happens, and it is one-directional:
the *buffer* stores full-precision :class:`~trading_bot.core.models.Candle`
objects, and only the derived DataFrame is ``float64``. Execution and risk read
prices via :meth:`BufferedMarketDataProvider.last_candle`, so no money value is
ever round-tripped through a binary float.

Ordering and de-duplication
---------------------------
Every candle — seeded or streamed — passes through the single gate
:meth:`BufferedMarketDataProvider._append`, which enforces the buffer's one
invariant: *strictly increasing ``open_time``, closed candles only*. Because the
invariant holds on write, :meth:`get_dataframe` never has to sort or de-duplicate
on read. Three cases:

* ``open_time > last`` — a brand-new bar; append.
* ``open_time == last`` — the same bar re-delivered (a reconnect replay, or the
  closed version of a bar seeded while still forming); replace in place.
* ``open_time < last`` — stale; drop. Binance replays recent bars after a
  reconnect, so this is routine, not an error.

**Gaps are not backfilled.** If the stream is down longer than one bar, the
missing bars stay missing until the process restarts and re-seeds; the buffer
stays *correct* (ordered, no duplicates) but may be *incomplete*. Gap detection
plus a REST backfill on reconnect is the natural next hardening step.

(ANNOTATED AT M5l P91, C44, P-3l: **gap DETECTION is now built, and the backfill
is not.** :meth:`BufferedMarketDataProvider._append` records a gap when an
appended bar's ``open_time`` is more than one timeframe after the last, logs
``bars_gap_detected`` once per gap, and :meth:`bars_since_gap` reports how many
consecutive bars have followed it, which is what the engine's BUY guard reads.
Missing bars are still never fetched: a REST backfill is deferred by the project
owner's ruling, P91 pin 4. What survives: everything above, including that the
buffer stays ordered and may be incomplete.)

(ANNOTATED AT M5o P162, H6, R-OF: **the backfill is now built, and "Gaps are not
backfilled" and "Missing bars are still never fetched" above are no longer true of a
hole the repair closes.** When a live closed bar arrives more than one timeframe after
the buffer's last, :meth:`BufferedMarketDataProvider._repair_hole` fetches the missing
bars over REST BEFORE that bar is appended, because the bars before it would otherwise
be dropped as stale. A repaired bar is inserted into the buffer and reaches NO
subscriber and NO chain observer; the live bar is then appended and notified normally,
on a gap-free buffer. The fetch is bounded (1.5 s a call, 2 attempts, 4.0 s in all). If
it fails, or the response is empty or has any defect, nothing is written and the gap
guard stands exactly as before: the live bar's append records the gap. A partial answer
is inserted and the bars still missing are a smaller gap. A hole at least as long as the
buffer, or than one REST page, is repaired by a RESEED of the whole buffer, never by a
partial insert. The stream has no reconnect hook and needs none: the first bar after a
reconnect is what reveals the hole. What survives: the append gate, its three cases, the
single latest-gap record and everything that reads it, and that a hole is never repaired
when no live bar arrives to reveal it.)

(ANNOTATED AT M5o P163, H6, R-OF-1: **"the live bar is then appended and notified
normally, on a gap-free buffer" above is no longer true of the bar that revealed a hole
the repair closed.** That bar is appended and is NOT notified: it reaches no subscriber,
so no signal and no reconciliation pass, and signals resume on the following bar. The
chain observers still see it, and one INFO line, ``feed_bar_withheld``, names it. A
FAILED repair repairs nothing, and its revealing bar is notified as before. What
survives: everything else in the annotation above, including that a repaired bar itself
reaches no subscriber and no observer.)

Concurrency
-----------
State is mutated only from inside the asyncio event loop — by ``start()`` during
seeding and by the stream's dispatch task afterwards — and :meth:`get_dataframe`
is synchronous with no ``await`` in it, so it cannot be preempted mid-read. No
locks are needed and none are used. That guarantee is *structural*, not
incidental: a future consumer running on another thread (a dashboard, say) must
marshal onto the loop with ``loop.call_soon_threadsafe`` rather than call these
methods directly.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final

import numpy as np
import pandas as pd

from trading_bot.core.exceptions import DataError
from trading_bot.core.interfaces import (
    CandleHandler,
    ExchangeClient,
    MarketDataProvider,
    MarketDataStream,
)
from trading_bot.core.models import Candle
from trading_bot.utils.helpers import timeframe_to_ms
from trading_bot.utils.logger import get_logger

if TYPE_CHECKING:  # pragma: no cover - typing only
    from trading_bot.config.settings import Settings

_log = get_logger(__name__)

#: Columns of every frame produced here, in order. Also the ``Candle`` field
#: names, which is what lets the builder read them generically.
OHLCV_COLUMNS: Final[tuple[str, ...]] = ("open", "high", "low", "close", "volume")

#: Name of the DataFrame index (the candle's opening time, tz-aware UTC).
INDEX_NAME: Final = "open_time"

# Defaults for direct construction; ``create()`` overrides them from DataConfig.
_DEFAULT_HISTORY_LIMIT: Final = 500
_DEFAULT_BUFFER_SIZE: Final = 1000

#: The repair's bound (H6). It runs on the candle pipeline BEFORE the handler chain, so it
#: is a budget and not an abstinence: one round trip is cut off at 1.5 s, a failing read is
#: tried at most twice (1.5 + the client's 0.5 s first backoff + 1.5 = 3.5 s), and the
#: whole repair is cut off at 4.0 s whatever the client does. Not a term in the config
#: coherence check; whether it belongs there is the owner's (docs/RUN_LEDGER.md section 91).
_BACKFILL_CALL_TIMEOUT_S: Final = 1.5
_BACKFILL_ATTEMPTS: Final = 2
_BACKFILL_DEADLINE_S: Final = 4.0

#: The most bars one klines request returns. A hole of this many bars or more cannot be
#: fetched in one call, so it is repaired by a reseed.
_KLINES_PAGE: Final = 1000

_MILLISECOND: Final = timedelta(milliseconds=1)

_Key = tuple[str, str]


class _BackfillRefusedError(Exception):
    """A repair that must not be applied; ``reason`` is the short code the log line carries."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class _Gap:
    """The most recent run of missing bars on one pair.

    ``resumed_from`` is the ``open_time`` of the first bar that arrived AFTER the
    gap, from which contiguity is counted. A later gap replaces this record, so
    it always describes the latest one and every bar since ``resumed_from`` is
    consecutive.
    """

    missing_bars: int
    last_before: datetime
    resumed_from: datetime


def _refusal_reason(
    candles: Sequence[Candle], key: _Key, last: datetime, revealing: datetime, step: timedelta
) -> str | None:
    """Why a ranged response must not be inserted, or ``None`` if every bar in it is sound.

    The response is asked to be the bars that OPEN strictly between ``last`` (the
    buffer's newest bar) and ``revealing`` (the live bar that showed the hole), on
    the timeframe's grid anchored at ``last``, closed, for this series, strictly
    increasing. **One defect refuses the whole response**, not the bar: a venue
    answer that repeats a bar or invents an off-grid one is not one to take the
    rest of on trust. The reasons are the codes the ``feed_backfill_failed`` line
    carries, and each has a test that produces it alone.
    """
    if not candles:
        return "empty"
    seen: set[datetime] = set()
    previous = last
    for candle in candles:
        if candle.symbol.upper() != key[0] or candle.timeframe != key[1]:
            return "wrong_series"
        if not candle.is_closed:
            return "forming_bar"
        opened = candle.open_time
        if opened in (last, revealing) or opened in seen:
            return "duplicate_bar"
        if opened < last or opened > revealing:
            return "out_of_range"
        if (opened - last) % step:
            return "off_grid"
        if opened < previous:
            return "out_of_order"
        seen.add(opened)
        previous = opened
    return None


def _key(symbol: str, timeframe: str) -> _Key:
    """Normalise a pair to its buffer key.

    Symbols are upper-cased so ``track("btcusdt", "1m")`` and
    ``get_dataframe("BTCUSDT", "1m")` address the same buffer; this matches the
    normalisation :class:`~trading_bot.exchange.websocket_client.BinanceMarketDataStream`
    applies when routing candles to handlers.
    """
    return (symbol.upper(), timeframe)


def _empty_frame() -> pd.DataFrame:
    """An empty OHLCV frame that still satisfies the dtype/tz contract.

    ``pd.DatetimeIndex([])`` is tz-*naive*, so the timezone must be stated
    explicitly. Without this, a strategy that ran before the first candle
    arrived would see a differently-typed index than one that ran after.
    """
    return pd.DataFrame(
        {name: np.empty(0, dtype=np.float64) for name in OHLCV_COLUMNS},
        index=pd.DatetimeIndex([], tz="UTC", name=INDEX_NAME),
    )


def _build_frame(candles: Sequence[Candle]) -> pd.DataFrame:
    """Materialise buffered candles as a float64 OHLCV frame.

    No sorting or de-duplication happens here: the append gate guarantees the
    buffer is already ordered and unique, so this is a straight O(n) projection.
    """
    rows = list(candles)
    if not rows:
        return _empty_frame()
    return pd.DataFrame(
        {
            name: np.fromiter(
                (float(getattr(candle, name)) for candle in rows),
                dtype=np.float64,
                count=len(rows),
            )
            for name in OHLCV_COLUMNS
        },
        index=pd.DatetimeIndex([candle.open_time for candle in rows], name=INDEX_NAME),
    )


class BufferedMarketDataProvider(MarketDataProvider):
    """Rolling-buffer market-data provider over any exchange client + stream.

    Named for *what it does* rather than for Binance: it is composed purely from
    the :class:`~trading_bot.core.interfaces.ExchangeClient` and
    :class:`~trading_bot.core.interfaces.MarketDataStream` ports, so it works
    unchanged against a different exchange, a replay harness, or the scripted
    fakes the unit tests drive it with.
    """

    def __init__(
        self,
        client: ExchangeClient,
        stream: MarketDataStream,
        *,
        history_limit: int = _DEFAULT_HISTORY_LIMIT,
        buffer_size: int = _DEFAULT_BUFFER_SIZE,
        owns_client: bool = False,
        clock: Callable[[], float] = time.monotonic,
        backfill_deadline_s: float = _BACKFILL_DEADLINE_S,
        backfill: bool = True,
    ) -> None:
        """Build a provider over injected ports.

        ``owns_client`` decides whether :meth:`stop` closes ``client``. It is
        ``True`` only when :meth:`create` built the client itself; an injected
        client belongs to the caller, and silently closing someone else's
        connection pool is a nasty surprise in a long-lived process.

        ``backfill_deadline_s`` cuts off one REST repair of a feed hole; it is a
        parameter so a test can prove the cut-off without waiting four seconds.

        ``backfill=False`` turns the repair off: no read is made and no line is
        logged for a hole, which then stays a gap exactly as before H6. The
        backtest root passes it, because the hole in a stored series is what a
        backtest measures (R-DZ is the owner's); every live path keeps the default.
        """
        if history_limit < 1:
            raise ValueError("history_limit must be >= 1")
        if buffer_size < history_limit:
            raise ValueError("buffer_size must be >= history_limit")
        if backfill_deadline_s <= 0:
            raise ValueError("backfill_deadline_s must be > 0")

        self._client = client
        self._stream = stream
        self._history_limit = history_limit
        self._buffer_size = buffer_size
        self._backfill_deadline_s = backfill_deadline_s
        self._backfill = backfill
        self._owns_client = owns_client

        self._buffers: dict[_Key, deque[Candle]] = {}
        # The latest gap per pair, written only by `_append`. Absent means no
        # gap has been seen on this pair since the process started.
        self._gaps: dict[_Key, _Gap] = {}
        # Memoised frames. Presence == clean; the key is dropped on every
        # accepted append. See get_dataframe() for why this is worth caching.
        self._frames: dict[_Key, pd.DataFrame] = {}
        self._handlers: list[CandleHandler] = []
        # Observers of each accepted bar's handler chain, and the monotonic clock
        # that times it. Injected so the watchdog's thresholds are tested without
        # real time. An observer reports and never decides.
        self._clock = clock
        self._chain_observers: list[Callable[[Candle, float, float], None]] = []
        self._started = False
        # **A SECOND FLAG, and `_started` deliberately cannot serve.** Teardown
        # releases resources this object holds from CONSTRUCTION -- the stream's
        # own `AsyncClient`, opened in `_BinanceSocketSource.create` -- so
        # "have I released?" is not "did I start?". A provider built and never
        # started still has a socket manager to close, which is why `stop()`
        # keys on this rather than on `_started`. See `stop()`.
        self._stopped = False

    # -- construction -------------------------------------------------------
    @classmethod
    async def create(
        cls,
        settings: Settings,
        *,
        client: ExchangeClient | None = None,
        stream: MarketDataStream | None = None,
    ) -> BufferedMarketDataProvider:
        """Build a provider wired to Binance from :class:`Settings`.

        Sizing comes from ``settings.config.data``; every enabled pair in
        ``settings.config.trading`` is tracked automatically, so callers do not
        repeat the pair list. Both adapters honour ``settings.mode``, so the
        default is Testnet and live trading requires an explicit mode change.

        Passing ``client``/``stream`` injects pre-built ports instead. The
        composition root (``engine.modes.live_system``) uses ``client``, because
        it builds the REST client first to prime exchange filters and seed the
        portfolio before any socket exists; tests use both to stay hermetic.

        **An injected port is not closed here.** ``owns_client`` is
        ``client is None``, so under injection :meth:`stop` closes nothing and
        neither does the failure path below -- the caller that supplied the
        client is the one that must close it.
        """
        # Imported lazily, mirroring BinanceClient.create: keeps python-binance
        # and aiohttp off the import path of anything that only needs the
        # provider's types, including the hermetic unit tests.
        from trading_bot.exchange.binance_client import BinanceClient
        from trading_bot.exchange.websocket_client import BinanceMarketDataStream

        data = settings.config.data
        owns_client = client is None
        resolved_client = client if client is not None else await BinanceClient.create(settings)
        try:
            resolved_stream = (
                stream if stream is not None else await BinanceMarketDataStream.create(settings)
            )
        except Exception:
            # Don't leak the client we just opened if the stream fails to build.
            if owns_client:
                await resolved_client.close()
            raise

        provider = cls(
            resolved_client,
            resolved_stream,
            history_limit=data.history_limit,
            buffer_size=data.buffer_size,
            owns_client=owns_client,
        )
        for pair in settings.config.trading.enabled_pairs:
            provider.track(pair.symbol, pair.timeframe)
        return provider

    # -- registration -------------------------------------------------------
    def track(self, symbol: str, timeframe: str) -> None:
        """Register a pair for seeding and live updates. Idempotent.

        Must be called before :meth:`start`. Tracking afterwards would create a
        buffer that is never seeded and never subscribed, so it raises instead
        of silently producing a pair that looks tracked but stays empty.
        """
        if self._started:
            raise RuntimeError("track() must be called before start()")
        self._buffers.setdefault(_key(symbol, timeframe), deque(maxlen=self._buffer_size))

    def on_candle(self, handler: CandleHandler) -> None:
        """Register a callback fired after each newly accepted closed candle.

        This is the engine's wake-up signal: rather than polling, the trading
        loop subscribes here and evaluates strategies when a bar actually
        closes. Handlers run in registration order and are isolated from each
        other (see :meth:`_notify`).
        """
        self._handlers.append(handler)

    def observe_chain(self, observer: Callable[[Candle, float, float], None]) -> None:
        """Register ``observer(candle, started_at, finished_at)``, called once per accepted bar.

        ``started_at`` is the instant the bar was accepted and its handler chain
        began, ``finished_at`` the instant every subscriber returned, both read
        from the provider's monotonic clock. Called AFTER the chain, and isolated
        like the chain itself: an observer that raises is logged and cannot stop
        the feed. This is the watchdog's one input from the data path.
        """
        self._chain_observers.append(observer)

    @property
    def tracked_pairs(self) -> list[_Key]:
        """The ``(symbol, timeframe)`` pairs currently tracked, in insertion order."""
        return list(self._buffers)

    # -- lifecycle ----------------------------------------------------------
    async def start(self) -> None:
        """Seed history, wire the stream, and go live. Idempotent.

        Ordering matters and is deliberate: **seed everything first, then
        subscribe, then start the stream.** Seeding before the feed is live
        means no live candle can race ahead of the history it belongs after, so
        there is no interleaving to reason about.

        The cost of that ordering is a small blind window between the last REST
        response and the first WebSocket message — a bar closing inside it is
        missed and not backfilled (see the module docstring). The window is
        bounded by the seeding round-trips, typically well under a second for a
        handful of pairs, which is far shorter than the shortest supported bar.

        (ANNOTATED AT M5o P162, H6: **"missed and not backfilled" is no longer
        true of that window.** The first live bar reveals a bar missed inside it
        as a one-bar hole and the repair fetches it. What survives: the ordering
        and the window's size.)
        """
        if self._started:
            return
        if not self._buffers:
            raise ValueError("no tracked pairs; call track() before start()")

        for symbol, timeframe in list(self._buffers):
            await self._seed(symbol, timeframe)

        for symbol, timeframe in self._buffers:
            self._stream.subscribe(symbol, timeframe, self._make_handler((symbol, timeframe)))

        await self._stream.start()
        self._started = True
        _log.info("Market-data provider started for %d pair(s)", len(self._buffers))

    async def stop(self) -> None:
        """Stop the stream and release owned resources.

        Idempotent. Safe to call any time.

        The client is closed in a ``finally`` so a stream that fails to shut
        down cleanly still cannot leak the REST connection pool.

        **THE GUARD KEYS ON ``_stopped``, AND ``_started`` DELIBERATELY CANNOT
        SERVE.** This is the asymmetry with :meth:`TradingEngine.stop`, which
        keys on ``_started`` correctly: that method releases only what
        :meth:`TradingEngine.start` acquired, so an engine that never started
        has nothing to release. **This one is different.** The stream owns a
        second ``AsyncClient``, opened in ``_BinanceSocketSource.create`` at
        CONSTRUCTION time, and :meth:`stop` is the only thing that closes it --
        so a provider built and never started still holds a live aiohttp
        session. MEASURED: an ``if not self._started: return`` guard here fails
        three existing tests, ``test_stop_is_safe_before_start`` among them,
        each reporting a stream that was never stopped.

        So the fact being guarded is *"have I released?"*, which nothing on this
        object previously encoded. ``CLAUDE.md`` forbids a **root** papering
        over double-teardown with a "did I already stop?" flag, on the grounds
        that it duplicates a fact the object owns and goes stale when anything
        else calls ``stop()``; neither applies to an object tracking itself
        inside its own ``stop()``. Swapping ``_stream`` to ``None`` -- the idiom
        :meth:`BinanceMarketDataStream.stop` uses for its task -- was rejected
        only because ``_stream`` is non-Optional and read by four other methods.

        **It is set BEFORE the work, so a teardown that raises is not retried.**
        The ``finally`` still closes the client on that path, and a second
        attempt at a stream that already failed to stop would re-raise over the
        original error -- the masking the nested teardown exists to prevent.
        """
        if self._stopped:
            return
        self._stopped = True
        self._started = False
        try:
            await self._stream.stop()
        finally:
            if self._owns_client:
                await self._client.close()

    # -- reads --------------------------------------------------------------
    def get_dataframe(self, symbol: str, timeframe: str) -> pd.DataFrame:
        """Return the rolling OHLCV window as a time-ordered float64 frame.

        The frame is memoised and invalidated on append, then **copied** on the
        way out. Both halves earn their keep: the copy stops one strategy's
        ``df["sma"] = ...`` from corrupting what every other consumer sees, and
        the memo means repeated reads within a bar skip the expensive part —
        rebuilding converts every Decimal and every datetime, which measures
        ~140x the cost of copying the finished frame at a 1000-bar buffer.
        """
        key = self._require(symbol, timeframe)
        frame = self._frames.get(key)
        if frame is None:
            frame = _build_frame(self._buffers[key])
            self._frames[key] = frame
        return frame.copy()

    def candle_count(self, symbol: str, timeframe: str) -> int:
        return len(self._buffers[self._require(symbol, timeframe)])

    def last_candle(self, symbol: str, timeframe: str) -> Candle | None:
        buffer = self._buffers[self._require(symbol, timeframe)]
        return buffer[-1] if buffer else None

    def bars_since_gap(self, symbol: str, timeframe: str) -> int | None:
        """Consecutive bars buffered since the latest gap, or ``None`` if none was seen.

        Counts the first bar after the gap as 1, so a gap that has just closed
        reads ``1``. Computed from timestamps rather than from the buffer's
        length, so it stays right after the deque evicts old rows, and it is only
        sound because a later gap REPLACES the record: every bar since
        ``resumed_from`` is consecutive by construction.
        """
        key = self._require(symbol, timeframe)
        gap = self._gaps.get(key)
        if gap is None:
            return None
        buffer = self._buffers[key]
        step_ms = timeframe_to_ms(timeframe)
        elapsed_ms = int((buffer[-1].open_time - gap.resumed_from).total_seconds() * 1000)
        return elapsed_ms // step_ms + 1

    def _require(self, symbol: str, timeframe: str) -> _Key:
        """Resolve a pair to its key, or fail loudly if it was never tracked.

        Raising beats returning an empty frame: a strategy handed silence
        indistinguishable from "the market is quiet" could act on a typo in
        config.yaml. A *tracked* pair with no candles yet is a different, valid
        state and does return an empty frame.
        """
        key = _key(symbol, timeframe)
        if key not in self._buffers:
            raise DataError(f"{symbol}/{timeframe} is not tracked; call track() first")
        return key

    # -- writes -------------------------------------------------------------
    async def _seed(self, symbol: str, timeframe: str) -> None:
        """Fill one buffer with REST history."""
        candles = await self._client.get_klines(symbol, timeframe, limit=self._history_limit)
        accepted = sum(1 for candle in candles if self._append((symbol, timeframe), candle))

        # A trailing still-forming bar is the normal case, not an anomaly: REST
        # history is almost always fetched mid-bar. Warning about it would fire
        # on every startup and teach the operator to ignore warnings, so it is
        # separated out and only genuinely out-of-order data is escalated.
        forming = sum(1 for candle in candles if not candle.is_closed)
        out_of_order = len(candles) - accepted - forming
        if out_of_order > 0:
            _log.warning(
                "Seeding %s/%s dropped %d out-of-order candle(s) of %d; history came back unsorted",
                symbol,
                timeframe,
                out_of_order,
                len(candles),
            )
        if forming:
            _log.debug(
                "Ignored %d still-forming candle(s) while seeding %s/%s",
                forming,
                symbol,
                timeframe,
            )
        _log.info("Seeded %s/%s with %d closed candle(s)", symbol, timeframe, accepted)

    def _append(self, key: _Key, candle: Candle) -> bool:
        """Insert ``candle`` into its buffer, upholding the ordering invariant.

        Returns ``True`` if the buffer changed. Forming candles are rejected
        here rather than at the call sites so seeding and streaming cannot drift
        apart: the stream already filters them, but REST history can end on a
        bar that is still open, and a strategy must never see a partial bar as
        final.
        """
        if not candle.is_closed:
            return False

        buffer = self._buffers[key]
        if buffer and candle.open_time < buffer[-1].open_time:
            return False  # stale replay after a reconnect
        if buffer and candle.open_time == buffer[-1].open_time:
            buffer[-1] = candle  # same bar re-delivered, possibly corrected
        else:
            self._record_gap_if_any(key, candle)
            buffer.append(candle)  # the normal case: a new bar
        self._frames.pop(key, None)  # invalidate the memoised frame
        return True

    def _record_gap_if_any(self, key: _Key, candle: Candle) -> None:
        """Record and log a gap when ``candle`` is not exactly one timeframe after the last bar.

        Called only for a bar that is about to be APPENDED, so a re-delivered or
        stale bar can never register one. **Once per gap**: the log line is
        emitted here, at detection, and never again while the bars that follow
        are consecutive. Seeded history goes through the same gate, so a gap
        inside REST history is recorded as well -- the window an indicator reads
        spans it either way.
        """
        buffer = self._buffers[key]
        if not buffer:
            return
        last = buffer[-1].open_time
        step_ms = timeframe_to_ms(key[1])
        delta_ms = int((candle.open_time - last).total_seconds() * 1000)
        if delta_ms <= step_ms:
            return
        missing = max(delta_ms // step_ms - 1, 1)
        self._gaps[key] = _Gap(
            missing_bars=missing, last_before=last, resumed_from=candle.open_time
        )
        _log.warning(
            "%s/%s: %d bar(s) missing between %s and %s",
            key[0],
            key[1],
            missing,
            last.isoformat(),
            candle.open_time.isoformat(),
            extra={
                "event": "bars_gap_detected",
                "symbol": key[0],
                "timeframe": key[1],
                "missing_bars": missing,
                "from": last.isoformat(),
                "to": candle.open_time.isoformat(),
            },
        )

    # -- feed-hole repair (H6, R-OF) ----------------------------------------
    async def _repair_hole(self, key: _Key, candle: Candle) -> bool:
        """Close the hole in front of ``candle`` from REST, if there is one. Never raises.

        Returns ``True`` exactly when the buffer was REPAIRED -- a successful
        insert, a partial insert or a reseed -- and ``False`` when there was no
        hole, repair is off, or the repair failed. The caller reads it (R-OF-1).

        **R-OF.** A repaired bar restores the buffer's continuity and reaches NO
        subscriber and NO chain observer: this method inserts into the buffer and
        nothing else. A failure leaves the buffer as it was and the existing gap
        guard stands: :meth:`_append` records the gap when it appends the live
        bar, exactly as it did before a repair existed.

        **R-OF-1.** The live bar that REVEALED the hole is appended, but when this
        returns ``True`` the handler does not dispatch it: signals resume on the
        following bar. That keeps the repair out of the revealing bar's own
        dispatch path. A ``False`` is dispatched exactly as before a repair existed.

        **Only a failure to LEARN anything is caught here.** ``Exception`` is caught
        so that a repair can never cost the live bar; a cancellation is a
        ``BaseException`` and propagates, so a stop still stops. The buffer is
        written only after the response is fully validated and with no ``await``
        between the check and the write, so a cut-off can only ever strike a read.
        """
        buffer = self._buffers[key]
        if not self._backfill or not candle.is_closed or not buffer:
            return False
        last = buffer[-1].open_time
        step_ms = timeframe_to_ms(key[1])
        delta_ms = (candle.open_time - last) // _MILLISECOND
        if delta_ms <= step_ms:
            return False  # contiguous, re-delivered or stale: nothing is missing
        step = timedelta(milliseconds=step_ms)
        first_missing = last + step
        last_missing = candle.open_time - step
        if delta_ms % step_ms:
            self._log_backfill_failed(key, first_missing, last_missing, 0, "off_grid")
            return False
        missing = delta_ms // step_ms - 1
        reseed = missing >= min(self._buffer_size, _KLINES_PAGE)
        try:
            await asyncio.wait_for(
                self._reseed(key, first_missing, last_missing, missing)
                if reseed
                else self._insert_missing(key, last, candle.open_time, step, missing),
                timeout=self._backfill_deadline_s,
            )
        except _BackfillRefusedError as exc:
            self._log_backfill_failed(key, first_missing, last_missing, missing, exc.reason)
            return False
        except TimeoutError:
            self._log_backfill_failed(key, first_missing, last_missing, missing, "deadline")
            return False
        except Exception as exc:
            self._log_backfill_failed(
                key, first_missing, last_missing, missing, "fetch_failed", exc
            )
            return False
        return True

    async def _insert_missing(
        self, key: _Key, last: datetime, revealing: datetime, step: timedelta, missing: int
    ) -> None:
        """Fetch the ``missing`` bars between ``last`` and ``revealing`` and insert them in order.

        One ranged read. The response is validated whole before anything is
        written and a defect refuses all of it, so no bar of an untrustworthy
        response reaches the buffer. A response with FEWER bars than were missing
        is not a defect: what the venue returned is inserted, and the bars it did
        not return are left as a gap, recorded by the same code that records one
        when a live bar is appended.
        """
        candles = await self._client.get_klines(
            key[0],
            key[1],
            limit=missing,
            start_time=last + step,
            end_time=revealing - step,
            timeout_s=_BACKFILL_CALL_TIMEOUT_S,
            attempts=_BACKFILL_ATTEMPTS,
        )
        reason = _refusal_reason(candles, key, last, revealing, step)
        if reason is not None:
            raise _BackfillRefusedError(reason)

        buffer = self._buffers[key]
        for candle in candles:
            self._record_gap_if_any(key, candle)
            buffer.append(candle)
        self._frames.pop(key, None)
        still_missing = missing - len(candles)
        _log.info(
            "%s/%s: backfilled %d of %d missing bar(s) between %s and %s",
            key[0],
            key[1],
            len(candles),
            missing,
            candles[0].open_time.isoformat(),
            candles[-1].open_time.isoformat(),
            extra={
                "event": "feed_backfilled",
                "symbol": key[0],
                "timeframe": key[1],
                "from": candles[0].open_time.isoformat(),
                "to": candles[-1].open_time.isoformat(),
                "bars": len(candles),
                "mode": "insert",
                "still_missing": still_missing,
            },
        )

    async def _reseed(
        self, key: _Key, first_missing: datetime, last_missing: datetime, missing: int
    ) -> None:
        """Replace the buffer with the latest ``history_limit`` bars, for a hole too long to insert.

        A hole at least as long as the buffer (or than one REST page) cannot be
        inserted without evicting the bars the insert just made, so the buffer is
        REBUILT as the boot seed builds it, through the same gate. **The fetch comes
        first and the swap second**: a failed or empty answer leaves the old buffer,
        its gap record and its frame exactly as they were. The swap runs with no
        ``await`` in it, so nothing observes the half-built buffer.
        """
        candles = await self._client.get_klines(
            key[0],
            key[1],
            limit=self._history_limit,
            timeout_s=_BACKFILL_CALL_TIMEOUT_S,
            attempts=_BACKFILL_ATTEMPTS,
        )
        if any(c.symbol.upper() != key[0] or c.timeframe != key[1] for c in candles):
            raise _BackfillRefusedError("wrong_series")
        old_buffer = self._buffers[key]
        old_gap = self._gaps.pop(key, None)
        self._buffers[key] = deque(maxlen=self._buffer_size)
        accepted = sum(1 for c in candles if self._append(key, c))
        if accepted == 0:
            self._buffers[key] = old_buffer
            if old_gap is not None:
                self._gaps[key] = old_gap
            self._frames.pop(key, None)
            raise _BackfillRefusedError("empty")
        _log.info(
            "%s/%s: reseeded with %d closed bar(s) to cover %d missing between %s and %s",
            key[0],
            key[1],
            accepted,
            missing,
            first_missing.isoformat(),
            last_missing.isoformat(),
            extra={
                "event": "feed_backfilled",
                "symbol": key[0],
                "timeframe": key[1],
                "from": self._buffers[key][0].open_time.isoformat(),
                "to": self._buffers[key][-1].open_time.isoformat(),
                "bars": accepted,
                "mode": "reseed",
            },
        )

    def _log_backfill_failed(
        self,
        key: _Key,
        first_missing: datetime,
        last_missing: datetime,
        missing: int,
        reason: str,
        exc: Exception | None = None,
    ) -> None:
        """Say a repair did not happen, and why. The gap guard stands; nothing was written."""
        extra: dict[str, object] = {
            "event": "feed_backfill_failed",
            "symbol": key[0],
            "timeframe": key[1],
            "from": first_missing.isoformat(),
            "to": last_missing.isoformat(),
            "missing_bars": missing,
            "reason": reason,
        }
        if exc is not None:
            extra["error_type"] = type(exc).__name__
            extra["error"] = str(exc)
        _log.warning(
            "%s/%s: could not backfill %d missing bar(s) between %s and %s (%s); "
            "the gap guard stands",
            key[0],
            key[1],
            missing,
            first_missing.isoformat(),
            last_missing.isoformat(),
            reason,
            extra=extra,
        )

    def _make_handler(self, key: _Key) -> CandleHandler:
        """Build the stream callback for one pair.

        The key is bound at subscribe time rather than re-derived from the
        candle, so a candle can only ever land in the buffer that was seeded
        for it.
        """

        async def handler(candle: Candle) -> None:
            # A hole before this bar is repaired FIRST: once the bar is appended the
            # bars before it would be dropped as stale. The repair never raises and
            # notifies nobody, so the live bar below is handled whatever it does.
            repaired = await self._repair_hole(key, candle)
            if not self._append(key, candle):
                _log.debug(
                    "Ignored non-advancing candle for %s/%s at %s",
                    key[0],
                    key[1],
                    candle.open_time,
                )
                return
            started_at = self._clock()
            if repaired:
                # R-OF-1: THE BAR THAT REVEALED THE HOLE REPAIRS THE BUFFER AND
                # DISPATCHES NOTHING. It is in the buffer, so the next bar's frame
                # is contiguous with it, but it reaches no subscriber -- no signal,
                # and no reconciliation pass either, the driver being a subscriber
                # (`M5o-084`). The chain observers below still see it: it really
                # arrived, and the watchdog's clock must say so.
                _log.info(
                    "%s/%s: the bar opening %s revealed a hole that was repaired; it is "
                    "buffered and not dispatched",
                    key[0],
                    key[1],
                    candle.open_time.isoformat(),
                    extra={
                        "event": "feed_bar_withheld",
                        "symbol": key[0],
                        "timeframe": key[1],
                        "open_time": candle.open_time.isoformat(),
                    },
                )
            else:
                await self._notify(candle)
            finished_at = self._clock()
            for observer in self._chain_observers:
                try:
                    observer(candle, started_at, finished_at)
                except Exception:
                    _log.exception("Chain observer failed for %s/%s; continuing", key[0], key[1])

        return handler

    async def _notify(self, candle: Candle) -> None:
        """Fan a new candle out to subscribers, isolating failures.

        Mirrors the stream's handler isolation: a buggy consumer must not be
        able to kill the data feed the rest of the bot depends on.
        """
        for handler in self._handlers:
            try:
                await handler(candle)
            except Exception:
                _log.exception(
                    "Market-data candle handler failed for %s/%s; continuing",
                    candle.symbol,
                    candle.timeframe,
                )
