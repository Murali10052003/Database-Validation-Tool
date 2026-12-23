"""Splitting one table into key ranges that parallel workers compare independently.

Pure: no I/O. The caller gathers what the plan needs (row estimate, key types, min/max key or
sampled quantile boundaries, whether the key's order needs a full sort, whether an index serves a
range scan) and this module decides the number of workers and the ranges.

A plan is a list of **half-open** ranges ``[low, high)``: non-overlapping, contiguous, the first
unbounded below and the last unbounded above, so together they cover the whole key space (rows
with any key, even outside the sampled min/max, fall in exactly one range). The same boundaries
are applied to both databases.

A table that cannot or should not be split gets **one unbounded range** and a ``reason`` that
explains why; that is never an error. Splitting is refused when:

* parallel comparison is disabled, the table is small, has no statistics, or no spare
  connections exist;
* the key's order needs a full sort (a text key under a non-binary collation, the Oracle NLSSORT
  or national-charset path): every range would sort the whole table again;
* the key type is not splittable, a text key is fixed-width (blank padding makes boundaries
  disagree between the databases), or no usable boundaries exist;
* ``require_index_range_scan`` is on and the database would not use an index range scan.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Literal

from app.core.enums import LogicalType

KeyKind = Literal["integer", "decimal", "date", "timestamp", "text", "other"]
BoundaryMethod = Literal["equal_width", "quantile"]

_EQUAL_WIDTH_KINDS = {"integer", "decimal", "date", "timestamp"}


@dataclass(frozen=True)
class PartitionRange:
    """``low <= key < high``; ``None`` means unbounded on that side."""

    low: tuple | None = None
    high: tuple | None = None


@dataclass(frozen=True)
class PlanSettings:
    enabled: bool = True
    max_parallel_partitions: int = 6
    min_rows_for_parallel: int = 1_000_000
    partitions_per_worker: int = 4
    boundary_method: BoundaryMethod = "equal_width"
    require_index_range_scan: bool = True
    # Workers the connection pool can supply (pairs besides the main one).
    capacity: int = 0


@dataclass(frozen=True)
class PlanInputs:
    est_rows: int | None
    key_kinds: tuple[KeyKind, ...]
    min_key: tuple | None = None
    max_key: tuple | None = None
    # Quantile boundaries sampled by the adapter, in database order (one tuple per boundary).
    sampled_boundaries: tuple[tuple, ...] | None = None
    requires_sort: bool = False
    sort_reason: str | None = None
    fixed_width_text_key: bool = False
    # Whether the database uses an index range scan for the key; ``None`` = not checked.
    index_range_scan: bool | None = None


@dataclass(frozen=True)
class PartitionPlan:
    workers: int
    ranges: tuple[PartitionRange, ...]
    reason: str | None = None  # why the table is not split (``None`` when it is)
    method: BoundaryMethod | None = None

    @property
    def partitionable(self) -> bool:
        return len(self.ranges) > 1


@dataclass(frozen=True)
class Preflight:
    """What can be decided without reading the database, and what to read otherwise."""

    plan: PartitionPlan | None  # final when set
    workers: int = 1
    partitions: int = 1
    method: BoundaryMethod | None = None
    needs_bounds: bool = False
    needs_sample: bool = False
    needs_explain: bool = False


def single_range(reason: str | None) -> PartitionPlan:
    return PartitionPlan(1, (PartitionRange(),), reason)


def key_kind(logical_type: LogicalType, is_text: bool = False) -> KeyKind:
    """How a key column can be split: by value width (numbers, dates) or by sampled quantiles."""
    if logical_type in {LogicalType.SMALLINT, LogicalType.INTEGER, LogicalType.BIGINT}:
        return "integer"
    if logical_type is LogicalType.DECIMAL:
        return "decimal"
    if logical_type is LogicalType.DATE:
        return "date"
    if logical_type is LogicalType.TIMESTAMP:
        return "timestamp"
    if is_text or logical_type in {LogicalType.STRING, LogicalType.FIXED_STRING,
                                   LogicalType.TEXT}:
        return "text"
    return "other"


def combine_kinds(source: KeyKind, target: KeyKind) -> KeyKind:
    """The kind both databases can honour with the same boundary values."""
    if source == target:
        return source
    pair = {source, target}
    if pair == {"integer", "decimal"}:
        return "decimal"
    if pair == {"date", "timestamp"}:
        return "timestamp"
    return "other"


def wanted_workers(est_rows: int | None, settings: PlanSettings) -> int:
    """``min(max_parallel_partitions, ceil(est_rows / min_rows_for_parallel), capacity)``."""
    if not est_rows or est_rows <= 0:
        return 1
    by_size = math.ceil(est_rows / max(settings.min_rows_for_parallel, 1))
    return max(min(settings.max_parallel_partitions, by_size, settings.capacity), 1)


def preflight(inputs: PlanInputs, settings: PlanSettings) -> Preflight:
    """Decide what is already known: a final single-range plan, or what to fetch next."""
    refusal = _refusal(inputs, settings)
    if refusal is not None:
        return Preflight(single_range(refusal))
    workers = wanted_workers(inputs.est_rows, settings)
    if workers < 2:
        if settings.max_parallel_partitions < 2:
            reason = "at most one worker per table is allowed (max_parallel_partitions)"
        elif settings.capacity < 2:
            reason = "no spare connections for more than one parallel worker"
        else:
            reason = (f"table has {inputs.est_rows:,} rows, below the "
                      f"{settings.min_rows_for_parallel:,} needed to use more than one worker")
        return Preflight(single_range(reason))
    partitions = workers * max(settings.partitions_per_worker, 1)
    single = len(inputs.key_kinds) == 1
    method: BoundaryMethod = (
        settings.boundary_method if single and inputs.key_kinds[0] in _EQUAL_WIDTH_KINDS
        else "quantile")
    return Preflight(
        None, workers, partitions, method, needs_bounds=method == "equal_width",
        needs_sample=method == "quantile", needs_explain=settings.require_index_range_scan)


def _refusal(inputs: PlanInputs, settings: PlanSettings) -> str | None:
    if not settings.enabled:
        return "parallel comparison is disabled"
    if inputs.est_rows is None:
        return "table has no statistics, so its size is unknown; compared by one worker"
    if inputs.requires_sort:
        why = f" ({inputs.sort_reason})" if inputs.sort_reason else ""
        return ("the key's order needs a full sort" + why
                + "; splitting would sort the table once per range")
    if not inputs.key_kinds or "other" in inputs.key_kinds:
        return "the key type cannot be split into ranges"
    if "text" in inputs.key_kinds and inputs.fixed_width_text_key:
        return "a fixed-width text key cannot be split safely (blank padding)"
    return None


def plan_partitions(inputs: PlanInputs, settings: PlanSettings) -> PartitionPlan:
    """The final plan once the database was read (see :func:`preflight`)."""
    early = preflight(inputs, settings)
    if early.plan is not None:
        return early.plan
    if settings.require_index_range_scan and inputs.index_range_scan is False:
        return single_range("no index range scan on the key; splitting would scan the table "
                            "once per range")
    if early.method == "equal_width":
        boundaries = _equal_width(inputs, early.partitions)
        if boundaries is None:
            return single_range("the key has too few distinct values to split")
    else:
        boundaries = _quantile(inputs, early.partitions)
        if boundaries is None:
            return single_range(
                "no usable key boundaries were sampled" if inputs.sampled_boundaries is None
                or not inputs.sampled_boundaries else "the key has too few distinct values")
    if not boundaries:
        return single_range("the key has too few distinct values to split")
    return PartitionPlan(early.workers, ranges_from_boundaries(boundaries), None, early.method)


def ranges_from_boundaries(boundaries: Sequence[tuple]) -> tuple[PartitionRange, ...]:
    """``n`` boundaries make ``n + 1`` contiguous ranges, unbounded at both ends."""
    edges: list[tuple | None] = [None, *boundaries, None]
    return tuple(PartitionRange(edges[i], edges[i + 1]) for i in range(len(edges) - 1))


# -- boundaries ----------------------------------------------------------------------------


def _quantile(inputs: PlanInputs, partitions: int) -> list[tuple] | None:
    sampled = inputs.sampled_boundaries
    if not sampled:
        return None
    unique: list[tuple] = []
    for boundary in sampled:
        if not unique or boundary != unique[-1]:
            unique.append(tuple(boundary))
    wanted = partitions - 1
    if len(unique) <= wanted:
        return unique
    # Keep evenly spaced boundaries of what was sampled.
    step = len(unique) / (wanted + 1)
    chosen = [unique[min(int(round(step * (i + 1))) - 1, len(unique) - 1)]
              for i in range(wanted)]
    deduped: list[tuple] = []
    for boundary in chosen:
        if not deduped or boundary != deduped[-1]:
            deduped.append(boundary)
    return deduped


def _equal_width(inputs: PlanInputs, partitions: int) -> list[tuple] | None:
    if not inputs.min_key or not inputs.max_key or len(inputs.key_kinds) != 1:
        return None
    kind = inputs.key_kinds[0]
    low, high = inputs.min_key[0], inputs.max_key[0]
    if low is None or high is None:
        return None
    if kind == "integer":
        return _integer_boundaries(int(low), int(high), partitions)
    if kind == "decimal":
        return _decimal_boundaries(Decimal(str(low)), Decimal(str(high)), partitions)
    if kind in {"date", "timestamp"}:
        return _temporal_boundaries(_as_datetime(low), _as_datetime(high), partitions,
                                    whole_days=kind == "date")
    return None


def _integer_boundaries(low: int, high: int, partitions: int) -> list[tuple] | None:
    span = high - low + 1
    if span < 2:
        return None
    count = min(partitions, span)
    values = sorted({low + (span * i) // count for i in range(1, count)})
    return [(value,) for value in values if low < value <= high] or None


def _decimal_boundaries(low: Decimal, high: Decimal, partitions: int) -> list[tuple] | None:
    if high <= low:
        return None
    width = (high - low) / partitions
    values = []
    for i in range(1, partitions):
        value = low + width * i
        if low < value <= high and (not values or value > values[-1]):
            values.append(value)
    return [(value,) for value in values] or None


def _temporal_boundaries(low: datetime, high: datetime, partitions: int, *,
                         whole_days: bool) -> list[tuple] | None:
    if whole_days:
        # Whole-day boundaries keep date and timestamp columns of the two databases in step.
        low = low.replace(hour=0, minute=0, second=0, microsecond=0)
        high = high.replace(hour=0, minute=0, second=0, microsecond=0)
        span = (high - low).days + 1
        if span < 2:
            return None
        count = min(partitions, span)
        values = sorted({low + timedelta(days=(span * i) // count) for i in range(1, count)})
        return [(v,) for v in values if low < v <= high] or None
    micros = (high - low) // timedelta(microseconds=1)
    if micros < 1:
        return None
    count = min(partitions, micros + 1)
    values = sorted({low + timedelta(microseconds=(micros + 1) * i // count)
                     for i in range(1, count)})
    return [(v,) for v in values if low < v <= high] or None


def _as_datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    raise TypeError(f"not a date or timestamp: {type(value).__name__}")
