"""Key-ordered streaming support shared by the engine adapters.

Holds the engine-neutral pieces: the half-open :class:`KeyInterval`, the per-column type
probe result, and the builder of the ``WHERE``/``ORDER BY`` text with bind variables
(composite keys become lexicographic predicates because Oracle has no row-value
comparison). Dialect differences (placeholders, binary collation) are injected through
:class:`KeyDialect`; every value travels as a bind variable and every identifier is quoted
by the engine's own helper.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.core.enums import LogicalType

# Bound on closing a connection that an interrupted call may have left mid-request.
ABANDON_CLOSE_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class KeyInterval:
    """Rows with ``low <= key < high`` compared lexicographically over the key columns.

    Bounds are tuples with one value per key column; ``None`` leaves that side open. This is
    deliberately independent of :class:`app.adapters._profile.KeyRange`, which is a
    single-column integer range used by the profiler.
    """

    low: tuple | None = None
    high: tuple | None = None

    def __post_init__(self) -> None:
        for name, bound in (("low", self.low), ("high", self.high)):
            if bound is None:
                continue
            if not isinstance(bound, tuple) or not bound:
                raise ValueError(f"KeyInterval.{name} must be a non-empty tuple or None")
            if any(value is None for value in bound):
                raise ValueError(f"KeyInterval.{name} cannot contain NULL")

    @property
    def unbounded(self) -> bool:
        return self.low is None and self.high is None


@dataclass(frozen=True)
class ColumnTypeInfo:
    """What later phases need to know about a column to order, hash or exclude it."""

    name: str
    native_type: str
    logical_type: LogicalType
    # clob | blob | bfile | long | long_raw (Oracle), bytea (PostgreSQL); None for inline types.
    lob_kind: str | None = None
    is_xml: bool = False
    is_json: bool = False
    # Character data: its order depends on collation, so key predicates need a binary one.
    is_text: bool = False
    # CHAR/NCHAR/bpchar compare blank-padded, so 'a' and 'a ' are equal.
    is_fixed_width: bool = False
    # 32-bit float (Oracle BINARY_FLOAT, PostgreSQL real): both sides round to float32 to compare.
    is_float32: bool = False

    @property
    def is_lob(self) -> bool:
        return self.lob_kind is not None

    @property
    def orderable(self) -> bool:
        """Whether the column can serve as a key column of an ordered stream."""
        return (
            not self.is_xml
            and not self.is_json
            and self.lob_kind in (None, "bytea")
            and self.logical_type != LogicalType.UNKNOWN
        )


def base_type_name(native_type: str) -> str:
    """Upper-cased type name without any ``(...)`` qualifier."""
    return native_type.split("(", 1)[0].strip().upper()


@dataclass(frozen=True)
class KeyOrdering:
    """Whether ordering a table by its key needs a full sort instead of an index-ordered scan.

    ``requires_sort`` tells the Phase 7 planner not to split the table (every partition would
    sort the whole table): use one worker and no partitioning. ``reason`` is ``national_charset``
    (Oracle text key on a non-Unicode database character set), ``nlssort`` (Oracle text key
    whose session collation is not binary) or ``None`` when an index can serve the order.
    """

    requires_sort: bool = False
    reason: str | None = None


@dataclass(frozen=True)
class TableStats:
    """Optimizer statistics of a table: approximate row count and when it was last analysed.

    Both are ``None`` when the database holds no statistics; the estimate then widens its range.
    """

    est_rows: int | None = None
    last_analyzed: datetime | None = None


@dataclass(frozen=True)
class KeyDialect:
    """Engine-specific text fragments used by :func:`build_key_stream_query`."""

    quote: Callable[[str], str]
    placeholder: Callable[[str], str]
    # Wrap an expression of a text key so it orders and compares by binary collation.
    binary_column: Callable[[str], str]
    binary_bind: Callable[[str], str]


@dataclass(frozen=True)
class KeyStreamQuery:
    sql: str
    params: dict[str, Any]


@dataclass(frozen=True)
class StreamHooks:
    """What an engine's data accessor needs from its adapter to stream rows."""

    connection: Callable[[], Any]
    abandon: Callable[[], Awaitable[None]]
    column_types: Callable[[str, str], Awaitable[list[ColumnTypeInfo]]]


