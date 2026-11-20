#!/usr/bin/env python
"""The M5p in-sample runner: the four momentum candidates and the D4 benchmark, judged by the pre-registration.

``docs/M5P_PREREGISTRATION.md`` (SHA-256 ``2243332c8d15f64f62a1e5e5d63dcddfe2ff48d23c8b1430b8a94bf3e6c48403``)
fixes the gates and ``docs/M5P_CHARTER_DRAFT.md`` section 11 records the readings this module makes where that text
is silent (R-PC1 to R-PC12). This module applies them and decides nothing of its own.

**The guard comes first.** :func:`check_guard` reads the charter from ``HEAD``, not from the working file, and
refuses unless every path of :data:`FROZEN_PATHS` has exactly one line ``M5P frozen digest <path> <sha256>`` there
and its bytes in the working tree hash to it. The verdict is a function of every one of those files, so a change to
any of them after the pre-registration, this module included, is an amendment and the guard refuses the edited tree.
**There is no override**: no flag, environment variable or configuration key skips it. :func:`check_span` refuses
any span that touches the reserved window ``[2024-01-01, 2026-10-01)``, and the loader refuses a month inside it
before it opens a file, so no price of that window is read by this runner.

**What it judges.** A candidate passes if (a) it was invested in at least 52 rebalance weeks, (b) the 5th
percentile of its stationary-bootstrap annualised Sharpe is above 0, (c) its deflated Sharpe ratio exceeds 0.95 with
N = 227 trials and the trial variance taken over M5n's six recorded daily Sharpe ratios and these four, and (d) its
annualised Sharpe exceeds the benchmark's. The Sharpe, the moments and the bootstrap are
:mod:`trading_bot.backtesting.sharpe_stats`, unchanged. Selection is the highest Sharpe, then more invested weeks,
then the smaller k; a tie that survives all three is ``INDETERMINATE``.

**The deflated Sharpe ratio takes N and V from different counts.** ``sharpe_stats.deflated_sharpe`` requires as many
Sharpe ratios as trials, and the pre-registration asks for N = 227 with V over ten. :func:`deflated_sharpe_pooled`
takes the expected maximum from ``sharpe_stats._expected_maximum_sharpe`` and applies ``deflated_sharpe``'s own
closing expression; a test pins the two equal wherever the counts agree (``M5p-059``).

**What it reads.** Only the zips the archive manifest lists, for the months from 2019-07 to the span's last month,
each checked against the manifest's SHA-256 and row count before it is parsed, and from each row only
``open_time``, ``open`` and ``close``. The venue's lot step and minimum notional come from ``RULES.json``, which is
a frozen input and which does not exist until the owner supplies it, so until then the guard refuses every run.

**What it writes.** One result file (``--out``, refused if it exists), canonical JSON, whose SHA-256 is printed
beside the report. Exit codes: 0 a verdict (a candidate selected, or FAIL); 1 no verdict (a tie, or a candidate
with no Sharpe ratio); 2 refused (the guard, an existing result file, an input that is not accepted, or an error).

Usage:
    python scripts/m5p_evaluate.py --out RESULT.json
    python scripts/m5p_evaluate.py --data-dir DIR --out RESULT.json
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import re
import shutil
import subprocess
import sys
import traceback
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from pathlib import Path
from statistics import NormalDist
from typing import Final, TextIO

from trading_bot.backtesting.m5p.candidates import (
    BASE_COSTS,
    SENSITIVITY_COSTS,
    UNIVERSE,
    BuyAndHoldPolicy,
    momentum_candidates,
    owner_deposits,
)
from trading_bot.backtesting.m5p.rebalance import (
    CostModel,
    DailyBar,
    Fill,
    Side,
    SimulationConfig,
    SymbolRules,
    simulate,
)
from trading_bot.backtesting.sharpe_stats import (
    _expected_maximum_sharpe,
    sharpe,
    skewness_kurtosis,
    stationary_bootstrap_bounds,
)

REPO_ROOT: Path = Path(__file__).resolve().parents[1]
CHARTER_PATH: Final = "docs/M5P_CHARTER_DRAFT.md"
PREREGISTRATION_PATH: Final = "docs/M5P_PREREGISTRATION.md"
RUNNER_PATH: Final = "scripts/m5p_evaluate.py"
MANIFEST_PATH: Final = "docs/research/m5p/MANIFEST_1d.jsonl"
RULES_PATH: Final = "docs/research/m5p/RULES.json"
FROZEN_PATHS: Final = (
    PREREGISTRATION_PATH,
    RUNNER_PATH,
    "src/trading_bot/backtesting/sharpe_stats.py",
    "src/trading_bot/backtesting/m5p/ranking.py",
    "src/trading_bot/backtesting/m5p/rebalance.py",
    "src/trading_bot/backtesting/m5p/candidates.py",
    MANIFEST_PATH,
    RULES_PATH,
)

IN_SAMPLE_BEGIN: Final = date(2020, 1, 1)
IN_SAMPLE_END: Final = date(2024, 1, 1)
RESERVED_BEGIN: Final = date(2024, 1, 1)
RESERVED_END: Final = date(2026, 10, 1)

ARCHIVE_FIRST_MONTH: Final = "2019-07"
DEFAULT_DATA_DIR: Final = "data/m5p"
FEE_SENSITIVITY: Final = CostModel(fee=Decimal("0.00075"), slippage=Decimal("0.001"))
SENSITIVITIES: Final = (("slip_0.25", SENSITIVITY_COSTS), ("fee_0.075", FEE_SENSITIVITY))
ARCHIVE_FIELDS: Final = 12
DAY_MS: Final = 86_400_000
MAX_MEMBER_BYTES: Final = 50_000_000

MIN_INVESTED_WEEKS: Final = 52
DSR_MIN: Final = 0.95
BOOTSTRAP_P: Final = 1 / 20
RESAMPLES: Final = 10_000
SEED: Final = 20_261_121
LEDGER_TRIALS: Final = 223
M5P_TRIALS: Final = 4
N_TRIALS: Final = LEDGER_TRIALS + M5P_TRIALS
M5N_DAILY_SHARPES: Final[tuple[float, ...]] = (
    0.0390254243,
    0.026619422,
    0.0264710504,
    -0.0375332165,
    0.004275749,
    0.0093998007,
)
GATES: Final = ("weeks", "bootstrap", "dsr", "benchmark")


class RunnerError(Exception):
    """The evaluation cannot give a verdict: a candidate has no Sharpe ratio or the fills do not add up.

    Raised and never repaired.
    """


class InputError(Exception):
    """An input is not what the runner accepts: a span, a store, a manifest or a rules file."""


class GuardError(Exception):
    """A condition of the guard does not hold. ``code`` names which; the tests pin each."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


