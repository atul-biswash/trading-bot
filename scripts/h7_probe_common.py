"""Shared pieces of the three H7 Testnet probes (M5o P171, H7 preparation). Not a probe itself.

**WHAT THE PROBES ARE FOR.** ``docs/RUN_LEDGER.md`` section 135 part 7 lists what M5o built and no
venue has answered. Three of those are measurable on Testnet by a standalone request, and each has
its own script: ``probe_h7_oco.py`` (the OCO wire, a byte-identical resubmission, a leg's fill and
its sibling), ``probe_h7_oversize.py`` (a sell, a stop and an OCO sized one step above the free base)
and ``probe_h7_replace.py`` (a list cancelled and re-placed across a process restart). **Nothing
here runs against a venue by itself, and this tree never ran any of them in real mode.**

**THE GUARD IS THE FIRST THING EVERY PROBE DOES, AND IT HAS THREE OUTCOMES.** ``--dry`` prints the exact
requests it WOULD send and touches nothing: no settings, no ``.env``, no client, no socket, no lock.
``--authorised`` is the real mode and is the OWNER'S per-run act, never a default. **Neither is a
refusal**, and so are both together: a probe that placed orders when nobody said so, or that could be
told two things, is the failure the flag exists to prevent. The refusal is exit status 2 with the reason.

**THE REQUESTS ARE THE BOT'S OWN.** An OCO is built as an :class:`OcoOrderListRequest`, filter-checked by
``enforce_oco_filters`` and mapped by ``oco_request_to_params``; a single order by ``order_request_to_params``.
So a dry run prints what the executor's settlement correction would send, and a real run sends it. The
client order ids are the bot's ``tb1-`` scheme for lists (that is the point: the OCO is the bot's) and an
``h7p-`` scheme for the probes' own single orders.

**DRY MODE NEEDS NO NETWORK, so its inputs are arguments**: the symbol's filters come from a stored
exchange-info snapshot (``--exchange-info-root``, the tree ``scripts/download_exchange_info.py`` writes,
verified by its checksum), the reference price from ``--price`` and the base the account holds from
``--free-base`` (default zero, which makes the acquisition step appear). Real mode reads all three live.

**EVERY PROBE LEAVES THE ACCOUNT AS IT FOUND IT.** What it places it cancels by the ids it sent; base it
had to BUY to hold is sold back; and it ends by listing the symbol's open orders. A residue under one lot
step cannot be sold and is REPORTED, never hidden.

**A LEG THAT FILLS LEAVES A FILLED SELL CARRYING THE BOT'S IDS**, which the next boot's orphan scan reads
as an orphan sale (``boot_orphan_sale``, a CRITICAL). The runbook runs the probes BEFORE the H7 clone's
first boot, for that reason.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any, Final

from trading_bot.backtesting.exchange_info import SnapshotError, load_snapshot
from trading_bot.config.settings import get_settings
from trading_bot.core.enums import OrderSide, OrderType, TradingMode
from trading_bot.core.exceptions import ConfigError, TradingBotError
from trading_bot.core.models import OcoOrderListRequest, OrderRequest, SymbolInfo
from trading_bot.exchange.binance_client import BinanceClient
from trading_bot.exchange.models import (
    enforce_oco_filters,
    oco_request_to_params,
    order_request_to_params,
)
from trading_bot.utils.helpers import round_price, round_step_size
from trading_bot.utils.instance_lock import acquire as acquire_instance_lock
from trading_bot.utils.logger import setup_logging

__all__ = [
    "FAR_ABOVE",
    "FAR_BELOW",
    "MODE_DRY",
    "MODE_REAL",
    "NEAR",
    "PROBE_MODE",
    "Call",
    "ProbeRefusedError",
    "add_probe_arguments",
    "band_text",
    "bar_time",
    "buy_call",
    "decide_mode",
    "describe",
    "far_prices",
    "load_filters",
    "near_prices",
    "oco_call",
    "outcome",
    "oversize_quantity",
    "probe_order_id",
    "render_plan",
    "require_dry_inputs",
    "run_real",
    "sell_call",
    "smallest_quantity",
]

#: A literal and not a flag: there is no ``--mode`` and no config key that reaches this (``probe_x1.py``).
PROBE_MODE: Final = TradingMode.TESTNET
MODE_DRY: Final = "dry"
MODE_REAL: Final = "real"
#: The DEFAULT distance from the market of the legs of a probe that must NOT fill, as multiples of the
#: price, used where the symbol reports no band. **Annotated at M5o P172 (``M5o-450``): the claim that "the
#: Testnet BTCUSDT band is 2 up and 0.5 down" was WRONG** (it is ask 2 and 0.8, bid 1.2 and 0.5, per the
#: recorder's stored snapshot), and 0.7 sat OUTSIDE it, so :func:`far_prices` now takes the nearer of these
#: and a share of the way to the symbol's own band.
FAR_ABOVE: Final = Decimal("1.5")
FAR_BELOW: Final = Decimal("0.7")
#: How far from the market the legs of the probe that WANTS one to trigger sit: 0.05 percent.
NEAR: Final = Decimal("0.0005")
_EXIT_REFUSED: Final = 2


class ProbeRefusedError(Exception):
    """The guard refused: neither flag, both flags, or a dry run missing an input."""

    exit_status: Final = _EXIT_REFUSED


@dataclass(frozen=True)
class Call:
    """One request a probe makes: what it is for, the port method, and the wire parameters."""

    label: str
    method: str
    params: Mapping[str, Any]
    note: str = ""
    #: The typed request the real run hands the port (an ``OrderRequest`` or an
    #: ``OcoOrderListRequest``), the one ``params`` was mapped from. ``None`` for a read.
    request: Any = None


def decide_mode(*, dry: bool, authorised: bool) -> str:
    """The guard. ``--dry`` or ``--authorised``, exactly one; anything else refuses."""
    if dry and authorised:
        raise ProbeRefusedError(
            "--dry and --authorised were both given: one prints the requests and touches nothing, "
            "the other places orders, and a probe told both has not been told anything. Give one."
        )
    if dry:
        return MODE_DRY
    if authorised:
        return MODE_REAL
    raise ProbeRefusedError(
        "neither --dry nor --authorised was given. This probe places orders on Binance TESTNET; "
        "--authorised is the owner's per-run authorisation and is never a default. Use --dry to "
        "print the exact requests with no network call."
    )


def add_probe_arguments(parser: argparse.ArgumentParser) -> None:
    """The arguments every probe takes."""
    parser.add_argument("--symbol", default="BTCUSDT", help="the pair; Testnet only")
    parser.add_argument("--dry", action="store_true", help="print the requests; no network call")
    parser.add_argument(
        "--authorised",
        action="store_true",
        help="the owner's per-run act: place real Testnet orders",
    )
    parser.add_argument(
        "--exchange-info-root",
        type=Path,
        default=None,
        help="dry only: the store scripts/download_exchange_info.py wrote (holds _exchange_info/)",
    )
    parser.add_argument(
        "--price", type=_decimal, default=None, help="dry only: the reference price"
    )
    parser.add_argument(
        "--free-base",
        type=_decimal,
        default=Decimal(0),
        help="dry only: the base asset the account holds free (default 0, so the buy step shows)",
    )
    parser.add_argument(
        "--at",
        type=_instant,
        default=None,
        help="the entry bar time the ids derive from, as ...Z (default: now, to the second)",
    )


def _decimal(raw: str) -> Decimal:
    try:
        value = Decimal(raw)
    except ArithmeticError as exc:
        raise argparse.ArgumentTypeError(f"not a decimal: {raw!r}") from exc
    if not value.is_finite() or value < 0:
        raise argparse.ArgumentTypeError(f"must be a finite, non-negative decimal: {raw!r}")
    return value


def _instant(raw: str) -> datetime:
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an ISO timestamp: {raw!r}") from exc
    if value.tzinfo is None:
        raise argparse.ArgumentTypeError(f"carries no zone, write it as ...Z: {raw!r}")
    return value.astimezone(timezone.utc)


def bar_time(at: datetime | None, now: datetime) -> datetime:
    """The seed of every id: ``at``, or ``now``, truncated to the second and zoned UTC."""
    return (at if at is not None else now).astimezone(timezone.utc).replace(microsecond=0)


def probe_order_id(tag: str, seed: datetime) -> str:
    """A probe's own single-order id: ``h7p-<tag>-<ms>``, inside the venue's 36 characters."""
    identifier = f"h7p-{tag}-{int(seed.timestamp() * 1000)}"
    if len(identifier) > 36:
        raise ValueError(f"{identifier!r} is {len(identifier)} characters; the venue allows 36")
    return identifier


def load_filters(root: Path, symbol: str) -> SymbolInfo:
    """The symbol's Testnet filters from a stored snapshot, verified by its checksum.

    :raises ProbeRefusedError: no usable snapshot, so a dry run has nothing to size from.
    """
    try:
        return load_snapshot(root, "testnet", symbol).symbol_info
    except SnapshotError as exc:
        raise ProbeRefusedError(str(exc)) from exc


def _ceil_to_step(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        return value
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


def smallest_quantity(info: SymbolInfo, lowest_price: Decimal) -> Decimal:
    """The smallest step-aligned quantity that clears the lot minimum AND the notional at ``lowest_price``.

    **At the LOWEST price any leg carries**, because the venue evaluates ``price x quantity`` for every
    leg and the lowest one is the leg refused first (``CLAUDE.md``, the independent last line of defence).
    """
    step = info.effective_step_size
    return _ceil_to_step(max(info.effective_min_qty, info.min_notional / lowest_price), step)


def oversize_quantity(info: SymbolInfo, free_base: Decimal, lowest_price: Decimal) -> Decimal:
    """One lot step ABOVE the free base, and never below what clears the filters at ``lowest_price``.

    The second bound is what keeps a FILTER rejection from standing in for the BALANCE rejection the
    probe is measuring: a quantity too small for the notional would be refused for that, and the
    venue's answer to a balance shortfall would never be seen.
    """
    step = info.effective_step_size
    above = round_step_size(free_base, step) + step
    return max(above, smallest_quantity(info, lowest_price))


def near_prices(info: SymbolInfo, price: Decimal) -> tuple[Decimal, Decimal]:
    """The stop and the target 0.05 percent below and above ``price``, on the tick."""
    return (
        round_price(price * (1 - NEAR), info.price_tick),
        round_price(price * (1 + NEAR), info.price_tick),
    )


def band_text(info: SymbolInfo) -> str:
    """The symbol's ``PERCENT_PRICE_BY_SIDE`` band as a header line, so a run records what it was judged by."""
    band = info.percent_price
    if band is None:
        return f"{info.symbol} reports no PERCENT_PRICE_BY_SIDE filter"
    return (
        f"{info.symbol} PERCENT_PRICE_BY_SIDE over {band.avg_price_mins} min: ask {band.ask_multiplier_down} "
        f"to {band.ask_multiplier_up} (a SELL), bid {band.bid_multiplier_down} to {band.bid_multiplier_up}"
    )


