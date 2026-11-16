"""``scripts/m5o_census.py``: what M5o's booking paths wrote, counted from their own events.

Every log here is a few synthetic lines whose figures are worked by hand in the test, because a
census whose expected values were taken from its own output proves nothing (fixtures C1 to C6 are
``docs/RUN_LEDGER.md`` section 136's). The expensive failure is a silent one: a booking path that
the census cannot see reads as FEWER trades than the bot made, so the test that matters most is the
one proving the frozen census is blind to the events this one counts.
"""

from __future__ import annotations

import hashlib
import inspect
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import m5o_census as mc
import trade_census as tc

from trading_bot.engine import modes
from trading_bot.execution import executor, reconciliation_driver

LOGGER = "trading_bot.execution.executor"
BAR = "2026-11-20T10:00:00+00:00"


def line(event: str, stamp: str = "2026-11-20T10:05:00Z", **fields: str) -> str:
    """One log line in the bot's format, the event and its fields at the end."""
    tail = " ".join(f"{key}={value}" for key, value in fields.items())
    return f"{stamp} | INFO     | pid=1 | {LOGGER} | message event={event} {tail}".rstrip()


def booked(
    event: str = "close_booked",
    *,
    order_id: str = "11",
    symbol: str = "BTCUSDT",
    stamp: str = "2026-11-20T12:10:30Z",
    filled_at: str | None = "2026-11-20T12:10:00+00:00",
    **extra: str,
) -> str:
    """A booking line carrying every field the frozen census also needs."""
    fields = {
        "symbol": symbol,
        "order_id": order_id,
        "quantity": "1",
        "quote_total": "101",
        "realised": "1",
        **extra,
    }
    if filled_at is not None:
        fields["filled_at"] = filled_at
    return line(event, stamp, **fields)


def placed(symbol: str = "BTCUSDT", bar: str = BAR, stamp: str = "2026-11-20T10:00:03Z") -> str:
    return line(
        "order_placed",
        stamp,
        symbol=symbol,
        quantity="1",
        entry="100",
        stop_loss="98",
        entry_bar_time=bar,
    )


def kinds(census: mc.Census) -> dict[str, int]:
    return {kind.value: census.by_kind.get(kind, 0) for kind in mc.Kind}