_DIGEST_LINE = re.compile(r"M5P frozen digest (\S+) ([0-9a-f]{64})")


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    """Run ``git -C root ...`` and return the process; a missing or failing ``git`` refuses."""
    git = shutil.which("git")
    if git is None:
        raise GuardError("git_unavailable", "no git executable was found on the path")
    try:
        return subprocess.run(
            [git, "-C", str(root), *args],
            capture_output=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise GuardError("git_unavailable", f"git could not be run: {type(exc).__name__}") from exc


def check_guard(root: Path = REPO_ROOT) -> dict[str, str]:
    """Refuse (``GuardError``) unless every frozen path is recorded once in the charter at ``HEAD`` and its
    bytes hash to the record. Returns the recorded digests by path.

    The charter is read from ``HEAD`` so that a line that was only typed cannot satisfy it, and as bytes decoded
    strictly so that a carriage return stays on its line and makes it a different line.
    """
    shown = _git(root, "show", f"HEAD:{CHARTER_PATH}")
    if shown.returncode != 0:
        raise GuardError(
            "charter_unreadable",
            f"{CHARTER_PATH} cannot be read at HEAD of {root} (git show failed)",
        )
    try:
        lines = shown.stdout.decode("utf-8").split("\n")
    except UnicodeDecodeError as exc:
        raise GuardError("charter_unreadable", f"{CHARTER_PATH} at HEAD is not UTF-8") from exc
    digests: dict[str, str] = {}
    for path in FROZEN_PATHS:
        recorded = [
            m.group(2)
            for line in lines
            if (m := _DIGEST_LINE.fullmatch(line)) is not None and m.group(1) == path
        ]
        if not recorded:
            raise GuardError("digest_line_missing", f"the charter records no digest for {path}")
        if len(recorded) > 1:
            raise GuardError(
                "digest_line_duplicated", f"the charter records {path} {len(recorded)} times"
            )
        try:
            actual = hashlib.sha256((root / path).read_bytes()).hexdigest()
        except OSError as exc:
            raise GuardError(
                "digest_file_unreadable", f"{path} cannot be read: {type(exc).__name__}"
            ) from exc
        if actual != recorded[0]:
            raise GuardError(
                "digest_mismatch",
                f"{path} hashes to {actual}, not the {recorded[0]} the charter records",
            )
        digests[path] = recorded[0]
    return digests


def check_span(begin: date, end_exclusive: date) -> None:
    """Refuse a span that touches the reserved window; the span is ``[begin, end_exclusive)``.

    :raises InputError: the span is empty or backward.
    :raises GuardError: ``reserved_window_span``, a day of the span lies in ``[2024-01-01, 2026-10-01)``.
    """
    if end_exclusive <= begin:
        raise InputError(f"the span [{begin}, {end_exclusive}) is empty")
    if begin < RESERVED_END and end_exclusive > RESERVED_BEGIN:
        raise GuardError(
            "reserved_window_span",
            f"the span [{begin}, {end_exclusive}) touches the reserved window "
            f"[{RESERVED_BEGIN}, {RESERVED_END})",
        )


def deflation_benchmark(pool: Sequence[float], n: int) -> float:
    """The expected maximum daily Sharpe ``SR0`` of ``n`` trials whose Sharpe variance is the sample variance of
    ``pool`` (``ddof`` 1).

    :raises ValueError: a pool of fewer than two values, or ``n`` below the pool's size.
    """
    if len(pool) < 2:
        raise ValueError(f"the trial variance needs at least two Sharpe ratios, got {len(pool)}")
    if n < len(pool):
        raise ValueError(f"n is {n} but {len(pool)} Sharpe ratios were given; n cannot be fewer")
    return _expected_maximum_sharpe(pool, n)


def deflated_sharpe_pooled(
    sr: float, pool: Sequence[float], t: int, skew: float, kurt: float, n: int
) -> float:
    """``sharpe_stats.deflated_sharpe`` with the trial count ``n`` independent of the pool's size.

    ``sr`` is the candidate's daily, unannualised Sharpe, ``pool`` the daily Sharpe ratios whose sample variance
    is V, ``t`` the number of daily returns, ``skew`` and ``kurt`` the candidate's daily skewness and non-excess
    kurtosis. Where ``n`` equals ``len(pool)`` the result is ``deflated_sharpe``'s, to the bit.

    :raises ValueError: ``deflation_benchmark``'s conditions, ``t < 2``, a non-finite input, or a non-positive
        ``1 - g3 SR + (g4 - 1) / 4 SR^2``.
    """
    if t < 2:
        raise ValueError(f"t must be at least 2, got {t}")
    for name, value in (("sr", sr), ("skew", skew), ("kurt", kurt), *[("pool", s) for s in pool]):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value!r}")
    benchmark = deflation_benchmark(pool, n)
    variance_term = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if variance_term <= 0.0:
        raise ValueError(
            f"1 - g3 SR + (g4 - 1) / 4 SR^2 is {variance_term!r}; the Sharpe's variance is undefined"
        )
    z = (sr - benchmark) * math.sqrt(t - 1) / math.sqrt(variance_term)
    return NormalDist().cdf(z)