#: How far into the band the far prices may reach, as a fraction of the distance from the market to the
#: band's edge. Half way up, a quarter of the way down: a stop 15 percent under the market is far enough
#: not to trigger in a probe, and nothing is gained by hugging an edge the venue measures against an
#: AVERAGE price (``avgPriceMins``) that is not the last trade.
_BAND_UP_SHARE: Final = Decimal("0.5")
_BAND_DOWN_SHARE: Final = Decimal("0.25")


def far_prices(info: SymbolInfo, price: Decimal) -> tuple[Decimal, Decimal]:
    """The stop and the target far enough that neither can trigger or fill during a probe, on the tick.

    **INSIDE THE SYMBOL'S ``PERCENT_PRICE_BY_SIDE`` BAND, which is the venue's and not ours** (M5o P172,
    ``M5o-450``). The first real run of ``probe_h7_oversize.py`` sent the stop at 0.7 times the market and
    the OCO's lower leg with it, and the venue refused both ``-1013 PERCENT_PRICE_BY_SIDE`` BEFORE it
    looked at the balance: the Testnet band is ``askMultiplierUp 2`` and ``askMultiplierDown 0.8`` (and
    ``1.2`` and ``0.5`` for bids), not the symmetric 2 and 0.5 the first draft assumed from a fixture.
    A SELL is judged by the ASK multipliers. The far prices are therefore the nearer of the default
    (1.5 and 0.7 times) and a share of the way to the band's edge, so a symbol with no band keeps the
    default and a narrow one is respected.

    :raises ProbeRefusedError: the band leaves no room between the market and an edge.
    """
    above = FAR_ABOVE
    below = FAR_BELOW
    band = info.percent_price
    if band is not None:
        above = min(above, 1 + (band.ask_multiplier_up - 1) * _BAND_UP_SHARE)
        below = max(
            below, band.ask_multiplier_down + (1 - band.ask_multiplier_down) * _BAND_DOWN_SHARE
        )
    if above <= 1 or below >= 1:
        raise ProbeRefusedError(
            f"{info.symbol}'s price band leaves no room for a leg that cannot trigger or fill: "
            f"{below} to {above} times the market"
        )
    return (
        round_price(price * below, info.price_tick),
        round_price(price * above, info.price_tick),
    )


