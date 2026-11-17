"""``scripts/h7_daily.py``: the families it counts, the stop-rule figures, and the whole report.

Fixtures D1 to D4 are ``docs/RUN_LEDGER.md`` section 136's. The process list is supplied by the test
through the script's own seam, so nothing here starts a process or asks Windows anything; the log is a
few synthetic lines whose figures are worked by hand in the test.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import inspect
import socket
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import h7_daily as hd
from s4_daily import ProcessInfo

UTC = timezone.utc
T0 = datetime(2026, 11, 21, 9, 0, 0, tzinfo=UTC)
NOW = datetime(2026, 11, 23, 9, 0, 0, tzinfo=UTC)
RUN_CMD = "python -m trading_bot run"


def line(
    stamp: str, message: str, *, level: str = "INFO", pid: int = 5224, logger: str = "x"
) -> str:
    return f"{stamp} | {level:<8} | pid={pid} | {logger} | {message}"


def event_line(
    stamp: str, event: str, *, level: str = "INFO", extra: dict[str, str] | None = None
) -> str:
    tail = "".join(f" {key}={value}" for key, value in (extra or {}).items())
    return line(stamp, f"message event={event}{tail}", level=level)


def _id(family: hd.Family) -> str:
    """A node id with no colon or space: the event, and the field value that narrows it."""
    return "-".join(
        [
            family.event,
            *(value for _, value in family.where),
            *(f"with-{key}" for key in family.present),
        ]
    )


class TestEveryFamilyIsCountedWithItsLastOccurrence:
    @pytest.mark.parametrize("family", hd.FAMILIES, ids=[_id(f) for f in hd.FAMILIES])
    def test_d1_two_lines_count_two_and_the_last_is_the_later(self, family: hd.Family) -> None:
        """D1: each family, two lines and a distractor between, the second later.

        MUTATION: the last occurrence is the FIRST (survey ``c1``), which moves every id.
        """
        extra = dict(family.where) | dict.fromkeys(family.present, "0.499")
        capture = [
            event_line("2026-11-21T10:00:00Z", family.event, extra=extra),
            event_line("2026-11-21T10:30:00Z", "some_other_event"),
            event_line("2026-11-21T11:00:00Z", family.event, extra=extra),
        ]

        counts = {c.family.label: c for c in hd.count_families(capture)}

        found = counts[family.label]
        assert found.count == 2
        assert found.last_line_no == 3
        assert found.last_stamp == datetime(2026, 11, 21, 11, 0, 0, tzinfo=UTC)

    def test_n4_netted_placements_are_the_order_placed_lines_that_carry_protective_quantity(
        self,
    ) -> None:
        """N4 (``docs/RUN_LEDGER.md`` section 139): two ``order_placed`` lines, the FIRST netted and the
        second not. Placements 2 (last: line 2), netted 1 (last: line 1).

        MUTATION: ``_matches`` ignores ``present`` (survey ``p4``), so the netted family counts both.
        """
        capture = [
            event_line(
                "2026-11-21T10:00:00Z", "order_placed", extra={"protective_quantity": "0.499"}
            ),
            event_line("2026-11-21T11:00:00Z", "order_placed", extra={"quantity": "0.5"}),
        ]

        counts = {c.family.label: c for c in hd.count_families(capture)}

        placed = counts["orders placed"]
        netted = counts["orders placed, netted (protective_quantity)"]
        assert (placed.count, placed.last_line_no) == (2, 2)
        assert (netted.count, netted.last_line_no) == (1, 1)

    def test_a_family_with_no_line_is_zero_and_never(self) -> None:
        counts = {c.family.label: c for c in hd.count_families([])}

        assert all(c.count == 0 and c.last_line_no is None for c in counts.values())

    def test_an_event_that_shares_a_prefix_is_not_counted_as_the_shorter_one(self) -> None:
        """``feed_backfill_failed`` is not ``feed_backfilled``, nor the reverse."""
        capture = [
            event_line("2026-11-21T10:00:00Z", "feed_backfill_failed"),
            event_line("2026-11-21T10:01:00Z", "feed_backfill_failed"),
            event_line("2026-11-21T10:02:00Z", "feed_backfilled"),
        ]

        counts = {c.family.label: c.count for c in hd.count_families(capture)}

        assert counts["feed backfilled"] == 1
        assert counts["feed backfill failed"] == 2

    def test_d2_a_latch_is_the_three_named_refusals_and_no_other(self) -> None:
        """D2: only ``committed_risk_unknown``, ``close_halted`` and ``reconciliation_untrusted``.

        MUTATION: the field filter is dropped (survey ``c2``), so every ``risk_refused`` counts.
        """
        capture = [
            event_line(
                "2026-11-21T10:00:00Z", "risk_refused", extra={"stage": "committed_risk_unknown"}
            ),
            event_line("2026-11-21T10:01:00Z", "risk_refused", extra={"stage": "unaffordable"}),
            event_line(
                "2026-11-21T10:02:00Z", "dispatch_refused", extra={"reason": "close_halted"}
            ),
            event_line(
                "2026-11-21T10:03:00Z", "dispatch_refused", extra={"reason": "close_pending"}
            ),
            event_line("2026-11-21T10:04:00Z", "reconciliation_untrusted"),
        ]

        latches = {
            c.family.label: c.count
            for c in hd.count_families(capture)
            if c.family.group == "latches"
        }

        assert latches == {
            "entries refused: committed risk unknown": 1,
            "closes refused: halted": 1,
            "reconciliation untrusted": 1,
        }


class TestTheFamiliesAreTheEventsTheBotLogs:
    @pytest.mark.parametrize("family", hd.FAMILIES, ids=[_id(f) for f in hd.FAMILIES])
    def test_each_event_name_is_quoted_in_the_module_that_logs_it(self, family: hd.Family) -> None:
        """A rename in ``src/`` fails here and not by emptying a count."""
        source = inspect.getsource(importlib.import_module(family.module))

        assert f'"{family.event}"' in source

    def test_no_two_families_are_the_same_reading(self) -> None:
        readings = [(f.event, f.where, f.present) for f in hd.FAMILIES]

        assert len(readings) == len(set(readings))
        assert len({f.label for f in hd.FAMILIES}) == len(hd.FAMILIES)


class TestCriticalsAndTheWindow:
    def test_only_critical_lines_are_counted_with_the_last_and_a_count_per_event(self) -> None:
        """MUTATION: ``ERROR`` counts too (survey ``c7``)."""
        capture = [
            event_line("2026-11-21T10:00:00Z", "fee_asset_blocked", level="CRITICAL"),
            event_line("2026-11-21T10:01:00Z", "some_error", level="ERROR"),
            event_line("2026-11-21T10:02:00Z", "fee_asset_blocked", level="CRITICAL"),
            event_line("2026-11-21T10:03:00Z", "base_mismatch_persistent", level="CRITICAL"),
        ]

        found = hd.criticals_of(capture)

        assert found.count == 3
        assert found.last_line_no == 4
        assert found.last_event == "base_mismatch_persistent"
        assert dict(found.by_event) == {"fee_asset_blocked": 2, "base_mismatch_persistent": 1}

    def test_the_window_keeps_a_traceback_with_the_line_before_it(self) -> None:
        """MUTATION: an unstamped line is always dropped (survey ``c6``)."""
        capture = [
            event_line("2026-11-20T10:00:00Z", "before"),
            "Traceback (most recent call last):",
            event_line("2026-11-21T10:00:00Z", "after"),
            "  File something, line 1",
        ]

        assert hd.lines_since(capture, T0) == [capture[2], capture[3]]


class TestTheStopFigures:
    @pytest.mark.parametrize(
        ("days", "bookings", "minimum", "booked", "both", "cap"),
        [
            pytest.param(4, 70, False, True, False, False, id="four-days-seventy"),
            pytest.param(5, 59, True, False, False, False, id="five-days-fifty-nine"),
            pytest.param(5, 60, True, True, True, False, id="five-days-sixty"),
            pytest.param(10, 3, True, False, False, True, id="ten-days-three"),
        ],
    )
    def test_d3_the_conditions_are_stated_at_their_boundaries(
        self, days: int, bookings: int, minimum: bool, booked: bool, both: bool, cap: bool
    ) -> None:
        """D3. MUTATION: the day comparison is strict (survey ``c3``)."""
        figures = hd.stop_figures(t0=T0, now=T0 + timedelta(days=days), bookings=bookings)

        assert (
            figures.minimum_met,
            figures.bookings_met,
            figures.both_met,
            figures.cap_reached,
        ) == (
            minimum,
            booked,
            both,
            cap,
        )

    def test_the_figures_name_no_verdict(self) -> None:
        text = "\n".join(hd.render_stop(hd.stop_figures(t0=T0, now=NOW, bookings=60))).lower()

        for word in ("pass", "fail", "verdict", "should stop", "has ended"):
            assert word not in text


def write_log(path: Path, lines: list[str]) -> None:
    path.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8"))


class World:
    """A clone with a log family in a temporary directory, and the seams."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.clone = root / "clone"
        self.logs = self.clone / "logs"
        self.logs.mkdir(parents=True)
        (self.clone / "src").mkdir()
        self.scratch = root / "scratch" / "h7"
        self.processes = [ProcessInfo(5224, 3444, "python3.12.exe", RUN_CMD)]

    def write_logs(self) -> None:
        main = "trading_bot.main"
        write_log(
            self.logs / "trading_bot.log.1",
            [
                line(
                    "2026-11-20T08:00:00Z",
                    "Startup provenance event=boot_provenance verdict=accepted",
                    pid=4000,
                    logger=main,
                ),
                line("2026-11-20T08:00:01Z", "Starting in TESTNET mode", pid=4000, logger=main),
                line(
                    "2026-11-20T10:00:30Z",
                    "Closed event=close_booked symbol=BTCUSDT order_id=99 quantity=1 quote_total=101 realised=1",
                    pid=4000,
                ),
            ],
        )
        write_log(
            self.logs / "trading_bot.log",
            [
                line(
                    "2026-11-21T09:00:00Z",
                    "Startup provenance event=boot_provenance verdict=accepted",
                    logger=main,
                ),
                line("2026-11-21T09:00:01Z", "Starting in TESTNET mode", logger=main),
                line(
                    "2026-11-21T09:10:03Z",
                    "placed event=order_placed symbol=BTCUSDT quantity=1 entry=100 stop_loss=98 "
                    "entry_bar_time=2026-11-21T09:10:00+00:00",
                ),
                line(
                    "2026-11-21T11:20:30Z",
                    "Closed event=close_booked symbol=BTCUSDT order_id=1 quantity=1 quote_total=101 "
                    "realised=1 filled_at=2026-11-21T11:20:00+00:00",
                ),
                line(
                    "2026-11-21T12:00:00Z",
                    "owed event=close_booking_pending symbol=ETHUSDT order_id=2 quantity=1",
                    level="WARNING",
                ),
                line(
                    "2026-11-21T13:30:00Z",
                    "Closed event=close_booked symbol=ETHUSDT order_id=2 quantity=1 quote_total=50 "
                    "realised=2 booked_after_pending=True",
                ),
                line(
                    "2026-11-21T14:00:00Z",
                    "part event=exit_part_booked symbol=ETHUSDT order_id=3",
                    level="WARNING",
                ),
                line("2026-11-21T14:10:00Z", "backfilled event=feed_backfilled symbol=BTCUSDT"),
                line(
                    "2026-11-21T14:20:00Z",
                    "failed event=feed_backfill_failed symbol=BTCUSDT",
                    level="WARNING",
                ),
                line(
                    "2026-11-21T15:00:00Z",
                    "blocked event=fee_asset_blocked symbol=BTCUSDT",
                    level="CRITICAL",
                ),
                line(
                    "2026-11-21T15:05:00Z",
                    "refused event=risk_refused stage=committed_risk_unknown",
                    level="WARNING",
                ),
                line("2026-11-21T15:06:00Z", "boom event=something_else", level="ERROR"),
            ],
        )

    def args(self, *, t0: datetime | None = T0) -> argparse.Namespace:
        return argparse.Namespace(clone=self.clone, t0=t0, scratch=self.scratch)

    def env(self) -> hd.Environment:
        return hd.Environment(NOW, lambda: self.processes)


