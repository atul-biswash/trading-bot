#!/usr/bin/env python
"""M5p's archive tool: list, fetch and verify the 1d monthly kline archive, and read no price.

Usage:
    python scripts/m5p_archive.py list --out docs/research/m5p/LISTING.json
    python scripts/m5p_archive.py fetch --root data/m5p --symbols BTCUSDT ETHUSDT \
        --from 2019-07 --through 2026-10
    python scripts/m5p_archive.py report --root data/m5p

**EVERY REQUEST IS AN UNKEYED GET TO THE PUBLIC ARCHIVE.** The listing is asked of the bucket
behind ``data.binance.vision`` and a file of ``data.binance.vision`` itself, the two hosts
``scripts/download_data.py`` already allows; this script reuses that module's fetcher, its
retries, its listing walk and its ``obtain``, which verifies a zip against its published
``.CHECKSUM`` BEFORE writing a byte. There is no key, no venue endpoint and no Testnet path.

**IT READS NO PRICE COLUMN, AND THE REFUSAL IS IN CODE.** A 1d archive row has twelve fields.
:func:`read_columns` returns only the fields at the indexes it is asked for and refuses any
index outside :data:`ALLOWED_COLUMNS`, which holds ``open_time`` (0) and ``quote_asset_volume``
(7). The manifest builder asks for index 0 alone. So no open, high, low, close or base volume
is parsed, hashed into a figure or printed anywhere in this module, and what the commands
print is counts, months and gaps (P173's halt: no return or price change of any pair).

**THE STORE IS NEW AND SEPARATE.** ``--root`` is not ``data/historical``; zips are kept at
``<root>/_zips/<SYMBOL>/1d/`` with their ``.CHECKSUM`` files, and ``<root>/MANIFEST_1d.jsonl``
holds one line per zip: its size, its SHA-256 (equal to the published one, or the zip would
not have been written), its row count, its first and last ``open_time`` in milliseconds, and
how many rows are off the UTC day grid or outside the file's month. The manifest is rebuilt
from the zips on disk, each re-verified against its ``.CHECKSUM``, so it never describes a
file that is not there.

**A GAP IS REPORTED, NEVER FILLED.** ``report`` prints per series the months missing between
its first and last file and the days missing between its first and last bar, as counts. A
delisted series simply ends; its end is not a gap.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sys
import time
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from itertools import pairwise
from pathlib import Path
from typing import Any, Final, TextIO

from download_data import (
    _NEXT_MARKER,
    _TRUNCATED,
    LISTING_BASE,
    DownloadError,
    Fetcher,
    fetch_url,
    list_months,
    obtain,
    with_retries,
    write_atomic,
)

from trading_bot.data.historical import HistoricalDataError, parse_checksum, verify_zip

INTERVAL: Final = "1d"
DAY_MS: Final = 86_400_000
FIELDS: Final = 12
OPEN_TIME: Final = 0
QUOTE_ASSET_VOLUME: Final = 7
ALLOWED_COLUMNS: Final = (OPEN_TIME, QUOTE_ASSET_VOLUME)
KLINES_PREFIX: Final = "data/spot/monthly/klines/"
MANIFEST_NAME: Final = "MANIFEST_1d.jsonl"
ZIP_DIR: Final = "_zips"
DEFAULT_LISTING: Final = "docs/research/m5p/LISTING.json"
PACE_S: Final = 0.05

_MAX_MEMBER_BYTES: Final = 50_000_000
_SYMBOL_PREFIX: Final = re.compile(
    r"<Prefix>" + re.escape(KLINES_PREFIX) + r"([A-Z0-9]+)/</Prefix>"
)
_MONTH: Final = re.compile(r"(\d{4})-(0[1-9]|1[0-2])")
_DIGITS: Final = re.compile(r"\d+")
_SYMBOL: Final = re.compile(r"[A-Z0-9]{5,20}")


class ArchiveToolError(Exception):
    """An archive file or an argument is not what this tool accepts."""


def _month_index(month: str) -> int:
    found = _MONTH.fullmatch(month)
    if found is None:
        raise ArchiveToolError(f"not a month, YYYY-MM: {month!r}")
    return int(found.group(1)) * 12 + int(found.group(2)) - 1


def _month_name(index: int) -> str:
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def month_range(first: str, last: str) -> tuple[str, ...]:
    """Every month from ``first`` to ``last`` inclusive; empty if ``last`` precedes ``first``."""
    return tuple(_month_name(i) for i in range(_month_index(first), _month_index(last) + 1))


def month_bounds_ms(month: str) -> tuple[int, int]:
    """The UTC millisecond span ``[start, end)`` of a month."""
    index = _month_index(month)
    following = _month_name(index + 1)
    start = datetime(index // 12, index % 12 + 1, 1, tzinfo=timezone.utc)
    end = datetime(int(following[:4]), int(following[5:]), 1, tzinfo=timezone.utc)
    return int(start.timestamp()) * 1000, int(end.timestamp()) * 1000


def open_time_ms(raw: str) -> int:
    """An ``open_time`` in milliseconds: 13 digits are milliseconds, 16 are microseconds."""
    if _DIGITS.fullmatch(raw) is None:
        raise ArchiveToolError(f"open_time is not an integer: {raw!r}")
    if len(raw) == 13:
        return int(raw)
    if len(raw) == 16:
        if raw[-3:] != "000":
            raise ArchiveToolError(f"open_time is not a whole millisecond: {raw!r}")
        return int(raw) // 1000
    raise ArchiveToolError(f"open_time has {len(raw)} digits, neither 13 (ms) nor 16 (us)")


def read_columns(data: bytes, indexes: Sequence[int]) -> tuple[tuple[str, ...], ...]:
    """The fields at ``indexes`` of every row of a one-file zip, as the archive wrote them.

    Only an index in :data:`ALLOWED_COLUMNS` is accepted; any other raises before the zip is
    opened, which is what keeps every price column unread. A row must have twelve fields.
    """
    refused = [index for index in indexes if index not in ALLOWED_COLUMNS]
    if refused:
        raise ArchiveToolError(
            f"column {refused} is not allowed: only {list(ALLOWED_COLUMNS)} may be read"
        )
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ArchiveToolError(f"not a zip: {exc}") from exc
    with archive:
        members = archive.infolist()
        if len(members) != 1:
            raise ArchiveToolError(f"a zip holds one file, this one holds {len(members)}")
        if members[0].file_size > _MAX_MEMBER_BYTES:
            raise ArchiveToolError(f"the file inside is {members[0].file_size} bytes")
        text = archive.read(members[0]).decode("utf-8")
    rows: list[tuple[str, ...]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        fields = line.split(",")
        if len(fields) != FIELDS:
            raise ArchiveToolError(f"line {number}: {len(fields)} fields, not {FIELDS}")
        rows.append(tuple(fields[index] for index in indexes))
    if not rows:
        raise ArchiveToolError("the archive holds no rows")
    return tuple(rows)


def read_open_times(data: bytes) -> tuple[int, ...]:
    """Every row's ``open_time`` in milliseconds, strictly increasing; reads column 0 only."""
    times = tuple(open_time_ms(row[0]) for row in read_columns(data, (OPEN_TIME,)))
    for earlier, later in pairwise(times):
        if later <= earlier:
            raise ArchiveToolError(f"open_time does not increase: {earlier} then {later}")
    return times


