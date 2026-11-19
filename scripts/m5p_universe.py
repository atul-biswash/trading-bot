#!/usr/bin/env python
"""M5p's universe: P173's rule D1 applied to the archive listing and the 1d quote-volume column.

Usage:
    python scripts/m5p_universe.py candidates --listing docs/research/m5p/LISTING.json
    python scripts/m5p_universe.py build --listing docs/research/m5p/LISTING.json \
        --root data/m5p_window --out docs/research/m5p/UNIVERSE.json

D1, verbatim from P173: *"Binance USDT spot pairs listed before 2019-10-01, excluding
stablecoins, fiat-pegged, wrapped and leveraged tokens; the top 15 by mean daily quote volume
over 2019-10-01 to 2020-01-01. Fixed by this rule before any return is read; a pair stays in
the test until its data ends."*

**IT READS NO PRICE COLUMN.** The only archive columns this module touches are ``open_time``
and ``quote_asset_volume``, through ``m5p_archive.read_columns``, which refuses every other
index in code. A test feeds rows whose every other field is the string ``PRICE``.

**IT IS OFFLINE.** ``build`` reads zips already kept under ``--root`` (fetched by
``scripts/m5p_archive.py fetch``), re-verifies each against its ``.CHECKSUM`` and makes no
request. ``candidates`` reads the listing alone and prints symbol names and exclusion classes.

**THE READINGS THE RULE NEEDED** (``docs/M5P_CHARTER_DRAFT.md`` section 5, each the owner's to
overrule): a pair is listed before 2019-10-01 if its first monthly 1d archive is a month before
2019-10 (R1); the mean daily quote volume is the sum over the 92 calendar days of the window
divided by 92, a day with no bar counting as zero (R2), and the mean over the days that have a
bar is computed beside it as a sensitivity and reported as whether the top 15 differ; and the
exclusions are the base-asset tables below (R3), frozen against the candidate names and before
any volume was read. A base asset in no table is included. Ties break by symbol.

**THE LISTING DATE** of a universe pair is the UTC date of the first ``open_time`` in its first
month's archive, so ``build`` needs that one zip for each of the 15 and says which are missing
before it writes anything.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any, Final, TextIO

from download_data import write_atomic
from m5p_archive import (
    DAY_MS,
    QUOTE_ASSET_VOLUME,
    ArchiveToolError,
    month_bounds_ms,
    month_range,
    open_time_ms,
    read_columns,
    zip_path,
)

from trading_bot.data.historical import parse_checksum, verify_zip

QUOTE: Final = "USDT"
LISTED_BEFORE: Final = "2019-10"
WINDOW_FIRST_MONTH: Final = "2019-10"
WINDOW_LAST_MONTH: Final = "2019-12"
WINDOW_MONTHS: Final = month_range(WINDOW_FIRST_MONTH, WINDOW_LAST_MONTH)
WINDOW_START_MS: Final = month_bounds_ms(WINDOW_FIRST_MONTH)[0]
WINDOW_END_MS: Final = month_bounds_ms(WINDOW_LAST_MONTH)[1]
WINDOW_DAYS: Final = (WINDOW_END_MS - WINDOW_START_MS) // DAY_MS
TOP: Final = 15
NEXT_SHOWN: Final = 5

STABLECOINS: Final = frozenset(
    {
        "AEUR", "BUSD", "DAI", "EURI", "EURS", "FDUSD", "GUSD", "HUSD", "PAX", "PYUSD",
        "SUSD", "TUSD", "USDC", "USDD", "USDE", "USDP", "USDS", "USDSB", "UST", "USTC", "VAI",
    }
)  # fmt: skip
FIAT_PEGGED: Final = frozenset(
    {
        "ARS", "AUD", "BIDR", "BRL", "BVND", "COP", "CZK", "EUR", "GBP", "IDR", "JPY", "MXN",
        "NGN", "PLN", "RON", "RUB", "TRY", "UAH", "ZAR",
    }
)  # fmt: skip
WRAPPED: Final = frozenset(
    {"BETH", "BTCB", "RENBTC", "STETH", "WBETH", "WBNB", "WBTC", "WETH", "WSTETH"}
)
LEVERAGED_SUFFIXES: Final = ("UP", "DOWN", "BULL", "BEAR")

_VOLUME: Final = re.compile(r"\d+(\.\d+)?")
_EIGHT_PLACES: Final = Decimal("0.00000001")


class UniverseError(Exception):
    """The listing or the archives do not support the rule as written."""


def base_of(symbol: str) -> str:
    """The base asset of a ``QUOTE``-quoted symbol."""
    if not symbol.endswith(QUOTE) or len(symbol) == len(QUOTE):
        raise UniverseError(f"not a {QUOTE} symbol: {symbol!r}")
    return symbol[: -len(QUOTE)]


def exclusion(base: str, all_bases: frozenset[str]) -> str | None:
    """The class of token the rule excludes ``base`` as, or ``None``.

    A leveraged token is a base ending in UP, DOWN, BULL or BEAR whose stem is itself a base
    of some listed USDT symbol; a base that merely ends in those letters is not one.
    """
    if base in STABLECOINS:
        return "stablecoin"
    if base in FIAT_PEGGED:
        return "fiat-pegged"
    if base in WRAPPED:
        return "wrapped"
    for suffix in LEVERAGED_SUFFIXES:
        stem = base[: -len(suffix)]
        if base.endswith(suffix) and stem and stem in all_bases:
            return "leveraged"
    return None


@dataclass(frozen=True)
class Candidate:
    symbol: str
    base: str
    first: str
    last: str
    contiguous: bool
    excluded: str | None


def candidates(listing: Mapping[str, Any]) -> list[Candidate]:
    """Every symbol whose first 1d archive month is before ``LISTED_BEFORE``, with its class."""
    series: Mapping[str, Mapping[str, Any]] = listing["series"]
    all_bases = frozenset(base_of(symbol) for symbol in series if symbol.endswith(QUOTE))
    found = []
    for symbol in sorted(series):
        span = series[symbol]
        if not symbol.endswith(QUOTE) or not span["first"] < LISTED_BEFORE:
            continue
        base = base_of(symbol)
        found.append(
            Candidate(
                symbol,
                base,
                span["first"],
                span["last"],
                bool(span["contiguous"]),
                exclusion(base, all_bases),
            )
        )
    return found


def _read_verified(root: Path, symbol: str, month: str) -> bytes | None:
    """The month's zip bytes, verified against its ``.CHECKSUM``, or ``None`` if not on disk."""
    path = zip_path(root, symbol, month)
    if not path.is_file():
        return None
    sum_path = path.with_name(path.name + ".CHECKSUM")
    if not sum_path.is_file():
        raise UniverseError(f"{path.name} has no .CHECKSUM beside it")
    digest = parse_checksum(sum_path.read_text(encoding="utf-8"), path.name)
    data = path.read_bytes()
    verify_zip(data, digest)
    return data


