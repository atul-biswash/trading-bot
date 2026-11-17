#!/usr/bin/env python
"""H7 probe (B1): a standalone OCO for base the account holds, its duplicate-id behaviour and its sibling.

Authorised by the OWNER per run, on Testnet only (``docs/H7_RUNBOOK.md``). **This tree never ran it in real
mode.** ``--dry`` prints the exact requests and touches nothing; ``--authorised`` places them; neither or
both is refused (``h7_probe_common.decide_mode``). It takes the instance lock of the directory it is launched
from, which does NOT exclude a bot running from a deployment clone: check that no bot is running first.

WHAT IT MEASURES, each of which ``docs/RUN_LEDGER.md`` section 135 part 7 item 4 lists as UNMEASURED:

1. **The OCO's wire.** ``POST /api/v3/orderList/oco`` with the parameter set ``oco_request_to_params`` writes
   (ten keys), placed through ``create_oco_order_list``: accepted or refused, the leg statuses and ids the
   answer carries.
2. **A byte-identical resubmission while the list is live.** An OTOCO's is refused ``-2010 'Duplicate order
   sent.'`` (section 125, arm 10). Whether an OCO's is, is the question; an ACCEPTANCE would mean OCO lists
   are not deduplicated, and the second list is then cancelled too.
3. **A leg's fill and its sibling.** The legs sit 0.05 percent either side of the market and are watched for
   ``--wait-s`` seconds. If one fills, both legs are read again: an OTOCO's sibling EXPIRES (``M5k-080``),
   and whether an OCO's does is the question. **A window with no fill reports the sibling expiry UNOBSERVED**
   and cancels; the owner may run it again. Nothing here can force a leg to fill.

It acquires the base it needs by a ``MARKET`` buy only when the account holds less than the smallest
quantity that clears the filters, and returns it by a ``MARKET`` sell unless a leg already sold it.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING

from h7_probe_common import (
    MODE_DRY,
    Call,
    ProbeRefusedError,
    add_probe_arguments,
    band_text,
    bar_time,
    buy_call,
    decide_mode,
    describe,
    near_prices,
    oco_call,
    outcome,
    render_plan,
    require_dry_inputs,
    run_real,
    sell_call,
    smallest_quantity,
)

from trading_bot.core.enums import OrderStatus
from trading_bot.core.exceptions import TradingBotError
from trading_bot.core.models import OcoOrderListRequest, SymbolInfo

if TYPE_CHECKING:  # pragma: no cover - typing only
    from trading_bot.core.interfaces import ExchangeClient

TAG = "oco"
DEFAULT_WAIT_S = 900
DEFAULT_POLL_S = 5


@dataclass(frozen=True)
class Plan:
    """The probe's requests, built from the filters, a price, the base held and the id seed."""

    info: SymbolInfo
    price: Decimal
    free_base: Decimal
    seed: datetime
    quantity: Decimal
    request: OcoOrderListRequest
    calls: tuple[Call, ...]
    buys: bool


def build_plan(
    info: SymbolInfo,
    price: Decimal,
    free_base: Decimal,
    seed: datetime,
    *,
    wait_s: int = DEFAULT_WAIT_S,
) -> Plan:
    """Every request of the probe, in the order it is made. A pure function of its arguments."""
    stop, target = near_prices(info, price)
    quantity = smallest_quantity(info, stop)
    place, request = oco_call(
        "place the OCO: the legs 0.05 percent either side of the market",
        info,
        quantity=quantity,
        stop=stop,
        target=target,
        seed=seed,
        generation=1,
        note="UNMEASURED wire; a refusal is a finding, not a defect (R-OI-1 (6)).",
    )
    above = str(place.params["aboveClientOrderId"])
    below = str(place.params["belowClientOrderId"])
    buys = free_base < quantity
    calls: list[Call] = []
    if buys:
        calls.append(
            buy_call(
                "acquire the base (the account holds less than the smallest quantity)",
                info,
                quantity,
                TAG,
                seed,
            )
        )
    calls.append(place)
    calls.append(
        Call(
            "resubmit the IDENTICAL list while the first is live",
            "create_oco_order_list",
            dict(place.params),
            "an OTOCO's is refused -2010 'Duplicate order sent.'; acceptance is a finding and the second list is cancelled",
            request,
        )
    )
    calls.append(
        Call(
            f"poll the above leg every {DEFAULT_POLL_S} s for up to {wait_s} s",
            "get_order",
            {"symbol": info.symbol, "origClientOrderId": above},
        )
    )
    calls.append(
        Call(
            f"poll the below leg every {DEFAULT_POLL_S} s for up to {wait_s} s",
            "get_order",
            {"symbol": info.symbol, "origClientOrderId": below},
            "when one leg FILLS, both legs are read again: the sibling's status is the measurement",
        )
    )
    calls.append(
        Call(
            "cancel the list if no leg filled",
            "cancel_order_list",
            {"symbol": info.symbol, "orderListId": "<orderListId from the placement answer>"},
        )
    )
    if buys:
        calls.append(
            sell_call(
                "return the acquired base, unless a leg already sold it", info, quantity, TAG, seed
            )
        )
    return Plan(info, price, free_base, seed, quantity, request, tuple(calls), buys)