def rebalance_mondays(begin: date, end_exclusive: date) -> tuple[date, ...]:
    """Every Monday ``d`` with ``begin <= d < end_exclusive``: the weeks a candidate can rebalance in (R-PC1)."""
    first = begin + timedelta(days=(7 - begin.weekday()) % 7)
    days: list[date] = []
    day = first
    while day < end_exclusive:
        days.append(day)
        day += timedelta(days=7)
    return tuple(days)


def invested_weeks(fills: Sequence[Fill], begin: date, end_exclusive: date) -> int:
    """How many rebalance Mondays end with at least one pair held, replaying every fill up to that Monday.

    A position carried unchanged through a Monday counts; a fill before the first Monday is replayed too.

    :raises RunnerError: a sale of more than is held.
    """
    ordered = sorted(fills, key=lambda fill: fill.day)
    holdings: dict[str, Decimal] = {}
    cursor = 0
    count = 0
    for monday in rebalance_mondays(begin, end_exclusive):
        while cursor < len(ordered) and ordered[cursor].day <= monday:
            fill = ordered[cursor]
            held = holdings.get(fill.symbol, Decimal(0))
            held = held + fill.quantity if fill.side is Side.BUY else held - fill.quantity
            if held < 0:
                raise RunnerError(f"{fill.symbol} is sold below zero on {fill.day}")
            holdings[fill.symbol] = held
            cursor += 1
        if any(quantity > 0 for quantity in holdings.values()):
            count += 1
    return count


@dataclass(frozen=True)
class Gates:
    """Which of the four gates a candidate clears, in the order of pre-registration item 3."""

    weeks: bool
    bootstrap: bool
    dsr: bool
    benchmark: bool

    def by_name(self) -> dict[str, bool]:
        return dict(zip(GATES, (self.weeks, self.bootstrap, self.dsr, self.benchmark), strict=True))

    def failed(self) -> tuple[str, ...]:
        return tuple(name for name, passed in self.by_name().items() if not passed)


def evaluate_gates(
    *,
    weeks: int,
    bootstrap_p5: float | None,
    dsr: float,
    sharpe_annual: float,
    benchmark_annual: float,
) -> Gates:
    """Pre-registration item 3 (a) to (d): at least 52 weeks, a bootstrap 5th percentile above 0 (none fails),
    a deflated Sharpe ratio above 0.95, and an annualised Sharpe above the benchmark's (equal fails)."""
    return Gates(
        weeks=weeks >= MIN_INVESTED_WEEKS,
        bootstrap=bootstrap_p5 is not None and bootstrap_p5 > 0.0,
        dsr=dsr > DSR_MIN,
        benchmark=sharpe_annual > benchmark_annual,
    )


@dataclass(frozen=True)
class CandidateRun:
    """What one candidate's simulation yields, as plain data: its identity, its invested weeks and its daily
    net returns. The judgement reads nothing else."""

    name: str
    k: int
    lookback_weeks: int
    invested_weeks: int
    returns: tuple[float, ...]


@dataclass(frozen=True)
class CandidateJudgement:
    name: str
    k: int
    lookback_weeks: int
    invested_weeks: int
    days: int
    sharpe_annual: float
    sharpe_daily: float
    skew: float
    kurt: float
    boot_p5: float | None
    boot_error: str | None
    dsr: float
    benchmark_annual: float
    gates: Gates
    status: str


@dataclass(frozen=True)
class Judgement:
    """The candidates, and the outcome: ``SELECTED``, ``FAIL`` (none passes) or ``INDETERMINATE`` (a tie)."""

    candidates: tuple[CandidateJudgement, ...]
    outcome: str
    selected: str | None
    tied: tuple[str, ...]
    trials: int
    sr0_daily: float
    benchmark_annual: float


