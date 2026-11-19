"""``scripts/m5p_universe.py``: D1 applied to a listing and to archive fixtures, plus the committed listing.

**The price rule.** Every fixture row carries the string ``PRICE`` in each field the module must not read,
so a parse of an open, high, low, close, base volume, close time or any trailing field would raise; and a
spy shows the module asks ``read_columns`` for ``(0, 7)`` or ``(0,)`` and nothing else.

**One test reads a committed file.** ``docs/research/m5p/LISTING.json`` is the listing P173 took on
2026-11-20; the test pins the 80 candidates and the 6 stablecoin exclusions the names review found, so a
listing that changes under the rule changes this test and not the universe silently.
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
import zipfile
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import m5p_archive as arc
import m5p_universe as uni

from trading_bot.data.historical import ChecksumMismatchError

POISON = "PRICE"
DAY = 86_400_000
COMMITTED_LISTING = (
    Path(__file__).resolve().parents[2] / "docs" / "research" / "m5p" / "LISTING.json"
)


def _ms(year: int, month: int, day: int = 1) -> int:
    return int(datetime(year, month, day, tzinfo=timezone.utc).timestamp()) * 1000


def _row(open_ms: int, volume: str, *, unit: int = 1) -> str:
    fields = [POISON] * 12
    fields[0] = str(open_ms * unit)
    fields[7] = volume
    return ",".join(fields)


def _put(root: Path, symbol: str, month: str, rows: list[str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("x.csv", "\n".join(rows) + "\n")
    data = buffer.getvalue()
    path = arc.zip_path(root, symbol, month)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    path.with_name(path.name + ".CHECKSUM").write_text(f"{digest}  {path.name}\n", encoding="ascii")
    return data


def _days(year: int, month: int, count: int, volume: str, *, first_day: int = 1) -> list[str]:
    return [_row(_ms(year, month, first_day + d), volume) for d in range(count)]


def _full_window(root: Path, symbol: str, volume: str) -> None:
    _put(root, symbol, "2019-10", _days(2019, 10, 31, volume))
    _put(root, symbol, "2019-11", _days(2019, 11, 30, volume))
    _put(root, symbol, "2019-12", _days(2019, 12, 31, volume))


def _span(
    first: str = "2019-09", last: str = "2026-10", *, contiguous: bool = True
) -> dict[str, Any]:
    return {"first": first, "last": last, "months": 1, "contiguous": contiguous}


def _candidate(symbol: str = "AAAUSDT", **kw: Any) -> uni.Candidate:
    span = _span(**kw)
    return uni.Candidate(symbol, symbol[:-4], span["first"], span["last"], span["contiguous"], None)


# -- the exclusion table and the candidate filter ---------------------------------------------------


def test_the_window_is_92_calendar_days() -> None:
    assert uni.WINDOW_DAYS == 92
    assert uni.WINDOW_MONTHS == ("2019-10", "2019-11", "2019-12")
    assert _ms(2019, 10) == uni.WINDOW_START_MS
    assert _ms(2020, 1) == uni.WINDOW_END_MS


@pytest.mark.parametrize(
    ("base", "expected"),
    [
        ("USDC", "stablecoin"),
        ("BUSD", "stablecoin"),
        ("EUR", "fiat-pegged"),
        ("TRY", "fiat-pegged"),
        ("WBTC", "wrapped"),
        ("BTCB", "wrapped"),
        ("BTCUP", "leveraged"),
        ("ETHDOWN", "leveraged"),
        ("BNBBULL", "leveraged"),
        ("EOSBEAR", "leveraged"),
        ("BTC", None),
        ("BAND", None),
        ("SUP", None),
        ("QWERTYUP", None),
    ],
)
def test_the_exclusion_classes(base: str, expected: str | None) -> None:
    bases = frozenset({"BTC", "ETH", "BNB", "EOS", "BAND", "SUP"})
    assert uni.exclusion(base, bases) == expected


def test_a_bare_suffix_is_not_a_leveraged_token() -> None:
    assert uni.exclusion("UP", frozenset({"UP"})) is None
    assert uni.exclusion("DOWN", frozenset({"DOWN"})) is None


def test_the_candidate_filter_is_a_first_month_before_2019_10() -> None:
    listing = {
        "series": {
            "AAAUSDT": _span("2019-09"),
            "BBBUSDT": _span("2019-10"),
            "CCCUSDT": _span("2017-08"),
            "DDDBTC": _span("2018-01"),
            "USDCUSDT": _span("2018-12"),
        }
    }
    found = uni.candidates(listing)
    assert [c.symbol for c in found] == ["AAAUSDT", "CCCUSDT", "USDCUSDT"]
    assert [c.excluded for c in found] == [None, None, "stablecoin"]


def test_a_non_usdt_symbol_has_no_base() -> None:
    with pytest.raises(uni.UniverseError):
        uni.base_of("ETHBTC")
    with pytest.raises(uni.UniverseError):
        uni.base_of("USDT")


def test_the_committed_listing_gives_80_candidates_and_6_stablecoin_exclusions() -> None:
    listing = json.loads(COMMITTED_LISTING.read_text(encoding="ascii"))
    found = uni.candidates(listing)
    assert len(found) == 80
    assert {c.symbol: c.excluded for c in found if c.excluded} == {
        "BUSDUSDT": "stablecoin",
        "PAXUSDT": "stablecoin",
        "TUSDUSDT": "stablecoin",
        "USDCUSDT": "stablecoin",
        "USDSBUSDT": "stablecoin",
        "USDSUSDT": "stablecoin",
    }
    assert {"BTCUSDT", "ETHUSDT", "BCHABCUSDT"} <= {c.symbol for c in found}


# -- reading volumes --------------------------------------------------------------------------------


def test_window_volumes_sum_the_quote_volume_and_never_parse_a_price(tmp_path: Path) -> None:
    _put(tmp_path, "AAAUSDT", "2019-10", _days(2019, 10, 31, "2.5"))
    _put(tmp_path, "AAAUSDT", "2019-11", _days(2019, 11, 30, "1"))
    _put(tmp_path, "AAAUSDT", "2019-12", _days(2019, 12, 31, "1"))
    volumes, missing = uni.window_volumes(tmp_path, _candidate())
    assert len(volumes) == 92 and missing == []
    assert sum(volumes.values()) == Decimal("2.5") * 31 + 30 + 31


def test_microsecond_archive_rows_are_read_in_milliseconds(tmp_path: Path) -> None:
    _put(tmp_path, "AAAUSDT", "2019-10", [_row(_ms(2019, 10), "7", unit=1000)])
    _put(tmp_path, "AAAUSDT", "2019-11", [_row(_ms(2019, 11), "1")])
    _put(tmp_path, "AAAUSDT", "2019-12", [_row(_ms(2019, 12), "1")])
    volumes, _ = uni.window_volumes(tmp_path, _candidate())
    assert volumes[_ms(2019, 10)] == Decimal(7)


def test_only_columns_zero_and_seven_are_requested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[int, ...]] = []
    real = uni.read_columns

    def spy(data: bytes, indexes: tuple[int, ...]) -> tuple[tuple[str, ...], ...]:
        asked.append(tuple(indexes))
        return real(data, indexes)

    monkeypatch.setattr(uni, "read_columns", spy)
    _full_window(tmp_path, "AAAUSDT", "3")
    _put(tmp_path, "AAAUSDT", "2019-09", _days(2019, 9, 5, "1", first_day=26))
    uni.window_volumes(tmp_path, _candidate())
    uni.listing_date(tmp_path, _candidate())
    assert asked and set(asked) <= {(0, 7), (0,)}
    assert (0, 7) in asked and (0,) in asked


def test_a_row_off_the_day_grid_or_outside_the_window_is_refused(tmp_path: Path) -> None:
    _put(tmp_path, "AAAUSDT", "2019-10", [_row(_ms(2019, 10) + 1000, "1")])
    with pytest.raises(uni.UniverseError, match="off the grid"):
        uni.window_volumes(tmp_path, _candidate())


def test_a_bad_volume_and_a_repeated_day_are_refused(tmp_path: Path) -> None:
    _put(tmp_path, "AAAUSDT", "2019-10", [_row(_ms(2019, 10), POISON)])
    with pytest.raises(uni.UniverseError, match="quote volume"):
        uni.window_volumes(tmp_path, _candidate())
    _put(tmp_path, "AAAUSDT", "2019-10", [_row(_ms(2019, 10), "1"), _row(_ms(2019, 10), "2")])
    with pytest.raises(uni.UniverseError, match="twice"):
        uni.window_volumes(tmp_path, _candidate())


def test_a_listed_month_missing_from_disk_is_an_error_unless_the_series_has_gaps(
    tmp_path: Path,
) -> None:
    _put(tmp_path, "AAAUSDT", "2019-10", _days(2019, 10, 31, "1"))
    _put(tmp_path, "AAAUSDT", "2019-12", _days(2019, 12, 31, "1"))
    with pytest.raises(uni.UniverseError, match="2019-11 is listed"):
        uni.window_volumes(tmp_path, _candidate())
    volumes, missing = uni.window_volumes(tmp_path, _candidate(contiguous=False))
    assert len(volumes) == 62 and missing == ["2019-11"]


def test_a_series_that_ends_before_the_window_has_no_volume_and_needs_no_file(
    tmp_path: Path,
) -> None:
    volumes, missing = uni.window_volumes(tmp_path, _candidate(last="2019-04"))
    assert volumes == {} and missing == []


def test_a_series_that_ends_inside_the_window_reads_only_its_months(tmp_path: Path) -> None:
    _put(tmp_path, "AAAUSDT", "2019-10", _days(2019, 10, 31, "1"))
    _put(tmp_path, "AAAUSDT", "2019-11", _days(2019, 11, 10, "1"))
    volumes, _ = uni.window_volumes(tmp_path, _candidate(last="2019-11"))
    assert len(volumes) == 41


def test_a_zip_that_changed_after_its_checksum_is_refused(tmp_path: Path) -> None:
    _put(tmp_path, "AAAUSDT", "2019-10", _days(2019, 10, 31, "1"))
    path = arc.zip_path(tmp_path, "AAAUSDT", "2019-10")
    path.write_bytes(path.read_bytes() + b"x")
    with pytest.raises(ChecksumMismatchError):
        uni.window_volumes(tmp_path, _candidate())


def test_a_zip_with_no_checksum_file_is_refused(tmp_path: Path) -> None:
    _put(tmp_path, "AAAUSDT", "2019-10", _days(2019, 10, 31, "1"))
    arc.zip_path(tmp_path, "AAAUSDT", "2019-10").with_name(
        "AAAUSDT-1d-2019-10.zip.CHECKSUM"
    ).unlink()
    with pytest.raises(uni.UniverseError, match=r"no \.CHECKSUM"):
        uni.window_volumes(tmp_path, _candidate())


# -- ranking ----------------------------------------------------------------------------------------


def _scored(symbol: str, total: str, days: int) -> uni.Scored:
    return uni.Scored(_candidate(symbol), Decimal(total), days, ())


def test_the_92_day_mean_ranks_a_pair_with_missing_days_below_one_with_none() -> None:
    steady = _scored("AAAUSDT", "920", 92)
    sparse = _scored("BBBUSDT", "690", 46)
    assert [s.candidate.symbol for s in uni.rank([sparse, steady])] == ["AAAUSDT", "BBBUSDT"]
    assert [s.candidate.symbol for s in uni.rank_present([steady, sparse])] == [
        "BBBUSDT",
        "AAAUSDT",
    ]
    assert steady.mean_92 == Decimal(10) and sparse.mean_92 == Decimal("7.5")
    assert sparse.mean_present == Decimal(15)


def test_a_tie_breaks_by_symbol_and_a_pair_with_no_bar_ranks_last() -> None:
    items = [_scored("CCCUSDT", "5", 1), _scored("AAAUSDT", "5", 1), _scored("ZZZUSDT", "0", 0)]
    assert [s.candidate.symbol for s in uni.rank(items)] == ["AAAUSDT", "CCCUSDT", "ZZZUSDT"]
    assert items[2].mean_present == Decimal(0)


# -- the universe -----------------------------------------------------------------------------------


def _world(tmp_path: Path, *, with_first_months: bool = True) -> dict[str, Any]:
    """17 eligible pairs with volumes 1..17 per day, a huge excluded stablecoin with no files."""
    series: dict[str, Any] = {"USDCUSDT": _span("2018-12")}
    for number in range(1, 18):
        symbol = f"P{number:02d}XUSDT"
        series[symbol] = _span("2019-09")
        _full_window(tmp_path, symbol, str(number))
        if with_first_months:
            _put(tmp_path, symbol, "2019-09", _days(2019, 9, 5, "1", first_day=10 + number % 5))
    series["LATEUSDT"] = _span("2019-10")
    return {"series": series}


def test_the_universe_is_the_top_15_with_dates_and_the_stablecoin_is_never_read(
    tmp_path: Path,
) -> None:
    listing = _world(tmp_path)
    record = uni.build(listing, tmp_path, "f" * 64)
    top = record["universe"]
    assert [e["rank"] for e in top] == list(range(1, 16))
    assert [e["symbol"] for e in top] == [f"P{n:02d}XUSDT" for n in range(17, 2, -1)]
    assert top[0]["mean_daily_quote_volume"] == "17.00000000"
    assert top[0]["total_quote_volume"] == "1564"
    assert top[0]["days_with_bar_in_window"] == 92
    assert top[0]["listing_month"] == "2019-09"
    assert record["excluded"] == {"USDCUSDT": "stablecoin"}
    assert record["candidates"] == 18 and record["ranked_pool"] == 17
    assert [e["symbol"] for e in record["next_in_rank"]] == ["P02XUSDT", "P01XUSDT"]
    assert record["sensitivity_present_day_mean_same_set"] is True
    assert record["listing_sha256"] == "f" * 64
    assert record["window"] == {"start": "2019-10-01", "end_exclusive": "2020-01-01", "days": 92}


def test_the_listing_date_is_the_first_open_time_of_the_first_month(tmp_path: Path) -> None:
    _put(tmp_path, "AAAUSDT", "2019-09", [_row(_ms(2019, 9, 17), "1"), _row(_ms(2019, 9, 18), "1")])
    assert uni.listing_date(tmp_path, _candidate()) == "2019-09-17"


def test_a_missing_first_month_refuses_before_anything_is_written(tmp_path: Path) -> None:
    listing = _world(tmp_path, with_first_months=False)
    with pytest.raises(uni.UniverseError, match="first-month zips missing"):
        uni.build(listing, tmp_path, "0" * 64)
    listing_file = tmp_path / "listing.json"
    listing_file.write_text(json.dumps(listing), encoding="ascii")
    target = tmp_path / "UNIVERSE.json"
    out = io.StringIO()
    code = uni.run(
        ["build", "--listing", str(listing_file), "--root", str(tmp_path), "--out", str(target)],
        out=out,
    )
    assert code == 3 and not target.exists()
    assert "first-month zips missing" in out.getvalue()


def test_the_sensitivity_flags_a_different_top_set(tmp_path: Path) -> None:
    """16 steady pairs at 11 to 26 a day and a pair that ends mid-window after 46 days at 20 a day:
    by the 92-day total it is 17th (920), by the present-day mean it is level with the 10th (20)."""
    series: dict[str, Any] = {}
    for number in range(1, 17):
        symbol = f"P{number:02d}XUSDT"
        series[symbol] = _span("2019-09")
        _full_window(tmp_path, symbol, str(number + 10))
    series["SPARSEUSDT"] = _span("2019-09", "2019-11")
    _put(tmp_path, "SPARSEUSDT", "2019-10", _days(2019, 10, 31, "20"))
    _put(tmp_path, "SPARSEUSDT", "2019-11", _days(2019, 11, 15, "20"))
    scored = uni._score(tmp_path, uni.candidates({"series": series}))
    by_total = [s.candidate.symbol for s in uni.rank(scored)]
    by_present = [s.candidate.symbol for s in uni.rank_present(scored)]
    assert by_total[-1] == "SPARSEUSDT"
    assert set(by_total[: uni.TOP]) == {f"P{n:02d}XUSDT" for n in range(2, 17)}
    assert "SPARSEUSDT" in by_present[: uni.TOP] and "P02XUSDT" not in by_present[: uni.TOP]
    assert set(by_total[: uni.TOP]) != set(by_present[: uni.TOP])


def test_the_render_is_deterministic_ascii_and_lf(tmp_path: Path) -> None:
    record = uni.build(_world(tmp_path), tmp_path, "a" * 64)
    text = uni.render(record)
    assert text == uni.render(json.loads(text))
    assert text.isascii() and "\r" not in text and text.endswith("}\n")


def test_the_build_command_writes_the_file_and_the_candidates_command_lists_names(
    tmp_path: Path,
) -> None:
    listing = _world(tmp_path)
    listing_file = tmp_path / "listing.json"
    listing_file.write_text(json.dumps(listing), encoding="ascii")
    out = io.StringIO()
    names = uni.run(["candidates", "--listing", str(listing_file)], out=out)
    assert names == 0
    assert "USDCUSDT 2018-12..2026-10 EXCLUDED stablecoin" in out.getvalue()
    assert "candidates 18, excluded 1, eligible 17" in out.getvalue()
    target = tmp_path / "UNIVERSE.json"
    built = io.StringIO()
    code = uni.run(
        ["build", "--listing", str(listing_file), "--root", str(tmp_path), "--out", str(target)],
        out=built,
    )
    assert code == 0 and target.is_file()
    assert "universe 15 of 17 eligible; same set by the present-day mean: True" in built.getvalue()
    assert (
        json.loads(target.read_text(encoding="ascii"))["listing_sha256"]
        == hashlib.sha256(listing_file.read_bytes()).hexdigest()
    )