def oco_call(
    label: str,
    info: SymbolInfo,
    *,
    quantity: Decimal,
    stop: Decimal,
    target: Decimal,
    seed: datetime,
    generation: int,
    note: str = "",
) -> tuple[Call, OcoOrderListRequest]:
    """An OCO as the bot builds it: the request, filter-checked, and its wire parameters."""
    request = OcoOrderListRequest(
        symbol=info.symbol,
        quantity=quantity,
        stop_price=stop,
        take_profit=target,
        entry_bar_time=seed,
        generation=generation,
    )
    sized = enforce_oco_filters(request, info)
    return Call(label, "create_oco_order_list", oco_request_to_params(sized), note, sized), sized


def buy_call(label: str, info: SymbolInfo, quantity: Decimal, tag: str, seed: datetime) -> Call:
    """A ``MARKET`` buy of ``quantity``, to hold the base a probe's legs rest on."""
    request = OrderRequest(
        symbol=info.symbol,
        side=OrderSide.BUY,
        type=OrderType.MARKET,
        quantity=quantity,
        client_order_id=probe_order_id(f"{tag}-buy", seed),
    )
    return Call(label, "create_order", order_request_to_params(request), "", request)


def sell_call(label: str, info: SymbolInfo, quantity: Decimal, tag: str, seed: datetime) -> Call:
    """A ``MARKET`` sell of ``quantity``, to return base a probe bought."""
    request = OrderRequest(
        symbol=info.symbol,
        side=OrderSide.SELL,
        type=OrderType.MARKET,
        quantity=quantity,
        client_order_id=probe_order_id(f"{tag}-sell", seed),
    )
    return Call(label, "create_order", order_request_to_params(request), "", request)