def status_of(gates: Gates) -> str:
    failed = gates.failed()
    return "PASS" if not failed else "FAILED (" + ", ".join(failed) + ")"


def select(rows: Sequence[CandidateJudgement]) -> tuple[str, str | None, tuple[str, ...]]:
    """Pre-registration item 4 over the rows with status ``PASS``: the highest annualised Sharpe, ties by more
    invested weeks and then the smaller k. Returns ``(outcome, selected, tied)``."""
    passing = [row for row in rows if row.status == "PASS"]
    if not passing:
        return "FAIL", None, ()

    def order(row: CandidateJudgement) -> tuple[float, int, int]:
        return (row.sharpe_annual, row.invested_weeks, -row.k)

    best = max(order(row) for row in passing)
    tops = tuple(row.name for row in passing if order(row) == best)
    if len(tops) > 1:
        return "INDETERMINATE", None, tops
    return "SELECTED", tops[0], ()


def judge(
    runs: Sequence[CandidateRun],
    benchmark_returns: Sequence[float],
    *,
    trials: int = N_TRIALS,
    prior: Sequence[float] = M5N_DAILY_SHARPES,
    resamples: int = RESAMPLES,
    seed: int = SEED,
    p: float = BOOTSTRAP_P,
) -> Judgement:
    """Apply pre-registration items 3 and 4 to ``runs``. Pure: no store, no clock, no backtester.

    The trial variance V is taken over ``prior`` and these runs' own daily Sharpe ratios, and N is ``trials``.

    :raises RunnerError: a candidate's or the benchmark's returns have no variance, so there is no Sharpe.
    :raises ValueError: the bootstrap's settings are invalid, ``runs`` is empty, or the pool and ``trials`` do not
        suit :func:`deflated_sharpe_pooled`.
    """
    if not runs:
        raise ValueError("there is no candidate to judge")
    if resamples < 1 or not 0.0 < p <= 1.0:
        raise ValueError(f"invalid bootstrap settings: p={p!r}, resamples={resamples}")
    daily: list[float] = []
    for run in runs:
        try:
            daily.append(sharpe(run.returns, annualise=False))
        except ValueError as exc:
            raise RunnerError(f"candidate {run.name} has no Sharpe ratio: {exc}") from exc
    try:
        benchmark_annual = sharpe(benchmark_returns)
    except ValueError as exc:
        raise RunnerError(f"the benchmark has no Sharpe ratio: {exc}") from exc
    pool = [*prior, *daily]
    rows: list[CandidateJudgement] = []
    for run, sr_daily in zip(runs, daily, strict=True):
        skew, kurt = skewness_kurtosis(run.returns)
        boot_p5: float | None
        boot_error: str | None
        try:
            boot_p5 = stationary_bootstrap_bounds(
                run.returns, p=p, resamples=resamples, seed=seed
            ).p5
            boot_error = None
        except ValueError as exc:
            boot_p5, boot_error = None, str(exc)
        dsr = deflated_sharpe_pooled(sr_daily, pool, len(run.returns), skew, kurt, trials)
        sharpe_annual = sharpe(run.returns)
        gates = evaluate_gates(
            weeks=run.invested_weeks,
            bootstrap_p5=boot_p5,
            dsr=dsr,
            sharpe_annual=sharpe_annual,
            benchmark_annual=benchmark_annual,
        )
        rows.append(
            CandidateJudgement(
                name=run.name,
                k=run.k,
                lookback_weeks=run.lookback_weeks,
                invested_weeks=run.invested_weeks,
                days=len(run.returns),
                sharpe_annual=sharpe_annual,
                sharpe_daily=sr_daily,
                skew=skew,
                kurt=kurt,
                boot_p5=boot_p5,
                boot_error=boot_error,
                dsr=dsr,
                benchmark_annual=benchmark_annual,
                gates=gates,
                status=status_of(gates),
            )
        )
    outcome, selected, tied = select(rows)
    return Judgement(
        candidates=tuple(rows),
        outcome=outcome,
        selected=selected,
        tied=tied,
        trials=trials,
        sr0_daily=deflation_benchmark(pool, trials),
        benchmark_annual=benchmark_annual,
    )


@dataclass(frozen=True)
class World:
    """One cost setting's simulation, as the judgement reads it: the four candidates and the benchmark."""

    runs: tuple[CandidateRun, ...]
    benchmark_returns: tuple[float, ...]


@dataclass(frozen=True)
class Flip:
    """A gate that a sensitivity would turn over."""

    name: str
    gate: str
    before: bool
    after: bool


def flips_between(base: Judgement, other: Judgement) -> tuple[Flip, ...]:
    """The gates that differ between two judgements of the same candidates, in candidate then gate order."""
    flips: list[Flip] = []
    for before, after in zip(base.candidates, other.candidates, strict=True):
        if before.name != after.name:
            raise ValueError(
                f"the judgements do not list the same candidates: {before.name}, {after.name}"
            )
        was, now = before.gates.by_name(), after.gates.by_name()
        flips.extend(
            Flip(before.name, gate, was[gate], now[gate])
            for gate in GATES
            if was[gate] != now[gate]
        )
    return tuple(flips)