def validate_stream_arguments(
    key_columns: Sequence[str],
    columns: Sequence[str],
    batch_size: int,
    key_range: KeyInterval | None,
    after_key: tuple | None,
) -> None:
    if not key_columns:
        raise ValueError("At least one key column is required")
    if not columns:
        raise ValueError("At least one column to select is required")
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    width = len(key_columns)
    for label, bound in (
        ("key_range.low", key_range.low if key_range else None),
        ("key_range.high", key_range.high if key_range else None),
        ("after_key", after_key),
    ):
        if bound is None:
            continue
        if not isinstance(bound, tuple) or len(bound) != width:
            raise ValueError(f"{label} must be a tuple with {width} value(s), one per key column")
        if any(value is None for value in bound):
            raise ValueError(f"{label} cannot contain NULL")


def find_column(infos: Sequence[ColumnTypeInfo], name: str) -> ColumnTypeInfo | None:
    """Exact name match first, then a unique case-insensitive one."""
    for info in infos:
        if info.name == name:
            return info
    matches = [info for info in infos if info.name.casefold() == name.casefold()]
    return matches[0] if len(matches) == 1 else None


def resolve_columns(
    infos: Sequence[ColumnTypeInfo], names: Sequence[str], role: str
) -> list[ColumnTypeInfo]:
    """The probe entry of each name; an unknown column is a caller error."""
    resolved: list[ColumnTypeInfo] = []
    for name in names:
        info = find_column(infos, name)
        if info is None:
            raise ValueError(f"Unknown {role} column: {name}")
        resolved.append(info)
    return resolved


def build_key_stream_query(
    *,
    qualified_table: str,
    columns: Sequence[str],
    key_columns: Sequence[str],
    key_is_text: Sequence[bool],
    dialect: KeyDialect,
    key_range: KeyInterval | None = None,
    after_key: tuple | None = None,
    select_expressions: Sequence[str] | None = None,
) -> KeyStreamQuery:
    """``SELECT columns FROM table [WHERE interval AND after_key] ORDER BY key``.

    ``select_expressions`` replaces the plain quoted column list (one expression per column,
    same order) for engines that must convert a column on the way out.
    """
    params: dict[str, Any] = {}

    def bind(value: Any, text: bool) -> str:
        name = f"k{len(params)}"
        params[name] = value
        placeholder = dialect.placeholder(name)
        return dialect.binary_bind(placeholder) if text else placeholder

    key_exprs = [
        dialect.binary_column(dialect.quote(column)) if text else dialect.quote(column)
        for column, text in zip(key_columns, key_is_text, strict=True)
    ]
    conditions: list[str] = []
    if key_range is not None and key_range.low is not None:
        conditions.append(_lexicographic(key_exprs, key_range.low, key_is_text, ">", True, bind))
    if key_range is not None and key_range.high is not None:
        conditions.append(_lexicographic(key_exprs, key_range.high, key_is_text, "<", False, bind))
    if after_key is not None:
        conditions.append(_lexicographic(key_exprs, after_key, key_is_text, ">", False, bind))

    select = ", ".join(select_expressions or [dialect.quote(column) for column in columns])
    sql = f"SELECT {select} FROM {qualified_table}"
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    sql += " ORDER BY " + ", ".join(key_exprs)
    return KeyStreamQuery(sql, params)