def window_volumes(root: Path, candidate: Candidate) -> tuple[dict[int, Decimal], list[str]]:
    """The quote volume of each day of the window that has a bar, and any window month missing.

    A month the listing places inside the series and the disk lacks is an error for a
    contiguous series; for a non-contiguous one it is a month the archive does not hold, and
    is returned so the output can say so.
    """
    volumes: dict[int, Decimal] = {}
    missing: list[str] = []
    for month in WINDOW_MONTHS:
        if not candidate.first <= month <= candidate.last:
            continue
        data = _read_verified(root, candidate.symbol, month)
        if data is None:
            if candidate.contiguous:
                raise UniverseError(f"{candidate.symbol} {month} is listed and is not on disk")
            missing.append(month)
            continue
        for raw_time, raw_volume in read_columns(data, (0, QUOTE_ASSET_VOLUME)):
            moment = open_time_ms(raw_time)
            if not WINDOW_START_MS <= moment < WINDOW_END_MS or moment % DAY_MS:
                raise UniverseError(f"{candidate.symbol} {month}: open_time {moment} off the grid")
            if _VOLUME.fullmatch(raw_volume) is None:
                raise UniverseError(f"{candidate.symbol} {month}: quote volume {raw_volume!r}")
            if moment in volumes:
                raise UniverseError(f"{candidate.symbol} {month}: day {moment} appears twice")
            volumes[moment] = Decimal(raw_volume)
    return volumes, missing


@dataclass(frozen=True)
class Scored:
    candidate: Candidate
    total: Decimal
    days: int
    missing_months: tuple[str, ...]

    @property
    def mean_92(self) -> Decimal:
        return self.total / WINDOW_DAYS

    @property
    def mean_present(self) -> Decimal:
        return self.total / self.days if self.days else Decimal(0)


def rank(scored: Sequence[Scored]) -> list[Scored]:
    """Highest 92-day mean first; ties by symbol."""
    return sorted(scored, key=lambda item: (-item.total, item.candidate.symbol))


def rank_present(scored: Sequence[Scored]) -> list[Scored]:
    """The sensitivity ranking: highest mean over the days that have a bar first; ties by symbol."""
    return sorted(scored, key=lambda item: (-item.mean_present, item.candidate.symbol))