@dataclass(frozen=True)
class Sensitivity:
    """A cost setting's judgement beside the base one. Reported; it never decides anything."""

    name: str
    costs: CostModel
    world: World
    judgement: Judgement
    flips: tuple[Flip, ...]

    @property
    def would_select(self) -> str:
        if self.judgement.outcome == "SELECTED":
            return str(self.judgement.selected)
        return "none" if self.judgement.outcome == "FAIL" else "indeterminate"


@dataclass(frozen=True)
class Evaluation:
    """The base world and its judgement, which alone decide, and the sensitivities beside it."""

    begin: date
    end_exclusive: date
    world: World
    judgement: Judgement
    sensitivities: tuple[Sensitivity, ...]
    frozen: Mapping[str, str]
    resamples: int = RESAMPLES
    seed: int = SEED
    p: float = BOOTSTRAP_P


def assemble_evaluation(
    begin: date,
    end_exclusive: date,
    base: World,
    sensitivities: Sequence[tuple[str, CostModel, World]],
    frozen: Mapping[str, str],
    *,
    resamples: int = RESAMPLES,
    seed: int = SEED,
    p: float = BOOTSTRAP_P,
) -> Evaluation:
    """Judge the base world and each sensitivity world with the same code. The outcome is the base judgement's."""
    judgement = judge(base.runs, base.benchmark_returns, resamples=resamples, seed=seed, p=p)
    beside: list[Sensitivity] = []
    for name, costs, world in sensitivities:
        other = judge(world.runs, world.benchmark_returns, resamples=resamples, seed=seed, p=p)
        beside.append(Sensitivity(name, costs, world, other, flips_between(judgement, other)))
    return Evaluation(
        begin, end_exclusive, base, judgement, tuple(beside), dict(frozen), resamples, seed, p
    )


def exit_code(evaluation: Evaluation) -> int:
    """0 a verdict (a candidate selected, or FAIL); 1 no verdict (a tie the pre-registration does not break)."""
    return 1 if evaluation.judgement.outcome == "INDETERMINATE" else 0


@dataclass(frozen=True)
class ManifestEntry:
    """One zip the archive manifest lists: its pair, its month, its SHA-256 and its row count."""

    symbol: str
    month: str
    sha256: str
    rows: int


_MONTH = re.compile(r"(\d{4})-(0[1-9]|1[0-2])")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_DIGITS = re.compile(r"[0-9]+")
_EPOCH = date(1970, 1, 1)


def month_start(month: str) -> date:
    found = _MONTH.fullmatch(month)
    if found is None:
        raise InputError(f"not a month, YYYY-MM: {month!r}")
    return date(int(found.group(1)), int(found.group(2)), 1)


def month_end(month: str) -> date:
    """The first day of the month after ``month``."""
    first = month_start(month)
    if first.month == 12:
        return date(first.year + 1, 1, 1)
    return date(first.year, first.month + 1, 1)


def month_range(first: str, last: str) -> tuple[str, ...]:
    """Every month from ``first`` to ``last`` inclusive; empty if ``last`` precedes ``first``."""
    months: list[str] = []
    current = month_start(first)
    stop = month_start(last)
    while current <= stop:
        name = f"{current.year:04d}-{current.month:02d}"
        months.append(name)
        current = month_end(name)
    return tuple(months)


def check_month(month: str) -> None:
    """Refuse a month that overlaps the reserved window, before any file of it is opened."""
    if month_start(month) < RESERVED_END and month_end(month) > RESERVED_BEGIN:
        raise GuardError(
            "reserved_window_data",
            f"the month {month} overlaps the reserved window [{RESERVED_BEGIN}, {RESERVED_END})",
        )


def read_manifest(root: Path) -> dict[tuple[str, str], ManifestEntry]:
    """The archive manifest under ``root``, one entry per ``(symbol, month)``.

    :raises InputError: the file cannot be read, a line is not a JSON object with a symbol, a month, a lower-case
        SHA-256 and a positive row count, or a pair and month appear twice.
    """
    path = root / MANIFEST_PATH
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise InputError(f"{MANIFEST_PATH} cannot be read: {type(exc).__name__}") from exc
    entries: dict[tuple[str, str], ManifestEntry] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise InputError(f"{MANIFEST_PATH} line {number} is not JSON") from exc
        if not isinstance(record, dict):
            raise InputError(f"{MANIFEST_PATH} line {number} is not an object")
        symbol, month = record.get("symbol"), record.get("month")
        digest, rows = record.get("sha256"), record.get("rows")
        if not isinstance(symbol, str) or not symbol:
            raise InputError(f"{MANIFEST_PATH} line {number} has no symbol")
        if not isinstance(month, str) or _MONTH.fullmatch(month) is None:
            raise InputError(f"{MANIFEST_PATH} line {number} has no month")
        if not isinstance(digest, str) or _HEX64.fullmatch(digest) is None:
            raise InputError(f"{MANIFEST_PATH} line {number} has no SHA-256")
        if isinstance(rows, bool) or not isinstance(rows, int) or rows < 1:
            raise InputError(f"{MANIFEST_PATH} line {number} has no row count")
        if (symbol, month) in entries:
            raise InputError(f"{MANIFEST_PATH} lists {symbol} {month} twice")
        entries[(symbol, month)] = ManifestEntry(symbol, month, digest, rows)
    return entries


