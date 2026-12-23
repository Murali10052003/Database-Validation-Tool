"""Directional Oracle -> PostgreSQL type-compatibility rules.

Equality of logical types is the wrong test for a migration: a target that is the same or
safely wider is fine, a lossy one is not, and some common mappings are only right if the data
cooperates. :func:`assess` therefore answers with one of three verdicts:

* ``PASS``    the same type, or a target that holds every source value;
* ``WARNING`` a common mapping that needs a data check (the note says which);
* ``FAIL``    a lossy target: shorter, lower precision or scale, or a different type.

:data:`RULES` is the single table of rules, keyed by ``(source kind, target kind)``. A pair
that has no row returns ``None`` and the caller keeps its strict comparison. Normalization of
native type names stays in :mod:`app.normalization.datatypes` and ``config/type_mappings``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from app.core.enums import LogicalType
from app.models.column import ColumnModel
from app.normalization.datatypes import base_type_name

# Oracle NUMBER holds at most 38 significant digits.
ORACLE_MAX_DIGITS = 38
# PostgreSQL timestamp, timestamptz and interval keep at most microseconds.
MAX_FRACTIONAL_DIGITS = 6
# The text form of an Oracle ROWID is 18 characters.
ROWID_CHARACTERS = 18
# Whole decimal digits that always fit each PostgreSQL integer type.
INTEGER_DIGITS = {LogicalType.SMALLINT: 4, LogicalType.INTEGER: 9, LogicalType.BIGINT: 18}

_SIZE = re.compile(r"\((\d+)\)")


class Verdict(str, Enum):
    PASS = "PASS"
    WARNING = "WARNING"
    FAIL = "FAIL"


@dataclass(frozen=True)
class TypeAssessment:
    """The verdict for one column pair; ``notes`` explain a WARNING or a FAIL."""

    verdict: Verdict
    notes: tuple[str, ...] = ()


class Kind(str, Enum):
    """A family of native types, on either side, that shares one compatibility rule."""

    NUMBER = "number"  # Oracle NUMBER, PostgreSQL numeric
    INTEGER = "integer"  # smallint, integer, bigint
    BOOLEAN = "boolean"
    ORACLE_FLOAT = "oracle_float"  # FLOAT(p): a decimal type
    FLOAT32 = "float32"  # BINARY_FLOAT, real
    FLOAT64 = "float64"  # BINARY_DOUBLE, double precision
    STRING = "string"  # VARCHAR2, NVARCHAR2, varchar
    CHAR = "char"  # CHAR, NCHAR, char
    TEXT = "text"
    ROWID = "rowid"  # ROWID, UROWID
    BYTES = "bytes"  # RAW, LONG RAW, BLOB, bytea
    UUID = "uuid"
    ORACLE_DATE = "oracle_date"  # DATE carries a time of day
    TIMESTAMP = "timestamp"
    TIMESTAMP_TZ = "timestamp_tz"
    INTERVAL = "interval"


Judge = Callable[[ColumnModel, ColumnModel], TypeAssessment]

_PASS = TypeAssessment(Verdict.PASS)
_LOGICAL_KINDS = {
    LogicalType.SMALLINT: Kind.INTEGER,
    LogicalType.INTEGER: Kind.INTEGER,
    LogicalType.BIGINT: Kind.INTEGER,
    LogicalType.BOOLEAN: Kind.BOOLEAN,
    LogicalType.DOUBLE: Kind.FLOAT64,
    LogicalType.FIXED_STRING: Kind.CHAR,
    LogicalType.TEXT: Kind.TEXT,
    LogicalType.BINARY: Kind.BYTES,
    LogicalType.BLOB: Kind.BYTES,
    LogicalType.UUID: Kind.UUID,
    LogicalType.TIMESTAMP_TZ: Kind.TIMESTAMP_TZ,
    LogicalType.INTERVAL: Kind.INTERVAL,
}


def kind_of(column: ColumnModel) -> Kind | None:
    """The rule family of a column, or ``None`` when no rule covers its type."""
    logical = column.logical_type
    base = base_type_name(column.native_type)
    if logical in _LOGICAL_KINDS:
        return _LOGICAL_KINDS[logical]
    if logical is LogicalType.DECIMAL:
        return None if base == "MONEY" else Kind.NUMBER
    if logical is LogicalType.FLOAT:
        return Kind.ORACLE_FLOAT if base == "FLOAT" else Kind.FLOAT32
    if logical is LogicalType.STRING:
        return Kind.ROWID if base in {"ROWID", "UROWID"} else Kind.STRING
    if logical is LogicalType.TIMESTAMP:
        return Kind.ORACLE_DATE if base == "DATE" else Kind.TIMESTAMP
    return None


def assess(source: ColumnModel, target: ColumnModel) -> TypeAssessment | None:
    """Judge an Oracle source column against its PostgreSQL target, or ``None`` if no rule."""
    judge = RULES.get((kind_of(source), kind_of(target)))
    return judge(source, target) if judge else None


# -- helpers ---------------------------------------------------------------------------


def difference(kind: str, source: object, target: object) -> str:
    """One finding line naming both sides: ``scale mismatch: source 0 vs target unspecified``."""
    return f"{kind} mismatch: source {_show(source)} vs target {_show(target)}"


def _show(value: object) -> str:
    return "unspecified" if value is None else str(value)


def _warn(source: ColumnModel, target: ColumnModel, note: str) -> TypeAssessment:
    return TypeAssessment(
        Verdict.WARNING, (f"{source.native_type} -> {target.native_type}: {note}",)
    )


def _fail(*notes: str) -> TypeAssessment:
    return TypeAssessment(Verdict.FAIL, notes)


def type_difference(source: ColumnModel, target: ColumnModel) -> str:
    return difference(
        "type",
        f"{source.native_type} ({source.logical_type.value})",
        f"{target.native_type} ({target.logical_type.value})",
    )


def _mismatch(source: ColumnModel, target: ColumnModel) -> TypeAssessment:
    return _fail(type_difference(source, target))


def _quoted(column: ColumnModel) -> str:
    return '"' + column.name.replace('"', '""') + '"'


def _length_shortfall(target: ColumnModel, needed: int | None) -> list[str]:
    """A note when the target cannot hold ``needed`` characters; no limit always holds them."""
    if target.length is None or (needed is not None and target.length >= needed):
        return []
    return [difference("length", needed, target.length)]


def _source_fraction(column: ColumnModel) -> int:
    """Fractional-second digits the source stores; a year-to-month interval has none."""
    if "TO MONTH" in column.native_type.upper():
        return 0
    return MAX_FRACTIONAL_DIGITS if column.precision is None else column.precision


# -- judges ----------------------------------------------------------------------------


def _pass(source: ColumnModel, target: ColumnModel) -> TypeAssessment:
    return _PASS


def _number_to_numeric(source: ColumnModel, target: ColumnModel) -> TypeAssessment:
    if target.precision is None:
        return _PASS  # unconstrained numeric holds every NUMBER
    target_scale = target.scale or 0
    if source.precision is None and source.scale is None:
        limit = target.precision - target_scale
        col = _quoted(source)
        return _warn(
            source,
            target,
            f"Oracle NUMBER has no fixed scale; values with more than {target_scale} decimal "
            f"places are rounded, values >= 10^{limit} fail. "
            f"Check: WHERE {col} <> ROUND({col}, {target_scale}) OR ABS({col}) >= 1e{limit}",
        )
    source_digits = ORACLE_MAX_DIGITS if source.precision is None else source.precision
    source_scale = source.scale or 0
    notes = []
    source_integer_digits = source_digits - source_scale
    target_integer_digits = target.precision - target_scale
    if target_integer_digits < source_integer_digits:
        notes.append(difference(
            "precision",
            f"{source.native_type} needs {source_integer_digits} integer digits",
            f"{target.native_type} holds {target_integer_digits}",
        ))
    if target_scale < source_scale:
        notes.append(difference("scale", source_scale, target_scale))
    return _fail(*notes) if notes else _PASS


def _number_to_integer(source: ColumnModel, target: ColumnModel) -> TypeAssessment:
    if source.precision is None and source.scale is None:
        return _mismatch(source, target)  # unconstrained NUMBER can hold decimals
    source_scale = source.scale or 0
    if source_scale > 0:
        return _fail(difference("scale", source_scale, 0))
    source_digits = (
        ORACLE_MAX_DIGITS if source.precision is None else source.precision
    ) - source_scale
    limit = INTEGER_DIGITS[target.logical_type]
    if source_digits <= limit:
        return _PASS
    if target.logical_type is LogicalType.BIGINT:
        col = _quoted(source)
        return _warn(
            source,
            target,
            f"values above 9.2e18 would overflow. Check: WHERE ABS({col}) > 9223372036854775807",
        )
    return _fail(difference(
        "precision",
        f"{source.native_type} needs {source_digits} digits",
        f"{target.native_type} holds {limit}",
    ))


def _number_to_boolean(source: ColumnModel, target: ColumnModel) -> TypeAssessment:
    if source.precision == 1 and not source.scale:
        col = _quoted(source)
        return _warn(
            source, target, f"check the values are only 0/1. Check: WHERE {col} NOT IN (0, 1)"
        )
    return _mismatch(source, target)


def _oracle_float(source: ColumnModel, target: ColumnModel) -> TypeAssessment:
    return _warn(source, target, "Oracle FLOAT is decimal; precision may be lost")


def _float64_to_float32(source: ColumnModel, target: ColumnModel) -> TypeAssessment:
    return _fail(difference(
        "precision", f"{source.native_type} is 64-bit", f"{target.native_type} is 32-bit"
    ))


def _string_widening(source: ColumnModel, target: ColumnModel) -> TypeAssessment:
    notes = _length_shortfall(target, source.length)
    return _fail(*notes) if notes else _PASS


def _char_to_string(source: ColumnModel, target: ColumnModel) -> TypeAssessment:
    notes = _length_shortfall(target, source.length)
    if notes:
        return _fail(*notes)
    return _warn(source, target, "trailing-space comparison differs")


def _char_to_text(source: ColumnModel, target: ColumnModel) -> TypeAssessment:
    return _warn(source, target, "trailing-space comparison differs")


def _rowid_to_string(source: ColumnModel, target: ColumnModel) -> TypeAssessment:
    notes = _length_shortfall(target, ROWID_CHARACTERS)
    return _fail(*notes) if notes else _PASS


def _bytes_to_uuid(source: ColumnModel, target: ColumnModel) -> TypeAssessment:
    size = _SIZE.search(source.native_type)
    if base_type_name(source.native_type) == "RAW" and size and int(size.group(1)) == 16:
        col = _quoted(source)
        return _warn(
            source,
            target,
            f"RAW(16) may hold values that are not UUIDs. Check: WHERE UTL_RAW.LENGTH({col}) <> 16",
        )
    return _mismatch(source, target)


def _fractional_seconds(source: ColumnModel, target: ColumnModel) -> TypeAssessment:
    source_digits = _source_fraction(source)
    target_digits = MAX_FRACTIONAL_DIGITS if target.precision is None else target.precision
    if source_digits > MAX_FRACTIONAL_DIGITS and target_digits >= MAX_FRACTIONAL_DIGITS:
        return _warn(
            source,
            target,
            "PostgreSQL stores at most microseconds; values are rounded to 6 fractional digits",
        )
    if target_digits >= source_digits:
        return _PASS
    return _fail(difference(
        "precision", f"{source_digits} fractional-second digits", f"{target_digits}"
    ))


# The one table of rules. A pair with no row is compared strictly by the caller.
RULES: dict[tuple[Kind | None, Kind | None], Judge] = {
    (Kind.NUMBER, Kind.NUMBER): _number_to_numeric,
    (Kind.NUMBER, Kind.INTEGER): _number_to_integer,
    (Kind.NUMBER, Kind.BOOLEAN): _number_to_boolean,
    (Kind.ORACLE_FLOAT, Kind.FLOAT32): _oracle_float,
    (Kind.ORACLE_FLOAT, Kind.FLOAT64): _oracle_float,
    (Kind.FLOAT32, Kind.FLOAT64): _pass,
    (Kind.FLOAT64, Kind.FLOAT32): _float64_to_float32,
    (Kind.STRING, Kind.STRING): _string_widening,
    (Kind.STRING, Kind.TEXT): _pass,
    (Kind.CHAR, Kind.CHAR): _string_widening,
    (Kind.CHAR, Kind.STRING): _char_to_string,
    (Kind.CHAR, Kind.TEXT): _char_to_text,
    (Kind.ROWID, Kind.STRING): _rowid_to_string,
    (Kind.ROWID, Kind.TEXT): _pass,
    (Kind.BYTES, Kind.BYTES): _pass,
    (Kind.BYTES, Kind.UUID): _bytes_to_uuid,
    (Kind.ORACLE_DATE, Kind.TIMESTAMP): _pass,
    (Kind.TIMESTAMP, Kind.TIMESTAMP): _fractional_seconds,
    (Kind.TIMESTAMP_TZ, Kind.TIMESTAMP_TZ): _fractional_seconds,
    (Kind.INTERVAL, Kind.INTERVAL): _fractional_seconds,
}
