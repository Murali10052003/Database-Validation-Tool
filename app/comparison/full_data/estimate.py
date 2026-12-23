"""Pre-run duration estimate of a full-data run.

Pure: no I/O and no clock (the caller passes ``now``). The service gathers the inputs (row-count
estimates, statistics age, planned workers, measured throughput) and this module turns them
into a per-table range and a wall-clock total for the whole run.

Rules:

* per table: ``time = est_rows / rate(workers)``
* the range is +-30% for fresh statistics and +-50% when the statistics are stale or missing
* the wall clock simulates ``max_parallel_tables`` slots, longest table first
* the rate comes from, in order: a measurement of an earlier run (catalog), a short calibration
  of the largest eligible table, ``default_rows_per_sec``
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

SPREAD = 0.30
WIDE_SPREAD = 0.50
STALE_AFTER_DAYS = 30
# Throughput of ``w`` workers relative to one: ``1 + (w - 1) * PARALLEL_EFFICIENCY``. A guess
# used only until a measurement exists for that worker count (the Phase 9 benchmark refines it).
PARALLEL_EFFICIENCY = 0.7
# How many recent measurements the median is taken over.
MEASUREMENTS_USED = 5

THROUGHPUT_MEASURED = "measured"
THROUGHPUT_CALIBRATION = "calibration"
THROUGHPUT_DEFAULT = "default"


@dataclass(frozen=True)
class Throughput:
    """A rows/second figure measured (or guessed) with ``workers`` workers on one table."""

    rows_per_sec: float
    workers: int
    source: str


def speedup(workers: int) -> float:
    return 1.0 + (max(workers, 1) - 1) * PARALLEL_EFFICIENCY


def rate_for(workers: int, base: Throughput) -> float:
    """Expected rows/second with ``workers`` workers, scaled from ``base`` if needed."""
    if workers == base.workers:
        return base.rows_per_sec
    return base.rows_per_sec / speedup(base.workers) * speedup(workers)


def choose_throughput(
    measured: Sequence[tuple[int, float]], calibrated: float | None, default: float,
    workers: int = 1,
) -> Throughput:
    """Pick the best available throughput: measured, then calibration, then the default.

    ``measured`` are ``(workers, rows_per_sec)`` of earlier runs, newest first. A measurement at
    the requested worker count wins; otherwise the one with the fewest workers (the cleanest
    per-worker figure) is scaled by :func:`rate_for`.
    """
    usable = [(w, r) for w, r in measured if r and r > 0 and w >= 1]
    if usable:
        exact = [r for w, r in usable if w == workers]
        if exact:
            return Throughput(statistics.median(exact[:MEASUREMENTS_USED]), workers,
                              THROUGHPUT_MEASURED)
        fewest = min(w for w, _ in usable)
        rates = [r for w, r in usable if w == fewest][:MEASUREMENTS_USED]
        return Throughput(statistics.median(rates), fewest, THROUGHPUT_MEASURED)
    if calibrated and calibrated > 0:
        return Throughput(calibrated, 1, THROUGHPUT_CALIBRATION)
    return Throughput(max(float(default), 1.0), 1, THROUGHPUT_DEFAULT)


@dataclass(frozen=True)
class EstimateWarning:
    table: str | None
    code: str
    message: str


@dataclass(frozen=True)
class TableInput:
    table: str
    est_rows: int | None
    stats_last_analyzed: datetime | None
    key_columns: tuple[str, ...] = ()
    partitionable: bool = False
    workers: int = 1
    partitions: int = 1
    fallback_reason: str | None = None
    # False when the table cannot be compared at all (no usable key...): it adds no time.
    comparable: bool = True
    warnings: tuple[EstimateWarning, ...] = ()


@dataclass(frozen=True)
class TableEstimate:
    table: str
    est_rows: int | None
    stats_last_analyzed: datetime | None
    key_columns: tuple[str, ...]
    partitionable: bool
    workers: int
    partitions: int
    fallback_reason: str | None
    comparable: bool
    eta_s: float | None
    eta_low_s: float | None
    eta_high_s: float | None


@dataclass(frozen=True)
class RunEstimate:
    tables: list[TableEstimate]
    eta_s: float
    eta_low_s: float
    eta_high_s: float
    throughput_source: str
    rows_per_sec: float
    warnings: list[EstimateWarning] = field(default_factory=list)


def statistics_age_days(last_analyzed: datetime | None, now: datetime) -> float | None:
    if last_analyzed is None:
        return None
    if last_analyzed.tzinfo is None:
        last_analyzed = last_analyzed.replace(tzinfo=UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return max((now - last_analyzed).total_seconds() / 86400.0, 0.0)


def spread_for(est_rows: int | None, last_analyzed: datetime | None,
               now: datetime) -> tuple[float, EstimateWarning | None]:
    """Relative half-width of the range, plus the warning that explains a widened one."""
    if est_rows is None:
        return WIDE_SPREAD, None  # the caller warns that the table has no estimate
    age = statistics_age_days(last_analyzed, now)
    if age is None:
        return WIDE_SPREAD, EstimateWarning(
            None, "unknown_statistics_age",
            "the time the statistics were gathered is unknown; the range is wider")
    if age > STALE_AFTER_DAYS:
        return WIDE_SPREAD, EstimateWarning(
            None, "stale_statistics",
            f"statistics are {int(age)} days old; the row count may be off and the range is wider")
    return SPREAD, None


def schedule(durations: Sequence[float], slots: int) -> float:
    """Wall-clock of running ``durations`` on ``slots`` parallel slots, longest first."""
    slots = max(int(slots), 1)
    finish = [0.0] * slots
    for duration in sorted(durations, reverse=True):
        index = finish.index(min(finish))
        finish[index] += duration
    return max(finish, default=0.0)


def estimate_run(
    tables: Sequence[TableInput], throughput: Throughput, *, max_parallel_tables: int,
    now: datetime,
) -> RunEstimate:
    """Per-table and total duration of a full-data run."""
    estimates: list[TableEstimate] = []
    warnings: list[EstimateWarning] = []
    mid: list[float] = []
    low: list[float] = []
    high: list[float] = []
    unknown = 0
    for item in tables:
        warnings.extend(item.warnings)
        eta = eta_low = eta_high = None
        if item.comparable and item.est_rows is None:
            unknown += 1
            warnings.append(EstimateWarning(
                item.table, "no_statistics",
                "no row estimate (no statistics); the table is not included in the total"))
        elif item.comparable and item.est_rows is not None:
            seconds = item.est_rows / max(rate_for(max(item.workers, 1), throughput), 1e-9)
            spread, note = spread_for(item.est_rows, item.stats_last_analyzed, now)
            if note is not None:
                warnings.append(EstimateWarning(item.table, note.code, note.message))
            eta, eta_low, eta_high = seconds, seconds * (1 - spread), seconds * (1 + spread)
            mid.append(eta)
            low.append(eta_low)
            high.append(eta_high)
        estimates.append(TableEstimate(
            item.table, item.est_rows, item.stats_last_analyzed, item.key_columns,
            item.partitionable, item.workers, item.partitions, item.fallback_reason,
            item.comparable, _rounded(eta), _rounded(eta_low), _rounded(eta_high)))
    total, total_low, total_high = (schedule(x, max_parallel_tables) for x in (mid, low, high))
    if unknown:  # tables without a row estimate make the whole total less certain
        total_low = min(total_low, total * (1 - WIDE_SPREAD))
        total_high = max(total_high, total * (1 + WIDE_SPREAD))
    return RunEstimate(
        estimates, _rounded(total) or 0.0, _rounded(total_low) or 0.0,
        _rounded(total_high) or 0.0, throughput.source, round(throughput.rows_per_sec, 1),
        warnings)


def _rounded(value: float | None) -> float | None:
    return None if value is None else round(value, 1)
