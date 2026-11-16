#!/usr/bin/env python
"""Census what M5o's booking paths wrote in a frozen capture of the bot's log. Read only.

**IT READS A CAPTURE AND NOTHING ELSE**, as ``scripts/trade_census.py`` does and for the same reasons:
a path under a ``logs/`` directory is refused before a byte is read (the same function
``scripts/run_census.py`` uses), there is no default argument, nothing is written, no socket is
opened and nothing is imported from ``trading_bot``. Every figure carries the SHA-256 of the file it
came from.

**WHY A SECOND CENSUS.** ``trade_census.py`` is frozen (S4's instrument) and reads four events. M5o
added booking paths that write others, and that census cannot see them: a sale recorded and owed to
the books (``close_booking_pending``), a part booked (``exit_part_booked``), a dust close
(``close_dust_booked``), an orphan sale found at boot (``boot_orphan_sale``). A run that books through
those paths reads as FEWER trades than it made. This tool counts them, each from its own event and
its own fields, and states the frozen census's figure beside its own so a disagreement is visible.

**WHAT IT COUNTS** (the value the bot logs, pinned to its source constant by
``tests/unit/test_m5o_census.py``, so a rename fails a test rather than emptying a count):

1. **whole closes**: ``close_booked`` without ``booked_after_pending``, ``exit_booked``,
   ``boot_exit_booked``;
2. **deferred bookings**: ``close_booked`` WITH ``booked_after_pending=True``, a sale that was
   recorded as owed and booked once both its legs were measured (R-OG);
3. **parts**: ``exit_part_booked``, ``boot_part_booked``; and **part completions**:
   ``exit_pending_part_completed``, ``boot_pending_part_completed``;
4. **dust closes**: ``close_dust_booked``, ``boot_dust_closed``;
5. **orphan sales**: ``boot_orphan_sale``, a filled SELL of ours that no record accounts for;
6. **pending records**: ``close_booking_pending``, ``boot_booking_restored``. A record is
   **OUTSTANDING** when its ``order_id`` has no deferred booking after it. Matching is by
   ``(symbol, order_id)``, because that is what both lines carry (``boot_booking_restored`` calls it
   ``sale_order_id``).

**HOLD DURATION, WHERE THE EVENTS ALLOW.** Two figures, each stated with its own denominator. The
POSITION'S HOLD is the matched ``order_placed`` line's ``entry_bar_time`` to the closing booking's
``filled_at``, for a whole close or a deferred booking; the match is the LATEST placement of that
symbol on an earlier line, which is right because a symbol cannot be re-entered while held. A booking
with no placement earlier in this capture (a rotated log, a boot booking) or no ``filled_at`` gives
none, and the report lists why. A PENDING RECORD'S WAIT is the first pending line of a sale to its
deferred booking, both stamps zoned.

**ANOMALIES ARE LISTED, NEVER COUNTED AWAY**: a line of an M5o event missing a field this reads, a
naive stamp, one order booked twice, a deferred booking with no pending record in the capture, and a
disagreement with the frozen census over the bookings both can see. A line that could not be read is
still counted where its event and symbol are known, because a census that drops what it cannot parse
reports fewer trades than happened.

Exit status 0 when there is no anomaly, 1 when there is one, 2 when the path is refused.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Final

from run_census import CaptureRefusedError, digest_of, reject_live_log
from trade_census import parse_capture

__all__ = [
    "Anomaly",
    "Census",
    "Kind",
    "Occurrence",
    "census_of",
    "main",
    "render",
]

EVENT_PLACED: Final = "order_placed"
EVENT_CLOSE_BOOKED: Final = "close_booked"
EVENT_EXIT_BOOKED: Final = "exit_booked"
EVENT_BOOT_EXIT_BOOKED: Final = "boot_exit_booked"
EVENT_EXIT_PART_BOOKED: Final = "exit_part_booked"
EVENT_BOOT_PART_BOOKED: Final = "boot_part_booked"
EVENT_EXIT_PENDING_PART_COMPLETED: Final = "exit_pending_part_completed"
EVENT_BOOT_PENDING_PART_COMPLETED: Final = "boot_pending_part_completed"
EVENT_CLOSE_DUST_BOOKED: Final = "close_dust_booked"
EVENT_BOOT_DUST_CLOSED: Final = "boot_dust_closed"
EVENT_BOOT_ORPHAN_SALE: Final = "boot_orphan_sale"
EVENT_CLOSE_BOOKING_PENDING: Final = "close_booking_pending"
EVENT_BOOT_BOOKING_RESTORED: Final = "boot_booking_restored"

#: The key a ``close_booked`` line carries when it books a sale that waited for its entry (R-OG).
DEFERRED_MARK: Final = "booked_after_pending"

_EVENT_PATTERN = re.compile(r"event=([a-z0-9_]+)")
_FIELD_PATTERN = re.compile(r"(?<![\w.])([a-z][a-z0-9_]*)=(\S+)")
_STAMP_PATTERN = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(Z?)")
_ANOMALY_EXIT: Final = 1
_REFUSED_EXIT: Final = 2


class Kind(str, Enum):
    """What an M5o event counts as."""

    WHOLE_CLOSE = "whole close"
    DEFERRED_BOOKING = "deferred booking"
    PART = "part"
    PART_COMPLETION = "part completion"
    DUST_CLOSE = "dust close"
    ORPHAN_SALE = "orphan sale"
    PENDING_RECORD = "pending record"


#: Event to kind, for every event that is not ``close_booked`` (whose kind its own field decides).
_KINDS: Final = {
    EVENT_EXIT_BOOKED: Kind.WHOLE_CLOSE,
    EVENT_BOOT_EXIT_BOOKED: Kind.WHOLE_CLOSE,
    EVENT_EXIT_PART_BOOKED: Kind.PART,
    EVENT_BOOT_PART_BOOKED: Kind.PART,
    EVENT_EXIT_PENDING_PART_COMPLETED: Kind.PART_COMPLETION,
    EVENT_BOOT_PENDING_PART_COMPLETED: Kind.PART_COMPLETION,
    EVENT_CLOSE_DUST_BOOKED: Kind.DUST_CLOSE,
    EVENT_BOOT_DUST_CLOSED: Kind.DUST_CLOSE,
    EVENT_BOOT_ORPHAN_SALE: Kind.ORPHAN_SALE,
    EVENT_CLOSE_BOOKING_PENDING: Kind.PENDING_RECORD,
    EVENT_BOOT_BOOKING_RESTORED: Kind.PENDING_RECORD,
}
_EVENTS: Final = frozenset({EVENT_PLACED, EVENT_CLOSE_BOOKED, *_KINDS})

#: Kinds a line of which is matched by ``(symbol, order_id)``, so the id is required of it.
_NEEDS_ORDER_ID: Final = frozenset(
    {Kind.WHOLE_CLOSE, Kind.DEFERRED_BOOKING, Kind.ORPHAN_SALE, Kind.PENDING_RECORD}
)
#: The kinds that CLOSE a position, so a hold duration is read from them.
_CLOSING: Final = frozenset({Kind.WHOLE_CLOSE, Kind.DEFERRED_BOOKING})
#: The kinds that are a booking the frozen census can read.
_FROZEN_VISIBLE: Final = frozenset({Kind.WHOLE_CLOSE, Kind.DEFERRED_BOOKING})


@dataclass(frozen=True)
class Occurrence:
    """One line of an M5o event, read."""

    line_no: int
    event: str
    kind: Kind
    stamp: datetime | None
    symbol: str | None
    order_id: str | None
    filled_at: datetime | None


@dataclass(frozen=True)
class Placement:
    """One ``order_placed`` line, as far as a hold duration needs it."""

    line_no: int
    symbol: str
    entry_bar_time: datetime


@dataclass(frozen=True)
class Anomaly:
    """A line, or a fact about the capture, that the census reports and does not hide."""

    line_no: int | None
    event: str
    reason: str


@dataclass(frozen=True)
class Hold:
    """One closing booking's hold: entry bar to the sale's fill."""

    line_no: int
    symbol: str
    held: timedelta


@dataclass(frozen=True)
class Wait:
    """One deferred booking's wait: the sale's first pending line to its booking."""

    symbol: str
    order_id: str
    waited: timedelta


@dataclass(frozen=True)
class Census:
    """Everything one capture says about M5o's booking paths."""

    lines: int
    by_event: dict[str, int]
    by_kind: dict[Kind, int]
    pending_sales: int
    outstanding: tuple[Occurrence, ...]
    holds: tuple[Hold, ...]
    unheld: tuple[tuple[int, str], ...]
    waits: tuple[Wait, ...]
    anomalies: tuple[Anomaly, ...]
    frozen_bookings: int
    frozen_anomalies: int
    own_bookings: int


