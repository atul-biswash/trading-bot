"""The M5p in-sample runner's judgement, guard and span check, on invented worlds only.

Every expectation is the one ``docs/RUN_LEDGER_M5P.md`` section 12 predicted before the runner existed: the 208
Mondays, the invested-weeks fixture worked by hand, the judge worlds built from four deterministic cycles, the
gates at their boundaries, and the guard's refusal codes. No real return, price or Sharpe of ``data/m5p`` is read
here: the one real file read is the repository's own text, to pin two constants against the records they cite.
"""

from __future__ import annotations

import hashlib
import inspect
import re
import subprocess
import sys
from collections.abc import Sequence
from datetime import date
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
    tmp_path: Path, *, lines: list[str] | None = None, charter: bytes | None = None
) -> Repo:
    repo = Repo(tmp_path / "repo")
    repo.path.mkdir(parents=True)
    repo.git("init", "-q")
    repo.git("symbolic-ref", "HEAD", "refs/heads/main")
    for path, data in FILES.items():
        repo.write(path, data)
    body = charter if charter is not None else "\n".join(lines or charter_lines()).encode("utf-8")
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