@pytest.fixture
def world(tmp_path: Path) -> World:
    w = World(tmp_path)
    w.write_logs()
    return w


class TestRun:
    def test_the_report_states_the_census_the_counts_and_the_stop_figures(
        self, world: World
    ) -> None:
        status, report = hd.run(world.args(), world.env())
        text = "\n".join(report)

        assert status == 0
        # The census, from T0: one whole close (order 1), one deferred booking (order 2), one part;
        # the booking before T0 (order 99) is not counted.
        assert "whole close      : 1" in text
        assert "deferred booking : 1" in text
        assert "part             : 1" in text
        assert "OUTSTANDING (no deferred booking after the record) : 0" in text
        # The families and the criticals.
        assert any("close booking pending" in r and r.split()[3] == "1" for r in report)
        assert any("feed backfill failed" in r and " 1 " in r for r in report)
        assert "== CRITICAL lines : 1 ==" in text
        assert "fee_asset_blocked : 1" in text
        # The stop figures: two days in, two bookings (parts are not bookings).
        assert "bookings since T0 (whole closes and deferred bookings) : 2 against 60" in text
        assert "at least 5 days elapsed : no" in text

    def test_d4_it_freezes_beside_a_report_and_leaves_the_clone_untouched(
        self, world: World
    ) -> None:
        before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in world.logs.iterdir()}

        status, _ = hd.run(world.args(), world.env())

        destination = world.scratch / "2026-11-23"
        names = sorted(p.name for p in destination.iterdir())
        assert status == 0
        assert any(n.endswith("-capture.log") for n in names)
        assert any(n.endswith("-h7-report.txt") for n in names)
        assert any(n.endswith("-SHA256SUMS.txt") for n in names)
        after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in world.logs.iterdir()}
        assert after == before

    def test_the_window_is_applied_to_the_counts_and_not_to_the_boots_list(
        self, world: World
    ) -> None:
        """MUTATION: ``--t0`` is ignored (survey ``c8``): the booking of order 99 is counted."""
        _, with_t0 = hd.run(world.args(), world.env())
        world.scratch = world.root / "scratch2"
        _, without = hd.run(world.args(t0=None), world.env())

        assert "boots at or after T0 : 1 (1 run)" in "\n".join(with_t0)
        assert "whole close      : 1" in "\n".join(with_t0)
        assert "whole close      : 2" in "\n".join(without)
        assert "T0 was not given" in "\n".join(without)

    def test_a_dead_bot_is_stated_as_a_fact(self, world: World) -> None:
        world.processes = []

        _, report = hd.run(world.args(), world.env())

        assert any("alive as a 'run' process : no" in r for r in report)

    def test_the_report_gives_no_verdict(self, world: World) -> None:
        _, report = hd.run(world.args(), world.env())
        text = "\n".join(report).lower()

        for word in ("verdict:", "stop now", "has ended", "run passed", "run failed"):
            assert word not in text

    @pytest.mark.parametrize("where", ["clone", "repo"])
    def test_a_destination_inside_the_clone_or_this_repository_is_refused_before_a_write(
        self, world: World, where: str
    ) -> None:
        """MUTATION: the guards are dropped (survey ``c4``)."""
        inside = (
            world.clone / "scratch"
            if where == "clone"
            else Path(__file__).resolve().parents[2] / "scratch_h7_test"
        )
        args = world.args()
        args.scratch = inside

        status, report = hd.run(args, world.env())

        assert status == 2
        assert report[0].startswith("REFUSED")
        assert not inside.exists()

    def test_a_destination_under_a_logs_directory_is_refused(self, world: World) -> None:
        args = world.args()
        args.scratch = world.root / "logs" / "h7"

        status, report = hd.run(args, world.env())

        assert status == 2
        assert report[0].startswith("REFUSED")

    def test_it_opens_no_socket(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
        def refuse(*args: object, **kwargs: object) -> None:
            raise AssertionError("h7_daily opened a socket")

        monkeypatch.setattr(socket, "socket", refuse)

        status, _ = hd.run(world.args(), world.env())

        assert status == 0

    def test_the_script_itself_starts_no_process_and_writes_only_through_the_freeze(self) -> None:
        source = inspect.getsource(hd)

        for forbidden in (
            "import subprocess",
            "import socket",
            "import requests",
            ".write_text(",
            "rmtree",
        ):
            assert forbidden not in source


class TestTheCommandLine:
    def test_the_clone_is_required_and_has_no_default(self) -> None:
        with pytest.raises(SystemExit):
            hd._build_parser().parse_args([])

    def test_the_defaults_are_the_documented_ones(self) -> None:
        args = hd._build_parser().parse_args(["--clone", "somewhere"])

        assert args.scratch == Path(r"F:\trading bot\scratch\h7")
        assert args.t0 is None

    def test_t0_is_read_as_utc_and_a_naive_one_is_refused(self) -> None:
        parsed = hd._build_parser().parse_args(["--clone", "c", "--t0", "2026-11-21T09:00:00Z"])
        assert parsed.t0 == T0

        with pytest.raises(SystemExit):
            hd._build_parser().parse_args(["--clone", "c", "--t0", "2026-11-21T09:00:00"])
