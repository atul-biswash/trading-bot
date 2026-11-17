#!/usr/bin/env python
"""H7 probe (B3): a list cancelled in one process and re-placed in the NEXT, the restart window.

Authorised by the OWNER per run, on Testnet only (``docs/H7_RUNBOOK.md``). **This tree never ran it in real
mode.** ``--dry`` prints the exact requests of the chosen phase (both by default) and touches nothing;
``--authorised`` places them; neither or both is refused (``h7_probe_common.decide_mode``). It takes the
instance lock of the directory it is launched from, which does NOT exclude a bot running from a deployment
clone: check that no bot is running first.

WHAT IT MEASURES: ``docs/RUN_LEDGER.md`` section 135 part 7 item 5, *"the cancel-then-re-place window"*. M5o's
correction cancels a list and then places a new one at the next generation; a process that dies between the
two leaves a cancelled list and nothing in its place, and the boot's ``RestoreAndClose`` (``M5o-363``) is
written against what the venue then reports. This measures what the venue reports.

TWO INVOCATIONS, AND THE GAP BETWEEN THEM IS THE RESTART. ``--phase cancel`` (a process of its own) places an
OCO at generation 1 whose legs are far from the market and cannot trigger, cancels the list, writes a state
file and EXITS. ``--phase replace`` (a second process, run later) reads the state file, then asks the venue
what it says of the cancelled list (``get_all_order_lists``, and each leg by ``get_order``), places an OCO at
generation 2 under the same entry bar time, reads it back, cancels it and returns the base. The state file
refuses to be overwritten, so one run of ``cancel`` cannot erase an earlier one's evidence.

It acquires the base it needs by a ``MARKET`` buy only when the account holds less than the quantity, and
``replace`` returns it. A residue under one lot step is reported.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Final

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
    far_prices,
    oco_call,
    outcome,
    render_plan,
    require_dry_inputs,
    run_real,
    sell_call,
    smallest_quantity,
)

from trading_bot.core.exceptions import TradingBotError
from trading_bot.core.interfaces import ExchangeClient
from trading_bot.core.models import SymbolInfo

TAG = "rp"
DEFAULT_STATE: Final = Path(r"F:\trading bot\scratch\h7\probe_replace_state.json")
PHASES: Final = ("cancel", "replace", "both")


@dataclass(frozen=True)
class Plan:
    """The requests of both phases, from the same seed, quantity and prices."""

    info: SymbolInfo
    price: Decimal
    free_base: Decimal
    seed: datetime
    quantity: Decimal
    stop: Decimal
    target: Decimal
    buys: bool
    cancel_phase: tuple[Call, ...]
    replace_phase: tuple[Call, ...]


def build_plan(info: SymbolInfo, price: Decimal, free_base: Decimal, seed: datetime) -> Plan:
    """Both phases' requests. The list is placed at generation 1 and re-placed at generation 2."""
    stop, target = far_prices(info, price)
    quantity = smallest_quantity(info, stop)
    buys = free_base < quantity
    first, _ = oco_call(
        "place the OCO at generation 1, legs far from the market",
        info,
        quantity=quantity,
        stop=stop,
        target=target,
        seed=seed,
        generation=1,
        note="UNMEASURED wire (the OCO probe measures it); the legs cannot trigger",
    )
    second, _ = oco_call(
        "re-place the OCO at generation 2, the same entry bar time",
        info,
        quantity=quantity,
        stop=stop,
        target=target,
        seed=seed,
        generation=2,
        note="the next generation's ids, as the settlement correction names them",
    )
    first_ids = (str(first.params["aboveClientOrderId"]), str(first.params["belowClientOrderId"]))
    cancel_calls: list[Call] = []
    if buys:
        cancel_calls.append(
            buy_call(
                "acquire the base (the account holds less than the quantity)",
                info,
                quantity,
                TAG,
                seed,
            )
        )
    cancel_calls += [
        first,
        Call(
            "cancel the generation-1 list",
            "cancel_order_list",
            {"symbol": info.symbol, "orderListId": "<orderListId from the placement answer>"},
        ),
        Call(
            "write the state file and EXIT (the restart)",
            "(no request)",
            {"state": "symbol, seed, generation 1, quantity, prices, orderListId, bought"},
            "the state file refuses to be overwritten",
        ),
    ]
    replace_calls = [
        Call(
            "(second process) read what the venue reports of the cancelled list",
            "get_all_order_lists",
            {},
            "the list's status, and which of its legs it still names",
        ),
        Call(
            "(second process) read the generation-1 above leg",
            "get_order",
            {"symbol": info.symbol, "origClientOrderId": first_ids[0]},
        ),
        Call(
            "(second process) read the generation-1 below leg",
            "get_order",
            {"symbol": info.symbol, "origClientOrderId": first_ids[1]},
        ),
        second,
        Call(
            "cancel the generation-2 list",
            "cancel_order_list",
            {"symbol": info.symbol, "orderListId": "<orderListId from the placement answer>"},
        ),
    ]
    if buys:
        replace_calls.append(sell_call("return the acquired base", info, quantity, TAG, seed))
    return Plan(
        info,
        price,
        free_base,
        seed,
        quantity,
        stop,
        target,
        buys,
        tuple(cancel_calls),
        tuple(replace_calls),
    )