def paced(
    fetcher: Fetcher, *, delay: float = PACE_S, sleep: Callable[[float], None] = time.sleep
) -> Fetcher:
    """Wait ``delay`` seconds before each request, so the listing walk is not a burst."""

    def fetch(url: str) -> bytes:
        sleep(delay)
        return fetcher(url)

    return fetch


def list_symbols(fetcher: Fetcher) -> tuple[str, ...]:
    """Every symbol the spot monthly kline archive holds a directory for, following the pages."""
    symbols: set[str] = set()
    marker = ""
    while True:
        url = f"{LISTING_BASE}?delimiter=/&prefix={KLINES_PREFIX}" + (
            f"&marker={marker}" if marker else ""
        )
        page = fetcher(url).decode("utf-8")
        symbols.update(_SYMBOL_PREFIX.findall(page))
        if _TRUNCATED.search(page) is None:
            return tuple(sorted(symbols))
        following = _NEXT_MARKER.search(page)
        marker = following.group(1) if following is not None else ""
        if not marker:
            raise DownloadError("a truncated symbol listing names no next page", retryable=False)


@dataclass(frozen=True)
class Span:
    """What the listing says of one symbol's 1d archive: its first and last month."""

    first: str
    last: str
    months: int
    contiguous: bool


def span_of(months: Sequence[str]) -> Span:
    """The first month, last month, count and continuity of a non-empty month list."""
    if not months:
        raise ArchiveToolError("a span needs at least one month")
    ordered = sorted(set(months))
    return Span(
        ordered[0],
        ordered[-1],
        len(ordered),
        len(ordered) == len(month_range(ordered[0], ordered[-1])),
    )