def build_keys_lookup_query(
    *,
    qualified_table: str,
    columns: Sequence[str],
    key_columns: Sequence[str],
    key_is_text: Sequence[bool],
    keys: Sequence[tuple],
    dialect: KeyDialect,
    select_expressions: Sequence[str] | None = None,
    composite: str = "or",
) -> KeyStreamQuery:
    """``SELECT columns FROM table WHERE key IN (...)`` for a handful of keys, binds only.

    A single key column becomes ``col IN (:k0, :k1, ...)``. A composite key becomes, with
    ``composite="or"`` (default), ``(a = :k0 AND b = :k1) OR (a = :k2 AND b = :k3) ...`` or, with
    ``composite="tuple_in"``, ``(a, b) IN ((:k0, :k1), (:k2, :k3), ...)``. Text columns use the
    dialect's comparison wrapping (only needed when the session collation is not binary). Rows
    come back in no particular order; callers match them by key.
    """
    if not keys:
        raise ValueError("At least one key is required")
    if composite not in {"or", "tuple_in"}:
        raise ValueError(f"Unknown composite lookup style: {composite}")
    params: dict[str, Any] = {}

    def bind(value: Any, text: bool) -> str:
        name = f"k{len(params)}"
        params[name] = value
        placeholder = dialect.placeholder(name)
        return dialect.binary_bind(placeholder) if text else placeholder

    exprs = [
        dialect.binary_column(dialect.quote(column)) if text else dialect.quote(column)
        for column, text in zip(key_columns, key_is_text, strict=True)
    ]
    if len(exprs) == 1:
        condition = f"{exprs[0]} IN ({', '.join(bind(key[0], key_is_text[0]) for key in keys)})"
    elif composite == "tuple_in":
        tuples = ", ".join(
            "(" + ", ".join(bind(value, text) for value, text in zip(key, key_is_text,
                                                                     strict=True)) + ")"
            for key in keys
        )
        condition = f"({', '.join(exprs)}) IN ({tuples})"
    else:
        condition = " OR ".join(
            "(" + " AND ".join(
                f"{expr} = {bind(value, text)}"
                for expr, value, text in zip(exprs, key, key_is_text, strict=True)
            ) + ")"
            for key in keys
        )
    select = ", ".join(select_expressions or [dialect.quote(column) for column in columns])
    return KeyStreamQuery(f"SELECT {select} FROM {qualified_table} WHERE {condition}", params)


# Keys fetched per statement by ``fetch_rows_by_keys`` (binds per statement stay far below every
# engine's limit; Oracle allows 1,000 expressions in an IN list).
LOOKUP_KEYS_PER_STATEMENT = 200

# Partition planning reads a sample of this many keys (the quantile boundaries come from it).
SAMPLE_TARGET_ROWS = 20_000
SAMPLE_ROW_CAP = 100_000

RowLimit = Callable[[str, int], str]


def _order_expressions(
    dialect: KeyDialect, key_columns: Sequence[str], key_is_text: Sequence[bool]
) -> list[str]:
    return [
        dialect.binary_column(dialect.quote(column)) if text else dialect.quote(column)
        for column, text in zip(key_columns, key_is_text, strict=True)
    ]


def build_key_edge_query(
    *,
    qualified_table: str,
    key_columns: Sequence[str],
    key_is_text: Sequence[bool],
    dialect: KeyDialect,
    descending: bool,
    limit: RowLimit,
    select_expressions: Sequence[str] | None = None,
) -> KeyStreamQuery:
    """The first (or last) key of the table in key order: ``ORDER BY key [DESC]``, one row.

    Uses the same ordering as the stream, so the result is the true smallest/largest key.
    ``limit`` wraps the engine's own "first N rows" syntax (``ROWNUM`` or ``LIMIT``).
    """
    order = ", ".join(
        f"{expression} DESC" if descending else expression
        for expression in _order_expressions(dialect, key_columns, key_is_text))
    select = ", ".join(select_expressions or [dialect.quote(column) for column in key_columns])
    return KeyStreamQuery(
        limit(f"SELECT {select} FROM {qualified_table} ORDER BY {order}", 1), {})


def sample_percent(est_rows: int | None, target: int = SAMPLE_TARGET_ROWS) -> float | None:
    """Percentage of a table to sample for about ``target`` keys; ``None`` = read every key.

    A table with at most ``target`` rows (or an unknown size) is read whole: sampling it would
    only add noise.
    """
    if not est_rows or est_rows <= target:
        return None
    return min(max(100.0 * target / est_rows, 0.000001), 99.99)