def _open_day(raw: str, where: str) -> date:
    """The UTC day of an ``open_time``: 13 digits are milliseconds and 16 are microseconds."""
    if _DIGITS.fullmatch(raw) is None:
        raise InputError(f"{where}: open_time is not an integer: {raw!r}")
    if len(raw) == 13:
        milliseconds = int(raw)
    elif len(raw) == 16:
        if raw[-3:] != "000":
            raise InputError(f"{where}: open_time is not a whole millisecond: {raw!r}")
        milliseconds = int(raw) // 1000
    else:
        raise InputError(f"{where}: open_time has {len(raw)} digits, neither 13 nor 16")
    if milliseconds % DAY_MS != 0:
        raise InputError(f"{where}: open_time {raw} is off the UTC day grid")
    return _EPOCH + timedelta(days=milliseconds // DAY_MS)


def parse_zip(data: bytes, symbol: str, month: str) -> list[DailyBar]:
    """The bars of one monthly 1d zip, reading ``open_time``, ``open`` and ``close`` and no other field.

    :raises GuardError: ``reserved_window_data``, a row dated inside the reserved window.
    :raises InputError: the zip, a row, a date or a price is not what the archive writes.
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise InputError(f"{symbol} {month}: not a zip: {exc}") from exc
    with archive:
        members = archive.infolist()
        if len(members) != 1:
            raise InputError(f"{symbol} {month}: a zip holds one file, this one {len(members)}")
        if members[0].file_size > MAX_MEMBER_BYTES:
            raise InputError(f"{symbol} {month}: the file inside is {members[0].file_size} bytes")
        try:
            text = archive.read(members[0]).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InputError(f"{symbol} {month}: the file inside is not UTF-8") from exc
    first, following = month_start(month), month_end(month)
    bars: list[DailyBar] = []
    for number, line in enumerate(text.splitlines(), start=1):
        where = f"{symbol} {month} line {number}"
        fields = line.split(",")
        if len(fields) != ARCHIVE_FIELDS:
            raise InputError(f"{where}: {len(fields)} fields, not {ARCHIVE_FIELDS}")
        day = _open_day(fields[0], where)
        if RESERVED_BEGIN <= day < RESERVED_END:
            raise GuardError(
                "reserved_window_data", f"{where}: a row dated {day} is inside the reserved window"
            )
        if not first <= day < following:
            raise InputError(f"{where}: the day {day} is outside the month")
        try:
            bars.append(
                DailyBar(symbol=symbol, day=day, open=Decimal(fields[1]), close=Decimal(fields[4]))
            )
        except (InvalidOperation, ValueError) as exc:
            raise InputError(f"{where}: an open or close is not a positive decimal") from exc
    if not bars:
        raise InputError(f"{symbol} {month}: the archive holds no rows")
    return bars


def load_bars(
    data_dir: Path,
    manifest: Mapping[tuple[str, str], ManifestEntry],
    symbols: Sequence[str],
    *,
    first_month: str,
    last_month: str,
    end_exclusive: date,
) -> dict[str, list[DailyBar]]:
    """Every pair's daily bars from the zips the manifest lists, before ``end_exclusive``.

    Every month is checked against the reserved window before any file is opened. A zip is hashed and compared
    with the manifest before it is parsed, and its row count compared after.

    :raises GuardError: a month or a row inside the reserved window.
    :raises InputError: a pair with no listed file, a listed file that is missing, a hash or a row count that
        differs from the manifest, or days that do not increase.
    """
    months = month_range(first_month, last_month)
    for month in months:
        check_month(month)
    world: dict[str, list[DailyBar]] = {}
    for symbol in symbols:
        listed = [month for month in months if (symbol, month) in manifest]
        if not listed:
            raise InputError(
                f"the manifest lists no file of {symbol} from {first_month} to {last_month}"
            )
        bars: list[DailyBar] = []
        for month in listed:
            entry = manifest[(symbol, month)]
            path = data_dir / "_zips" / symbol / "1d" / f"{symbol}-1d-{month}.zip"
            try:
                data = path.read_bytes()
            except OSError as exc:
                raise InputError(
                    f"{symbol} {month}: the zip cannot be read: {type(exc).__name__}"
                ) from exc
            actual = hashlib.sha256(data).hexdigest()
            if actual != entry.sha256:
                raise InputError(
                    f"{symbol} {month}: the zip hashes to {actual}, not the manifest's {entry.sha256}"
                )
            parsed = parse_zip(data, symbol, month)
            if len(parsed) != entry.rows:
                raise InputError(
                    f"{symbol} {month}: {len(parsed)} rows, the manifest says {entry.rows}"
                )
            bars.extend(parsed)
        for earlier, later in pairwise(bars):
            if later.day <= earlier.day:
                raise InputError(f"{symbol}: the day {later.day} does not follow {earlier.day}")
        kept = [bar for bar in bars if bar.day < end_exclusive]
        if not kept:
            raise InputError(f"{symbol} has no bar before {end_exclusive}")
        world[symbol] = kept
    return world


def load_rules(root: Path, symbols: Sequence[str]) -> dict[str, SymbolRules]:
    """The lot step and minimum notional of each pair from ``RULES.json``, each a string and never a number.

    :raises InputError: the file cannot be read, a pair is missing, a figure is not a string or not a decimal, or
        it fails the rule's own bounds (a positive step, a non-negative minimum).
    """
    path = root / RULES_PATH
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise InputError(f"{RULES_PATH} cannot be read: {type(exc).__name__}") from exc
    if not isinstance(document, dict):
        raise InputError(f"{RULES_PATH} is not an object")
    rules: dict[str, SymbolRules] = {}
    for symbol in symbols:
        entry = document.get(symbol)
        if not isinstance(entry, dict):
            raise InputError(f"{RULES_PATH} has no rules for {symbol}")
        step, minimum = entry.get("step_size"), entry.get("min_notional")
        if not isinstance(step, str) or not isinstance(minimum, str):
            raise InputError(f"{RULES_PATH}: the rules of {symbol} must be strings")
        try:
            rules[symbol] = SymbolRules(step_size=Decimal(step), min_notional=Decimal(minimum))
        except (InvalidOperation, ValueError) as exc:
            raise InputError(f"{RULES_PATH}: the rules of {symbol} are not valid") from exc
    return rules


def decimals_to_floats(values: Sequence[Decimal]) -> tuple[float, ...]:
    """The one ``Decimal`` to ``float`` boundary of this runner: a day's time-weighted return becomes the float
    the estimators take."""
    return tuple(float(value) for value in values)


def simulate_world(
    bars: Mapping[str, Sequence[DailyBar]],
    rules: Mapping[str, SymbolRules],
    costs: CostModel,
    *,
    begin: date,
    end_exclusive: date,
    symbols: Sequence[str],
) -> World:
    """Run the four candidates and the benchmark over ``[begin, end_exclusive)`` at ``costs``, with the owner's
    deposits (D10), and keep each one's daily returns and invested weeks."""
    end = end_exclusive - timedelta(days=1)
    config = SimulationConfig(
        start=begin,
        end=end,
        deposits=owner_deposits(begin, end),
        costs=costs,
        rules={symbol: rules[symbol] for symbol in bars},
    )
    runs: list[CandidateRun] = []
    for name, policy in momentum_candidates(tuple(symbols)).items():
        result = simulate(bars, policy, config)
        runs.append(
            CandidateRun(
                name=name,
                k=policy.k,
                lookback_weeks=policy.lookback_weeks,
                invested_weeks=invested_weeks(result.fills, begin, end_exclusive),
                returns=decimals_to_floats([day.daily_return for day in result.days]),
            )
        )
    held = simulate(bars, BuyAndHoldPolicy(), config)
    return World(tuple(runs), decimals_to_floats([day.daily_return for day in held.days]))


def evaluate(
    root: Path,
    data_dir: Path,
    frozen: Mapping[str, str],
    *,
    begin: date,
    end_exclusive: date,
    symbols: Sequence[str],
    resamples: int = RESAMPLES,
    seed: int = SEED,
    p: float = BOOTSTRAP_P,
) -> Evaluation:
    """Load the span's bars, run the base world and each sensitivity, and judge them.

    :raises GuardError: ``reserved_window_span`` or ``reserved_window_data``, before any file is opened.
    :raises InputError: an input is not accepted.
    :raises RunnerError: no verdict can be given.
    """
    check_span(begin, end_exclusive)
    last_day = end_exclusive - timedelta(days=1)
    manifest = read_manifest(root)
    bars = load_bars(
        data_dir,
        manifest,
        symbols,
        first_month=ARCHIVE_FIRST_MONTH,
        last_month=f"{last_day.year:04d}-{last_day.month:02d}",
        end_exclusive=end_exclusive,
    )
    rules = load_rules(root, symbols)

    def world(costs: CostModel) -> World:
        return simulate_world(
            bars, rules, costs, begin=begin, end_exclusive=end_exclusive, symbols=symbols
        )

    return assemble_evaluation(
        begin,
        end_exclusive,
        world(BASE_COSTS),
        [(name, costs, world(costs)) for name, costs in SENSITIVITIES],
        frozen,
        resamples=resamples,
        seed=seed,
        p=p,
    )


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 10)


