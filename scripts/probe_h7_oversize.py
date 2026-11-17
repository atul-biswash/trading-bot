#!/usr/bin/env python
"""H7 probe (B2): a sell, a stop and an OCO each sized ONE STEP ABOVE the base the account holds free.

Authorised by the OWNER per run, on Testnet only (``docs/H7_RUNBOOK.md``). **This tree never ran it in real
mode.** ``--dry`` prints the exact requests and touches nothing; ``--authorised`` places them; neither or
both is refused (``h7_probe_common.decide_mode``). It takes the instance lock of the directory it is launched
from, which does NOT exclude a bot running from a deployment clone: check that no bot is running first.

WHAT IT MEASURES: ``docs/RUN_LEDGER.md`` section 135 part 7 item 2, *"a protective leg or a sale larger than
the base held"*. M5o's settlement correction exists to avoid exactly this request, and has never seen the
venue's answer to it: the code, the message, and whether a stop is REJECTED at placement, ACCEPTED, or
accepted and refused only when it triggers (the last cannot be observed by this probe and is said so).

**NO FILL IS POSSIBLE BY CONSTRUCTION, and that is why it needs no base and sells none.** The three requests
are a ``LIMIT`` sell far above the market, a ``STOP_LOSS_LIMIT`` sell whose trigger is far below it, and an
OCO whose legs are those two prices. A sell limit far above cannot fill below it; a sell stop far below
cannot trigger above it. **"Far" is INSIDE the symbol's own ``PERCENT_PRICE_BY_SIDE`` band** (M5o P172,
``M5o-450``): the first real run put the stop at 0.7 times the market, below the Testnet ask band's 0.8, and
the venue refused it and the OCO for the BAND before it looked at the balance, so the balance answer for
those two was never obtained. :func:`h7_probe_common.far_prices` now takes the nearer of 1.5 and 0.7 times and
a share of the way to the band's edge (1.5 and 0.85 times on the Testnet BTCUSDT band), and a real run prints
the band it was judged by. The quantity is one lot step above the free base and never below
what clears the lot minimum and the notional at the LOWEST price (so a filter rejection cannot stand in for
the balance rejection being measured). Each request that is ACCEPTED is cancelled at once, by the ids it
was sent under; each that is refused prints the venue's code and message verbatim.

It ends by listing the symbol's open orders, which must be the count it started with.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from h7_probe_common import (
    MODE_DRY,
    Call,
    ProbeRefusedError,
    add_probe_arguments,
    band_text,
    bar_time,
    decide_mode,
    describe,
    far_prices,
    oco_call,
    outcome,
    oversize_quantity,
    probe_order_id,
    render_plan,
    require_dry_inputs,
    run_real,
)

from trading_bot.core.enums import OrderSide, OrderType
from trading_bot.core.exceptions import TradingBotError
from trading_bot.core.interfaces import ExchangeClient
from trading_bot.core.models import OrderRequest, SymbolInfo
from trading_bot.exchange.models import order_request_to_params

TAG = "os"


@dataclass(frozen=True)
class Plan:
    """The probe's three requests and what they were sized from."""

    info: SymbolInfo
    price: Decimal
    free_base: Decimal
    seed: datetime
    quantity: Decimal
    calls: tuple[Call, ...]