def build_key_sample_query(
    *,
    qualified_table: str,
    key_columns: Sequence[str],
    key_is_text: Sequence[bool],
    dialect: KeyDialect,
    sample_clause: str,
    limit: RowLimit,
    select_expressions: Sequence[str] | None = None,
    row_cap: int = SAMPLE_ROW_CAP,
) -> KeyStreamQuery:
    """Keys of a (sampled) table in key order, capped at ``row_cap`` rows.

    ``sample_clause`` is the engine's sampling syntax placed after the table (empty = no
    sampling); it is built by the adapter from a computed percentage, never from user input.
    The inner select aliases each key expression to its column name so the outer ORDER BY (with
    the binary collation of text keys) reads the same names.
    """
    expressions = select_expressions or [dialect.quote(column) for column in key_columns]
    inner = ", ".join(
        f"{expression} AS {dialect.quote(column)}"
        for expression, column in zip(expressions, key_columns, strict=True))
    outer = ", ".join(dialect.quote(column) for column in key_columns)
    order = ", ".join(_order_expressions(dialect, key_columns, key_is_text))
    sql = (f"SELECT {outer} FROM (SELECT {inner} FROM {qualified_table}{sample_clause}) "
           f"sampled_keys ORDER BY {order}")
    return KeyStreamQuery(limit(sql, row_cap), {})


def quantile_boundaries(ordered_keys: Sequence[tuple], count: int) -> list[tuple]:
    """``count - 1`` evenly spaced boundaries of keys already in database order.

    A boundary equal to the smallest key would make the first range empty and a repeated key
    makes an empty range, so both are dropped; fewer boundaries than asked means few distinct
    keys.
    """
    total = len(ordered_keys)
    if total == 0 or count < 2:
        return []
    boundaries: list[tuple] = []
    smallest = tuple(ordered_keys[0])
    for position in range(1, count):
        key = tuple(ordered_keys[min(total * position // count, total - 1)])
        if key != smallest and (not boundaries or key != boundaries[-1]):
            boundaries.append(key)
    return boundaries


def validate_lookup_arguments(
    key_columns: Sequence[str], columns: Sequence[str], keys: Sequence[tuple]
) -> None:
    if not key_columns:
        raise ValueError("At least one key column is required")
    if not columns:
        raise ValueError("At least one column to select is required")
    width = len(key_columns)
    for key in keys:
        if not isinstance(key, tuple) or len(key) != width:
            raise ValueError(f"Every key must be a tuple with {width} value(s)")
        if any(value is None for value in key):
            raise ValueError("A key cannot contain NULL")


def _lexicographic(
    expressions: Sequence[str],
    values: tuple,
    is_text: Sequence[bool],
    operator: str,
    inclusive: bool,
    bind: Callable[[Any, bool], str],
) -> str:
    """``key <op> values`` over a composite key as ``(k1 > a) OR (k1 = a AND k2 > b) ...``.

    A composite predicate is preceded by the redundant bound ``k1 >= a`` (``<=`` for ``<``)
    so the optimizer can range-scan the leading key column instead of evaluating the OR
    chain for every row. The bound never changes the result: every row the expansion accepts
    satisfies it.
    """
    count = len(expressions)
    if count == 1:
        orderer = f"{operator}{'=' if inclusive else ''}"
        return f"{expressions[0]} {orderer} {bind(values[0], is_text[0])}"
    leading = f"{expressions[0]} {operator}= {bind(values[0], is_text[0])}"
    terms: list[str] = []
    for index in range(count):
        parts = [
            f"{expressions[earlier]} = {bind(values[earlier], is_text[earlier])}"
            for earlier in range(index)
        ]
        parts.append(f"{expressions[index]} {operator} {bind(values[index], is_text[index])}")
        terms.append("(" + " AND ".join(parts) + ")")
    if inclusive:
        terms.append("(" + " AND ".join(
            f"{expressions[position]} = {bind(values[position], is_text[position])}"
            for position in range(count)
        ) + ")")
    return f"({leading} AND (" + " OR ".join(terms) + "))"