def _plain(value: Decimal) -> str:
    return format(value, "f")


def _judgement_document(judgement: Judgement) -> dict[str, object]:
    return {
        "outcome": judgement.outcome,
        "selected": judgement.selected,
        "tied": list(judgement.tied),
        "trials": judgement.trials,
        "sr0_daily": _rounded(judgement.sr0_daily),
        "benchmark_sharpe_annual": _rounded(judgement.benchmark_annual),
        "candidates": [
            {
                "name": c.name,
                "k": c.k,
                "lookback_weeks": c.lookback_weeks,
                "invested_weeks": c.invested_weeks,
                "days": c.days,
                "sharpe_annual": _rounded(c.sharpe_annual),
                "sharpe_daily": _rounded(c.sharpe_daily),
                "skew": _rounded(c.skew),
                "kurtosis": _rounded(c.kurt),
                "boot_p5": _rounded(c.boot_p5),
                "boot_error": c.boot_error,
                "dsr": _rounded(c.dsr),
                "gates": c.gates.by_name(),
                "status": c.status,
            }
            for c in judgement.candidates
        ],
    }


def result_document(evaluation: Evaluation) -> dict[str, object]:
    """The result file's content, JSON-ready. A float is rounded to 10 places and a cost is a decimal string."""
    return {
        "schema": 1,
        "window": [evaluation.begin.isoformat(), evaluation.end_exclusive.isoformat()],
        "parameters": {
            "bootstrap_p": evaluation.p,
            "resamples": evaluation.resamples,
            "seed": evaluation.seed,
            "dsr_min": DSR_MIN,
            "min_invested_weeks": MIN_INVESTED_WEEKS,
            "ledger_trials": LEDGER_TRIALS,
            "m5p_trials": M5P_TRIALS,
            "fee": _plain(BASE_COSTS.fee),
            "slippage": _plain(BASE_COSTS.slippage),
        },
        "frozen": dict(sorted(evaluation.frozen.items())),
        "judgement": _judgement_document(evaluation.judgement),
        "sensitivities": [
            {
                "name": s.name,
                "fee": _plain(s.costs.fee),
                "slippage": _plain(s.costs.slippage),
                "would_select": s.would_select,
                "flips": [
                    {"name": f.name, "gate": f.gate, "before": f.before, "after": f.after}
                    for f in s.flips
                ],
                "judgement": _judgement_document(s.judgement),
            }
            for s in evaluation.sensitivities
        ],
    }