def dry_report(args: argparse.Namespace, now: datetime) -> list[str]:
    info, price = require_dry_inputs(args.exchange_info_root, args.price, args.symbol.upper())
    seed = bar_time(args.at, now)
    plan = build_plan(info, price, args.free_base, seed)
    header = [
        f"symbol {info.symbol}  reference price {price}  free {info.base_asset} {args.free_base}",
        f"quantity {plan.quantity}  legs at {plan.stop} and {plan.target} (far: neither can trigger)",
        f"entry bar time (the ids' seed) {seed.isoformat()}   phase {args.phase}",
    ]
    out: list[str] = []
    if args.phase in ("cancel", "both"):
        out += render_plan(
            "probe_h7_replace, phase CANCEL (process one)", header, plan.cancel_phase
        )
    if args.phase in ("replace", "both"):
        out += render_plan(
            "probe_h7_replace, phase REPLACE (process two, after the restart)",
            header,
            plan.replace_phase,
        )
    return out


def _state_text(plan: Plan, order_list_id: int, bought: bool) -> str:
    return json.dumps(
        {
            "symbol": plan.info.symbol,
            "seed": plan.seed.isoformat(),
            "generation": 1,
            "quantity": str(plan.quantity),
            "stop": str(plan.stop),
            "target": str(plan.target),
            "order_list_id": order_list_id,
            "bought": bought,
        },
        indent=2,
        sort_keys=True,
    )


async def execute_cancel(client: ExchangeClient, args: argparse.Namespace) -> int:
    """Process one: place, cancel, write the state file, exit. The base stays bought for ``replace``."""
    state: Path = args.state
    if state.exists():
        print(
            f"REFUSED: {state} exists; one run of cancel cannot erase an earlier one's evidence",
            file=sys.stderr,
        )
        return 2
    info = await client.get_symbol_info(args.symbol.upper())
    price = (await client.get_ticker(info.symbol)).last
    balances = await client.get_balances()
    free = next((b.free for b in balances if b.asset == info.base_asset), Decimal(0))
    plan = build_plan(info, price, free, bar_time(args.at, datetime.now(timezone.utc)))
    print(
        "\n".join(
            render_plan(
                "probe_h7_replace: CANCEL phase, REAL RUN on Testnet",
                [band_text(info)],
                plan.cancel_phase,
            )
        )
    )
    if plan.buys:
        print(f"bought: {describe(await client.create_order(plan.cancel_phase[0].request))}")
    try:
        placed = await client.create_oco_order_list(
            plan.cancel_phase[1 if plan.buys else 0].request
        )
    except TradingBotError as exc:
        # A refusal of an UNMEASURED wire is the finding: report it, return what was bought, and
        # write no state file, because there is no list for the second phase to read.
        print(f"the OCO placement was REFUSED (the finding): {outcome(exc)}")
        if plan.buys:
            sold = await client.create_order(plan.replace_phase[-1].request)
            print(f"returned the acquired base: {describe(sold)}")
        return 1
    print(f"placed: {describe(placed)}")
    try:
        cancelled = await client.cancel_order_list(info.symbol, int(placed.order_list_id))
    except TradingBotError as exc:
        print(
            f"!! the cancel of list {placed.order_list_id} FAILED: {outcome(exc)}. The list may "
            "still rest and the base is still held; NO state file is written.",
            file=sys.stderr,
        )
        return 1
    print(f"cancelled: {describe(cancelled)}")
    state.parent.mkdir(parents=True, exist_ok=True)
    with state.open("x", encoding="utf-8", newline="") as handle:
        handle.write(_state_text(plan, int(placed.order_list_id), plan.buys) + "\n")
    print(f"state written to {state}. END THIS PROCESS, then run --phase replace.")
    return 0