def build_plan(info: SymbolInfo, price: Decimal, free_base: Decimal, seed: datetime) -> Plan:
    """The three oversize requests, none of which can fill or trigger. A pure function."""
    stop, target = far_prices(info, price)
    quantity = oversize_quantity(info, free_base, stop)
    limit = OrderRequest(
        symbol=info.symbol,
        side=OrderSide.SELL,
        type=OrderType.LIMIT,
        quantity=quantity,
        price=target,
        client_order_id=probe_order_id(f"{TAG}-lim", seed),
    )
    stop_limit = OrderRequest(
        symbol=info.symbol,
        side=OrderSide.SELL,
        type=OrderType.STOP_LOSS_LIMIT,
        quantity=quantity,
        price=stop,
        stop_price=stop,
        client_order_id=probe_order_id(f"{TAG}-stp", seed),
    )
    oco, _ = oco_call(
        "an OCO sized one step above the free base",
        info,
        quantity=quantity,
        stop=stop,
        target=target,
        seed=seed,
        generation=1,
        note="the pair the settlement correction would place for a position that holds less than it rests for, here for MORE",
    )
    calls = (
        Call(
            "a LIMIT sell one step above the free base, far above the market",
            "create_order",
            order_request_to_params(limit),
            "cannot fill: nothing bids that far above the market",
            limit,
        ),
        Call(
            "a STOP_LOSS_LIMIT sell one step above the free base, triggering far below the market",
            "create_order",
            order_request_to_params(stop_limit),
            "cannot trigger: the market would have to fall that far, inside the venue's price band",
            stop_limit,
        ),
        oco,
        Call(
            "list the symbol's open orders (before and after; the counts must match)",
            "get_open_orders",
            {"symbol": info.symbol},
        ),
    )
    return Plan(info, price, free_base, seed, quantity, calls)


def dry_report(args: argparse.Namespace, now: datetime) -> list[str]:
    info, price = require_dry_inputs(args.exchange_info_root, args.price, args.symbol.upper())
    seed = bar_time(args.at, now)
    plan = build_plan(info, price, args.free_base, seed)
    header = [
        f"symbol {info.symbol}  reference price {price}  free {info.base_asset} {args.free_base}",
        f"quantity {plan.quantity}  (one lot step above the free base, and never below what clears the "
        "filters at the lowest price)",
        f"entry bar time (the ids' seed) {seed.isoformat()}",
    ]
    return render_plan("probe_h7_oversize: requests larger than the base held", header, plan.calls)


async def execute(client: ExchangeClient, args: argparse.Namespace) -> int:
    """The real run: each request, its outcome verbatim, and every accepted one cancelled."""
    info = await client.get_symbol_info(args.symbol.upper())
    price = (await client.get_ticker(info.symbol)).last
    balances = await client.get_balances()
    free = next((b.free for b in balances if b.asset == info.base_asset), Decimal(0))
    seed = bar_time(args.at, datetime.now(timezone.utc))
    plan = build_plan(info, price, free, seed)
    print(
        "\n".join(
            render_plan(
                "probe_h7_oversize: REAL RUN on Testnet",
                [f"seed {seed.isoformat()}", band_text(info)],
                plan.calls,
            )
        )
    )
    before = len(await client.get_open_orders(info.symbol))
    for call in plan.calls[:3]:
        try:
            if call.method == "create_order":
                accepted = await client.create_order(call.request)
                print(f"{call.label}: ACCEPTED -> {describe(accepted)}")
                try:
                    await client.cancel_order(info.symbol, accepted.order_id)
                    print(f"  cancelled order {accepted.order_id}")
                except TradingBotError as exc:
                    print(
                        f"  !! the cancel FAILED: {outcome(exc)} (the order may still rest)",
                        file=sys.stderr,
                    )
            else:
                placed = await client.create_oco_order_list(call.request)
                print(f"{call.label}: ACCEPTED -> {describe(placed)}")
                try:
                    await client.cancel_order_list(info.symbol, int(placed.order_list_id))
                    print(f"  cancelled list {placed.order_list_id}")
                except TradingBotError as exc:
                    print(
                        f"  !! the cancel FAILED: {outcome(exc)} (the list may still rest)",
                        file=sys.stderr,
                    )
        except TradingBotError as exc:
            print(f"{call.label}: REFUSED -> {outcome(exc)}")
    after = len(await client.get_open_orders(info.symbol))
    print(f"open orders on {info.symbol}: {before} before, {after} after")
    return 0 if before == after else 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    add_probe_arguments(parser)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        mode = decide_mode(dry=args.dry, authorised=args.authorised)
        if mode == MODE_DRY:
            for line in dry_report(args, datetime.now(timezone.utc)):
                print(line)
            return 0
    except ProbeRefusedError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return exc.exit_status
    return run_real(lambda client: execute(client, args))


if __name__ == "__main__":
    raise SystemExit(main())