def canonical_json(document: Mapping[str, object]) -> bytes:
    """The bytes the result file holds and the digest covers: sorted keys, ASCII, one trailing LF."""
    return (json.dumps(document, sort_keys=True, indent=1, ensure_ascii=True) + "\n").encode(
        "ascii"
    )


def _fixed(value: float | None, places: int = 4) -> str:
    return "none" if value is None else f"{value:.{places}f}"


def render(evaluation: Evaluation) -> list[str]:
    """The report: the pool's figures, one line per candidate, the outcome, then the sensitivities."""
    judgement = evaluation.judgement
    lines = [
        f"M5p in-sample evaluation [{evaluation.begin}, {evaluation.end_exclusive})",
        f"trials N={judgement.trials} (ledger {LEDGER_TRIALS} + {M5P_TRIALS}); SR0 daily "
        f"{_fixed(judgement.sr0_daily, 6)}, annualised {_fixed(judgement.sr0_daily * math.sqrt(365))}",
        f"benchmark annualised Sharpe {_fixed(judgement.benchmark_annual)}",
    ]
    for c in judgement.candidates:
        lines.append(
            f"{c.name} k={c.k} lookback={c.lookback_weeks}w weeks={c.invested_weeks} "
            f"sharpe={_fixed(c.sharpe_annual)} boot_p5={_fixed(c.boot_p5)} dsr={_fixed(c.dsr, 6)} "
            f"{c.status}"
        )
    lines.append(f"outcome={judgement.outcome} selected={judgement.selected}")
    for s in evaluation.sensitivities:
        lines.append(f"sensitivity {s.name}: would_select={s.would_select} flips={len(s.flips)}")
        lines.extend(f"  flip {f.name} {f.gate} {f.before} -> {f.after}" for f in s.flips)
    return lines


def main(argv: Sequence[str] | None = None, out: TextIO | None = None) -> int:
    stream = out if out is not None else sys.stdout
    parser = argparse.ArgumentParser(
        description="The M5p runner: judge the four momentum candidates in sample."
    )
    parser.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    parser.add_argument(
        "--out", required=True, help="the result file; refused if it already exists"
    )
    args = parser.parse_args(argv)
    try:
        frozen = check_guard(REPO_ROOT)
    except GuardError as exc:
        print(f"refused: {exc.code}: {exc}", file=sys.stderr)
        return 2
    target = Path(args.out)
    if target.exists():
        print(
            f"refused: result_exists: {target} already exists; there is one result file",
            file=sys.stderr,
        )
        return 2
    try:
        evaluation = evaluate(
            REPO_ROOT,
            Path(args.data_dir),
            frozen,
            begin=IN_SAMPLE_BEGIN,
            end_exclusive=IN_SAMPLE_END,
            symbols=UNIVERSE,
        )
    except GuardError as exc:
        print(f"refused: {exc.code}: {exc}", file=sys.stderr)
        return 2
    except InputError as exc:
        print(f"refused: input: {exc}", file=sys.stderr)
        return 2
    except RunnerError as exc:
        print(f"no verdict: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        print(
            f"error: {type(exc).__name__} at {Path(frame.filename).name}:{frame.lineno}",
            file=sys.stderr,
        )
        return 2
    payload = canonical_json(result_document(evaluation))
    with open(target, "xb") as handle:
        handle.write(payload)
    digest = hashlib.sha256(payload).hexdigest()
    for line in render(evaluation):
        print(line, file=stream)
    print(f"result_file={target}", file=stream)
    print(f"result_sha256={digest}", file=stream)
    return exit_code(evaluation)


if __name__ == "__main__":
    sys.exit(main())