def _fields(line: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for key, value in _FIELD_PATTERN.findall(line):
        found.setdefault(key, value)
    return found


def _stamp(line: str) -> datetime | None:
    """The line's own stamp, or ``None`` when it is naive (local time with no zone) or absent."""
    match = _STAMP_PATTERN.match(line)
    if match is None or match.group(7) != "Z":
        return None
    year, month, day, hour, minute, second = (int(part) for part in match.groups()[:6])
    return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)


def _iso(raw: str | None) -> datetime | None:
    """A zoned ISO instant in UTC, or ``None`` when absent, unreadable or naive."""
    if raw is None:
        return None
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return value.astimezone(timezone.utc) if value.tzinfo is not None else None


def _kind_of(event: str, fields: dict[str, str]) -> Kind | None:
    if event == EVENT_CLOSE_BOOKED:
        return Kind.DEFERRED_BOOKING if fields.get(DEFERRED_MARK) == "True" else Kind.WHOLE_CLOSE
    return _KINDS.get(event)


def _order_id(event: str, fields: dict[str, str]) -> str | None:
    key = "sale_order_id" if event == EVENT_BOOT_BOOKING_RESTORED else "order_id"
    value = fields.get(key)
    return value if value else None


def _median(values: Sequence[timedelta]) -> timedelta:
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def census_of(lines: Sequence[str]) -> Census:
    """Read the M5o events out of ``lines``. Never raises on a line it cannot read."""
    occurrences: list[Occurrence] = []
    placements: list[Placement] = []
    anomalies: list[Anomaly] = []
    by_event: dict[str, int] = {}
    for line_no, line in enumerate(lines, start=1):
        found = _EVENT_PATTERN.search(line)
        if found is None or found.group(1) not in _EVENTS:
            continue
        event = found.group(1)
        fields = _fields(line)
        symbol = fields.get("symbol")
        if event == EVENT_PLACED:
            bar = _iso(fields.get("entry_bar_time"))
            if symbol is not None and bar is not None:
                placements.append(Placement(line_no, symbol, bar))
            continue
        kind = _kind_of(event, fields)
        if kind is None:  # pragma: no cover - _EVENTS is built from the same table
            continue
        by_event[event] = by_event.get(event, 0) + 1
        stamp = _stamp(line)
        order_id = _order_id(event, fields)
        occurrence = Occurrence(
            line_no=line_no,
            event=event,
            kind=kind,
            stamp=stamp,
            symbol=symbol,
            order_id=order_id,
            filled_at=_iso(fields.get("filled_at")),
        )
        occurrences.append(occurrence)
        if symbol is None:
            anomalies.append(Anomaly(line_no, event, "missing field symbol"))
        if kind in _NEEDS_ORDER_ID and order_id is None:
            anomalies.append(
                Anomaly(line_no, event, "missing the order id this line is matched by")
            )
        if stamp is None:
            anomalies.append(Anomaly(line_no, event, "the line's stamp is naive or absent"))

    by_kind: dict[Kind, int] = {}
    for occurrence in occurrences:
        by_kind[occurrence.kind] = by_kind.get(occurrence.kind, 0) + 1

    # -- pending records, and which are still outstanding ----------------------------------------
    deferred = [o for o in occurrences if o.kind is Kind.DEFERRED_BOOKING]
    pending = [o for o in occurrences if o.kind is Kind.PENDING_RECORD]
    first_pending: dict[tuple[str, str], Occurrence] = {}
    for record in pending:
        if record.symbol is not None and record.order_id is not None:
            first_pending.setdefault((record.symbol, record.order_id), record)
    outstanding: list[Occurrence] = []
    for key, record in first_pending.items():
        if not any(
            (booking.symbol, booking.order_id) == key and booking.line_no > record.line_no
            for booking in deferred
        ):
            outstanding.append(record)

    waits: list[Wait] = []
    for booking in deferred:
        if booking.symbol is None or booking.order_id is None:
            continue
        owed = first_pending.get((booking.symbol, booking.order_id))
        if owed is None or owed.line_no > booking.line_no:
            anomalies.append(
                Anomaly(
                    booking.line_no,
                    booking.event,
                    "a deferred booking with no pending record before it in this capture",
                )
            )
        elif owed.stamp is not None and booking.stamp is not None:
            waits.append(Wait(booking.symbol, booking.order_id, booking.stamp - owed.stamp))

    # -- one order booked twice ------------------------------------------------------------------
    booked: dict[tuple[str, str], int] = {}
    for occurrence in occurrences:
        if occurrence.kind not in _CLOSING or occurrence.symbol is None:
            continue
        if occurrence.order_id is None:
            continue
        key = (occurrence.symbol, occurrence.order_id)
        if key in booked:
            anomalies.append(
                Anomaly(
                    occurrence.line_no,
                    occurrence.event,
                    f"{key[0]} order {key[1]} is booked twice (first at line {booked[key]})",
                )
            )
        else:
            booked[key] = occurrence.line_no

    # -- hold durations ----------------------------------------------------------------------------
    holds: list[Hold] = []
    unheld: list[tuple[int, str]] = []
    for occurrence in occurrences:
        if occurrence.kind not in _CLOSING:
            continue
        if occurrence.symbol is None:
            continue
        if occurrence.filled_at is None:
            unheld.append((occurrence.line_no, "the booking carries no filled_at"))
            continue
        earlier = [
            p
            for p in placements
            if p.symbol == occurrence.symbol and p.line_no < occurrence.line_no
        ]
        if not earlier:
            unheld.append(
                (
                    occurrence.line_no,
                    f"no order_placed of {occurrence.symbol} on an earlier line of this capture",
                )
            )
            continue
        latest = max(earlier, key=lambda p: p.line_no)
        holds.append(
            Hold(
                occurrence.line_no, occurrence.symbol, occurrence.filled_at - latest.entry_bar_time
            )
        )

    # -- the frozen census, beside this one ----------------------------------------------------
    frozen = parse_capture(lines)
    own_bookings = len(
        {
            (o.symbol, o.order_id)
            for o in occurrences
            if o.kind in _FROZEN_VISIBLE and o.symbol is not None and o.order_id is not None
        }
    )
    if len(frozen.bookings) != own_bookings:
        anomalies.append(
            Anomaly(
                None,
                "frozen census",
                f"the frozen census reads {len(frozen.bookings)} bookings "
                f"(and {len(frozen.anomalies)} anomalies); this tool reads {own_bookings} "
                "whole closes and deferred bookings by distinct order",
            )
        )

    return Census(
        lines=len(lines),
        by_event=dict(sorted(by_event.items())),
        by_kind=by_kind,
        pending_sales=len(first_pending),
        outstanding=tuple(outstanding),
        holds=tuple(holds),
        unheld=tuple(unheld),
        waits=tuple(waits),
        anomalies=tuple(sorted(anomalies, key=lambda a: (a.line_no is None, a.line_no or 0))),
        frozen_bookings=len(frozen.bookings),
        frozen_anomalies=len(frozen.anomalies),
        own_bookings=own_bookings,
    )