async def execute_replace(client: ExchangeClient, args: argparse.Namespace) -> int:
    """Process two: read what the venue says, re-place at generation 2, read back, cancel, return the base."""
    state: Path = args.state
    if not state.exists():
        print(f"REFUSED: {state} does not exist; run --phase cancel first", file=sys.stderr)
        return 2
    saved = json.loads(state.read_text(encoding="utf-8"))
    info = await client.get_symbol_info(saved["symbol"])
    seed = datetime.fromisoformat(saved["seed"])
    quantity, stop, target = (
        Decimal(saved["quantity"]),
        Decimal(saved["stop"]),
        Decimal(saved["target"]),
    )
    # The SAME legs as process one placed, at generation 1 (to read them) and 2 (to place): the prices
    # are the state file's, never recomputed from a price this process reads.
    first, _ = oco_call(
        "generation 1", info, quantity=quantity, stop=stop, target=target, seed=seed, generation=1
    )
    second, _ = oco_call(
        "generation 2", info, quantity=quantity, stop=stop, target=target, seed=seed, generation=2
    )
    lists = await client.get_all_order_lists()
    mine = [lst for lst in lists if lst.order_list_id == str(saved["order_list_id"])]
    print(f"what the venue reports of list {saved['order_list_id']}: {describe(mine)}")
    for name in ("aboveClientOrderId", "belowClientOrderId"):
        try:
            order = await client.get_order(info.symbol, client_order_id=str(first.params[name]))
            print(f"generation-1 {name}: {describe(order)}")
        except TradingBotError as exc:
            print(f"generation-1 {name}: {outcome(exc)}")
    placed_id: int | None = None
    try:
        placed = await client.create_oco_order_list(second.request)
        placed_id = int(placed.order_list_id)
        print(f"re-placed at generation 2: {describe(placed)}")
    except TradingBotError as exc:
        print(f"re-place at generation 2 REFUSED: {outcome(exc)}")
    finally:
        if placed_id is not None:
            cancelled = await client.cancel_order_list(info.symbol, placed_id)
            print(f"cancelled the generation-2 list: {describe(cancelled)}")
        if saved["bought"]:
            sold = await client.create_order(
                sell_call("return the acquired base", info, quantity, TAG, seed).request
            )
            print(f"returned the acquired base: {describe(sold)}")
        print(
            f"open orders on {info.symbol} at the end: {len(await client.get_open_orders(info.symbol))}"
        )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    add_probe_arguments(parser)
    parser.add_argument("--phase", choices=PHASES, default="both", help="which process this is")
    parser.add_argument(
        "--state", type=Path, default=DEFAULT_STATE, help="the state file between phases"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        mode = decide_mode(dry=args.dry, authorised=args.authorised)
        if mode == MODE_DRY:
            for line in dry_report(args, datetime.now(timezone.utc)):
                print(line)
            return 0
        if args.phase == "both":
            raise ProbeRefusedError(
                "a real run is ONE phase per process, because the gap between them is the restart "
                "being measured: give --phase cancel, and later --phase replace"
            )
    except ProbeRefusedError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return exc.exit_status
    if args.phase == "cancel":
        return run_real(lambda client: execute_cancel(client, args))
    return run_real(lambda client: execute_replace(client, args))


if __name__ == "__main__":
    raise SystemExit(main())
