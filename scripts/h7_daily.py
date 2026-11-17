#!/usr/bin/env python
"""The owner's daily check for the H7 supervised Testnet run (M5o P171, H7 preparation). Read only, no verdict.

Usage, from the repository root, once a day:

    .venv\\Scripts\\python.exe scripts\\h7_daily.py --clone "F:\\trading bot\\deploy\\<sha>" --t0 2026-11-21T09:00:00Z

**IT TOUCHES NOTHING IN ANY CLONE**, in ``scripts/s4_daily.py``'s way and by its own machinery: the bot's
log family is frozen by copying bytes with a read-only open (``s4_daily.freeze_family``, imported, and
that script stays frozen and unedited), every later figure is taken from the frozen copy, and the only
files it writes are the freeze and the report under ``F:\\trading bot\\scratch\\h7\\<UTC date>\\``. A
destination under a ``logs/`` directory, under the clone, under this repository, or under any directory
with a ``.git`` entry among its ancestors is refused before a byte is written. It starts no process
beyond one read-only PowerShell query (the process list), and opens no socket and no ``.env``. **The
clone is an argument with no default**: no H7 clone exists when this is written, and a default pointing
at the S4 clone would answer last month's question.

**WHAT IT REPORTS, AND NOTHING ELSE:**

1. whether the bot process is alive, and how old the log's last line is;
2. every boot at or after ``--t0`` with its pid, marked ``run`` or ``other``, as ``s4_daily.py`` marks them;
3. the M5o census of the frozen capture (``scripts/m5o_census.py``: whole closes, deferred bookings, parts,
   dust closes, orphan sales, pending records and the ones outstanding, hold durations, anomalies);
4. the COUNT and the LAST occurrence of each family of events the run is watching, grouped, each beside
   the event it is read from (orders placed and, of those, the NETTED ones, which are the ``order_placed``
   lines that carry ``protective_quantity`` (M5o P172, R-OI-4 (3)); ``feed_backfilled`` and
   ``feed_backfill_failed``, pending settlements and bookings, parts, dust, corrections,
   base-reconciliation warnings, fee blocks, latches), and every ``CRITICAL`` line;
5. the stop rule's arithmetic, with **no verdict**: days since ``--t0`` against 5 and 10, and bookings
   against 60.

**A LATCH IS READ AS THE REFUSAL THE S4 LATCH EPISODES WERE MADE OF**, which are three lines the log
carries: ``risk_refused`` with ``stage=committed_risk_unknown``, ``dispatch_refused`` with
``reason=close_halted``, and ``reconciliation_untrusted``. That is the executing session's reading and
the owner's to overrule (``docs/RUN_LEDGER.md`` section 136, question 2).

**A BOOKING, FOR THE STOP RULE, IS A WHOLE CLOSE OR A DEFERRED BOOKING** (``m5o_census.py``'s two kinds
that end a position). A part, a dust close and an orphan sale are counted and shown and are NOT bookings
here. The owner may rule otherwise.

**THE ARITHMETIC IS NOT A VERDICT.** It states each figure and which of the rule's conditions it meets as
of this invocation, and never says whether the run has ended.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Final

import m5o_census
from s4_daily import (
    Boot,
    FreezeRefusedError,
    ProbeError,
    ProcessInfo,
    boots_since,
    bot_status,
    duration_text,
    freeze_family,
    read_log,
    real_processes,
    utc_text,
)

__all__ = [
    "FAMILIES",
    "Family",
    "FamilyCount",
    "StopFigures",
    "count_families",
    "main",
    "run",
    "stop_figures",
]

SCRATCH_ROOT: Final = Path(r"F:\trading bot\scratch\h7")
MINIMUM_DAYS: Final = 5
CAP_DAYS: Final = 10
REQUIRED_BOOKINGS: Final = 60
_EXIT_INPUT: Final = 2

_LINE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})Z \| (\w+)\s*\| pid=(\d+) \| ([\w.]+) \| (.*)$"
)
_EVENT = re.compile(r"event=([a-z0-9_]+)")
_FIELD = re.compile(r"(?<![\w.])([a-z][a-z0-9_]*)=(\S+)")


@dataclass(frozen=True)
class Family:
    """One thing the run is watching: the event it is read from, and optional field values it needs.

    ``module`` is the source module the event is logged from, which the tests use to pin the name to
    its emitter (``event`` must appear, quoted, in that module's source).

    ``where`` names field VALUES a line must carry; ``present`` (M5o P172, R-OI-4 (3)) names fields it
    must merely CARRY, whatever they hold. The second is what counts a netted placement: the
    ``order_placed`` line writes ``protective_quantity`` when it is not the whole entry and omits it
    otherwise, so presence is the whole fact.
    """

    group: str
    label: str
    event: str
    module: str
    where: tuple[tuple[str, str], ...] = ()
    present: tuple[str, ...] = ()


_EXE: Final = "trading_bot.execution.executor"
_DRV: Final = "trading_bot.execution.reconciliation_driver"
_MODES: Final = "trading_bot.engine.modes"

#: Every family the daily check counts, in the order it prints them.
FAMILIES: Final = (
    Family("placements", "orders placed", "order_placed", _EXE),
    Family(
        "placements",
        "orders placed, netted (protective_quantity)",
        "order_placed",
        _EXE,
        present=("protective_quantity",),
    ),
    Family("feed", "feed backfilled", "feed_backfilled", "trading_bot.data.market_data"),
    Family("feed", "feed backfill failed", "feed_backfill_failed", "trading_bot.data.market_data"),
    Family("pending settlements", "entry settlement pending", "entry_settlement_pending", _EXE),
    Family("pending settlements", "entry settled late", "entry_settled_late", _DRV),
    Family(
        "pending settlements",
        "entry settlement retry failed",
        "entry_settlement_retry_failed",
        _DRV,
    ),
    Family("pending settlements", "entry settlement abandoned", "entry_settlement_abandoned", _DRV),
    Family("pending settlements", "close settlement deferred", "close_settlement_deferred", _EXE),
    Family("pending settlements", "exit settlement deferred", "exit_settlement_deferred", _DRV),
    Family("pending settlements", "sale settled late", "sale_settled_late", _DRV),
    Family("pending bookings", "close booking pending", "close_booking_pending", _EXE),
    Family("pending bookings", "booking restored at boot", "boot_booking_restored", _MODES),
    Family("pending bookings", "close booking owed", "close_record_booking_owed", _EXE),
    Family("pending bookings", "close booking abandoned", "close_booking_abandoned", _DRV),
    Family("parts", "exit part booked", "exit_part_booked", _EXE),
    Family("parts", "boot part booked", "boot_part_booked", _MODES),
    Family("parts", "exit part book failed", "exit_part_book_failed", _EXE),
    Family("dust", "close dust booked", "close_dust_booked", _EXE),
    Family("dust", "boot dust closed", "boot_dust_closed", _MODES),
    Family("dust", "close dust failed", "close_dust_failed", _EXE),
    Family("corrections", "correction started", "protection_correction_started", _EXE),
    Family("corrections", "correction placed", "protection_corrected", _EXE),
    Family(
        "corrections", "correction fell back to a sale", "protection_correction_fallback_sale", _EXE
    ),
    Family(
        "corrections", "correction sold a lone stop", "protection_correction_stop_only_sold", _EXE
    ),
    Family(
        "corrections", "correction attempt failed", "protection_correction_attempt_failed", _EXE
    ),
    Family("corrections", "correction cancel failed", "protection_correction_cancel_failed", _EXE),
    Family("corrections", "correction abandoned", "protection_correction_abandoned", _EXE),
    Family(
        "base reconciliation",
        "base mismatch",
        "base_mismatch",
        "trading_bot.execution.base_reconciliation",
    ),
    Family(
        "base reconciliation",
        "base mismatch persistent",
        "base_mismatch_persistent",
        "trading_bot.execution.base_reconciliation",
    ),
    Family(
        "base reconciliation",
        "base check unreadable",
        "base_check_unreadable",
        "trading_bot.execution.base_reconciliation",
    ),
    Family("fee blocks", "fee asset blocked", "fee_asset_blocked", "trading_bot.core.portfolio"),
    Family(
        "latches",
        "entries refused: committed risk unknown",
        "risk_refused",
        _MODES,
        (("stage", "committed_risk_unknown"),),
    ),
    Family(
        "latches", "closes refused: halted", "dispatch_refused", _EXE, (("reason", "close_halted"),)
    ),
    Family("latches", "reconciliation untrusted", "reconciliation_untrusted", _DRV),
    Family(
        "rate override",
        "commission rate override",
        "commission_rate_override",
        "trading_bot.execution.commission",
    ),
)


@dataclass(frozen=True)
class FamilyCount:
    """One family's count and the last line that matched it."""

    family: Family
    count: int
    last_stamp: datetime | None
    last_line_no: int | None


@dataclass(frozen=True)
class Criticals:
    """Every ``CRITICAL`` line: how many, the last one, and a count per event."""

    count: int
    last_stamp: datetime | None
    last_line_no: int | None
    last_event: str | None
    by_event: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class StopFigures:
    """The stop rule's instants and counts as of ``now``; no verdict."""

    t0: datetime
    now: datetime
    elapsed: timedelta
    bookings: int
    minimum_met: bool
    bookings_met: bool
    both_met: bool
    cap_reached: bool
    earliest_by_days: datetime
    cap: datetime


@dataclass(frozen=True)
class Environment:
    """What comes from outside the files, so a test supplies it."""

    now: datetime
    list_processes: Callable[[], list[ProcessInfo]]


@dataclass
class _Report:
    lines: list[str] = field(default_factory=list)

    def add(self, text: str = "") -> None:
        self.lines.append(text)


def _stamp_of(line: str) -> datetime | None:
    match = _LINE.match(line)
    if match is None:
        return None
    year, month, day, hour, minute, second = (int(part) for part in match.groups()[:6])
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


def lines_since(lines: Sequence[str], t0: datetime) -> list[str]:
    """The capture's lines from ``t0`` on. A line with no stamp (a traceback line) goes with the one before."""
    kept: list[str] = []
    include = False
    for line in lines:
        stamp = _stamp_of(line)
        if stamp is not None:
            include = stamp >= t0
        if include:
            kept.append(line)
    return kept


def _matches(family: Family, line: str) -> bool:
    found = _EVENT.search(line)
    if found is None or found.group(1) != family.event:
        return False
    if not family.where and not family.present:
        return True
    fields: dict[str, str] = {}
    for key, value in _FIELD.findall(line):
        fields.setdefault(key, value)
    return all(fields.get(key) == value for key, value in family.where) and all(
        key in fields for key in family.present
    )


def count_families(
    lines: Sequence[str], families: Sequence[Family] = FAMILIES
) -> tuple[FamilyCount, ...]:
    """Count each family over ``lines``, with the stamp and line number of the LAST match."""
    counts: dict[int, int] = {}
    lasts: dict[int, tuple[datetime | None, int]] = {}
    for line_no, line in enumerate(lines, start=1):
        if "event=" not in line:
            continue
        for index, family in enumerate(families):
            if _matches(family, line):
                counts[index] = counts.get(index, 0) + 1
                lasts[index] = (_stamp_of(line), line_no)
    return tuple(
        FamilyCount(
            family,
            counts.get(index, 0),
            lasts[index][0] if index in lasts else None,
            lasts[index][1] if index in lasts else None,
        )
        for index, family in enumerate(families)
    )


def criticals_of(lines: Sequence[str]) -> Criticals:
    """Every line the bot logged at ``CRITICAL``."""
    count = 0
    last: tuple[datetime | None, int, str | None] | None = None
    by_event: dict[str, int] = {}
    for line_no, line in enumerate(lines, start=1):
        match = _LINE.match(line)
        if match is None or match.group(7) != "CRITICAL":
            continue
        count += 1
        found = _EVENT.search(line)
        event = found.group(1) if found is not None else "(no event field)"
        by_event[event] = by_event.get(event, 0) + 1
        last = (_stamp_of(line), line_no, event)
    return Criticals(
        count=count,
        last_stamp=None if last is None else last[0],
        last_line_no=None if last is None else last[1],
        last_event=None if last is None else last[2],
        by_event=tuple(sorted(by_event.items())),
    )


def stop_figures(*, t0: datetime, now: datetime, bookings: int) -> StopFigures:
    """The rule's figures: at least 5 days and at least 60 bookings, or 10 days. No verdict."""
    elapsed = now - t0
    minimum_met = elapsed >= timedelta(days=MINIMUM_DAYS)
    bookings_met = bookings >= REQUIRED_BOOKINGS
    return StopFigures(
        t0=t0,
        now=now,
        elapsed=elapsed,
        bookings=bookings,
        minimum_met=minimum_met,
        bookings_met=bookings_met,
        both_met=minimum_met and bookings_met,
        cap_reached=elapsed >= timedelta(days=CAP_DAYS),
        earliest_by_days=t0 + timedelta(days=MINIMUM_DAYS),
        cap=t0 + timedelta(days=CAP_DAYS),
    )


def _yes(flag: bool) -> str:
    return "yes" if flag else "no"


def render_stop(figures: StopFigures) -> list[str]:
    return [
        f"days since T0 : {duration_text(figures.elapsed)}  ({figures.elapsed.total_seconds() / 86_400:.3f} d)",
        f"bookings since T0 (whole closes and deferred bookings) : {figures.bookings} against {REQUIRED_BOOKINGS}",
        f"T0 + {MINIMUM_DAYS} d : {utc_text(figures.earliest_by_days)}    T0 + {CAP_DAYS} d : {utc_text(figures.cap)}",
        f"at least {MINIMUM_DAYS} days elapsed : {_yes(figures.minimum_met)}",
        f"at least {REQUIRED_BOOKINGS} bookings : {_yes(figures.bookings_met)}",
        f"both of those : {_yes(figures.both_met)}",
        f"{CAP_DAYS} days elapsed : {_yes(figures.cap_reached)}",
    ]


def _render_boots(boots: Sequence[Boot]) -> list[str]:
    out = [f"boots at or after T0 : {len(boots)} ({sum(1 for b in boots if b.kind == 'run')} run)"]
    for boot in boots:
        counted = "run boot" if boot.kind == "run" else "other (not a run boot)"
        out.append(
            f"  {utc_text(boot.stamp)}  pid {boot.pid}  verdict={boot.verdict}  {counted}"
            f"  last line {utc_text(boot.last_stamp)}  clean stop marker {'yes' if boot.clean_stop else 'no'}"
        )
    return out


def _render_families(counts: Sequence[FamilyCount]) -> list[str]:
    out: list[str] = []
    group: str | None = None
    for item in counts:
        if item.family.group != group:
            group = item.family.group
            out.append(f"  [{group}]")
        where = "".join(f" {key}={value}" for key, value in item.family.where) + "".join(
            f" {key}=<present>" for key in item.family.present
        )
        last = (
            "never"
            if item.last_line_no is None
            else f"{utc_text(item.last_stamp)} (capture line {item.last_line_no})"
        )
        out.append(
            f"    {item.family.label:<42} {item.count:>5}   last {last}   [event={item.family.event}{where}]"
        )
    return out


def run(
    args: argparse.Namespace,
    env: Environment,
    *,
    protected: Sequence[Path] = (),
) -> tuple[int, list[str]]:
    """Freeze, read, render. Returns the exit status and the report lines."""
    clone: Path = args.clone
    t0: datetime | None = args.t0
    destination = args.scratch / env.now.astimezone(timezone.utc).strftime("%Y-%m-%d")
    guards = (clone, Path(__file__).resolve().parent.parent, *protected)
    try:
        freeze = freeze_family(clone / "logs", destination, env.now, guards)
    except FreezeRefusedError as exc:
        return _EXIT_INPUT, [f"REFUSED: {exc}"]
    all_lines = freeze.capture.read_text(encoding="utf-8", errors="replace").splitlines()
    lines = all_lines if t0 is None else lines_since(all_lines, t0)
    facts = read_log(all_lines)
    census = m5o_census.census_of(lines)
    report = _Report()
    now = env.now
    report.add(
        f"h7_daily  now {utc_text(now)}  T0 {utc_text(t0) if t0 else 'not given'}  clone {clone}"
    )
    report.add()
    report.add("== freeze ==")
    report.add(f"directory  : {freeze.directory}")
    for item in freeze.files:
        report.add(f"  {item.sha256}  {item.size:>10}  {item.source.name}  ->  {item.copy.name}")
    for item in freeze.outside:
        report.add(
            f"  {item.sha256}  {item.size:>10}  {item.source.name}  ->  {item.copy.name}"
            "  (outside the capture: no order to place it in)"
        )
    report.add(f"capture    : {freeze.capture.name}  {freeze.capture_size} bytes")
    report.add(f"capture sha256 : {freeze.capture_sha256}")
    if freeze.family_changed:
        report.add("WARNING: the set of log files changed while it was being copied; run it again")

    report.add()
    report.add("== bot process ==")
    try:
        status = bot_status(env.list_processes(), clone, facts.last_pid)
        report.add(f"last pid in the log : {status.last_pid}")
        report.add(f"that pid alive as a 'run' process : {_yes(status.pid_alive)}")
        report.add(f"launcher pids for this clone : {list(status.launcher_pids)}")
    except ProbeError as exc:
        report.add(f"process list unavailable: {exc}")
    if facts.last_stamp is None:
        report.add("log's last line : none (the capture holds no stamped line)")
    else:
        report.add(
            f"log's last line : {utc_text(facts.last_stamp)} (capture line {facts.last_line_no}), "
            f"{duration_text(now - facts.last_stamp)} before now"
        )

    report.add()
    report.add("== boots ==")
    boots = facts.boots if t0 is None else boots_since(facts.boots, t0)
    report.lines.extend(_render_boots(boots))

    report.add()
    report.add("== the M5o census (scripts/m5o_census.py) of the capture from T0 ==")
    report.lines.extend(m5o_census.render(census))

    report.add()
    report.add(
        "== what the run is watching: count and LAST occurrence, over the capture from T0 =="
    )
    report.lines.extend(_render_families(count_families(lines)))

    critical = criticals_of(lines)
    report.add()
    report.add(f"== CRITICAL lines : {critical.count} ==")
    if critical.count:
        report.add(
            f"last : {utc_text(critical.last_stamp)} (capture line {critical.last_line_no}) "
            f"event={critical.last_event}"
        )
        for event, count in critical.by_event:
            report.add(f"  {event} : {count}")

    report.add()
    report.add("== stop rule arithmetic, not a verdict ==")
    if t0 is None:
        report.add("T0 was not given (--t0), so no day or booking arithmetic is stated")
    else:
        bookings = census.by_kind.get(m5o_census.Kind.WHOLE_CLOSE, 0) + census.by_kind.get(
            m5o_census.Kind.DEFERRED_BOOKING, 0
        )
        report.lines.extend(render_stop(stop_figures(t0=t0, now=now, bookings=bookings)))

    text = ("\n".join(report.lines) + "\n").encode("utf-8", errors="replace")
    with (destination / f"{freeze.stamp}-h7-report.txt").open("xb") as handle:
        handle.write(text)
    return 0, report.lines


def _utc_instant(raw: str) -> datetime:
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an ISO timestamp: {raw!r}") from exc
    if value.tzinfo is None:
        raise argparse.ArgumentTypeError(f"carries no zone, write it as ...Z: {raw!r}")
    return value.astimezone(timezone.utc)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="h7_daily.py",
        description="Read-only daily check of the H7 Testnet run. Freezes the log outside every clone; "
        "reports without a verdict.",
    )
    parser.add_argument("--clone", type=Path, required=True, help="the H7 deployment clone")
    parser.add_argument(
        "--t0",
        type=_utc_instant,
        default=None,
        help="the run's start, from its boot_provenance line, as ...Z",
    )
    parser.add_argument(
        "--scratch", type=Path, default=SCRATCH_ROOT, help="where freezes are written"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    env = Environment(datetime.now(timezone.utc), real_processes)
    status, report = run(args, env)
    for line in report:
        print(line)
    return status


if __name__ == "__main__":
    sys.exit(main())