def render_listing(record: dict[str, Any]) -> str:
    """The listing as JSON with one line per top-level key and one line per symbol.

    ``indent=1`` writes a line per field, which makes the record four times as long as it is
    wide and too long for one reviewable commit; this layout is the same data, keys sorted.
    """
    series = record["series"]
    others = {key: value for key, value in sorted(record.items()) if key != "series"}
    lines = ["{"]
    lines += [f'"{key}": {json.dumps(value, sort_keys=True)},' for key, value in others.items()]
    lines.append('"series": {')
    names = sorted(series)
    for position, name in enumerate(names):
        comma = "," if position < len(names) - 1 else ""
        lines.append(f'"{name}": {json.dumps(series[name], sort_keys=True)}{comma}')
    lines += ["}", "}"]
    return "\n".join(lines) + "\n"


def build_listing(
    fetcher: Fetcher, *, quote: str = "USDT", taken_at: datetime | None = None
) -> dict[str, Any]:
    """The listing record: every ``quote``-quoted symbol with a 1d archive, and its span.

    A symbol whose 1d directory lists no month is counted in ``without_1d`` and not spanned.
    """
    everything = list_symbols(fetcher)
    quoted = [symbol for symbol in everything if symbol.endswith(quote)]
    series: dict[str, dict[str, Any]] = {}
    without: list[str] = []
    for symbol in quoted:
        months = list_months(fetcher, symbol, INTERVAL)
        if not months:
            without.append(symbol)
            continue
        series[symbol] = asdict(span_of(months))
    moment = taken_at if taken_at is not None else datetime.now(timezone.utc)
    return {
        "source": f"{LISTING_BASE}?delimiter=/&prefix={KLINES_PREFIX}",
        "taken_at_utc": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "interval": INTERVAL,
        "quote": quote,
        "symbols_total": len(everything),
        "quoted_total": len(quoted),
        "quoted_without_1d": without,
        "series": series,
    }


@dataclass(frozen=True)
class ManifestEntry:
    """One verified zip: its size, digest, row count, first and last bar, and two grid counts."""

    symbol: str
    month: str
    bytes: int
    sha256: str
    rows: int
    first_open_ms: int
    last_open_ms: int
    off_grid: int
    outside_month: int


def describe_zip(symbol: str, month: str, data: bytes, sha256: str) -> ManifestEntry:
    """A manifest line for a verified zip, from its ``open_time`` column alone."""
    times = read_open_times(data)
    start, end = month_bounds_ms(month)
    return ManifestEntry(
        symbol=symbol,
        month=month,
        bytes=len(data),
        sha256=sha256,
        rows=len(times),
        first_open_ms=times[0],
        last_open_ms=times[-1],
        off_grid=sum(1 for t in times if t % DAY_MS),
        outside_month=sum(1 for t in times if not start <= t < end),
    )


def manifest_line(entry: ManifestEntry) -> str:
    return json.dumps(asdict(entry), sort_keys=True, separators=(",", ":"))


def zip_path(root: Path, symbol: str, month: str) -> Path:
    return root / ZIP_DIR / symbol / INTERVAL / f"{symbol}-{INTERVAL}-{month}.zip"