def dry_report(args: argparse.Namespace, now: datetime) -> list[str]:
    info, price = require_dry_inputs(args.exchange_info_root, args.price, args.symbol.upper())
    seed = bar_time(args.at, now)
    plan = build_plan(info, price, args.free_base, seed, wait_s=args.wait_s)
    header = [
        f"symbol {info.symbol}  reference price {price}  free {info.base_asset} {args.free_base}",
        f"quantity {plan.quantity}  (the smallest step-aligned quantity clearing the lot minimum and "
        f"the notional at the stop {plan.request.stop_price})",
        f"entry bar time (the ids' seed) {seed.isoformat()}",
    ]
    return render_plan("probe_h7_oco: a standalone OCO for held base", header, plan.calls)


async def _status_of(
    client: ExchangeClient, symbol: str, client_order_id: str
) -> OrderStatus | None:
    try:
        return (await client.get_order(symbol, client_order_id=client_order_id)).status
    except TradingBotError as exc:
        print(f"  !! reading {client_order_id}: {outcome(exc)}", file=sys.stderr)
        return None


async def execute(client: ExchangeClient, args: argparse.Namespace) -> int:
    """The real run. Cancels what it placed and returns what it bought, in a ``finally``."""
    info = await client.get_symbol_info(args.symbol.upper())
    price = (await client.get_ticker(info.symbol)).last
    balances = await client.get_balances()
    free = next((b.free for b in balances if b.asset == info.base_asset), Decimal(0))
    seed = bar_time(args.at, datetime.now(timezone.utc))
    plan = build_plan(info, price, free, seed, wait_s=args.wait_s)
    place = next(c for c in plan.calls if c.method == "create_oco_order_list")
    above, below = str(place.params["aboveClientOrderId"]), str(place.params["belowClientOrderId"])
    print(
        "\n".join(
            render_plan(
                "probe_h7_oco: REAL RUN on Testnet",
                [f"seed {seed.isoformat()}", band_text(info)],
                plan.calls,
            )
        )
    )
    placed_ids: list[int] = []
    bought = False
    filled = False
    try:
        if plan.buys:
            bought_order = await client.create_order(plan.calls[0].request)
            bought = True
            print(f"bought: {describe(bought_order)}")
        try:
            first = await client.create_oco_order_list(plan.request)
        except TradingBotError as exc:
            # A refusal of an UNMEASURED wire is the finding, not a failure of the probe: report it
            # verbatim, and the `finally` below returns what was bought.
            print(f"the OCO placement was REFUSED (the finding): {outcome(exc)}")
            return 0
        placed_ids.append(int(first.order_list_id))
        print(f"placed: {describe(first)}")
        try:
            duplicate = await client.create_oco_order_list(plan.request)
        except TradingBotError as exc:
            print(f"duplicate resubmission REFUSED: {outcome(exc)}")
        else:
            placed_ids.append(int(duplicate.order_list_id))
            print(f"duplicate resubmission ACCEPTED (not deduplicated): {describe(duplicate)}")
        elapsed = 0
        while elapsed < args.wait_s and not filled:
            statuses = {
                "above": await _status_of(client, info.symbol, above),
                "below": await _status_of(client, info.symbol, below),
            }
            if OrderStatus.FILLED in statuses.values():
                filled = True
                print(f"a leg FILLED after {elapsed} s: {statuses}")
                after = {
                    "above": await _status_of(client, info.symbol, above),
                    "below": await _status_of(client, info.symbol, below),
                }
                print(f"both legs read again (the sibling's status is the measurement): {after}")
                break
            await asyncio.sleep(args.poll_s)
            elapsed += args.poll_s
        if not filled:
            print(f"no leg filled in {args.wait_s} s: the sibling expiry is UNOBSERVED")
    finally:
        for list_id in placed_ids:
            try:
                cancelled = await client.cancel_order_list(info.symbol, list_id)
                print(f"cancelled list {list_id}: {describe(cancelled)}")
            except TradingBotError as exc:
                print(f"cancel of list {list_id}: {outcome(exc)} (normal when a leg filled)")
        if bought and not filled:
            sold = await client.create_order(plan.calls[-1].request)
            print(f"returned the acquired base: {describe(sold)}")
        final = await client.get_open_orders(info.symbol)
        print(f"open orders on {info.symbol} at the end: {len(final)}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    add_probe_arguments(parser)
    parser.add_argument(
        "--wait-s", type=int, default=DEFAULT_WAIT_S, help="how long to watch the legs"
    )
    parser.add_argument("--poll-s", type=int, default=DEFAULT_POLL_S, help="seconds between reads")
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