def render_plan(title: str, header: Sequence[str], calls: Sequence[Call]) -> list[str]:
    """The dry run's output: the header facts, then each request exactly as it would be sent."""
    out = [title, "MODE: DRY. No network call, no settings read, no client, no lock.", *header, ""]
    for number, call in enumerate(calls, start=1):
        out.append(f"{number}. {call.label}")
        out.append(f"   {call.method}")
        for key, value in call.params.items():
            out.append(f"     {key}: {value}")
        if call.note:
            out.append(f"   NOTE: {call.note}")
        out.append("")
    return out


def describe(model: Any) -> str:
    """A venue answer as JSON, for the real run's report (money is a string, never a number)."""
    dump = model.model_dump(mode="json") if hasattr(model, "model_dump") else model
    return json.dumps(dump, indent=2, default=str, sort_keys=True)


def require_dry_inputs(
    root: Path | None, price: Decimal | None, symbol: str
) -> tuple[SymbolInfo, Decimal]:
    """The two things a dry run cannot read from a venue: the filters and a reference price."""
    if root is None or price is None or price <= 0:
        raise ProbeRefusedError(
            "--dry needs --exchange-info-root (a store holding _exchange_info/testnet/<SYMBOL>.json) "
            "and a positive --price, because it makes no network call to read either"
        )
    return load_filters(root, symbol), price


def outcome(exc: BaseException) -> str:
    """One venue refusal as a line: its class, its code when it has one, and its message."""
    code = getattr(exc, "code", None)
    return f"{type(exc).__name__} code={code} message={exc}"


async def _with_client(body: Callable[[BinanceClient], Awaitable[int]]) -> int:
    settings = get_settings()
    # A literal, not read from config: see PROBE_MODE. There is no live path here to select.
    settings.mode = PROBE_MODE
    setup_logging(settings.config.logging)
    settings.binance_credentials()
    print("Connecting to Binance TESTNET (hardcoded; this script has no live path).")
    client = await BinanceClient.create(settings)
    try:
        return await body(client)
    finally:
        await client.close()


def run_real(body: Callable[[BinanceClient], Awaitable[int]]) -> int:
    """The real mode: the instance lock first, then one client, then ``body``.

    **THE LOCK IS THE LAUNCH DIRECTORY'S** (``logs/.bot.lock``, relative to the working directory), so it
    excludes another probe or a bot started from THIS directory and does NOT exclude a bot running from a
    deployment clone, whose lock is its own (``CLAUDE.md``, deployment step 6). The guard against a probe
    beside a running bot is the runbook's check that no bot is running, run immediately before the probe.
    """
    try:
        with acquire_instance_lock():
            return asyncio.run(_with_client(body))
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return _EXIT_REFUSED
    except TradingBotError as exc:
        print(f"Exchange error: {exc}", file=sys.stderr)
        return 1