def _on_disk(root: Path) -> list[tuple[str, str]]:
    """Every ``(symbol, month)`` whose zip is kept under ``root``, in sorted order."""
    found: list[tuple[str, str]] = []
    base = root / ZIP_DIR
    if not base.is_dir():
        return found
    for series in sorted(path for path in base.iterdir() if path.is_dir()):
        wanted = re.compile(re.escape(f"{series.name}-{INTERVAL}-") + r"(\d{4}-\d{2})\.zip")
        directory = series / INTERVAL
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.zip")):
            match = wanted.fullmatch(path.name)
            if match is not None:
                found.append((series.name, match.group(1)))
    return found


def build_manifest(root: Path) -> list[ManifestEntry]:
    """Every zip under ``root``, re-verified against its ``.CHECKSUM`` and described."""
    entries: list[ManifestEntry] = []
    for symbol, month in _on_disk(root):
        path = zip_path(root, symbol, month)
        sum_path = path.with_name(path.name + ".CHECKSUM")
        if not sum_path.is_file():
            raise ArchiveToolError(f"{path.name} has no .CHECKSUM file beside it")
        digest = parse_checksum(sum_path.read_text(encoding="utf-8"), path.name)
        data = path.read_bytes()
        verify_zip(data, digest)
        entries.append(describe_zip(symbol, month, data, digest))
    return entries