class TestTheCounts:
    def test_c1_the_three_whole_close_events_are_whole_closes(self) -> None:
        """C1: a strategy close, a venue-triggered leg and a boot booking, none of them deferred."""
        census = mc.census_of(
            [
                booked("close_booked", order_id="11"),
                booked("exit_booked", order_id="12"),
                booked("boot_exit_booked", order_id="13"),
            ]
        )

        assert kinds(census)["whole close"] == 3
        assert kinds(census)["deferred booking"] == 0
        assert census.own_bookings == 3
        assert census.anomalies == ()

    def test_c2_a_booked_after_pending_close_is_deferred_and_matches_its_record(self) -> None:
        """C2: record at 10:00:00, booked 90 minutes later, same order 9001.

        MUTATIONS: ``booked_after_pending`` ignored, so the booking reads as whole (``b1``); every
        record counted outstanding without matching the order id (``b2``).
        """
        census = mc.census_of(
            [
                line(
                    "close_booking_pending",
                    "2026-11-20T10:00:00Z",
                    symbol="BTCUSDT",
                    order_id="9001",
                    quantity="1",
                ),
                booked(
                    "close_booked",
                    order_id="9001",
                    stamp="2026-11-20T11:30:00Z",
                    booked_after_pending="True",
                ),
            ]
        )

        assert kinds(census)["deferred booking"] == 1
        assert kinds(census)["whole close"] == 0
        assert kinds(census)["pending record"] == 1
        assert census.pending_sales == 1
        assert census.outstanding == ()
        assert [w.waited for w in census.waits] == [timedelta(hours=1, minutes=30)]
        assert census.anomalies == ()

    def test_c3_a_record_with_no_booking_after_it_is_outstanding_by_its_order_id(self) -> None:
        """C3: a deferred booking of ANOTHER order of the same symbol does not discharge it."""
        census = mc.census_of(
            [
                line("close_booking_pending", symbol="BTCUSDT", order_id="9002", quantity="1"),
                line("close_booking_pending", symbol="BTCUSDT", order_id="9003", quantity="1"),
                booked("close_booked", order_id="9003", booked_after_pending="True"),
            ]
        )

        assert [(o.symbol, o.order_id) for o in census.outstanding] == [("BTCUSDT", "9002")]

    def test_a_restored_record_is_matched_by_its_sale_order_id(self) -> None:
        """``boot_booking_restored`` calls the id ``sale_order_id``; a later deferred booking of it
        discharges the record, and a restored record alone is outstanding."""
        restored = line(
            "boot_booking_restored", symbol="ETHUSDT", quantity="2", sale_order_id="9005"
        )

        alone = mc.census_of([restored])
        discharged = mc.census_of(
            [
                restored,
                booked(
                    "close_booked", symbol="ETHUSDT", order_id="9005", booked_after_pending="True"
                ),
            ]
        )

        assert [o.order_id for o in alone.outstanding] == ["9005"]
        assert discharged.outstanding == ()

    def test_parts_part_completions_dust_and_orphans_are_each_counted(self) -> None:
        census = mc.census_of(
            [
                line("exit_part_booked", symbol="BTCUSDT", order_id="21"),
                line("boot_part_booked", symbol="ETHUSDT", order_id="22"),
                line("exit_pending_part_completed", symbol="BTCUSDT"),
                line("boot_pending_part_completed", symbol="ETHUSDT"),
                line("close_dust_booked", symbol="BTCUSDT", dust_quantity="0.00001"),
                line("boot_dust_closed", symbol="ETHUSDT", dust_quantity="0.0001"),
                line("boot_orphan_sale", symbol="BTCUSDT", order_id="31"),
            ]
        )

        counts = kinds(census)
        assert counts["part"] == 2
        assert counts["part completion"] == 2
        assert counts["dust close"] == 2
        assert counts["orphan sale"] == 1
        assert counts["whole close"] == 0
        assert census.anomalies == ()

    @pytest.mark.parametrize(
        ("event", "kind"),
        [
            pytest.param("exit_part_booked", "part", id="exit_part_booked"),
            pytest.param("boot_part_booked", "part", id="boot_part_booked"),
            pytest.param("close_dust_booked", "dust close", id="close_dust_booked"),
            pytest.param("boot_dust_closed", "dust close", id="boot_dust_closed"),
            pytest.param("boot_orphan_sale", "orphan sale", id="boot_orphan_sale"),
            pytest.param("close_booking_pending", "pending record", id="close_booking_pending"),
        ],
    )
    def test_c4_the_frozen_census_cannot_see_what_this_one_counts(
        self, event: str, kind: str
    ) -> None:
        """C4: a capture of ONE of the events section 103 showed the frozen census blind to.

        The frozen parser finds no booking and no anomaly in it, and this tool finds the event.
        MUTATIONS: each event dropped from the table (``b3``, ``b4``, ``b5``).
        """
        capture = [line(event, symbol="BTCUSDT", order_id="41", quantity="1")]

        frozen = tc.parse_capture(capture)
        census = mc.census_of(capture)

        assert frozen.bookings == ()
        assert frozen.anomalies == ()
        assert kinds(census)[kind] == 1


