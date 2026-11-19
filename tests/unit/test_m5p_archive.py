"""``scripts/m5p_archive.py``: the 1d archive tool, on fixtures. Nothing here opens a socket or reads a
recorded bar: every request goes through a scripted fetcher, and every archive row is built here.

**The price rule is pinned two ways.** ``read_columns`` refuses every index outside ``(0, 7)`` before it
opens the zip, and every fixture row carries the poison string ``PRICE`` in each field the tool must not
read, so a tool that parsed an open, a high, a low, a close, a base volume, a close time or any of the four
trailing fields would raise on the first row.
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import m5p_archive as arc
from download_data import LISTING_BASE, DownloadError, month_url

from trading_bot.data.historical import ChecksumMismatchError

POISON = "PRICE"
DAY = 86_400_000


def _ms(year: int, month: int, day: int = 1) -> int:
    return int(datetime(year, month, day, tzinfo=timezone.utc).timestamp()) * 1000


def _row(open_ms: int, quote_volume: str = "12.5", *, unit: int = 1) -> str:
    fields = [POISON] * 12
    fields[0] = str(open_ms * unit)
    fields[7] = quote_volume
    return ",".join(fields)


def _zip(rows: list[str], name: str = "X.csv") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, "\n".join(rows) + "\n")
    return buffer.getvalue()


def _month_zip(year: int, month: int, days: int, *, skip: tuple[int, ...] = ()) -> bytes:
    start = _ms(year, month)
    return _zip([_row(start + d * DAY) for d in range(days) if d not in skip])


class Scripted:
    """A fetcher over a dict of url -> body; any other URL is a test bug."""

    def __init__(self, pages: dict[str, bytes]) -> None:
        self.pages = pages
        self.requests: list[str] = []

    def __call__(self, url: str) -> bytes:
        self.requests.append(url)
        if url not in self.pages:
            raise DownloadError(f"unscripted: {url}", retryable=False)
        return self.pages[url]


def _listing_page(prefix_keys: list[str], *, truncated: bool = False, marker: str = "") -> bytes:
    body = "".join(f"<Contents><Key>{key}</Key></Contents>" for key in prefix_keys)
    tail = f"<NextMarker>{marker}</NextMarker>" if marker else ""
    flag = "true" if truncated else "false"
    return f"<ListBucketResult><IsTruncated>{flag}</IsTruncated>{tail}{body}</ListBucketResult>".encode()


def _months_url(symbol: str, marker: str = "") -> str:
    prefix = f"data/spot/monthly/klines/{symbol}/1d/"
    return f"{LISTING_BASE}?delimiter=/&prefix={prefix}" + (f"&marker={marker}" if marker else "")


def _months_page(symbol: str, months: list[str]) -> bytes:
    keys = [f"data/spot/monthly/klines/{symbol}/1d/{symbol}-1d-{m}.zip" for m in months]
    return _listing_page(keys)


def _serve(pages: dict[str, bytes], symbol: str, month: str, data: bytes) -> str:
    name = f"{symbol}-1d-{month}.zip"
    digest = hashlib.sha256(data).hexdigest()
    pages[month_url(symbol, "1d", month, suffix="zip")] = data
    pages[month_url(symbol, "1d", month, suffix="CHECKSUM")] = f"{digest}  {name}\n".encode()
    return digest


# -- the price rule ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "indexes", [(1,), (2,), (3,), (4,), (5,), (6,), (8,), (11,), (0, 4), (7, 6)]
)
def test_a_price_column_is_refused_before_the_zip_is_opened(indexes: tuple[int, ...]) -> None:
    """The bytes are not a zip. A refusal that names the column, and not the zip, proves the check
    came first."""
    with pytest.raises(arc.ArchiveToolError, match="not allowed"):
        arc.read_columns(b"this is not a zip", indexes)


def test_the_allowed_columns_are_open_time_and_quote_volume_only() -> None:
    assert arc.ALLOWED_COLUMNS == (0, 7)


def test_only_the_asked_fields_are_returned_and_poisoned_prices_are_never_parsed() -> None:
    data = _zip([_row(_ms(2019, 10), "1.5"), _row(_ms(2019, 10, 2), "2.25")])
    assert arc.read_columns(data, (0, 7)) == (
        (str(_ms(2019, 10)), "1.5"),
        (str(_ms(2019, 10, 2)), "2.25"),
    )
    assert arc.read_columns(data, (7,)) == (("1.5",), ("2.25",))
    assert arc.read_open_times(data) == (_ms(2019, 10), _ms(2019, 10, 2))


def test_a_row_with_the_wrong_field_count_is_refused() -> None:
    data = _zip(["1,2,3"])
    with pytest.raises(arc.ArchiveToolError, match="line 1: 3 fields, not 12"):
        arc.read_columns(data, (0,))


def test_a_zip_with_two_files_or_no_rows_is_refused() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("a.csv", _row(_ms(2019, 10)) + "\n")
        archive.writestr("b.csv", _row(_ms(2019, 10)) + "\n")
    with pytest.raises(arc.ArchiveToolError, match="holds one file"):
        arc.read_columns(buffer.getvalue(), (0,))
    empty = io.BytesIO()
    with zipfile.ZipFile(empty, "w") as archive:
        archive.writestr("a.csv", "")
    with pytest.raises(arc.ArchiveToolError, match="no rows"):
        arc.read_columns(empty.getvalue(), (0,))


def test_the_open_time_unit_is_decided_by_digit_count() -> None:
    assert arc.open_time_ms("1569888000000") == 1569888000000
    assert arc.open_time_ms("1569888000000000") == 1569888000000
    with pytest.raises(arc.ArchiveToolError, match="neither 13"):
        arc.open_time_ms("15698880000")
    with pytest.raises(arc.ArchiveToolError, match="whole millisecond"):
        arc.open_time_ms("1569888000000001")
    with pytest.raises(arc.ArchiveToolError, match="not an integer"):
        arc.open_time_ms(POISON)


def test_microsecond_rows_are_read_in_milliseconds() -> None:
    data = _zip([_row(_ms(2025, 1), unit=1000)])
    assert arc.read_open_times(data) == (_ms(2025, 1),)


def test_open_times_must_increase() -> None:
    data = _zip([_row(_ms(2019, 10, 2)), _row(_ms(2019, 10, 1))])
    with pytest.raises(arc.ArchiveToolError, match="does not increase"):
        arc.read_open_times(data)


def test_the_manifest_builder_asks_for_column_zero_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[int, ...]] = []
    real = arc.read_columns

    def spy(data: bytes, indexes: tuple[int, ...]) -> tuple[tuple[str, ...], ...]:
        asked.append(tuple(indexes))
        return real(data, indexes)

    monkeypatch.setattr(arc, "read_columns", spy)
    data = _month_zip(2019, 10, 3)
    arc.describe_zip("AAAUSDT", "2019-10", data, hashlib.sha256(data).hexdigest())
    assert asked == [(0,)]


# -- the listing ------------------------------------------------------------------------------------


def test_the_symbol_listing_follows_its_pages() -> None:
    prefix = "data/spot/monthly/klines/"
    first = (
        f"<ListBucketResult><Prefix>{prefix}</Prefix><IsTruncated>true</IsTruncated>"
        f"<NextMarker>{prefix}BBBUSDT/</NextMarker><CommonPrefixes><Prefix>{prefix}AAAUSDT/</Prefix>"
        f"</CommonPrefixes><CommonPrefixes><Prefix>{prefix}BBBUSDT/</Prefix></CommonPrefixes>"
        f"</ListBucketResult>"
    ).encode()
    second = (
        f"<ListBucketResult><Prefix>{prefix}</Prefix><IsTruncated>false</IsTruncated>"
        f"<CommonPrefixes><Prefix>{prefix}CCCBTC/</Prefix></CommonPrefixes></ListBucketResult>"
    ).encode()
    fetcher = Scripted(
        {
            f"{LISTING_BASE}?delimiter=/&prefix={prefix}": first,
            f"{LISTING_BASE}?delimiter=/&prefix={prefix}&marker={prefix}BBBUSDT/": second,
        }
    )
    assert arc.list_symbols(fetcher) == ("AAAUSDT", "BBBUSDT", "CCCBTC")
    assert len(fetcher.requests) == 2


def test_a_span_reports_first_last_count_and_continuity() -> None:
    assert arc.span_of(["2019-09", "2019-08", "2019-10"]) == arc.Span("2019-08", "2019-10", 3, True)
    assert arc.span_of(["2019-08", "2019-11"]) == arc.Span("2019-08", "2019-11", 2, False)
    with pytest.raises(arc.ArchiveToolError):
        arc.span_of([])


def test_the_listing_record_spans_usdt_symbols_and_counts_the_rest() -> None:
    prefix = "data/spot/monthly/klines/"
    top = (
        "<ListBucketResult><IsTruncated>false</IsTruncated>"
        + "".join(
            f"<CommonPrefixes><Prefix>{prefix}{s}/</Prefix></CommonPrefixes>"
            for s in ("AAAUSDT", "BBBBTC", "CCCUSDT")
        )
        + "</ListBucketResult>"
    ).encode()
    fetcher = Scripted(
        {
            f"{LISTING_BASE}?delimiter=/&prefix={prefix}": top,
            _months_url("AAAUSDT"): _months_page("AAAUSDT", ["2019-08", "2019-09", "2019-11"]),
            _months_url("CCCUSDT"): _months_page("CCCUSDT", []),
        }
    )
    record = arc.build_listing(fetcher, taken_at=datetime(2026, 11, 20, tzinfo=timezone.utc))
    assert record["symbols_total"] == 3
    assert record["quoted_total"] == 2
    assert record["quoted_without_1d"] == ["CCCUSDT"]
    assert record["series"] == {
        "AAAUSDT": {"first": "2019-08", "last": "2019-11", "months": 3, "contiguous": False}
    }
    assert record["taken_at_utc"] == "2026-11-20T00:00:00Z"
    assert not any(url.endswith("BBBBTC/1d/") for url in fetcher.requests)


# -- fetching and the manifest ----------------------------------------------------------------------


def _world(symbol: str = "AAAUSDT") -> tuple[Scripted, dict[str, str]]:
    pages: dict[str, bytes] = {_months_url(symbol): _months_page(symbol, ["2019-09", "2019-10"])}
    digests = {
        "2019-09": _serve(pages, symbol, "2019-09", _month_zip(2019, 9, 30)),
        "2019-10": _serve(pages, symbol, "2019-10", _month_zip(2019, 10, 31, skip=(4,))),
    }
    return Scripted(pages), digests


def test_a_fetch_verifies_stores_and_describes_every_month(tmp_path: Path) -> None:
    fetcher, digests = _world()
    result = arc.fetch_series(fetcher, tmp_path, "AAAUSDT", "2019-07", "2026-10", out=io.StringIO())
    assert (result.listed, result.fetched, result.reused, result.failed, result.ok) == (
        2,
        2,
        0,
        {},
        True,
    )
    entries = arc.build_manifest(tmp_path)
    assert [(e.symbol, e.month, e.rows, e.sha256) for e in entries] == [
        ("AAAUSDT", "2019-09", 30, digests["2019-09"]),
        ("AAAUSDT", "2019-10", 30, digests["2019-10"]),
    ]
    assert all(e.off_grid == 0 and e.outside_month == 0 for e in entries)
    assert entries[1].first_open_ms == _ms(2019, 10)
    assert entries[1].last_open_ms == _ms(2019, 10, 31)
    sha = arc.write_manifest(tmp_path, entries)
    text = (tmp_path / arc.MANIFEST_NAME).read_text(encoding="ascii")
    assert hashlib.sha256(text.encode("ascii")).hexdigest() == sha
    assert [json.loads(line)["month"] for line in text.splitlines()] == ["2019-09", "2019-10"]


def test_a_second_fetch_reuses_the_zips_on_disk(tmp_path: Path) -> None:
    fetcher, _ = _world()
    arc.fetch_series(fetcher, tmp_path, "AAAUSDT", "2019-07", "2026-10", out=io.StringIO())
    again = arc.fetch_series(fetcher, tmp_path, "AAAUSDT", "2019-07", "2026-10", out=io.StringIO())
    assert (again.fetched, again.reused) == (0, 2)


def test_the_months_outside_the_requested_range_are_not_fetched(tmp_path: Path) -> None:
    fetcher, _ = _world()
    result = arc.fetch_series(fetcher, tmp_path, "AAAUSDT", "2019-10", "2019-10", out=io.StringIO())
    assert result.listed == 1
    assert [month for _, month in arc._on_disk(tmp_path)] == ["2019-10"]


def test_a_zip_that_misses_its_published_checksum_is_not_stored(tmp_path: Path) -> None:
    fetcher, _ = _world()
    bad = month_url("AAAUSDT", "1d", "2019-10", suffix="CHECKSUM")
    fetcher.pages[bad] = f"{'0' * 64}  AAAUSDT-1d-2019-10.zip\n".encode()
    out = io.StringIO()
    result = arc.fetch_series(fetcher, tmp_path, "AAAUSDT", "2019-07", "2026-10", out=out)
    assert result.ok is False
    assert list(result.failed) == ["2019-10"]
    assert "ChecksumMismatchError" in result.failed["2019-10"]
    assert [month for _, month in arc._on_disk(tmp_path)] == ["2019-09"]


def test_a_series_the_archive_does_not_list_is_a_note_not_a_crash(tmp_path: Path) -> None:
    fetcher = Scripted({_months_url("ZZZUSDT"): _months_page("ZZZUSDT", [])})
    result = arc.fetch_series(fetcher, tmp_path, "ZZZUSDT", "2019-07", "2026-10", out=io.StringIO())
    assert result.ok is False
    assert "lists no month" in result.note


def test_a_stored_zip_that_changes_on_disk_fails_the_re_verification(tmp_path: Path) -> None:
    fetcher, _ = _world()
    arc.fetch_series(fetcher, tmp_path, "AAAUSDT", "2019-07", "2026-10", out=io.StringIO())
    path = arc.zip_path(tmp_path, "AAAUSDT", "2019-09")
    path.write_bytes(path.read_bytes() + b"x")
    with pytest.raises(ChecksumMismatchError):
        arc.build_manifest(tmp_path)


def test_a_zip_with_no_checksum_file_beside_it_is_refused(tmp_path: Path) -> None:
    path = arc.zip_path(tmp_path, "AAAUSDT", "2019-09")
    path.parent.mkdir(parents=True)
    path.write_bytes(_month_zip(2019, 9, 2))
    with pytest.raises(arc.ArchiveToolError, match=r"no \.CHECKSUM"):
        arc.build_manifest(tmp_path)


def test_rows_off_the_day_grid_or_outside_the_month_are_counted() -> None:
    odd = _zip([_row(_ms(2019, 10) + 1000), _row(_ms(2019, 10, 2)), _row(_ms(2019, 11))])
    entry = arc.describe_zip("AAAUSDT", "2019-10", odd, "0" * 64)
    assert (entry.rows, entry.off_grid, entry.outside_month) == (3, 1, 1)


# -- gaps -------------------------------------------------------------------------------------------


def _entry(month: str, rows: int, first: int, last: int) -> arc.ManifestEntry:
    return arc.ManifestEntry("AAAUSDT", month, 1, "0" * 64, rows, first, last, 0, 0)


def test_coverage_counts_missing_months_and_missing_days() -> None:
    entries = [
        _entry("2019-09", 30, _ms(2019, 9), _ms(2019, 9, 30)),
        _entry("2019-11", 29, _ms(2019, 11), _ms(2019, 11, 30)),
    ]
    (report,) = arc.coverage(entries)
    assert report.missing_months == ("2019-10",)
    bars = (_ms(2019, 11, 30) - _ms(2019, 9)) // DAY + 1
    assert report.missing_days == bars - 59
    assert (report.files, report.first_month, report.last_month) == (2, "2019-09", "2019-11")


def test_a_series_that_ends_early_has_no_gap_after_its_last_file() -> None:
    (report,) = arc.coverage([_entry("2019-09", 30, _ms(2019, 9), _ms(2019, 9, 30))])
    assert report.missing_months == () and report.missing_days == 0


def test_the_printed_coverage_is_counts_only() -> None:
    entries = [_entry("2019-09", 30, _ms(2019, 9), _ms(2019, 9, 30))]
    out = io.StringIO()
    arc.print_coverage(arc.coverage(entries), out)
    text = out.getvalue()
    assert "AAAUSDT 2019-09..2019-09: files 1, rows 30, missing months 0" in text
    assert "series 1, files 1" in text
    assert POISON not in text


# -- the command line -------------------------------------------------------------------------------


def test_the_fetch_command_writes_the_manifest_and_prints_counts(tmp_path: Path) -> None:
    fetcher, _ = _world()
    out = io.StringIO()
    code = arc.run(
        [
            "fetch",
            "--root",
            str(tmp_path),
            "--symbols",
            "AAAUSDT",
            "--from",
            "2019-07",
            "--through",
            "2026-10",
        ],
        fetcher=fetcher,
        out=out,
    )
    assert code == 0
    assert "AAAUSDT: listed 2, fetched 2, reused 0, failed 0" in out.getvalue()
    assert "manifest 2 files, sha256 " in out.getvalue()
    assert (tmp_path / arc.MANIFEST_NAME).is_file()
    again = io.StringIO()
    assert arc.run(["report", "--root", str(tmp_path)], out=again) == 0
    assert "series 1, files 2" in again.getvalue()


def test_the_fetch_command_refuses_a_bad_month_or_symbol(tmp_path: Path) -> None:
    out = io.StringIO()
    bad_month = [
        "fetch",
        "--root",
        str(tmp_path),
        "--symbols",
        "AAAUSDT",
        "--from",
        "2019-13",
        "--through",
        "2026-10",
    ]
    assert arc.run(bad_month, fetcher=Scripted({}), out=out) == 2
    bad_symbol = [
        "fetch",
        "--root",
        str(tmp_path),
        "--symbols",
        "../x",
        "--from",
        "2019-07",
        "--through",
        "2026-10",
    ]
    assert arc.run(bad_symbol, fetcher=Scripted({}), out=out) == 2


def test_the_list_command_writes_a_sorted_ascii_record(tmp_path: Path) -> None:
    prefix = "data/spot/monthly/klines/"
    top = (
        "<ListBucketResult><IsTruncated>false</IsTruncated>"
        f"<CommonPrefixes><Prefix>{prefix}AAAUSDT/</Prefix></CommonPrefixes></ListBucketResult>"
    ).encode()
    fetcher = Scripted(
        {
            f"{LISTING_BASE}?delimiter=/&prefix={prefix}": top,
            _months_url("AAAUSDT"): _months_page("AAAUSDT", ["2019-09"]),
        }
    )
    target = tmp_path / "LISTING.json"
    out = io.StringIO()
    assert arc.run(["list", "--out", str(target)], fetcher=fetcher, out=out) == 0
    record = json.loads(target.read_text(encoding="ascii"))
    assert list(record["series"]) == ["AAAUSDT"]
    assert "symbols 1, USDT-quoted 1, with a 1d archive 1, without 0" in out.getvalue()


def test_the_month_helpers_cross_a_year_boundary() -> None:
    assert arc.month_range("2019-11", "2020-02") == ("2019-11", "2019-12", "2020-01", "2020-02")
    assert arc.month_range("2020-02", "2019-11") == ()
    assert arc.month_bounds_ms("2019-12") == (_ms(2019, 12), _ms(2020, 1))
    with pytest.raises(arc.ArchiveToolError):
        arc.month_range("2019-13", "2020-01")


def test_the_rendered_listing_is_the_same_data_with_one_line_per_symbol() -> None:
    record = {
        "interval": "1d",
        "quote": "USDT",
        "series": {
            "BBBUSDT": {"first": "2019-09", "last": "2019-10", "months": 2, "contiguous": True},
            "AAAUSDT": {"first": "2019-08", "last": "2019-08", "months": 1, "contiguous": True},
        },
        "symbols_total": 2,
    }
    text = arc.render_listing(record)
    assert json.loads(text) == record
    assert text.endswith("}\n") and "\r" not in text
    lines = text.splitlines()
    assert len(lines) == 2 + 3 + 1 + 2 + 1  # braces, three keys, series opener, two symbols, closer
    assert [line.split('"')[1] for line in lines if line.startswith('"') and "{" in line] == [
        "series",
        "AAAUSDT",
        "BBBUSDT",
    ]
    empty = arc.render_listing({"interval": "1d", "series": {}})
    assert json.loads(empty) == {"interval": "1d", "series": {}}