def write_manifest(root: Path, entries: Sequence[ManifestEntry]) -> str:
    """Write ``MANIFEST_1d.jsonl`` and return its SHA-256."""
    text = "".join(manifest_line(entry) + "\n" for entry in entries)
    write_atomic(root / MANIFEST_NAME, text.encode("ascii"))
    return hashlib.sha256(text.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class SeriesCoverage:
    symbol: str
    files: int
    first_month: str
    last_month: str
    missing_months: tuple[str, ...]
    rows: int
    missing_days: int
    off_grid: int
    outside_month: int


def coverage(entries: Sequence[ManifestEntry]) -> list[SeriesCoverage]:
    """Per series, the months missing between its first and last file and the days missing
    between its first and last bar. A delisted series ends; its end is not counted."""
    by_symbol: dict[str, list[ManifestEntry]] = {}
    for entry in entries:
        by_symbol.setdefault(entry.symbol, []).append(entry)
    result: list[SeriesCoverage] = []
    for symbol in sorted(by_symbol):
        group = sorted(by_symbol[symbol], key=lambda entry: entry.month)
        months = {entry.month for entry in group}
        span = month_range(group[0].month, group[-1].month)
        rows = sum(entry.rows for entry in group)
        bars = (group[-1].last_open_ms - group[0].first_open_ms) // DAY_MS + 1
        result.append(
            SeriesCoverage(
                symbol=symbol,
                files=len(group),
                first_month=group[0].month,
                last_month=group[-1].month,
                missing_months=tuple(month for month in span if month not in months),
                rows=rows,
                missing_days=bars - rows,
                off_grid=sum(entry.off_grid for entry in group),
                outside_month=sum(entry.outside_month for entry in group),
            )
        )
    return result


def print_coverage(report: Sequence[SeriesCoverage], out: TextIO) -> None:
    """Counts only: files, months missing, days missing, off-grid and outside-month rows."""
    for item in report:
        print(
            f"{item.symbol} {item.first_month}..{item.last_month}: files {item.files}, "
            f"rows {item.rows}, missing months {len(item.missing_months)}"
            + (f" {list(item.missing_months)}" if item.missing_months else "")
            + f", missing days {item.missing_days}, off-grid {item.off_grid}, "
            f"outside month {item.outside_month}",
            file=out,
        )
    print(
        f"series {len(report)}, files {sum(item.files for item in report)}, "
        f"missing months {sum(len(item.missing_months) for item in report)}, "
        f"missing days {sum(item.missing_days for item in report)}, "
        f"off-grid {sum(item.off_grid for item in report)}, "
        f"outside month {sum(item.outside_month for item in report)}",
        file=out,
    )


@dataclass
class FetchResult:
    symbol: str
    listed: int = 0
    fetched: int = 0
    reused: int = 0
    failed: dict[str, str] = field(default_factory=dict)
    note: str = ""

    @property
    def ok(self) -> bool:
        return not self.failed and not self.note


def fetch_series(
    fetcher: Fetcher, root: Path, symbol: str, first: str, through: str, *, out: TextIO
) -> FetchResult:
    """Fetch and verify every listed month of ``symbol`` from ``first`` to ``through``."""
    result = FetchResult(symbol)
    failed = result.failed
    try:
        listed = [m for m in list_months(fetcher, symbol, INTERVAL) if first <= m <= through]
    except DownloadError as exc:
        result.note = f"listing failed: {exc}"
        return result
    result.listed = len(listed)
    if not listed:
        result.note = f"the archive lists no month of {symbol} from {first} through {through}"
        return result
    for month in listed:
        try:
            _data, _digest, fetched = obtain(fetcher, root, symbol, INTERVAL, month)
        except (DownloadError, HistoricalDataError, UnicodeDecodeError, OSError) as exc:
            failed[month] = f"{type(exc).__name__}: {exc}"
            print(f"FAILED {symbol} {month}: {failed[month]}", file=out)
            continue
        if fetched:
            result.fetched += 1
        else:
            result.reused += 1
    return result


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list", help="list the USDT symbols and their 1d spans")
    listing.add_argument("--out", default=DEFAULT_LISTING)
    fetch = commands.add_parser("fetch", help="fetch and verify 1d zips into a store")
    fetch.add_argument("--root", required=True)
    fetch.add_argument("--symbols", nargs="+", required=True)
    fetch.add_argument("--from", dest="first", required=True, help="first month, YYYY-MM")
    fetch.add_argument("--through", required=True, help="last month, YYYY-MM")
    report = commands.add_parser("report", help="re-verify a store offline and print its gaps")
    report.add_argument("--root", required=True)
    return parser


def run(argv: Sequence[str], *, fetcher: Fetcher | None = None, out: TextIO = sys.stdout) -> int:
    """0 on success, 1 if any month failed, 2 if the arguments are refused."""
    args = _parser().parse_args(argv)
    fetch = fetcher if fetcher is not None else with_retries(paced(fetch_url))
    if args.command == "list":
        record = build_listing(fetch)
        text = render_listing(record)
        write_atomic(Path(args.out), text.encode("ascii"))
        print(
            f"symbols {record['symbols_total']}, USDT-quoted {record['quoted_total']}, "
            f"with a 1d archive {len(record['series'])}, without {len(record['quoted_without_1d'])}"
            f"; wrote {args.out}, sha256 {hashlib.sha256(text.encode('ascii')).hexdigest()}",
            file=out,
        )
        return 0
    root = Path(args.root)
    if args.command == "report":
        entries = build_manifest(root)
        print_coverage(coverage(entries), out)
        return 0
    try:
        _month_index(args.first)
        _month_index(args.through)
    except ArchiveToolError as exc:
        print(f"refused: {exc}", file=out)
        return 2
    bad = [symbol for symbol in args.symbols if _SYMBOL.fullmatch(symbol) is None]
    if bad:
        print(f"refused: not symbols: {bad}", file=out)
        return 2
    results = [
        fetch_series(fetch, root, symbol, args.first, args.through, out=out)
        for symbol in args.symbols
    ]
    entries = build_manifest(root)
    digest = write_manifest(root, entries)
    for item in results:
        print(
            f"{item.symbol}: listed {item.listed}, fetched {item.fetched}, reused {item.reused}, "
            f"failed {len(item.failed)}" + (f", {item.note}" if item.note else ""),
            file=out,
        )
    print_coverage(coverage(entries), out)
    print(f"manifest {len(entries)} files, sha256 {digest}", file=out)
    return 0 if all(item.ok for item in results) else 1


def main() -> None:
    sys.exit(run(sys.argv[1:]))


if __name__ == "__main__":
    main()
