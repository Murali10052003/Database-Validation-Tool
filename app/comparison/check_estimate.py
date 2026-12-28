"""Rough pre-run time estimate of the standard checks, from table sizes alone.

Pure: table sizes in, figures out. The row-by-row comparison has its own, throughput-based
estimator (:mod:`app.comparison.full_data.estimate`); this module covers the other checks. The
rates are fixed round figures, so the result is an order of magnitude and carries a wide range.
"""

from __future__ import annotations

from dataclasses import dataclass

STRUCTURE_CHECKS = frozenset({
    "schema", "constraints", "indexes", "sequences", "views", "routines", "triggers",
    "partitions", "rules",
})

# Rows per second of one scan on one table.
COUNT_ROWS_PER_SEC = 5_000_000
AGGREGATE_ROWS_PER_SEC = 2_000_000
ORPHAN_ROWS_PER_SEC = 1_500_000
# Fixed seconds: reading the structure, and one ordered fetch per table for the checksum.
STRUCTURE_BASE_SECONDS = 5.0
STRUCTURE_SECONDS_PER_TABLE = 0.05
CHECKSUM_SECONDS_PER_TABLE = 0.5
# The range around the figure: an order-of-magnitude guess, not a measurement.
LOW_FACTOR, HIGH_FACTOR = 0.5, 2.0

LABELS = {
    "structure": "Structure checks",
    "row_count": "Row counts",
    "aggregate": "Aggregates",
    "checksum": "Checksums",
    "referential_integrity": "Referential integrity",
}


@dataclass(frozen=True)
class TableSize:
    """What the estimate needs to know about one table."""

    table: str
    rows: int | None
    numeric_columns: int = 0
    foreign_keys: int = 0


@dataclass(frozen=True)
class CheckEstimate:
    check: str
    label: str
    covers: str
    eta_s: float
    eta_low_s: float
    eta_high_s: float


def _estimate(check: str, covers: str, seconds: float) -> CheckEstimate:
    return CheckEstimate(
        check, LABELS[check], covers, round(seconds, 1),
        round(seconds * LOW_FACTOR, 1), round(seconds * HIGH_FACTOR, 1))


def _scan_seconds(sizes: list[float], workers: int) -> float:
    """Tables are scanned ``workers`` at a time; the largest table is the lower bound."""
    if not sizes:
        return 0.0
    return max(sum(sizes) / max(workers, 1), max(sizes))


def estimate_checks(
    checks: list[str], tables: list[TableSize], *, parallel_workers: int = 1,
) -> list[CheckEstimate]:
    """One estimate per selected group of checks, in run order (structure first)."""
    selected = set(checks)
    estimates: list[CheckEstimate] = []
    structure = [check for check in checks if check in STRUCTURE_CHECKS]
    if structure:
        seconds = STRUCTURE_BASE_SECONDS + STRUCTURE_SECONDS_PER_TABLE * len(tables)
        estimates.append(_estimate("structure", f"{len(structure)} selected", seconds))
    if "row_count" in selected:
        seconds = _scan_seconds(
            [(t.rows or 0) / COUNT_ROWS_PER_SEC for t in tables], parallel_workers)
        estimates.append(_estimate("row_count", f"{len(tables)} tables", seconds))
    if "aggregate" in selected:
        scanned = [t for t in tables if t.numeric_columns]
        seconds = _scan_seconds(
            [(t.rows or 0) / AGGREGATE_ROWS_PER_SEC * (1 + 0.05 * t.numeric_columns)
             for t in scanned], parallel_workers)
        estimates.append(_estimate("aggregate", f"{len(scanned)} tables with numeric columns",
                                   seconds))
    if "checksum" in selected:
        seconds = CHECKSUM_SECONDS_PER_TABLE * len(tables) / max(parallel_workers, 1)
        estimates.append(_estimate("checksum", f"{len(tables)} tables", seconds))
    if "referential_integrity" in selected:
        keyed = [t for t in tables if t.foreign_keys]
        seconds = _scan_seconds(
            [(t.rows or 0) / ORPHAN_ROWS_PER_SEC * t.foreign_keys for t in keyed],
            parallel_workers)
        estimates.append(_estimate("referential_integrity",
                                   f"{sum(t.foreign_keys for t in keyed)} foreign keys", seconds))
    return estimates
