"""The M5p in-sample runner's judgement, guard and span check, on invented worlds only.

Every expectation is the one ``docs/RUN_LEDGER_M5P.md`` section 12 predicted before the runner existed: the 208
Mondays, the invested-weeks fixture worked by hand, the judge worlds built from four deterministic cycles, the
gates at their boundaries, and the guard's refusal codes. No real return, price or Sharpe of ``data/m5p`` is read
here: the one real file read is the repository's own text, to pin two constants against the records they cite.
"""

from __future__ import annotations

import hashlib
import inspect
import io
import json
import re
import subprocess
import sys
import zipfile
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from trading_bot.backtesting.m5p.rebalance import CostModel, Fill, Side
from trading_bot.backtesting.sharpe_stats import (
    deflated_sharpe,
    sharpe,
    skewness_kurtosis,
    stationary_bootstrap_bounds,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import m5p_evaluate as ev

ROOT = Path(__file__).resolve().parents[2]
GRID = ((3, 2), (3, 4), (5, 2), (5, 4))
NAMES = ("mom_k3_l2w", "mom_k3_l4w", "mom_k5_l2w", "mom_k5_l4w")


def cycle(values: Sequence[float], days: int = 300) -> tuple[float, ...]:
    return tuple(values[index % len(values)] for index in range(days))


STRONG = cycle((0.02, 0.01, 0.015, 0.012, 0.018, 0.01, 0.016, 0.011, 0.019, 0.013))
WEAK = cycle((0.01, -0.01, 0.012, -0.011, 0.009, -0.009, 0.011, -0.012, 0.008, -0.008))
LOW = cycle((0.001, -0.002))
HIGH = cycle((0.0150, 0.0149, 0.0151, 0.0150))
FLAT = tuple(0.0 for _ in range(300))
BOOT = {"resamples": 400}


def runs_of(
    series: Sequence[Sequence[float]], weeks: Sequence[int] = (60, 60, 60, 60)
) -> tuple[ev.CandidateRun, ...]:
    return tuple(
        ev.CandidateRun(
            name=f"mom_k{k}_l{lookback}w",
            k=k,
            lookback_weeks=lookback,
            invested_weeks=count,
            returns=tuple(returns),
        )
        for (k, lookback), returns, count in zip(GRID, series, weeks, strict=True)
    )


def row(
    name: str, k: int, weeks: int, sharpe_annual: float, status: str = "PASS"
) -> ev.CandidateJudgement:
    return ev.CandidateJudgement(
        name=name,
        k=k,
        lookback_weeks=2,
        invested_weeks=weeks,
        days=300,
        sharpe_annual=sharpe_annual,
        sharpe_daily=sharpe_annual / 19.0,
        skew=0.0,
        kurt=3.0,
        boot_p5=1.0,
        boot_error=None,
        dsr=0.99,
        benchmark_annual=0.0,
        gates=ev.Gates(True, True, True, True),
        status=status,
    )


class TestTheConstantsAreThePreRegistrations:
    def test_the_in_sample_window_and_the_reserved_one(self) -> None:
        assert date(2020, 1, 1) == ev.IN_SAMPLE_BEGIN
        assert date(2024, 1, 1) == ev.IN_SAMPLE_END
        assert date(2024, 1, 1) == ev.RESERVED_BEGIN
        assert date(2026, 10, 1) == ev.RESERVED_END

    def test_the_gate_settings(self) -> None:
        assert ev.MIN_INVESTED_WEEKS == 52
        assert ev.DSR_MIN == 0.95
        assert ev.BOOTSTRAP_P == 1 / 20
        assert ev.RESAMPLES == 10_000
        assert ev.SEED == 20_261_121

    def test_the_trial_count_is_the_ledger_total_plus_four(self) -> None:
        assert (ev.LEDGER_TRIALS, ev.M5P_TRIALS, ev.N_TRIALS) == (223, 4, 227)
        assert len(ev.M5N_DAILY_SHARPES) == 6

    def test_the_ledger_total_is_the_row_the_m5n_history_records(self) -> None:
        history = (ROOT / "docs" / "PHASE_HISTORY.md").read_text(encoding="utf-8")
        assert "**223 = 1 + 216 + 6**" in history

    def test_each_m5n_sharpe_rounds_to_the_log_entry_8_figure(self) -> None:
        log = (ROOT / "docs" / "research" / "LOG.md").read_text(encoding="utf-8")
        annual: dict[str, float] = {}
        for line in log.splitlines():
            match = re.match(r"\| (C[1-6]) \|", line)
            if match is not None:
                annual[match.group(1)] = float(line.split("|")[5].strip())
        assert sorted(annual) == ["C1", "C2", "C3", "C4", "C5", "C6"]
        for label, daily in zip(sorted(annual), ev.M5N_DAILY_SHARPES, strict=True):
            assert round(daily * 365**0.5, 4) == annual[label]

    def test_the_frozen_set_is_the_eight_paths_in_the_charters_order(self) -> None:
        assert ev.FROZEN_PATHS == (
            "docs/M5P_PREREGISTRATION.md",
            "scripts/m5p_evaluate.py",
            "src/trading_bot/backtesting/sharpe_stats.py",
            "src/trading_bot/backtesting/m5p/ranking.py",
            "src/trading_bot/backtesting/m5p/rebalance.py",
            "src/trading_bot/backtesting/m5p/candidates.py",
            "docs/research/m5p/MANIFEST_1d.jsonl",
            "docs/research/m5p/RULES.json",
        )

    def test_the_gate_names_are_in_the_preregistrations_order(self) -> None:
        assert ev.GATES == ("weeks", "bootstrap", "dsr", "benchmark")


class TestTheReservedWindowSpan:
    @pytest.mark.parametrize(
        ("begin", "end"),
        [
            (date(2020, 1, 1), date(2024, 1, 1)),
            (date(2020, 1, 1), date(2020, 7, 1)),
            (date(2026, 10, 1), date(2026, 11, 1)),
            (date(2019, 7, 1), date(2019, 8, 1)),
        ],
    )
    def test_a_span_clear_of_the_window_is_accepted(self, begin: date, end: date) -> None:
        ev.check_span(begin, end)

    @pytest.mark.parametrize(
        ("begin", "end"),
        [
            (date(2020, 1, 1), date(2024, 1, 2)),
            (date(2023, 12, 31), date(2024, 1, 2)),
            (date(2024, 1, 1), date(2024, 1, 2)),
            (date(2025, 6, 1), date(2025, 7, 1)),
            (date(2026, 9, 30), date(2026, 10, 1)),
            (date(2020, 1, 1), date(2027, 1, 1)),
            (date(2024, 6, 1), date(2030, 1, 1)),
        ],
    )
    def test_a_span_that_touches_the_window_is_refused(self, begin: date, end: date) -> None:
        with pytest.raises(ev.GuardError) as caught:
            ev.check_span(begin, end)
        assert caught.value.code == "reserved_window_span"

    def test_the_last_day_before_the_window_is_not_touching(self) -> None:
        ev.check_span(date(2023, 12, 31), date(2024, 1, 1))

    def test_the_first_day_after_the_window_is_not_touching(self) -> None:
        ev.check_span(date(2026, 10, 1), date(2026, 10, 2))

    @pytest.mark.parametrize(
        ("begin", "end"),
        [(date(2020, 1, 1), date(2020, 1, 1)), (date(2020, 2, 1), date(2020, 1, 1))],
    )
    def test_an_empty_or_backward_span_is_refused_as_an_input(self, begin: date, end: date) -> None:
        with pytest.raises(ev.InputError):
            ev.check_span(begin, end)


class TestTheCalendar:
    def test_the_in_sample_window_has_208_mondays_from_the_sixth_of_january(self) -> None:
        mondays = ev.rebalance_mondays(ev.IN_SAMPLE_BEGIN, ev.IN_SAMPLE_END)
        assert len(mondays) == 208
        assert mondays[0] == date(2020, 1, 6)
        assert mondays[-1] == date(2023, 12, 25)
        assert {monday.weekday() for monday in mondays} == {0}

    def test_a_monday_begin_is_itself_the_first_and_an_exclusive_end_is_not_included(self) -> None:
        assert ev.rebalance_mondays(date(2020, 1, 6), date(2020, 1, 20)) == (
            date(2020, 1, 6),
            date(2020, 1, 13),
        )
        assert ev.rebalance_mondays(date(2020, 1, 6), date(2020, 1, 21)) == (
            date(2020, 1, 6),
            date(2020, 1, 13),
            date(2020, 1, 20),
        )

    def test_a_sunday_begin_starts_on_the_next_day(self) -> None:
        assert ev.rebalance_mondays(date(2020, 1, 5), date(2020, 1, 8)) == (date(2020, 1, 6),)

    def test_a_span_without_a_monday_has_none(self) -> None:
        assert ev.rebalance_mondays(date(2020, 1, 7), date(2020, 1, 13)) == ()


def fill(day: date, symbol: str, side: Side, quantity: str) -> Fill:
    return Fill(
        day=day,
        symbol=symbol,
        side=side,
        quantity=Decimal(quantity),
        price=Decimal(10),
        fee=Decimal(0),
        reason="test",
    )


WEEKS_FIXTURE = (
    fill(date(2020, 1, 6), "AAAUSDT", Side.BUY, "2"),
    fill(date(2020, 1, 20), "AAAUSDT", Side.SELL, "2"),
    fill(date(2020, 1, 27), "BBBUSDT", Side.BUY, "1"),
    fill(date(2020, 1, 29), "BBBUSDT", Side.SELL, "1"),
    fill(date(2020, 2, 10), "CCCUSDT", Side.BUY, "3"),
    fill(date(2020, 2, 17), "CCCUSDT", Side.SELL, "1"),
)


class TestInvestedWeeks:
    def test_the_hand_worked_fixture_is_five_weeks_of_seven(self) -> None:
        assert ev.invested_weeks(WEEKS_FIXTURE, date(2020, 1, 1), date(2020, 2, 18)) == 5

    def test_the_input_order_does_not_matter(self) -> None:
        shuffled = tuple(reversed(WEEKS_FIXTURE))
        assert ev.invested_weeks(shuffled, date(2020, 1, 1), date(2020, 2, 18)) == 5

    def test_a_position_carried_through_a_monday_counts(self) -> None:
        fills = (fill(date(2020, 1, 6), "AAAUSDT", Side.BUY, "2"),)
        assert ev.invested_weeks(fills, date(2020, 1, 1), date(2020, 2, 18)) == 7

    def test_a_fill_before_the_first_monday_is_replayed(self) -> None:
        early = (fill(date(2020, 1, 1), "DDDUSDT", Side.BUY, "4"), *WEEKS_FIXTURE)
        assert ev.invested_weeks(early, date(2020, 1, 1), date(2020, 2, 18)) == 7

    def test_a_partial_sale_still_holds_the_pair(self) -> None:
        fills = (
            fill(date(2020, 1, 6), "AAAUSDT", Side.BUY, "2"),
            fill(date(2020, 1, 13), "AAAUSDT", Side.SELL, "1"),
        )
        assert ev.invested_weeks(fills, date(2020, 1, 1), date(2020, 1, 14)) == 2

    def test_a_sale_in_the_middle_of_a_week_ends_that_weeks_holding(self) -> None:
        fills = (
            fill(date(2020, 1, 6), "AAAUSDT", Side.BUY, "2"),
            fill(date(2020, 1, 8), "AAAUSDT", Side.SELL, "2"),
        )
        assert ev.invested_weeks(fills, date(2020, 1, 1), date(2020, 1, 21)) == 1

    def test_a_fill_after_the_span_is_not_replayed(self) -> None:
        fills = (fill(date(2020, 3, 2), "AAAUSDT", Side.BUY, "2"),)
        assert ev.invested_weeks(fills, date(2020, 1, 1), date(2020, 2, 18)) == 0

    def test_no_fills_is_no_weeks(self) -> None:
        assert ev.invested_weeks((), date(2020, 1, 1), date(2020, 2, 18)) == 0

    def test_two_pairs_held_at_once_count_the_week_once(self) -> None:
        fills = (
            fill(date(2020, 1, 6), "AAAUSDT", Side.BUY, "2"),
            fill(date(2020, 1, 6), "BBBUSDT", Side.BUY, "2"),
        )
        assert ev.invested_weeks(fills, date(2020, 1, 1), date(2020, 1, 7)) == 1

    def test_a_sale_of_more_than_is_held_is_refused(self) -> None:
        fills = (
            fill(date(2020, 1, 6), "AAAUSDT", Side.BUY, "2"),
            fill(date(2020, 1, 7), "AAAUSDT", Side.SELL, "3"),
        )
        with pytest.raises(ev.RunnerError):
            ev.invested_weeks(fills, date(2020, 1, 1), date(2020, 1, 14))

    def test_a_sale_of_an_unheld_pair_is_refused(self) -> None:
        fills = (fill(date(2020, 1, 6), "AAAUSDT", Side.SELL, "1"),)
        with pytest.raises(ev.RunnerError):
            ev.invested_weeks(fills, date(2020, 1, 1), date(2020, 1, 14))


class TestThePooledDeflatedSharpeRatio:
    POOLS = (
        (0.01, 0.02, 0.03),
        (-0.04, 0.0, 0.01, 0.07),
        (0.0390254243, 0.026619422, 0.0264710504, -0.0375332165, 0.004275749),
    )

    @pytest.mark.parametrize("pool", POOLS)
    def test_it_equals_the_estimators_own_where_the_counts_agree(
        self, pool: tuple[float, ...]
    ) -> None:
        pooled = ev.deflated_sharpe_pooled(0.05, pool, 400, 0.3, 6.0, len(pool))
        assert pooled == deflated_sharpe(0.05, pool, 400, 0.3, 6.0, len(pool))

    def test_more_trials_deflate_more(self) -> None:
        pool = self.POOLS[2]
        values = [ev.deflated_sharpe_pooled(0.1, pool, 1461, 0.0, 6.0, n) for n in (5, 50, 227)]
        assert values[0] > values[1] > values[2]

    def test_only_the_variance_of_the_pool_enters(self) -> None:
        pool = self.POOLS[2]
        shifted = tuple(value + 0.5 for value in pool)
        base = ev.deflated_sharpe_pooled(0.1, pool, 300, 0.0, 6.0, 227)
        assert 0.1 < base < 0.99
        assert ev.deflated_sharpe_pooled(0.1, shifted, 300, 0.0, 6.0, 227) == pytest.approx(
            base, rel=1e-9
        )

    def test_a_longer_series_is_more_confident_of_the_same_sharpe(self) -> None:
        pool = self.POOLS[2]
        short = ev.deflated_sharpe_pooled(0.12, pool, 300, 0.0, 6.0, 227)
        long = ev.deflated_sharpe_pooled(0.12, pool, 1461, 0.0, 6.0, 227)
        assert long > short

    def test_the_expected_maximum_of_the_six_m5n_trials_at_227(self) -> None:
        sr0 = ev.deflation_benchmark(ev.M5N_DAILY_SHARPES, 227)
        assert sr0 == pytest.approx(0.07605114825762875, rel=1e-12)
        assert sr0 * 365**0.5 == pytest.approx(1.4529551473551747, rel=1e-12)

    def test_fewer_trials_than_the_pool_is_refused(self) -> None:
        with pytest.raises(ValueError, match="cannot be fewer"):
            ev.deflated_sharpe_pooled(0.1, (0.0, 0.1, 0.2), 300, 0.0, 3.0, 2)

    @pytest.mark.parametrize("pool", [(), (0.1,)])
    def test_a_pool_of_fewer_than_two_is_refused(self, pool: tuple[float, ...]) -> None:
        with pytest.raises(ValueError, match="at least two"):
            ev.deflated_sharpe_pooled(0.1, pool, 300, 0.0, 3.0, 227)

    def test_fewer_than_two_returns_is_refused(self) -> None:
        with pytest.raises(ValueError, match="t must be at least 2"):
            ev.deflated_sharpe_pooled(0.1, (0.0, 0.1), 1, 0.0, 3.0, 227)

    @pytest.mark.parametrize("bad", [float("nan"), float("inf")])
    def test_a_non_finite_input_is_refused(self, bad: float) -> None:
        with pytest.raises(ValueError, match="finite"):
            ev.deflated_sharpe_pooled(bad, (0.0, 0.1), 300, 0.0, 3.0, 227)
        with pytest.raises(ValueError, match="finite"):
            ev.deflated_sharpe_pooled(0.1, (0.0, bad), 300, 0.0, 3.0, 227)

    def test_an_undefined_variance_term_is_refused(self) -> None:
        with pytest.raises(ValueError, match="undefined"):
            ev.deflated_sharpe_pooled(1.0, (0.0, 0.1), 300, 10.0, 1.0, 227)


class TestTheGatesAtTheirBoundaries:
    @staticmethod
    def gates(
        weeks: int = 60,
        bootstrap_p5: float | None = 0.5,
        dsr: float = 0.99,
        sharpe_annual: float = 1.0,
        benchmark_annual: float = 0.5,
    ) -> ev.Gates:
        return ev.evaluate_gates(
            weeks=weeks,
            bootstrap_p5=bootstrap_p5,
            dsr=dsr,
            sharpe_annual=sharpe_annual,
            benchmark_annual=benchmark_annual,
        )

    def test_everything_clear_passes(self) -> None:
        gates = self.gates()
        assert gates.failed() == ()
        assert ev.status_of(gates) == "PASS"

    def test_fifty_one_weeks_fails_and_fifty_two_passes(self) -> None:
        assert self.gates(weeks=51).weeks is False
        assert self.gates(weeks=52).weeks is True

    def test_a_bootstrap_percentile_of_zero_fails_and_a_hair_above_passes(self) -> None:
        assert self.gates(bootstrap_p5=0.0).bootstrap is False
        assert self.gates(bootstrap_p5=1e-12).bootstrap is True
        assert self.gates(bootstrap_p5=-1e-12).bootstrap is False

    def test_no_bootstrap_at_all_fails(self) -> None:
        assert self.gates(bootstrap_p5=None).bootstrap is False

    def test_a_deflated_sharpe_of_exactly_the_bar_fails_and_above_passes(self) -> None:
        assert self.gates(dsr=0.95).dsr is False
        assert self.gates(dsr=0.9500001).dsr is True
        assert self.gates(dsr=0.9499999).dsr is False

    def test_a_sharpe_equal_to_the_benchmarks_fails_and_above_passes(self) -> None:
        assert self.gates(sharpe_annual=0.5, benchmark_annual=0.5).benchmark is False
        assert self.gates(sharpe_annual=0.5000001, benchmark_annual=0.5).benchmark is True
        assert self.gates(sharpe_annual=-0.2, benchmark_annual=-0.3).benchmark is True

    def test_each_gate_decides_alone(self) -> None:
        assert self.gates(weeks=10).failed() == ("weeks",)
        assert self.gates(bootstrap_p5=-1.0).failed() == ("bootstrap",)
        assert self.gates(dsr=0.1).failed() == ("dsr",)
        assert self.gates(sharpe_annual=0.1).failed() == ("benchmark",)

    def test_failures_are_listed_in_the_preregistrations_order(self) -> None:
        gates = self.gates(weeks=1, bootstrap_p5=None, dsr=0.0, sharpe_annual=0.0)
        assert gates.failed() == ("weeks", "bootstrap", "dsr", "benchmark")
        assert ev.status_of(gates) == "FAILED (weeks, bootstrap, dsr, benchmark)"
        assert gates.by_name() == {
            "weeks": False,
            "bootstrap": False,
            "dsr": False,
            "benchmark": False,
        }


class TestSelection:
    def test_none_passing_is_a_fail(self) -> None:
        rows = [row("a", 3, 60, 1.0, "FAILED (dsr)"), row("b", 5, 60, 2.0, "FAILED (weeks)")]
        assert ev.select(rows) == ("FAIL", None, ())

    def test_no_rows_is_a_fail(self) -> None:
        assert ev.select([]) == ("FAIL", None, ())

    def test_the_higher_sharpe_wins(self) -> None:
        rows = [row("a", 3, 90, 1.0), row("b", 5, 60, 1.5), row("c", 3, 70, 1.2)]
        assert ev.select(rows) == ("SELECTED", "b", ())

    def test_a_failed_row_is_never_selected_whatever_its_sharpe(self) -> None:
        rows = [row("a", 3, 60, 1.0), row("b", 5, 60, 9.0, "FAILED (dsr)")]
        assert ev.select(rows) == ("SELECTED", "a", ())

    def test_equal_sharpe_goes_to_more_invested_weeks(self) -> None:
        rows = [row("a", 3, 60, 1.0), row("b", 5, 61, 1.0)]
        assert ev.select(rows) == ("SELECTED", "b", ())

    def test_equal_sharpe_and_weeks_goes_to_the_smaller_k(self) -> None:
        rows = [row("a", 5, 60, 1.0), row("b", 3, 60, 1.0)]
        assert ev.select(rows) == ("SELECTED", "b", ())

    def test_a_tie_on_all_three_is_indeterminate_and_names_both(self) -> None:
        rows = [row("mom_k3_l2w", 3, 60, 1.0), row("mom_k3_l4w", 3, 60, 1.0), row("c", 5, 60, 0.5)]
        assert ev.select(rows) == ("INDETERMINATE", None, ("mom_k3_l2w", "mom_k3_l4w"))

    def test_a_lower_sharpe_with_more_weeks_does_not_win(self) -> None:
        rows = [row("a", 3, 52, 1.1), row("b", 5, 200, 1.0)]
        assert ev.select(rows) == ("SELECTED", "a", ())


class TestTheJudgeWorlds:
    def judged(
        self,
        series: Sequence[Sequence[float]],
        benchmark: Sequence[float] = LOW,
        weeks: Sequence[int] = (60, 60, 60, 60),
    ) -> ev.Judgement:
        return ev.judge(runs_of(series, weeks), benchmark, **BOOT)

    def test_no_pass(self) -> None:
        judgement = self.judged([WEAK, WEAK, WEAK, WEAK])
        assert judgement.outcome == "FAIL"
        assert judgement.selected is None
        assert [c.status for c in judgement.candidates] == ["FAILED (bootstrap, dsr)"] * 4
        assert all(c.gates.weeks and c.gates.benchmark for c in judgement.candidates)

    def test_one_pass_is_selected(self) -> None:
        judgement = self.judged([STRONG, WEAK, WEAK, WEAK])
        first = judgement.candidates[0]
        assert (judgement.outcome, judgement.selected) == ("SELECTED", "mom_k3_l2w")
        assert first.status == "PASS"
        assert first.boot_p5 is not None and first.boot_p5 > 0.0
        assert first.dsr > 0.95
        assert [c.status for c in judgement.candidates[1:]] == ["FAILED (bootstrap, dsr)"] * 3

    def test_the_candidates_keep_their_order_and_identity(self) -> None:
        judgement = self.judged([WEAK, WEAK, WEAK, STRONG])
        assert [c.name for c in judgement.candidates] == list(NAMES)
        assert [(c.k, c.lookback_weeks) for c in judgement.candidates] == list(GRID)
        assert judgement.selected == "mom_k5_l4w"

    def test_a_floor_failure_at_fifty_one_weeks_and_a_pass_at_fifty_two(self) -> None:
        short = self.judged([STRONG, WEAK, WEAK, WEAK], weeks=(51, 60, 60, 60))
        assert short.candidates[0].status == "FAILED (weeks)"
        assert (short.outcome, short.selected) == ("FAIL", None)
        enough = self.judged([STRONG, WEAK, WEAK, WEAK], weeks=(52, 60, 60, 60))
        assert enough.candidates[0].status == "PASS"
        assert (enough.outcome, enough.selected) == ("SELECTED", "mom_k3_l2w")

    def test_a_higher_benchmark_decides_alone(self) -> None:
        judgement = self.judged([STRONG, WEAK, WEAK, WEAK], benchmark=HIGH)
        assert judgement.candidates[0].status == "FAILED (benchmark)"
        assert (judgement.outcome, judgement.selected) == ("FAIL", None)

    def test_a_benchmark_equal_to_the_candidate_fails_it(self) -> None:
        judgement = self.judged([STRONG, WEAK, WEAK, WEAK], benchmark=STRONG)
        assert judgement.candidates[0].status == "FAILED (benchmark)"

    def test_a_lower_benchmark_lets_it_pass(self) -> None:
        judgement = self.judged([STRONG, WEAK, WEAK, WEAK], benchmark=LOW)
        assert judgement.candidates[0].gates.benchmark is True
        assert judgement.benchmark_annual == pytest.approx(sharpe(LOW), rel=1e-12)

    def test_a_candidate_with_no_variance_gives_no_verdict(self) -> None:
        with pytest.raises(ev.RunnerError, match="mom_k5_l4w has no Sharpe"):
            self.judged([STRONG, WEAK, WEAK, FLAT])

    def test_a_benchmark_with_no_variance_gives_no_verdict(self) -> None:
        with pytest.raises(ev.RunnerError, match="the benchmark has no Sharpe"):
            self.judged([STRONG, WEAK, WEAK, WEAK], benchmark=FLAT)

    def test_the_deflation_pools_the_six_recorded_sharpes_with_the_four_candidates(self) -> None:
        judgement = self.judged([STRONG, WEAK, WEAK, WEAK])
        first = judgement.candidates[0]
        dailies = [c.sharpe_daily for c in judgement.candidates]
        pool = [*ev.M5N_DAILY_SHARPES, *dailies]
        skew, kurt = skewness_kurtosis(STRONG)
        assert first.dsr == ev.deflated_sharpe_pooled(
            first.sharpe_daily, pool, 300, skew, kurt, 227
        )
        assert first.dsr != ev.deflated_sharpe_pooled(
            first.sharpe_daily, dailies, 300, skew, kurt, 227
        )
        assert judgement.trials == 227
        assert judgement.sr0_daily == ev.deflation_benchmark(pool, 227)

    def test_the_reported_figures_are_the_estimators(self) -> None:
        first = self.judged([STRONG, WEAK, WEAK, WEAK]).candidates[0]
        assert first.sharpe_annual == sharpe(STRONG)
        assert first.sharpe_daily == sharpe(STRONG, annualise=False)
        assert (first.skew, first.kurt) == skewness_kurtosis(STRONG)
        assert first.days == 300

    def test_the_bootstrap_uses_the_registered_block_length_and_seed(self) -> None:
        first = self.judged([WEAK, WEAK, WEAK, WEAK]).candidates[0]
        direct = stationary_bootstrap_bounds(WEAK, p=1 / 20, resamples=400, seed=20_261_121)
        assert first.boot_p5 == direct.p5

    def test_a_different_trial_count_moves_the_deflated_sharpe(self) -> None:
        few = ev.judge(runs_of([STRONG, WEAK, WEAK, WEAK]), LOW, trials=10, **BOOT)
        many = self.judged([STRONG, WEAK, WEAK, WEAK])
        assert few.candidates[0].dsr > many.candidates[0].dsr
        assert few.trials == 10

    def test_an_empty_candidate_list_is_refused(self) -> None:
        with pytest.raises(ValueError, match="no candidate"):
            ev.judge((), LOW, **BOOT)

    @pytest.mark.parametrize(("resamples", "p"), [(0, 0.05), (400, 0.0), (400, 1.5)])
    def test_invalid_bootstrap_settings_are_refused(self, resamples: int, p: float) -> None:
        with pytest.raises(ValueError, match="invalid bootstrap settings"):
            ev.judge(runs_of([WEAK] * 4), LOW, resamples=resamples, p=p)

    def test_the_defaults_are_the_registered_settings(self) -> None:
        signature = inspect.signature(ev.judge)
        assert signature.parameters["trials"].default == 227
        assert signature.parameters["prior"].default == ev.M5N_DAILY_SHARPES
        assert signature.parameters["resamples"].default == 10_000
        assert signature.parameters["seed"].default == 20_261_121
        assert signature.parameters["p"].default == 1 / 20


class TestAFlipThatDecidesNothing:
    SLIPPAGE = CostModel(fee=Decimal("0.001"), slippage=Decimal("0.0025"))

    def assembled(self, base: ev.World, sensitive: ev.World) -> ev.Evaluation:
        return ev.assemble_evaluation(
            date(2020, 1, 1),
            date(2024, 1, 1),
            base,
            [("slip_0.25", self.SLIPPAGE, sensitive)],
            {"docs/M5P_PREREGISTRATION.md": "a" * 64},
            **BOOT,
        )

    def test_a_sensitivity_that_would_select_changes_neither_the_outcome_nor_the_exit_code(
        self,
    ) -> None:
        base = ev.World(runs_of([WEAK] * 4), LOW)
        sensitive = ev.World(runs_of([STRONG, WEAK, WEAK, WEAK]), LOW)
        evaluation = self.assembled(base, sensitive)
        beside = evaluation.sensitivities[0]
        assert beside.flips == (
            ev.Flip("mom_k3_l2w", "bootstrap", False, True),
            ev.Flip("mom_k3_l2w", "dsr", False, True),
        )
        assert beside.would_select == "mom_k3_l2w"
        assert beside.judgement.outcome == "SELECTED"
        assert evaluation.judgement.outcome == "FAIL"
        assert evaluation.judgement.selected is None
        assert ev.exit_code(evaluation) == 0

    def test_a_sensitivity_that_would_not_select_is_none(self) -> None:
        base = ev.World(runs_of([STRONG, WEAK, WEAK, WEAK]), LOW)
        worse = ev.World(runs_of([WEAK] * 4), LOW)
        evaluation = self.assembled(base, worse)
        assert evaluation.sensitivities[0].would_select == "none"
        assert evaluation.judgement.selected == "mom_k3_l2w"
        assert evaluation.sensitivities[0].flips == (
            ev.Flip("mom_k3_l2w", "bootstrap", True, False),
            ev.Flip("mom_k3_l2w", "dsr", True, False),
        )

    def test_a_sensitivity_identical_to_the_base_flips_nothing(self) -> None:
        world = ev.World(runs_of([STRONG, WEAK, WEAK, WEAK]), LOW)
        evaluation = self.assembled(world, world)
        assert evaluation.sensitivities[0].flips == ()

    def test_the_evaluation_carries_its_span_and_the_frozen_digests(self) -> None:
        world = ev.World(runs_of([WEAK] * 4), LOW)
        evaluation = self.assembled(world, world)
        assert (evaluation.begin, evaluation.end_exclusive) == (date(2020, 1, 1), date(2024, 1, 1))
        assert evaluation.frozen == {"docs/M5P_PREREGISTRATION.md": "a" * 64}
        assert evaluation.sensitivities[0].name == "slip_0.25"
        assert evaluation.sensitivities[0].costs == self.SLIPPAGE

    def test_judgements_of_different_candidates_cannot_be_compared(self) -> None:
        one = ev.judge(runs_of([WEAK] * 4), LOW, **BOOT)
        renamed = tuple(
            ev.CandidateRun("other", r.k, r.lookback_weeks, r.invested_weeks, r.returns)
            for r in runs_of([WEAK] * 4)
        )
        two = ev.judge(renamed, LOW, **BOOT)
        with pytest.raises(ValueError, match="do not list the same candidates"):
            ev.flips_between(one, two)

    def test_would_select_names_an_unbroken_tie(self) -> None:
        tied = ev.Judgement(
            candidates=(),
            outcome="INDETERMINATE",
            selected=None,
            tied=("a", "b"),
            trials=227,
            sr0_daily=0.0,
            benchmark_annual=0.0,
        )
        world = ev.World(runs_of([WEAK] * 4), LOW)
        beside = ev.Sensitivity("x", self.SLIPPAGE, world, tied, ())
        assert beside.would_select == "indeterminate"

    def test_an_unbroken_tie_in_the_base_is_exit_code_one(self) -> None:
        world = ev.World(runs_of([WEAK] * 4), LOW)
        evaluation = self.assembled(world, world)
        tied = ev.Judgement((), "INDETERMINATE", None, ("a", "b"), 227, 0.0, 0.0)
        stopped = ev.Evaluation(
            evaluation.begin, evaluation.end_exclusive, world, tied, (), evaluation.frozen
        )
        assert ev.exit_code(stopped) == 1
        assert ev.exit_code(evaluation) == 0


# ---- the guard, on a throwaway repository ----------------------------------------------------------------

FILES: dict[str, bytes] = {path: f"# {path}, as frozen\n".encode() for path in ev.FROZEN_PATHS}


class Repo:
    """A throwaway git repository the guard is pointed at."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def git(self, *args: str) -> str:
        done = subprocess.run(
            [
                "git",
                "-C",
                str(self.path),
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.autocrlf=false",
                "-c",
                "core.fsmonitor=false",
                *args,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        return done.stdout.strip()

    def write(self, relative: str, data: bytes) -> None:
        target = self.path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")


def digest_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def charter_lines(
    drop: tuple[str, ...] = (), extra: tuple[str, ...] = (), files: dict[str, bytes] | None = None
) -> list[str]:
    source = files if files is not None else FILES
    lines = ["# charter", ""]
    for path in ev.FROZEN_PATHS:
        if path not in drop:
            lines.append(f"M5P frozen digest {path} {digest_of(source[path])}")
    return [*lines, *extra, ""]


def make_repo(
    tmp_path: Path,
    *,
    lines: list[str] | None = None,
    charter: bytes | None = None,
    files: dict[str, bytes] | None = None,
) -> Repo:
    repo = Repo(tmp_path / "repo")
    repo.path.mkdir(parents=True)
    repo.git("init", "-q")
    repo.git("symbolic-ref", "HEAD", "refs/heads/main")
    source = files if files is not None else FILES
    for path, data in source.items():
        repo.write(path, data)
    recorded = charter_lines(files=source) if lines is None else lines
    body = charter if charter is not None else "\n".join(recorded).encode("utf-8")
    repo.write(ev.CHARTER_PATH, body)
    repo.commit("frozen files and the charter")
    return repo


def refusal(root: Path) -> str:
    with pytest.raises(ev.GuardError) as caught:
        ev.check_guard(root)
    return caught.value.code


class TestTheGuardAccepts:
    def test_a_charter_that_records_every_frozen_file_returns_the_digests(
        self, tmp_path: Path
    ) -> None:
        repo = make_repo(tmp_path)
        assert ev.check_guard(repo.path) == {p: digest_of(d) for p, d in FILES.items()}

    def test_other_lines_in_the_charter_do_no_harm(self, tmp_path: Path) -> None:
        lines = charter_lines(extra=("M5P frozen digest some/other/path.py " + "b" * 64, "prose"))
        repo = make_repo(tmp_path, lines=lines)
        assert set(ev.check_guard(repo.path)) == set(ev.FROZEN_PATHS)


class TestTheGuardRefusesAMissingOrRepeatedLine:
    @pytest.mark.parametrize("path", ev.FROZEN_PATHS)
    def test_each_frozen_path_needs_its_line(self, tmp_path: Path, path: str) -> None:
        repo = make_repo(tmp_path, lines=charter_lines(drop=(path,)))
        with pytest.raises(ev.GuardError, match=re.escape(path)) as caught:
            ev.check_guard(repo.path)
        assert caught.value.code == "digest_line_missing"

    def test_a_line_recorded_twice_is_refused_even_when_both_agree(self, tmp_path: Path) -> None:
        path = ev.FROZEN_PATHS[1]
        again = f"M5P frozen digest {path} {digest_of(FILES[path])}"
        repo = make_repo(tmp_path, lines=charter_lines(extra=(again,)))
        assert refusal(repo.path) == "digest_line_duplicated"

    def test_a_typed_line_that_was_never_committed_does_not_count(self, tmp_path: Path) -> None:
        path = ev.FROZEN_PATHS[0]
        repo = make_repo(tmp_path, lines=charter_lines(drop=(path,)))
        typed = "\n".join(charter_lines()).encode("utf-8")
        repo.write(ev.CHARTER_PATH, typed)
        assert refusal(repo.path) == "digest_line_missing"

    def test_a_charter_with_crlf_line_endings_has_no_matching_line(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, charter="\r\n".join(charter_lines()).encode("utf-8"))
        assert refusal(repo.path) == "digest_line_missing"

    def test_a_line_with_text_after_the_digest_is_not_a_match(self, tmp_path: Path) -> None:
        lines = [line + " (frozen)" if line.startswith("M5P") else line for line in charter_lines()]
        repo = make_repo(tmp_path, lines=lines)
        assert refusal(repo.path) == "digest_line_missing"

    def test_an_upper_case_digest_is_not_a_match(self, tmp_path: Path) -> None:
        lines = [
            line[:-64] + line[-64:].upper() if line.startswith("M5P") else line
            for line in charter_lines()
        ]
        repo = make_repo(tmp_path, lines=lines)
        assert refusal(repo.path) == "digest_line_missing"

    def test_a_line_for_a_path_that_merely_starts_like_a_frozen_one_does_not_count(
        self, tmp_path: Path
    ) -> None:
        path = ev.FROZEN_PATHS[0]
        lines = charter_lines(drop=(path,), extra=(f"M5P frozen digest {path}.bak {'c' * 64}",))
        repo = make_repo(tmp_path, lines=lines)
        assert refusal(repo.path) == "digest_line_missing"

    def test_the_first_unrecorded_path_in_the_frozen_order_is_the_one_reported(
        self, tmp_path: Path
    ) -> None:
        lines = charter_lines(drop=(ev.FROZEN_PATHS[5], ev.FROZEN_PATHS[2]))
        repo = make_repo(tmp_path, lines=lines)
        with pytest.raises(ev.GuardError, match=re.escape(ev.FROZEN_PATHS[2])):
            ev.check_guard(repo.path)


class TestTheGuardRefusesAChangedFile:
    @pytest.mark.parametrize("path", ev.FROZEN_PATHS)
    def test_a_file_edited_after_it_was_recorded_is_refused(
        self, tmp_path: Path, path: str
    ) -> None:
        repo = make_repo(tmp_path)
        repo.write(path, FILES[path] + b"# an edit\n")
        with pytest.raises(ev.GuardError, match=re.escape(path)) as caught:
            ev.check_guard(repo.path)
        assert caught.value.code == "digest_mismatch"

    def test_the_runner_itself_is_among_the_files_a_change_refuses(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        repo.write("scripts/m5p_evaluate.py", b"# changed\n")
        assert refusal(repo.path) == "digest_mismatch"

    def test_a_missing_file_is_refused_as_unreadable(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path)
        (repo.path / ev.RULES_PATH).unlink()
        assert refusal(repo.path) == "digest_file_unreadable"

    def test_the_rules_file_not_existing_yet_refuses_whatever_the_charter_says(
        self, tmp_path: Path
    ) -> None:
        repo = make_repo(tmp_path)
        (repo.path / ev.RULES_PATH).unlink()
        repo.git("add", "-A")
        repo.git("commit", "-q", "-m", "rules removed")
        assert refusal(repo.path) == "digest_file_unreadable"


class TestTheGuardFailsClosed:
    def test_a_directory_that_is_not_a_repository(self, tmp_path: Path) -> None:
        assert refusal(tmp_path) == "charter_unreadable"

    def test_a_repository_without_the_charter_at_head(self, tmp_path: Path) -> None:
        repo = Repo(tmp_path / "repo")
        repo.path.mkdir()
        repo.git("init", "-q")
        repo.write("README", b"nothing\n")
        repo.commit("no charter")
        assert refusal(repo.path) == "charter_unreadable"

    def test_a_charter_that_is_not_utf8(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, charter=b"\xff\xfe not text")
        assert refusal(repo.path) == "charter_unreadable"

    def test_no_git_on_the_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        repo = make_repo(tmp_path)
        monkeypatch.setattr(ev.shutil, "which", lambda name: None)
        assert refusal(repo.path) == "git_unavailable"

    def test_a_git_that_cannot_be_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo = make_repo(tmp_path)

        def broken(*args: object, **kwargs: object) -> None:
            raise OSError("no such executable")

        monkeypatch.setattr(ev.subprocess, "run", broken)
        assert refusal(repo.path) == "git_unavailable"

    def test_the_charter_is_read_before_any_digest_is_checked(self, tmp_path: Path) -> None:
        repo = make_repo(tmp_path, charter=b"\xff\xfe")
        repo.write(ev.RULES_PATH, b"edited\n")
        assert refusal(repo.path) == "charter_unreadable"


# ---- the data path, on invented zips ---------------------------------------------------------------------


def ms_of(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp()) * 1000


def csv_row(day: date, open_: str, close: str, *, unit: int = 1) -> str:
    fields = ["JUNK"] * 12
    fields[0] = str(ms_of(day) * unit)
    fields[1] = open_
    fields[4] = close
    return ",".join(fields)


def zip_of(rows: Sequence[str], names: Sequence[str] = ("X.csv",)) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in names:
            archive.writestr(name, "\n".join(rows) + "\n")
    return buffer.getvalue()


def days_of(month: str) -> list[date]:
    first, following = ev.month_start(month), ev.month_end(month)
    return [first + timedelta(days=offset) for offset in range((following - first).days)]


def month_zip(month: str, price: str) -> bytes:
    return zip_of([csv_row(day, price, price) for day in days_of(month)])


SYMBOLS = ("BTCUSDT", "ETHUSDT", "XRPUSDT")
LEVELS = {"BTCUSDT": "100", "ETHUSDT": "50", "XRPUSDT": "25"}


class Store:
    """A throwaway store: flat-priced monthly zips, the manifest that lists them and a rules file."""

    def __init__(self, tmp_path: Path, last: str = "2020-06") -> None:
        self.data_dir = tmp_path / "store"
        lines: list[str] = []
        for symbol in SYMBOLS:
            for month in ev.month_range("2019-07", last):
                data = month_zip(month, LEVELS[symbol])
                target = self.data_dir / "_zips" / symbol / "1d" / f"{symbol}-1d-{month}.zip"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                record = {
                    "symbol": symbol,
                    "month": month,
                    "sha256": digest_of(data),
                    "rows": len(days_of(month)),
                }
                lines.append(json.dumps(record, sort_keys=True))
        self.manifest = ("\n".join(lines) + "\n").encode("utf-8")
        rules = {s: {"step_size": "0.001", "min_notional": "10"} for s in SYMBOLS}
        self.rules = json.dumps(rules, sort_keys=True).encode("utf-8")

    def files(self) -> dict[str, bytes]:
        return {**FILES, ev.MANIFEST_PATH: self.manifest, ev.RULES_PATH: self.rules}

    def root(self, tmp_path: Path) -> Path:
        base = tmp_path / "root"
        for path, data in (
            (ev.MANIFEST_PATH, self.manifest),
            (ev.RULES_PATH, self.rules),
        ):
            target = base / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return base


class TestMonths:
    def test_a_range_is_inclusive_and_crosses_a_year(self) -> None:
        assert ev.month_range("2019-11", "2020-02") == ("2019-11", "2019-12", "2020-01", "2020-02")
        assert ev.month_range("2020-03", "2020-03") == ("2020-03",)
        assert ev.month_range("2020-04", "2020-03") == ()

    def test_the_end_of_december_is_the_first_of_january(self) -> None:
        assert ev.month_end("2019-12") == date(2020, 1, 1)
        assert ev.month_end("2020-02") == date(2020, 3, 1)
        assert ev.month_start("2020-02") == date(2020, 2, 1)

    @pytest.mark.parametrize("bad", ["2020-13", "2020-00", "20-01", "2020-1", "2020/01", ""])
    def test_a_malformed_month_is_refused(self, bad: str) -> None:
        with pytest.raises(ev.InputError):
            ev.month_start(bad)

    @pytest.mark.parametrize("month", ["2019-07", "2023-12", "2026-10", "2027-01"])
    def test_a_month_clear_of_the_window_is_accepted(self, month: str) -> None:
        ev.check_month(month)

    @pytest.mark.parametrize("month", ["2024-01", "2024-12", "2025-06", "2026-09"])
    def test_a_month_inside_the_window_is_refused(self, month: str) -> None:
        with pytest.raises(ev.GuardError) as caught:
            ev.check_month(month)
        assert caught.value.code == "reserved_window_data"


def manifest_text(*records: Mapping[str, object]) -> bytes:
    return ("\n".join(json.dumps(record) for record in records) + "\n").encode("utf-8")


GOOD = {"symbol": "BTCUSDT", "month": "2020-01", "sha256": "a" * 64, "rows": 31}


class TestTheManifest:
    def write(self, tmp_path: Path, data: bytes) -> Path:
        target = tmp_path / ev.MANIFEST_PATH
        target.parent.mkdir(parents=True)
        target.write_bytes(data)
        return tmp_path

    def test_a_listing_is_read_by_pair_and_month(self, tmp_path: Path) -> None:
        other = {**GOOD, "month": "2020-02", "rows": 29, "bytes": 99}
        read = ev.read_manifest(self.write(tmp_path, manifest_text(GOOD, other)))
        assert read[("BTCUSDT", "2020-01")] == ev.ManifestEntry("BTCUSDT", "2020-01", "a" * 64, 31)
        assert read[("BTCUSDT", "2020-02")].rows == 29

    @pytest.mark.parametrize(
        "record",
        [
            {**GOOD, "symbol": ""},
            {**GOOD, "symbol": 7},
            {**GOOD, "month": "2020-13"},
            {**GOOD, "month": None},
            {**GOOD, "sha256": "A" * 64},
            {**GOOD, "sha256": "a" * 63},
            {**GOOD, "rows": 0},
            {**GOOD, "rows": True},
            {**GOOD, "rows": "31"},
        ],
    )
    def test_a_line_that_is_not_a_complete_entry_is_refused(
        self, tmp_path: Path, record: dict[str, object]
    ) -> None:
        with pytest.raises(ev.InputError):
            ev.read_manifest(self.write(tmp_path, manifest_text(record)))

    def test_a_pair_and_month_listed_twice_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ev.InputError, match="twice"):
            ev.read_manifest(self.write(tmp_path, manifest_text(GOOD, GOOD)))

    @pytest.mark.parametrize("text", [b"not json\n", b"[1, 2]\n", b"\n"])
    def test_a_line_that_is_not_a_json_object_is_refused(self, tmp_path: Path, text: bytes) -> None:
        with pytest.raises(ev.InputError):
            ev.read_manifest(self.write(tmp_path, text))

    def test_a_missing_manifest_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ev.InputError, match="cannot be read"):
            ev.read_manifest(tmp_path)


class TestParseZip:
    def parse(self, rows: Sequence[str], month: str = "2020-01", **kwargs: object) -> list:
        return ev.parse_zip(zip_of(rows, **kwargs), "BTCUSDT", month)  # type: ignore[arg-type]

    def test_a_row_is_its_day_its_open_and_its_close(self) -> None:
        bars = self.parse([csv_row(date(2020, 1, 1), "7195.24", "7230.00")])
        assert len(bars) == 1
        assert (bars[0].symbol, bars[0].day) == ("BTCUSDT", date(2020, 1, 1))
        assert (bars[0].open, bars[0].close) == (Decimal("7195.24"), Decimal("7230.00"))

    def test_no_other_column_is_parsed(self) -> None:
        row = csv_row(date(2020, 1, 1), "10", "11")
        assert row.count("JUNK") == 9
        assert len(self.parse([row])) == 1

    def test_a_microsecond_open_time_is_the_same_day(self) -> None:
        milli = self.parse([csv_row(date(2020, 1, 3), "1", "1")])
        micro = self.parse([csv_row(date(2020, 1, 3), "1", "1", unit=1000)])
        assert milli == micro

    def test_rows_keep_the_files_order(self) -> None:
        rows = [csv_row(date(2020, 1, d), "1", "1") for d in (1, 2, 3)]
        assert [bar.day.day for bar in self.parse(rows)] == [1, 2, 3]

    @pytest.mark.parametrize(
        "row",
        [
            "1577836800000,1,2,3",
            ",".join(["1577836800000"] + ["1"] * 12),
            "157783680000x," + ",".join(["1"] * 11),
            "15778368000000," + ",".join(["1"] * 11),
            "1577836800001," + ",".join(["1"] * 11),
            "1577836800000000001," + ",".join(["1"] * 11),
            "1577836800000001," + ",".join(["1"] * 11),
        ],
    )
    def test_a_row_the_archive_does_not_write_is_refused(self, row: str) -> None:
        with pytest.raises(ev.InputError):
            self.parse([row])

    @pytest.mark.parametrize("price", ["abc", "0", "-5", "NaN", "Infinity", "1.5e", ""])
    def test_a_price_that_is_not_a_positive_decimal_is_refused(self, price: str) -> None:
        with pytest.raises(ev.InputError, match="positive decimal"):
            self.parse([csv_row(date(2020, 1, 1), price, "1")])
        with pytest.raises(ev.InputError, match="positive decimal"):
            self.parse([csv_row(date(2020, 1, 1), "1", price)])

    def test_a_day_outside_the_files_month_is_refused(self) -> None:
        with pytest.raises(ev.InputError, match="outside the month"):
            self.parse([csv_row(date(2020, 2, 1), "1", "1")])
        with pytest.raises(ev.InputError, match="outside the month"):
            self.parse([csv_row(date(2019, 12, 31), "1", "1")])

    def test_a_row_dated_inside_the_reserved_window_is_refused_whatever_the_month(self) -> None:
        with pytest.raises(ev.GuardError) as caught:
            self.parse([csv_row(date(2024, 1, 5), "1", "1")], month="2023-12")
        assert caught.value.code == "reserved_window_data"

    def test_the_last_day_before_the_window_is_read(self) -> None:
        bars = self.parse([csv_row(date(2023, 12, 31), "1", "1")], month="2023-12")
        assert bars[0].day == date(2023, 12, 31)

    def test_a_zip_with_two_files_or_none_or_garbage_is_refused(self) -> None:
        row = csv_row(date(2020, 1, 1), "1", "1")
        with pytest.raises(ev.InputError, match="holds one file"):
            self.parse([row], names=("a.csv", "b.csv"))
        with pytest.raises(ev.InputError, match="holds one file"):
            ev.parse_zip(zip_of([], names=()), "BTCUSDT", "2020-01")
        with pytest.raises(ev.InputError, match="not a zip"):
            ev.parse_zip(b"garbage", "BTCUSDT", "2020-01")

    def test_an_empty_file_is_refused(self) -> None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("X.csv", b"")
        with pytest.raises(ev.InputError, match="no rows"):
            ev.parse_zip(buffer.getvalue(), "BTCUSDT", "2020-01")

    def test_a_blank_line_is_not_a_row(self) -> None:
        with pytest.raises(ev.InputError, match="1 fields, not 12"):
            self.parse([])

    def test_a_file_that_is_not_utf8_is_refused(self) -> None:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("X.csv", b"\xff\xfe\n")
        with pytest.raises(ev.InputError, match="UTF-8"):
            ev.parse_zip(buffer.getvalue(), "BTCUSDT", "2020-01")


class TestLoadBars:
    def load(self, store: Store, **changes: object) -> dict[str, list]:
        manifest = ev.read_manifest(store.root(store.data_dir.parent))
        settings: dict[str, object] = {
            "first_month": "2019-07",
            "last_month": "2020-06",
            "end_exclusive": date(2020, 7, 1),
        }
        settings.update(changes)
        return ev.load_bars(store.data_dir, manifest, SYMBOLS, **settings)  # type: ignore[arg-type]

    def test_every_pair_loads_every_day_in_order(self, tmp_path: Path) -> None:
        world = self.load(Store(tmp_path))
        assert sorted(world) == sorted(SYMBOLS)
        for symbol in SYMBOLS:
            days = [bar.day for bar in world[symbol]]
            assert days[0] == date(2019, 7, 1)
            assert days[-1] == date(2020, 6, 30)
            assert days == sorted(set(days))
            assert len(days) == 366
            assert {bar.close for bar in world[symbol]} == {Decimal(LEVELS[symbol])}

    def test_days_from_the_exclusive_end_are_dropped(self, tmp_path: Path) -> None:
        world = self.load(Store(tmp_path), end_exclusive=date(2020, 6, 15))
        assert world["BTCUSDT"][-1].day == date(2020, 6, 14)

    def test_a_zip_that_differs_from_the_manifest_is_refused_before_it_is_parsed(
        self, tmp_path: Path
    ) -> None:
        store = Store(tmp_path)
        target = store.data_dir / "_zips" / "ETHUSDT" / "1d" / "ETHUSDT-1d-2019-09.zip"
        target.write_bytes(zip_of(["garbage that would fail parsing"]))
        with pytest.raises(ev.InputError, match="hashes to"):
            self.load(store)

    def test_a_listed_zip_that_is_missing_is_refused(self, tmp_path: Path) -> None:
        store = Store(tmp_path)
        (store.data_dir / "_zips" / "XRPUSDT" / "1d" / "XRPUSDT-1d-2020-03.zip").unlink()
        with pytest.raises(ev.InputError, match="cannot be read"):
            self.load(store)

    def test_a_row_count_that_differs_from_the_manifest_is_refused(self, tmp_path: Path) -> None:
        store = Store(tmp_path)
        record = json.loads(store.manifest.decode().splitlines()[0])
        record["rows"] += 1
        lines = store.manifest.decode().splitlines()
        lines[0] = json.dumps(record, sort_keys=True)
        manifest = {(r["symbol"], r["month"]): r for r in map(json.loads, lines)}
        entries = {
            key: ev.ManifestEntry(r["symbol"], r["month"], r["sha256"], r["rows"])
            for key, r in manifest.items()
        }
        with pytest.raises(ev.InputError, match="the manifest says"):
            ev.load_bars(
                store.data_dir,
                entries,
                SYMBOLS,
                first_month="2019-07",
                last_month="2020-06",
                end_exclusive=date(2020, 7, 1),
            )

    def test_a_pair_the_manifest_does_not_list_is_refused(self, tmp_path: Path) -> None:
        store = Store(tmp_path)
        manifest = ev.read_manifest(store.root(tmp_path))
        with pytest.raises(ev.InputError, match="lists no file of LINKUSDT"):
            ev.load_bars(
                store.data_dir,
                manifest,
                ("LINKUSDT",),
                first_month="2019-07",
                last_month="2020-06",
                end_exclusive=date(2020, 7, 1),
            )

    def test_a_reserved_month_is_refused_before_any_file_is_opened(self, tmp_path: Path) -> None:
        store = Store(tmp_path)
        with pytest.raises(ev.GuardError) as caught:
            self.load(store, last_month="2024-01", end_exclusive=date(2024, 2, 1))
        assert caught.value.code == "reserved_window_data"

    def test_a_repeated_day_inside_a_file_is_refused(self, tmp_path: Path) -> None:
        data = zip_of([csv_row(date(2020, 1, 1), "1", "1")] * 2)
        target = tmp_path / "store" / "_zips" / "BTCUSDT" / "1d" / "BTCUSDT-1d-2020-01.zip"
        target.parent.mkdir(parents=True)
        target.write_bytes(data)
        entry = ev.ManifestEntry("BTCUSDT", "2020-01", digest_of(data), 2)
        with pytest.raises(ev.InputError, match="does not follow"):
            ev.load_bars(
                tmp_path / "store",
                {("BTCUSDT", "2020-01"): entry},
                ("BTCUSDT",),
                first_month="2020-01",
                last_month="2020-01",
                end_exclusive=date(2020, 2, 1),
            )

    def test_a_pair_with_no_bar_before_the_end_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ev.InputError, match="no bar before"):
            self.load(Store(tmp_path), end_exclusive=date(2019, 7, 1))


class TestTheRules:
    def write(self, tmp_path: Path, document: object) -> Path:
        target = tmp_path / ev.RULES_PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(document), encoding="utf-8")
        return tmp_path

    def test_strings_become_decimals(self, tmp_path: Path) -> None:
        document = {"BTCUSDT": {"step_size": "0.00001000", "min_notional": "10.00000000"}}
        rules = ev.load_rules(self.write(tmp_path, document), ("BTCUSDT",))
        assert rules["BTCUSDT"].step_size == Decimal("0.00001")
        assert rules["BTCUSDT"].min_notional == Decimal(10)

    @pytest.mark.parametrize(
        "entry",
        [
            {"step_size": 0.001, "min_notional": "10"},
            {"step_size": "0.001", "min_notional": 10},
            {"step_size": "0.001"},
            {"step_size": "0", "min_notional": "10"},
            {"step_size": "0.001", "min_notional": "-1"},
            {"step_size": "abc", "min_notional": "10"},
            "not an object",
        ],
    )
    def test_a_figure_that_is_not_a_valid_string_is_refused(
        self, tmp_path: Path, entry: object
    ) -> None:
        with pytest.raises(ev.InputError):
            ev.load_rules(self.write(tmp_path, {"BTCUSDT": entry}), ("BTCUSDT",))

    def test_a_pair_without_rules_is_refused(self, tmp_path: Path) -> None:
        document = {"BTCUSDT": {"step_size": "0.001", "min_notional": "10"}}
        with pytest.raises(ev.InputError, match="no rules for ETHUSDT"):
            ev.load_rules(self.write(tmp_path, document), ("BTCUSDT", "ETHUSDT"))

    def test_a_file_that_is_missing_or_not_an_object_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(ev.InputError, match="cannot be read"):
            ev.load_rules(tmp_path, ("BTCUSDT",))
        with pytest.raises(ev.InputError, match="not an object"):
            ev.load_rules(self.write(tmp_path, [1]), ("BTCUSDT",))

    def test_a_pair_the_run_does_not_use_is_not_required(self, tmp_path: Path) -> None:
        document = {"BTCUSDT": {"step_size": "0.001", "min_notional": "10"}, "X": 1}
        assert list(ev.load_rules(self.write(tmp_path, document), ("BTCUSDT",))) == ["BTCUSDT"]


def test_the_decimal_to_float_boundary_converts_exactly_once() -> None:
    values = ev.decimals_to_floats([Decimal("0.1"), Decimal("-0.25"), Decimal(0)])
    assert values == (0.1, -0.25, 0.0)
    assert all(type(value) is float for value in values)


# ---- a flat-price world, worked by hand ------------------------------------------------------------------


def world_of(
    tmp_path: Path, *, last: str = "2020-06", seed: int = ev.SEED
) -> tuple[Store, ev.Evaluation]:
    store = Store(tmp_path, last)
    evaluation = ev.evaluate(
        store.root(tmp_path),
        store.data_dir,
        {},
        begin=date(2020, 1, 1),
        end_exclusive=date(2020, 7, 1),
        symbols=SYMBOLS,
        resamples=200,
        seed=seed,
    )
    return store, evaluation


@pytest.fixture(scope="module")
def flat(tmp_path_factory: pytest.TempPathFactory) -> ev.Evaluation:
    return world_of(tmp_path_factory.mktemp("flat"))[1]


class TestAFlatWorld:
    """Every pair is flat all year, so equity moves only by costs, on the days something is bought. By hand:
    the first Monday is index 5 of 182 days; the benchmark buys on day 0 and on each first of a month."""

    def test_four_candidates_and_a_benchmark_of_182_days(self, flat: ev.Evaluation) -> None:
        assert [run.name for run in flat.world.runs] == list(NAMES)
        assert [(run.k, run.lookback_weeks) for run in flat.world.runs] == list(GRID)
        assert {len(run.returns) for run in flat.world.runs} == {182}
        assert len(flat.world.benchmark_returns) == 182

    def test_a_candidate_earns_nothing_until_its_first_monday_and_then_pays_costs(
        self, flat: ev.Evaluation
    ) -> None:
        for run in flat.world.runs:
            assert run.returns[:5] == (0.0,) * 5
            assert run.returns[5] < 0.0
            assert all(value <= 0.0 for value in run.returns)

    def test_every_monday_of_the_half_year_is_an_invested_week(self, flat: ev.Evaluation) -> None:
        assert {run.invested_weeks for run in flat.world.runs} == {26}

    def test_the_benchmark_pays_costs_on_day_zero_and_on_each_first_of_a_month(
        self, flat: ev.Evaluation
    ) -> None:
        returns = flat.world.benchmark_returns
        assert returns[0] < 0.0
        assert returns[1:31] == (0.0,) * 30
        assert returns[31] < 0.0
        assert returns[32:60] == (0.0,) * 28

    def test_a_half_year_cannot_reach_fifty_two_weeks(self, flat: ev.Evaluation) -> None:
        for candidate in flat.judgement.candidates:
            assert "weeks" in candidate.gates.failed()
        assert (flat.judgement.outcome, flat.judgement.selected) == ("FAIL", None)

    def test_the_sensitivities_are_the_two_the_preregistration_names(
        self, flat: ev.Evaluation
    ) -> None:
        names = [(s.name, s.costs.fee, s.costs.slippage) for s in flat.sensitivities]
        assert names == [
            ("slip_0.25", Decimal("0.001"), Decimal("0.0025")),
            ("fee_0.075", Decimal("0.00075"), Decimal("0.001")),
        ]

    def test_costs_move_the_benchmarks_first_day_the_right_way(self, flat: ev.Evaluation) -> None:
        slippage, fee = (s.world.benchmark_returns[0] for s in flat.sensitivities)
        base = flat.world.benchmark_returns[0]
        assert slippage < base < fee

    def test_the_evaluation_carries_the_registered_settings_it_ran_with(
        self, flat: ev.Evaluation
    ) -> None:
        assert (flat.resamples, flat.seed, flat.p) == (200, 20_261_121, 1 / 20)
        assert (flat.begin, flat.end_exclusive) == (date(2020, 1, 1), date(2020, 7, 1))


class TestEvaluateRefusesBeforeItOpensAnything:
    def test_a_span_touching_the_window_is_refused_with_no_store_at_all(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(ev.GuardError) as caught:
            ev.evaluate(
                tmp_path / "no-root",
                tmp_path / "no-store",
                {},
                begin=date(2023, 1, 1),
                end_exclusive=date(2024, 1, 2),
                symbols=SYMBOLS,
            )
        assert caught.value.code == "reserved_window_span"

    def test_a_missing_manifest_is_an_input_error(self, tmp_path: Path) -> None:
        with pytest.raises(ev.InputError, match="cannot be read"):
            ev.evaluate(
                tmp_path,
                tmp_path,
                {},
                begin=date(2020, 1, 1),
                end_exclusive=date(2020, 7, 1),
                symbols=SYMBOLS,
            )

    def test_a_world_in_which_nothing_is_ever_held_gives_no_verdict(self, tmp_path: Path) -> None:
        store = Store(tmp_path)
        with pytest.raises(ev.RunnerError, match="has no Sharpe"):
            ev.evaluate(
                store.root(tmp_path),
                store.data_dir,
                {},
                begin=date(2020, 1, 1),
                end_exclusive=date(2020, 7, 1),
                symbols=("XRPUSDT",),
                resamples=50,
            )


class TestTheResultFile:
    def test_the_document_holds_the_verdict_the_parameters_and_the_frozen_digests(
        self, flat: ev.Evaluation
    ) -> None:
        document = ev.result_document(flat)
        assert document["schema"] == 1
        assert document["window"] == ["2020-01-01", "2020-07-01"]
        assert document["parameters"] == {
            "bootstrap_p": 0.05,
            "resamples": 200,
            "seed": 20261121,
            "dsr_min": 0.95,
            "min_invested_weeks": 52,
            "ledger_trials": 223,
            "m5p_trials": 4,
            "fee": "0.001",
            "slippage": "0.001",
        }
        judgement = document["judgement"]
        assert isinstance(judgement, dict)
        assert (judgement["outcome"], judgement["selected"], judgement["trials"]) == (
            "FAIL",
            None,
            227,
        )
        assert [c["name"] for c in judgement["candidates"]] == list(NAMES)
        sensitivities = document["sensitivities"]
        assert isinstance(sensitivities, list)
        assert [s["name"] for s in sensitivities] == ["slip_0.25", "fee_0.075"]
        assert sensitivities[0]["slippage"] == "0.0025"

    def test_floats_are_rounded_to_ten_places(self, flat: ev.Evaluation) -> None:
        document = ev.result_document(flat)
        first = document["judgement"]["candidates"][0]  # type: ignore[index]
        assert first["sharpe_annual"] == round(flat.judgement.candidates[0].sharpe_annual, 10)

    def test_the_bytes_are_sorted_ascii_with_one_trailing_newline_and_repeat(
        self, flat: ev.Evaluation
    ) -> None:
        first = ev.canonical_json(ev.result_document(flat))
        assert first == ev.canonical_json(ev.result_document(flat))
        assert first.endswith(b"}\n") and not first.endswith(b"\n\n")
        assert all(byte < 128 for byte in first)
        parsed = json.loads(first)
        assert list(parsed) == sorted(parsed)

    def test_the_report_names_the_pool_the_candidates_and_the_outcome(
        self, flat: ev.Evaluation
    ) -> None:
        text = "\n".join(ev.render(flat))
        assert "trials N=227 (ledger 223 + 4)" in text
        assert "outcome=FAIL selected=None" in text
        assert "sensitivity slip_0.25: would_select=none" in text
        for name in NAMES:
            assert name in text


# ---- main, end to end on a throwaway repository ----------------------------------------------------------


def arm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store: Store | None = None
) -> tuple[Store, Repo]:
    store = store if store is not None else Store(tmp_path)
    repo = make_repo(tmp_path, files=store.files())
    monkeypatch.setattr(ev, "REPO_ROOT", repo.path)
    monkeypatch.setattr(ev, "UNIVERSE", SYMBOLS)
    monkeypatch.setattr(ev, "IN_SAMPLE_BEGIN", date(2020, 1, 1))
    monkeypatch.setattr(ev, "IN_SAMPLE_END", date(2020, 7, 1))
    return store, repo


class TestMain:
    def test_it_refuses_before_it_reads_a_store_or_a_manifest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        def explode(*args: object, **kwargs: object) -> None:
            raise AssertionError("the guard must refuse before anything is opened")

        monkeypatch.setattr(ev, "REPO_ROOT", tmp_path)
        for name in ("evaluate", "read_manifest", "load_bars", "load_rules"):
            monkeypatch.setattr(ev, name, explode)
        assert ev.main(["--out", str(tmp_path / "result.json")]) == 2
        assert "refused: charter_unreadable" in capsys.readouterr().err
        assert not (tmp_path / "result.json").exists()

    def test_there_is_no_flag_and_no_environment_variable_that_skips_the_guard(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(ev, "REPO_ROOT", tmp_path)
        for name in ("M5P_SKIP_GUARD", "M5P_FORCE", "SKIP_GUARD", "FORCE"):
            monkeypatch.setenv(name, "1")
        with pytest.raises(SystemExit):
            ev.main(["--out", str(tmp_path / "r.json"), "--skip-guard"])
        assert ev.main(["--out", str(tmp_path / "r.json")]) == 2
        assert "refused:" in capsys.readouterr().err

    def test_the_only_options_are_data_dir_and_out(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit):
            ev.main(["--help"])
        text = capsys.readouterr().out
        flags = {word.strip(",") for word in text.split() if word.startswith("-")}
        assert flags == {"-h", "--help", "--data-dir", "--out"}

    def test_a_verdict_writes_one_result_file_and_prints_its_digest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store, repo = arm(tmp_path, monkeypatch)
        target = tmp_path / "result.json"
        out = io.StringIO()
        assert ev.main(["--data-dir", str(store.data_dir), "--out", str(target)], out) == 0
        payload = target.read_bytes()
        printed = out.getvalue()
        assert f"result_sha256={hashlib.sha256(payload).hexdigest()}" in printed
        assert f"result_file={target}" in printed
        assert "outcome=FAIL selected=None" in printed
        document = json.loads(payload)
        assert document["frozen"] == {p: digest_of(d) for p, d in store.files().items()}
        assert document["parameters"]["resamples"] == 10_000
        assert document["parameters"]["seed"] == 20_261_121
        assert repo.path == ev.REPO_ROOT and not (repo.path / "result.json").exists()

    def test_a_second_run_to_the_same_path_is_refused_and_leaves_the_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        store, _ = arm(tmp_path, monkeypatch)
        target = tmp_path / "result.json"
        arguments = ["--data-dir", str(store.data_dir), "--out", str(target)]
        assert ev.main(arguments, io.StringIO()) == 0
        before = target.read_bytes()
        capsys.readouterr()
        assert ev.main(arguments, io.StringIO()) == 2
        assert "refused: result_exists" in capsys.readouterr().err
        assert target.read_bytes() == before

    def test_the_result_is_the_same_bytes_on_a_second_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store, _ = arm(tmp_path, monkeypatch)
        first, second = tmp_path / "a.json", tmp_path / "b.json"
        ev.main(["--data-dir", str(store.data_dir), "--out", str(first)], io.StringIO())
        ev.main(["--data-dir", str(store.data_dir), "--out", str(second)], io.StringIO())
        assert first.read_bytes() == second.read_bytes()

    def test_a_span_that_touches_the_window_is_refused_and_writes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        store, _ = arm(tmp_path, monkeypatch)
        monkeypatch.setattr(ev, "IN_SAMPLE_END", date(2024, 2, 1))
        target = tmp_path / "result.json"
        assert ev.main(["--data-dir", str(store.data_dir), "--out", str(target)]) == 2
        assert "refused: reserved_window_span" in capsys.readouterr().err
        assert not target.exists()

    def test_a_store_that_is_missing_is_refused_as_an_input(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        arm(tmp_path, monkeypatch)
        target = tmp_path / "result.json"
        assert ev.main(["--data-dir", str(tmp_path / "nowhere"), "--out", str(target)]) == 2
        assert "refused: input:" in capsys.readouterr().err
        assert not target.exists()

    def test_no_verdict_is_exit_code_one_and_writes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        store, _ = arm(tmp_path, monkeypatch)

        def no_sharpe(*args: object, **kwargs: object) -> None:
            raise ev.RunnerError("a candidate has no Sharpe ratio")

        monkeypatch.setattr(ev, "evaluate", no_sharpe)
        target = tmp_path / "result.json"
        assert ev.main(["--data-dir", str(store.data_dir), "--out", str(target)]) == 1
        assert "no verdict: a candidate has no Sharpe ratio" in capsys.readouterr().err
        assert not target.exists()

    def test_an_unexpected_error_is_exit_code_two_naming_its_type_and_place(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        store, _ = arm(tmp_path, monkeypatch)

        def broken(*args: object, **kwargs: object) -> None:
            raise KeyError("secret detail")

        monkeypatch.setattr(ev, "evaluate", broken)
        target = tmp_path / "result.json"
        assert ev.main(["--data-dir", str(store.data_dir), "--out", str(target)]) == 2
        error = capsys.readouterr().err
        assert error.startswith("error: KeyError at test_m5p_evaluate.py:")
        assert "secret detail" not in error
        assert not target.exists()

    def test_an_unbroken_tie_is_exit_code_one_and_still_writes_the_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store, _ = arm(tmp_path, monkeypatch)
        world = ev.World(runs_of([WEAK] * 4), LOW)
        tied = ev.Judgement((), "INDETERMINATE", None, ("a", "b"), 227, 0.0, 0.0)
        stopped = ev.Evaluation(date(2020, 1, 1), date(2020, 7, 1), world, tied, (), {})
        monkeypatch.setattr(ev, "evaluate", lambda *args, **kwargs: stopped)
        target = tmp_path / "result.json"
        assert (
            ev.main(["--data-dir", str(store.data_dir), "--out", str(target)], io.StringIO()) == 1
        )
        assert target.exists()


# ---- the three survivors the survey declared (RUN_LEDGER_M5P sections 14 to 16) --------------------------


def window_outcome(day: date, month: str) -> str | None:
    """The code of the ``GuardError`` that ``parse_zip`` raises for a one-row zip dated ``day`` in ``month``,
    or ``None`` when it reads the row. Returned and never raised, so a test that expects the row to be read
    fails by assertion and not by an error that escapes."""
    try:
        ev.parse_zip(zip_of([csv_row(day, "1", "1")]), "BTCUSDT", month)
    except ev.GuardError as exc:
        return exc.code
    return None


class TestTheRowEdgesOfTheReservedWindow:
    """The row check inside ``parse_zip``, pinned at both edges of ``[2024-01-01, 2026-10-01)``.

    The span and month checks were pinned at their edges by the first survey, and this check, which is the
    defence in depth behind them, was pinned only at 2024-01-05 inside the window (survivors s1 and s2).
    """

    def test_a_row_dated_the_windows_first_day_is_refused(self) -> None:
        assert window_outcome(date(2024, 1, 1), "2024-01") == "reserved_window_data"

    def test_the_first_day_after_the_window_is_read_and_the_last_day_inside_it_is_refused(
        self,
    ) -> None:
        assert window_outcome(date(2026, 10, 1), "2026-10") is None
        assert window_outcome(date(2026, 9, 30), "2026-09") == "reserved_window_data"


class TestTheResultFileRecordsTheSeedThatRan:
    """Every other evaluation these tests build runs with the registered seed, so the seed the result file
    records could not differ from the registered one (survivor s3)."""

    def test_the_seed_the_result_file_records_is_the_seed_the_run_used(
        self, tmp_path: Path
    ) -> None:
        _, evaluation = world_of(tmp_path, seed=777)
        document = ev.result_document(evaluation)
        assert evaluation.seed == 777
        assert document["parameters"]["seed"] == 777
        assert document["parameters"]["seed"] != ev.SEED