def listing_date(root: Path, candidate: Candidate) -> str:
    """The UTC date of the first ``open_time`` of the pair's first month's archive."""
    data = _read_verified(root, candidate.symbol, candidate.first)
    if data is None:
        raise UniverseError(f"{candidate.symbol} {candidate.first} is not on disk")
    first = min(open_time_ms(row[0]) for row in read_columns(data, (0,)))
    return datetime.fromtimestamp(first // 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def _eight(value: Decimal) -> str:
    return str(value.quantize(_EIGHT_PLACES, rounding=ROUND_HALF_EVEN))


def _score(root: Path, pool: Sequence[Candidate]) -> list[Scored]:
    scored = []
    for candidate in pool:
        volumes, missing = window_volumes(root, candidate)
        scored.append(
            Scored(candidate, sum(volumes.values(), Decimal(0)), len(volumes), tuple(missing))
        )
    return scored


def missing_first_months(root: Path, top: Sequence[Scored]) -> list[str]:
    """The symbols among ``top`` whose first month's zip is not on disk."""
    return [
        item.candidate.symbol
        for item in top
        if not zip_path(root, item.candidate.symbol, item.candidate.first).is_file()
    ]


def build(listing: Mapping[str, Any], root: Path, listing_sha256: str) -> dict[str, Any]:
    """The universe record. Raises ``UniverseError`` if a top-15 first-month zip is missing."""
    pool = candidates(listing)
    excluded = {c.symbol: c.excluded for c in pool if c.excluded is not None}
    eligible = [c for c in pool if c.excluded is None]
    scored = _score(root, eligible)
    ranked = rank(scored)
    top = ranked[:TOP]
    absent = missing_first_months(root, top)
    if absent:
        raise UniverseError(f"first-month zips missing for the top {TOP}: {absent}")
    by_present = [item.candidate.symbol for item in rank_present(scored)[:TOP]]
    universe: list[dict[str, Any]] = []
    for position, item in enumerate(top, start=1):
        candidate = item.candidate
        universe.append(
            {
                "rank": position,
                "symbol": candidate.symbol,
                "listing_date": listing_date(root, candidate),
                "listing_month": candidate.first,
                "last_archive_month": candidate.last,
                "mean_daily_quote_volume": _eight(item.mean_92),
                "total_quote_volume": str(item.total),
                "days_with_bar_in_window": item.days,
                "window_months_missing": list(item.missing_months),
            }
        )
    following = [
        {
            "rank": position,
            "symbol": item.candidate.symbol,
            "mean_daily_quote_volume": _eight(item.mean_92),
        }
        for position, item in enumerate(ranked[TOP : TOP + NEXT_SHOWN], start=TOP + 1)
    ]
    return {
        "rule": "D1 of P173; readings R1 to R3 of docs/M5P_CHARTER_DRAFT.md section 5",
        "listing_sha256": listing_sha256,
        "window": {
            "start": "2019-10-01",
            "end_exclusive": "2020-01-01",
            "days": WINDOW_DAYS,
        },
        "quote_asset": QUOTE,
        "candidates": len(pool),
        "excluded": excluded,
        "ranked_pool": len(eligible),
        "universe": universe,
        "next_in_rank": following,
        "sensitivity_present_day_mean_same_set": sorted(by_present)
        == sorted(entry["symbol"] for entry in universe),
        "sensitivity_present_day_mean_top": by_present,
    }


def render(record: Mapping[str, Any]) -> str:
    return json.dumps(record, sort_keys=True, indent=1) + "\n"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    commands = parser.add_subparsers(dest="command", required=True)
    names = commands.add_parser("candidates", help="print the candidates and exclusion classes")
    names.add_argument("--listing", required=True)
    build_cmd = commands.add_parser("build", help="rank the volumes and write the universe")
    build_cmd.add_argument("--listing", required=True)
    build_cmd.add_argument("--root", required=True)
    build_cmd.add_argument("--out", required=True)
    return parser


def run(argv: Sequence[str], *, out: TextIO = sys.stdout) -> int:
    """0 on success, 3 if a first-month zip is missing (nothing written), 1 on any other refusal."""
    args = _parser().parse_args(argv)
    raw = Path(args.listing).read_bytes()
    listing = json.loads(raw.decode("ascii"))
    if args.command == "candidates":
        pool = candidates(listing)
        for candidate in pool:
            print(
                f"{candidate.symbol} {candidate.first}..{candidate.last}"
                + (f" EXCLUDED {candidate.excluded}" if candidate.excluded else ""),
                file=out,
            )
        print(
            f"candidates {len(pool)}, excluded {sum(1 for c in pool if c.excluded)}, "
            f"eligible {sum(1 for c in pool if not c.excluded)}",
            file=out,
        )
        return 0
    root = Path(args.root)
    try:
        record = build(listing, root, hashlib.sha256(raw).hexdigest())
    except (UniverseError, ArchiveToolError) as exc:
        print(f"refused: {exc}", file=out)
        return 3 if "first-month zips missing" in str(exc) else 1
    text = render(record)
    write_atomic(Path(args.out), text.encode("ascii"))
    print(
        f"universe {len(record['universe'])} of {record['ranked_pool']} eligible; "
        f"same set by the present-day mean: {record['sensitivity_present_day_mean_same_set']}; "
        f"wrote {args.out}, sha256 {hashlib.sha256(text.encode('ascii')).hexdigest()}",
        file=out,
    )
    return 0


def main() -> None:
    sys.exit(run(sys.argv[1:]))


if __name__ == "__main__":
    main()