def _span(value: timedelta) -> str:
    total = int(value.total_seconds())
    sign = "-" if total < 0 else ""
    days, rest = divmod(abs(total), 86_400)
    hours, rest = divmod(rest, 3_600)
    minutes, seconds = divmod(rest, 60)
    prefix = f"{days}d " if days else ""
    return f"{sign}{prefix}{hours}:{minutes:02d}:{seconds:02d}"


def _stats(values: Sequence[timedelta]) -> str:
    if not values:
        return "none"
    return (
        f"n={len(values)}  min {_span(min(values))}  median {_span(_median(values))}  "
        f"max {_span(max(values))}"
    )


def render(census: Census) -> list[str]:
    """The report's body, with no header: ``main`` and ``h7_daily.py`` each add their own."""
    out: list[str] = []
    out.append(f"lines read : {census.lines}")
    out.append("")
    out.append("== bookings and records by kind ==")
    for kind in Kind:
        out.append(f"  {kind.value:<17}: {census.by_kind.get(kind, 0)}")
    out.append("")
    out.append("== by event (the value the bot logs) ==")
    if not census.by_event:
        out.append("  none")
    for event, count in census.by_event.items():
        out.append(f"  {event:<30}: {count}")
    out.append("")
    out.append("== pending records ==")
    out.append(f"  distinct sales owed to the books : {census.pending_sales}")
    out.append(f"  OUTSTANDING (no deferred booking after the record) : {len(census.outstanding)}")
    for record in census.outstanding:
        stamp = "naive" if record.stamp is None else record.stamp.isoformat()
        out.append(
            f"    line {record.line_no}  {record.symbol}  order {record.order_id}  "
            f"{record.event}  {stamp}"
        )
    out.append(
        f"  pending wait, record to deferred booking : {_stats([w.waited for w in census.waits])}"
    )
    out.append("")
    out.append("== hold duration (entry bar to the sale's fill, closing bookings only) ==")
    out.append(f"  {_stats([h.held for h in census.holds])}")
    out.append(f"  closing bookings with no hold figure : {len(census.unheld)}")
    for line_no, reason in census.unheld:
        out.append(f"    line {line_no}: {reason}")
    out.append("")
    out.append("== the frozen census beside this one ==")
    out.append(
        f"  scripts/trade_census.py reads {census.frozen_bookings} bookings and "
        f"{census.frozen_anomalies} anomalies; this tool reads {census.own_bookings} "
        "whole closes and deferred bookings by distinct order"
    )
    out.append("")
    out.append(f"== anomalies : {len(census.anomalies)} ==")
    for anomaly in census.anomalies:
        where = "capture" if anomaly.line_no is None else f"line {anomaly.line_no}"
        out.append(f"  {where}  {anomaly.event}: {anomaly.reason}")
    return out


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="m5o_census.py",
        description="Census the M5o booking paths in a frozen capture. Never reads the live log.",
    )
    parser.add_argument("capture", type=Path, help="a frozen copy of the log, never logs/")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    capture: Path = args.capture
    try:
        reject_live_log(capture)
    except CaptureRefusedError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return _REFUSED_EXIT
    digest = digest_of(capture)
    lines = capture.read_text(encoding="utf-8", errors="replace").splitlines()
    census = census_of(lines)
    print(f"m5o_census  capture {capture}")
    print(f"capture sha256 : {digest}")
    for line in render(census):
        print(line)
    return _ANOMALY_EXIT if census.anomalies else 0


if __name__ == "__main__":
    sys.exit(main())