class TestHoldDuration:
    def test_c5_a_hold_is_the_entry_bar_to_the_fill(self) -> None:
        """C5: entry bar 10:00:00, the sale filled at 12:10:00, so 2:10:00.

        MUTATION: the line's stamp (12:10:30) instead of ``filled_at`` (``b6``).
        """
        census = mc.census_of([placed(), booked(filled_at="2026-11-20T12:10:00+00:00")])

        assert [h.held for h in census.holds] == [timedelta(hours=2, minutes=10)]
        assert census.unheld == ()

    def test_the_latest_placement_of_the_symbol_before_the_booking_is_the_one_matched(self) -> None:
        """A closed position's earlier placement and another symbol's are not this booking's.

        The other symbol's placement is the LAST line before the booking, so a match that ignored
        the symbol would take it (``b12``), and the older BTCUSDT one is the first, so a match that
        took the earliest would take that (``b11``).
        """
        census = mc.census_of(
            [
                placed(bar="2026-11-19T08:00:00+00:00"),
                placed(bar=BAR),
                placed(symbol="ETHUSDT", bar="2026-11-20T11:00:00+00:00"),
                booked(order_id="51", filled_at="2026-11-20T12:10:00+00:00"),
            ]
        )

        assert [h.held for h in census.holds] == [timedelta(hours=2, minutes=10)]

    def test_a_booking_with_no_placement_or_no_fill_time_gives_no_hold_and_says_why(self) -> None:
        census = mc.census_of(
            [
                booked(order_id="61"),
                placed(symbol="ETHUSDT"),
                booked(symbol="ETHUSDT", order_id="62", filled_at=None),
            ]
        )

        assert census.holds == ()
        reasons = dict(census.unheld)
        assert "no order_placed of BTCUSDT" in reasons[1]
        assert reasons[3] == "the booking carries no filled_at"


class TestAnomalies:
    @pytest.mark.parametrize(
        ("capture", "fragment"),
        [
            pytest.param(
                [booked("close_booked", order_id="71", booked_after_pending="True")],
                "no pending record before it",
                id="deferred-with-no-record",
            ),
            pytest.param(
                [booked(order_id="72"), booked("exit_booked", order_id="72")],
                "booked twice",
                id="one-order-booked-twice",
            ),
            pytest.param(
                [line("exit_part_booked", order_id="73")],
                "missing field symbol",
                id="part-without-a-symbol",
            ),
            pytest.param(
                [line("boot_orphan_sale", symbol="BTCUSDT")],
                "missing the order id",
                id="orphan-without-an-order-id",
            ),
            pytest.param(
                [booked(order_id="74", stamp="2026-11-20 12:10:30")],
                "naive or absent",
                id="a-naive-stamp",
            ),
        ],
    )
    def test_c6_each_is_listed_with_its_reason(self, capture: list[str], fragment: str) -> None:
        """C6. MUTATION: no duplicate check (``b7``)."""
        census = mc.census_of(capture)

        assert any(fragment in a.reason for a in census.anomalies), census.anomalies

    def test_a_disagreement_with_the_frozen_census_is_an_anomaly_not_a_silent_difference(
        self,
    ) -> None:
        """A booking line the frozen parser cannot read (no ``quote_total``) is still counted
        here, and the two figures are printed side by side and flagged."""
        unreadable = line(
            "exit_booked", symbol="BTCUSDT", order_id="81", quantity="1", realised="1"
        )

        census = mc.census_of([booked(order_id="80"), unreadable])

        assert census.frozen_bookings == 1
        assert census.frozen_anomalies == 1
        assert census.own_bookings == 2
        assert any(a.event == "frozen census" for a in census.anomalies)

    def test_a_capture_both_census_read_the_same_way_has_no_disagreement(self) -> None:
        census = mc.census_of([booked(order_id="90"), booked("exit_booked", order_id="91")])

        assert census.frozen_bookings == census.own_bookings == 2
        assert not any(a.event == "frozen census" for a in census.anomalies)


