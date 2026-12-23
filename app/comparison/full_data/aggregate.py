"""Combining the results of the key ranges of one table into the result of the table.

Pure: plain counters and lists in, plain counters and lists out. The scheduler compares every range
independently and calls this once all of them finished (or failed, or were cancelled).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import fields
from typing import Any

from app.comparison.full_data.keyed_merge import MergeCounts


def sum_counts(parts: Iterable[MergeCounts]) -> MergeCounts:
    """Field-wise sum; the counters of the whole table are the sum of its ranges."""
    total = MergeCounts()
    for part in parts:
        for field in fields(MergeCounts):
            setattr(total, field.name, getattr(total, field.name) + getattr(part, field.name))
    return total


def merge_sample_keys(
    per_partition: Sequence[Mapping[str, Sequence[Any]]], limit: int
) -> dict[str, list[Any]]:
    """The first ``limit`` sample keys of each kind, taking the ranges in order.

    Ranges are ordered by key, so the merged samples are the smallest mismatched keys of the table,
    the same keys a single-worker run would have sampled first.
    """
    merged: dict[str, list[Any]] = {}
    for samples in per_partition:
        for kind, keys in samples.items():
            bucket = merged.setdefault(kind, [])
            room = limit - len(bucket)
            if room > 0:
                bucket.extend(keys[:room])
    return merged


MAX_PROBLEM_ROWS = 1000


def build_problem_rows(
    changed: Sequence[tuple[Any, ...]],
    samples: Mapping[str, Sequence[Any]],
    limit: int = MAX_PROBLEM_ROWS,
) -> list[dict[str, Any]]:
    """Keys and column names of the rows with problems, ``limit`` at most.

    Changed rows come first (in key order, with their differing columns and, where a column
    became NULL on one side only, which side), then the sampled missing, extra and duplicate keys
    (no columns). Only keys and column names: never row values.
    """
    rows: list[dict[str, Any]] = []
    for key, columns, *rest in changed:
        row: dict[str, Any] = {"key": list(key), "problem": "changed", "columns": list(columns)}
        if rest and rest[0]:
            row["null_changes"] = dict(rest[0])
        rows.append(row)
    for kinds, problem in ((("missing_in_target",), "missing_in_target"),
                           (("extra_in_target",), "extra_in_target"),
                           (("duplicate_source", "duplicate_target"), "duplicate_key")):
        seen: list[list[Any]] = []
        for kind in kinds:
            for key in samples.get(kind, ()):
                if list(key) not in seen:  # the same key may repeat on both sides
                    seen.append(list(key))
        rows.extend({"key": key, "problem": problem, "columns": []} for key in seen)
    return rows[:limit]


def first_failure(
    statuses: Sequence[tuple[str | None, str | None]]
) -> tuple[str | None, str | None]:
    """``(failure, error)`` of the first failed range in range order, or ``(None, None)``."""
    for failure, error in statuses:
        if failure is not None:
            return failure, error
    return None, None


def dedupe_notes(notes: Iterable[str]) -> list[str]:
    """Notes in first-seen order without repeats (every range may report the same caveat)."""
    seen: set[str] = set()
    ordered: list[str] = []
    for note in notes:
        if note not in seen:
            seen.add(note)
            ordered.append(note)
    return ordered
