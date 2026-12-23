"""Column-level drill-down of a changed row: which columns differ, by name only.

The row hash says a row changed but not where. Given the two sides' values of one row, each
column is encoded with the *same* per-column encoder the row hash used, so a column differs
here exactly when it contributed to the differing hash (values that only differ by driver type,
``1.50`` versus ``1.5``, a padded ``CHAR`` and so on are equal). Only column names leave this
module, never values. Pure: no I/O.

A differing column is also classed by what happened to its NULL: a value that became NULL on the
target (``null_in_target``), a NULL that received a value on the target (``null_in_source``), or
a different value on both sides. Two NULLs are equal, never a difference.
"""

from __future__ import annotations

from collections.abc import Sequence

from app.comparison.full_data.encoding import NULL_FIELD, RowHasher

NULL_IN_TARGET = "null_in_target"
NULL_IN_SOURCE = "null_in_source"
VALUE_DIFFERS = "value"


def classify_differences(
    source: RowHasher,
    target: RowHasher,
    source_values: Sequence[object],
    target_values: Sequence[object],
) -> list[tuple[str, str]]:
    """``(source column name, kind)`` of each differing column; kind says what happened to NULL."""
    source_fields = source.encode_columns(source_values)
    target_fields = target.encode_columns(target_values)
    differences: list[tuple[str, str]] = []
    for column, left, right in zip(source.columns, source_fields, target_fields, strict=True):
        if left == right:
            continue
        if right == NULL_FIELD:
            kind = NULL_IN_TARGET
        elif left == NULL_FIELD:
            kind = NULL_IN_SOURCE
        else:
            kind = VALUE_DIFFERS
        differences.append((column.name, kind))
    return differences


def differing_columns(
    source: RowHasher,
    target: RowHasher,
    source_values: Sequence[object],
    target_values: Sequence[object],
) -> list[str]:
    """Names (source side) of the compared columns whose normalised values differ."""
    return [name for name, _kind in classify_differences(
        source, target, source_values, target_values)]