class TestEventNamesArePinnedToTheirSources:
    """Renaming an event in ``src/`` fails here and not by emptying a count.

    MUTATION: one constant misspelt (``b9``).
    """

    @pytest.mark.parametrize(
        ("script", "source"),
        [
            pytest.param(mc.EVENT_PLACED, executor._EVENT_PLACED, id="order_placed"),
            pytest.param(mc.EVENT_CLOSE_BOOKED, executor._EVENT_CLOSE_BOOKED, id="close_booked"),
            pytest.param(
                mc.EVENT_CLOSE_BOOKED,
                reconciliation_driver._EVENT_CLOSE_BOOKED,
                id="close_booked-driver",
            ),
            pytest.param(
                mc.EVENT_EXIT_BOOKED, reconciliation_driver._EVENT_BOOKED, id="exit_booked"
            ),
            pytest.param(
                mc.EVENT_BOOT_EXIT_BOOKED, modes._EVENT_EXIT_BOOKED, id="boot_exit_booked"
            ),
            pytest.param(
                mc.EVENT_EXIT_PART_BOOKED, executor._EVENT_EXIT_PART_BOOKED, id="exit_part_booked"
            ),
            pytest.param(
                mc.EVENT_EXIT_PART_BOOKED,
                reconciliation_driver._EVENT_EXIT_PART_BOOKED,
                id="exit_part_booked-driver",
            ),
            pytest.param(
                mc.EVENT_BOOT_PART_BOOKED, modes._EVENT_BOOT_PART_BOOKED, id="boot_part_booked"
            ),
            pytest.param(
                mc.EVENT_EXIT_PENDING_PART_COMPLETED,
                executor._EVENT_PENDING_PART_COMPLETED,
                id="exit_pending_part_completed",
            ),
            pytest.param(
                mc.EVENT_EXIT_PENDING_PART_COMPLETED,
                reconciliation_driver._EVENT_PENDING_PART_COMPLETED,
                id="exit_pending_part_completed-driver",
            ),
            pytest.param(
                mc.EVENT_BOOT_PENDING_PART_COMPLETED,
                modes._EVENT_BOOT_PENDING_PART_COMPLETED,
                id="boot_pending_part_completed",
            ),
            pytest.param(
                mc.EVENT_CLOSE_DUST_BOOKED,
                executor._EVENT_CLOSE_DUST_BOOKED,
                id="close_dust_booked",
            ),
            pytest.param(
                mc.EVENT_BOOT_DUST_CLOSED, modes._EVENT_BOOT_DUST_CLOSED, id="boot_dust_closed"
            ),
            pytest.param(
                mc.EVENT_BOOT_ORPHAN_SALE, modes._EVENT_ORPHAN_SALE, id="boot_orphan_sale"
            ),
            pytest.param(
                mc.EVENT_CLOSE_BOOKING_PENDING,
                executor._EVENT_CLOSE_BOOKING_PENDING,
                id="close_booking_pending",
            ),
            pytest.param(
                mc.EVENT_BOOT_BOOKING_RESTORED,
                modes._EVENT_BOOKING_RESTORED,
                id="boot_booking_restored",
            ),
        ],
    )
    def test_each_event_name_is_the_value_its_emitter_logs(self, script: str, source: str) -> None:
        assert script == source

    def test_the_deferred_mark_is_the_key_the_driver_writes(self) -> None:
        """The one literal that is a KEY and not an event: ``booked_after_pending``."""
        written = inspect.getsource(reconciliation_driver.ReconciliationDriver._book_pending)

        assert f'"{mc.DEFERRED_MARK}": True' in written


class TestTheCommandLine:
    def test_a_path_under_logs_is_refused_before_a_byte_is_read(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """MUTATION: the refusal removed (``b8``)."""
        live = tmp_path / "logs" / "trading_bot.log"
        live.parent.mkdir()
        live.write_text(booked() + "\n", encoding="utf-8")

        status = mc.main([str(live)])

        assert status == 2
        assert "REFUSED" in capsys.readouterr().err

    def test_it_prints_the_digest_and_the_counts_writes_nothing_and_exits_clean(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        capture = tmp_path / "capture.log"
        text = "\n".join([placed(), booked()]) + "\n"
        capture.write_bytes(text.encode("utf-8"))
        before = sorted(p.name for p in tmp_path.iterdir())

        status = mc.main([str(capture)])

        out = capsys.readouterr().out
        assert status == 0
        assert f"capture sha256 : {hashlib.sha256(text.encode('utf-8')).hexdigest()}" in out
        assert "whole close      : 1" in out
        assert "hold duration" in out
        assert sorted(p.name for p in tmp_path.iterdir()) == before

    def test_an_anomaly_gives_exit_one_and_is_printed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        capture = tmp_path / "capture.log"
        capture.write_text(line("exit_part_booked", order_id="1") + "\n", encoding="utf-8")

        status = mc.main([str(capture)])

        assert status == 1
        assert "missing field symbol" in capsys.readouterr().out
