"""Choosing, mapping, normalising and comparing the key columns of a table.

Keys decide which source row meets which target row, so their normalisation differs from the
hashed values on purpose: text keys are *not* Unicode-normalised (two keys that differ only in
composition are distinct rows in both databases) and never lose their case. Ordering is by
Python comparison of the normalised tuples (numbers numerically, text by code point, which is
UTF-8 byte order), the same binary order the adapters ask the databases for. Timestamps keep full
microsecond precision: ``timestamp_precision`` applies to hashed values only, because rounding
keys would merge distinct rows into false duplicates. Pure: no I/O.

Known limit: Oracle ``TIMESTAMP(7-9)`` keys are rounded to microseconds by the stream (see the
Oracle ``select_expression``); two distinct keys that round to the same microsecond are reported
as a *duplicate* key, not as an order violation. PostgreSQL ``timestamp(6)`` could not hold both
rows either.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from app.comparison.full_data.encoding import (
    EPOCH,
    EncodingRules,
    micros_since_epoch,
    to_decimal,
    to_naive_utc,
)
from app.models.constraint import ConstraintType
from app.models.table import TableModel

NormalizedKey = tuple


class KeyValueError(ValueError):
    """A key value that cannot be used for matching (NULL, NaN or an unsupported type)."""


class KeyTypeMismatch(ValueError):
    """Two keys that cannot be ordered against each other (different value types)."""


@dataclass(frozen=True)
class KeySelection:
    columns: tuple[str, ...]
    kind: Literal["primary_key", "unique"]
    constraint_name: str


@dataclass(frozen=True)
class KeyChoice:
    """The key used to match rows, with the target column behind each source column."""

    source_columns: tuple[str, ...]
    target_columns: tuple[str, ...]
    kind: Literal["primary_key", "unique"]
    constraint_name: str


@dataclass(frozen=True)
class KeyProblem:
    """Why a table cannot be matched by key (column names only)."""

    reason: Literal["no_usable_key", "key_column_unmapped"]
    detail: str


def choose_key(table: TableModel) -> KeySelection | None:
    """The primary key, else the smallest unique constraint whose columns are all NOT NULL."""
    for constraint in table.constraints:
        if constraint.constraint_type is ConstraintType.PRIMARY_KEY and constraint.columns:
            return KeySelection(tuple(constraint.columns), "primary_key", constraint.name)
    columns = table.column_map()
    candidates = [
        constraint for constraint in table.constraints
        if constraint.constraint_type is ConstraintType.UNIQUE and constraint.columns
        and all(name in columns and not columns[name].nullable for name in constraint.columns)
    ]
    if not candidates:
        return None
    best = min(candidates, key=lambda constraint: len(constraint.columns))  # stable: first wins
    return KeySelection(tuple(best.columns), "unique", best.name)


def resolve_key(
    table: TableModel, map_column: Callable[[str], str | None]
) -> KeyChoice | KeyProblem:
    """Pick the key and map each of its columns to the target (``None`` = no counterpart)."""
    selection = choose_key(table)
    if selection is None:
        return KeyProblem(
            "no_usable_key", "no primary key or unique constraint on NOT NULL columns")
    targets: list[str] = []
    for name in selection.columns:
        target = map_column(name)
        if target is None:
            return KeyProblem(
                "key_column_unmapped", f"key column {name} has no counterpart in the target")
        targets.append(target)
    return KeyChoice(selection.columns, tuple(targets), selection.kind, selection.constraint_name)


def _key_element(value: object, rtrim: bool, rules: EncodingRules) -> object:
    if value is None:
        raise KeyValueError("key value is NULL")
    if isinstance(value, (bool, int, float, Decimal)):
        number = to_decimal(value)
        if not number.is_finite():
            raise KeyValueError("key value is NaN or infinite")
        return number
    if isinstance(value, str):
        return value.rstrip(" ") if rtrim and rules.fixed_string_rtrim else value
    if isinstance(value, datetime):
        naive = to_naive_utc(value) if value.utcoffset() is not None else value.replace(tzinfo=None)
        return EPOCH + timedelta(microseconds=micros_since_epoch(naive))
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    if isinstance(value, time):
        return (((value.hour * 60 + value.minute) * 60 + value.second) * 1_000_000
                + value.microsecond)
    if isinstance(value, timedelta):
        return (value.days * 86_400 + value.seconds) * 1_000_000 + value.microseconds
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    if isinstance(value, UUID):
        return value.bytes
    raise KeyValueError(f"unsupported key value type {type(value).__name__}")


class KeyNormalizer:
    """Turns the raw key columns of a row into one comparable tuple."""

    def __init__(self, rtrim: Sequence[bool], rules: EncodingRules | None = None) -> None:
        self._rtrim = tuple(rtrim)
        self._rules = rules or EncodingRules()

    def __call__(self, values: Sequence[object]) -> NormalizedKey:
        if len(values) != len(self._rtrim):
            raise ValueError(f"Expected {len(self._rtrim)} key values, got {len(values)}")
        return tuple(
            _key_element(value, rtrim, self._rules)
            for value, rtrim in zip(values, self._rtrim, strict=True)
        )


def compare_keys(left: NormalizedKey, right: NormalizedKey) -> int:
    """-1, 0 or 1 by lexicographic order of normalised keys."""
    try:
        return (left > right) - (left < right)
    except TypeError:
        raise KeyTypeMismatch("key values of different types cannot be ordered") from None
