"""Oracle data access (row counts and sampling)."""

from __future__ import annotations

import asyncio
import contextlib
import decimal
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from app.adapters._helpers import maybe_await
from app.adapters._key_index import oracle_key_indexed
from app.adapters._key_stream import (
    LOOKUP_KEYS_PER_STATEMENT,
    ColumnTypeInfo,
    KeyDialect,
    KeyInterval,
    KeyOrdering,
    StreamHooks,
    TableStats,
    base_type_name,
    build_key_edge_query,
    build_key_sample_query,
    build_key_stream_query,
    build_keys_lookup_query,
    quantile_boundaries,
    resolve_columns,
    sample_percent,
    validate_lookup_arguments,
    validate_stream_arguments,
)
from app.adapters._profile import (
    KeyRange,
    ProfileRequest,
    TableProfile,
    run_key_range,
    run_profile,
)
from app.adapters.oracle.type_mapping import quote_identifier
from app.core.enums import LogicalType
from app.core.exceptions import NotSupportedError, QueryError
from app.models.column import ColumnModel
from app.models.database import QueryResult

Fetch = Callable[[str, dict | None], Awaitable[QueryResult]]

_LOB_KINDS = {
    "CLOB": "clob", "NCLOB": "clob", "BLOB": "blob", "BFILE": "bfile",
    "LONG": "long", "LONG RAW": "long_raw",
}
_TEXT_TYPES = frozenset({"VARCHAR2", "NVARCHAR2", "VARCHAR", "CHAR", "NCHAR"})
_FIXED_TYPES = frozenset({"CHAR", "NCHAR"})

_NLS_BINARY = "NLSSORT({expression}, 'NLS_SORT=BINARY')"
# A database character set that is not Unicode (for example JA16SJIS) orders text by its own
# byte values, which differ from the code-point order PostgreSQL UTF8 produces. Converting to
# the national character set (AL16UTF16) first gives code-point order for the BMP.
_NATIONAL_BINARY = "NLSSORT(TO_NCHAR({expression}), 'NLS_SORT=BINARY')"
_UNICODE_CHARSETS = frozenset({"AL32UTF8", "UTF8"})
# Composite-key lookups: "or" expands to (a = :k0 AND b = :k1) OR ...; switch to "tuple_in"
# ((a, b) IN ((:k0, :k1), ...)) if the live EXPLAIN PLAN check shows a full scan.
COMPOSITE_LOOKUP = "or"
_PLAIN = KeyDialect(
    quote=quote_identifier,
    placeholder=lambda name: f":{name}",
    binary_column=lambda expression: expression,
    binary_bind=lambda placeholder: placeholder,
)
_NLSSORT = KeyDialect(
    quote=quote_identifier,
    placeholder=lambda name: f":{name}",
    binary_column=lambda expression: _NLS_BINARY.format(expression=expression),
    binary_bind=lambda placeholder: _NLS_BINARY.format(expression=placeholder),
)
_NATIONAL = KeyDialect(
    quote=quote_identifier,
    placeholder=lambda name: f":{name}",
    binary_column=lambda expression: _NATIONAL_BINARY.format(expression=expression),
    binary_bind=lambda placeholder: _NATIONAL_BINARY.format(expression=placeholder),
)


def classify_column(column: ColumnModel) -> ColumnTypeInfo:
    """Map an Oracle column to its ordering/LOB flags."""
    base = base_type_name(column.native_type)
    return ColumnTypeInfo(
        name=column.name,
        native_type=column.native_type,
        logical_type=column.logical_type,
        lob_kind=_LOB_KINDS.get(base),
        is_xml=base == "XMLTYPE",
        is_json=base == "JSON",
        is_text=base in _TEXT_TYPES,
        is_fixed_width=base in _FIXED_TYPES,
        is_float32=base == "BINARY_FLOAT",
    )


def number_as_decimal(cursor, metadata):
    """Output type handler: fetch NUMBER as ``Decimal`` (the default float/int loses digits).

    Installed on the key-stream cursor only, so every other query keeps the driver default.
    BINARY_FLOAT/BINARY_DOUBLE are other type codes and stay ``float``.
    """
    if getattr(metadata.type_code, "name", None) == "DB_TYPE_NUMBER":
        return cursor.var(decimal.Decimal, arraysize=cursor.arraysize)
    return None


_HIGH_PRECISION_TIMESTAMP = re.compile(r"^TIMESTAMP\((\d+)\)$", re.IGNORECASE)


def select_expression(info: ColumnTypeInfo) -> str:
    """The SELECT item of a column, so that both databases deliver comparable values.

    * Time-zone columns (``WITH TIME ZONE`` and ``WITH LOCAL TIME ZONE``) are read as the UTC
      instant: ``SYS_EXTRACT_UTC(CAST(col AS TIMESTAMP(6) WITH TIME ZONE))``. The driver would
      otherwise drop the offset, and a local-time-zone value depends on the session. The CAST
      also rounds to microseconds like the migrated PostgreSQL value.
    * ``TIMESTAMP(7-9)``: Python datetimes hold microseconds and the driver truncates finer
      values, while the migrated PostgreSQL value was rounded, so Oracle rounds with CAST.
    """
    quoted = quote_identifier(info.name)
    if info.logical_type == LogicalType.TIMESTAMP_TZ:
        return f"SYS_EXTRACT_UTC(CAST({quoted} AS TIMESTAMP(6) WITH TIME ZONE))"
    match = _HIGH_PRECISION_TIMESTAMP.match(info.native_type.strip())
    if match and int(match.group(1)) > 6:
        return f"CAST({quoted} AS TIMESTAMP(6))"
    return quoted


def _rownum_limit(sql: str, rows: int) -> str:
    """Oracle's "first N rows" that works on every version (``FETCH FIRST`` needs 12c)."""
    return f"SELECT * FROM ({sql}) WHERE ROWNUM <= {int(rows)}"


def plan_uses_index_range(steps) -> bool:
    """Whether an ``EXPLAIN PLAN`` (``(operation, options)`` rows) is an index range scan.

    True when the plan contains an ``INDEX ... RANGE SCAN`` and no full table scan. A sort of the
    range is acceptable: each range sorts only its own slice.
    """
    operations = [(str(op or "").upper(), str(options or "").upper()) for op, options in steps]
    if any(op == "TABLE ACCESS" and "FULL" in options for op, options in operations):
        return False
    return any(op == "INDEX" and "RANGE SCAN" in options for op, options in operations)


class OracleDataAccessor:
    """Reads data-level facts from Oracle."""

    def __init__(self, fetch: Fetch, stream: StreamHooks | None = None) -> None:
        self._fetch = fetch
        self._stream = stream
        self._binary_sort_cache: bool | None = None
        self._charset_cache: str | None = None

    async def stream_rows_by_key(
        self,
        schema: str,
        table: str,
        key_columns: list[str],
        columns: list[str],
        *,
        batch_size: int,
        key_range: KeyInterval | None = None,
        after_key: tuple | None = None,
    ) -> AsyncIterator[list[tuple]]:
        """Key-ordered batches over one cursor (``fetchmany``); see the adapter interface."""
        validate_stream_arguments(key_columns, columns, batch_size, key_range, after_key)
        if self._stream is None:
            raise NotSupportedError("This accessor was created without streaming hooks")
        infos = await self._stream.column_types(schema, table)
        key_infos = resolve_columns(infos, key_columns, "key")
        for info in key_infos:
            if not info.orderable:
                raise NotSupportedError(
                    f"Key column {info.name} ({info.native_type}) cannot be ordered"
                )
        is_text = [info.is_text for info in key_infos]
        selected = resolve_columns(infos, columns, "selected")
        for info in selected:
            if info.is_lob:
                raise NotSupportedError(
                    f"Column {info.name} is a {info.native_type} LOB; exclude it from the stream"
                )
        dialect, _reason = await self._text_key_dialect(any(is_text))
        query = build_key_stream_query(
            qualified_table=f"{quote_identifier(schema)}.{quote_identifier(table)}",
            columns=columns, key_columns=key_columns, key_is_text=is_text, dialect=dialect,
            key_range=key_range, after_key=after_key,
            select_expressions=[select_expression(info) for info in selected],
        )

        cursor = self._stream.connection().cursor()
        broken = False
        try:
            cursor.arraysize = batch_size
            cursor.prefetchrows = batch_size
            cursor.outputtypehandler = number_as_decimal
            await maybe_await(cursor.execute(query.sql, query.params))
            while True:
                rows = await maybe_await(cursor.fetchmany(batch_size))
                if not rows:
                    return
                yield [tuple(row) for row in rows]
        except asyncio.CancelledError:
            broken = True
            raise
        except Exception as exc:
            broken = True
            raise QueryError(f"Oracle key stream failed: {exc}") from exc
        finally:
            with contextlib.suppress(Exception):
                await maybe_await(cursor.close())
            if broken:
                # An interrupted call can leave the session mid-request; reconnect lazily.
                await self._stream.abandon()

    async def fetch_rows_by_keys(
        self,
        schema: str,
        table: str,
        key_columns: list[str],
        columns: list[str],
        keys: list[tuple],
    ) -> list[tuple]:
        """Rows for exactly these keys, ``LOOKUP_KEYS_PER_STATEMENT`` keys per statement."""
        validate_lookup_arguments(key_columns, columns, keys)
        if not keys:
            return []
        if self._stream is None:
            raise NotSupportedError("This accessor was created without streaming hooks")
        infos = await self._stream.column_types(schema, table)
        key_infos = resolve_columns(infos, key_columns, "key")
        selected = resolve_columns(infos, columns, "selected")
        for info in selected:
            if info.is_lob:
                raise NotSupportedError(
                    f"Column {info.name} is a {info.native_type} LOB; exclude it from the fetch"
                )
        is_text = [info.is_text for info in key_infos]
        # Equality is binary on a binary session; only a linguistic session needs NLSSORT.
        dialect = _NLSSORT if any(is_text) and await self._binary_sort_needed() else _PLAIN
        qualified = f"{quote_identifier(schema)}.{quote_identifier(table)}"
        expressions = [select_expression(info) for info in selected]
        rows: list[tuple] = []
        for start in range(0, len(keys), LOOKUP_KEYS_PER_STATEMENT):
            query = build_keys_lookup_query(
                qualified_table=qualified, columns=columns, key_columns=key_columns,
                key_is_text=is_text, keys=keys[start:start + LOOKUP_KEYS_PER_STATEMENT],
                dialect=dialect, select_expressions=expressions, composite=COMPOSITE_LOOKUP)
            rows.extend(await self._query_rows(query.sql, query.params))
        return rows

    async def _query_rows(self, sql: str, params: dict) -> list[tuple]:
        """Run one small query on a cursor with exact NUMBER handling (like the stream)."""
        assert self._stream is not None
        cursor = self._stream.connection().cursor()
        broken = False
        try:
            cursor.arraysize = cursor.prefetchrows = 1000
            cursor.outputtypehandler = number_as_decimal
            await maybe_await(cursor.execute(sql, params))
            rows: list[tuple] = []
            while True:
                batch = await maybe_await(cursor.fetchmany(1000))
                if not batch:
                    return rows
                rows.extend(tuple(row) for row in batch)
        except asyncio.CancelledError:
            broken = True
            raise
        except Exception as exc:
            broken = True
            raise QueryError(f"Oracle key lookup failed: {exc}") from exc
        finally:
            with contextlib.suppress(Exception):
                await maybe_await(cursor.close())
            if broken:
                await self._stream.abandon()

    async def key_indexed(self, schema: str, table: str, key_columns: list[str]) -> bool:
        """Whether an enabled primary/unique constraint is backed by a usable index on the key.

        Metadata only. The constraint must be ENABLED and name an index; that index must be
        VALID, or partitioned (N/A) with no UNUSABLE partition or subpartition, and its leading
        columns must be the key columns. A disabled key, or one that kept no index, is not
        indexed. Reverse-key, function-based and bitmap indexes cannot serve an ordered read.
        """
        result = await self._fetch(
            "SELECT c.constraint_name, i.owner, i.index_name, i.index_type, i.status, "
            "(SELECT COUNT(*) FROM all_ind_partitions p WHERE p.index_owner = i.owner "
            "AND p.index_name = i.index_name AND p.status NOT IN ('USABLE', 'N/A')) "
            "+ (SELECT COUNT(*) FROM all_ind_subpartitions sp WHERE sp.index_owner = i.owner "
            "AND sp.index_name = i.index_name AND sp.status <> 'USABLE'), "
            "ic.column_name "
            "FROM all_constraints c "
            "JOIN all_indexes i ON i.owner = NVL(c.index_owner, c.owner) "
            "AND i.index_name = c.index_name "
            "JOIN all_ind_columns ic ON ic.index_owner = i.owner AND ic.index_name = i.index_name "
            "WHERE c.owner = :owner AND c.table_name = :table_name "
            "AND c.constraint_type IN ('P', 'U') AND c.status = 'ENABLED' "
            "AND c.index_name IS NOT NULL "
            "ORDER BY c.constraint_name, ic.column_position",
            {"owner": schema, "table_name": table},
        )
        return oracle_key_indexed(key_columns, result.rows)

    async def _text_key_dialect(self, any_text_key: bool) -> tuple[KeyDialect, str | None]:
        """The dialect for the key's text columns and why it is not the plain one, if so.

        Non-text keys and AL32UTF8/UTF8 databases with a binary session keep the plain,
        index-friendly path unchanged.
        """
        if not any_text_key:
            return _PLAIN, None
        charset = await self._database_charset()
        if charset and charset not in _UNICODE_CHARSETS:
            return _NATIONAL, "national_charset"
        if await self._binary_sort_needed():
            return _NLSSORT, "nlssort"
        return _PLAIN, None

    async def key_ordering(
        self, schema: str, table: str, key_columns: list[str]
    ) -> KeyOrdering:
        """Whether a key-ordered stream of ``table`` needs a full sort (no index-ordered scan)."""
        if self._stream is None:
            raise NotSupportedError("This accessor was created without streaming hooks")
        infos = await self._stream.column_types(schema, table)
        any_text = any(info.is_text for info in resolve_columns(infos, key_columns, "key"))
        _dialect, reason = await self._text_key_dialect(any_text)
        return KeyOrdering(requires_sort=reason is not None, reason=reason)

    async def _key_context(self, schema: str, table: str, key_columns: list[str]):
        """Column probes of the key plus the dialect its text columns need (planning reads)."""
        if self._stream is None:
            raise NotSupportedError("This accessor was created without streaming hooks")
        infos = await self._stream.column_types(schema, table)
        key_infos = resolve_columns(infos, key_columns, "key")
        for info in key_infos:
            if not info.orderable:
                raise NotSupportedError(
                    f"Key column {info.name} ({info.native_type}) cannot be ordered")
        is_text = [info.is_text for info in key_infos]
        dialect, _reason = await self._text_key_dialect(any(is_text))
        return key_infos, is_text, dialect

    async def get_key_bounds(
        self, schema: str, table: str, key_columns: list[str]
    ) -> tuple[tuple, tuple] | None:
        """Smallest and largest key in key order (two index-served one-row queries)."""
        key_infos, is_text, dialect = await self._key_context(schema, table, key_columns)
        edges = []
        for descending in (False, True):
            query = build_key_edge_query(
                qualified_table=f"{quote_identifier(schema)}.{quote_identifier(table)}",
                key_columns=key_columns, key_is_text=is_text, dialect=dialect,
                descending=descending, limit=_rownum_limit,
                select_expressions=[select_expression(info) for info in key_infos])
            rows = await self._query_rows(query.sql, query.params)
            if not rows:
                return None
            edges.append(tuple(rows[0]))
        return edges[0], edges[1]

    async def sample_key_boundaries(
        self, schema: str, table: str, key_columns: list[str], count: int,
        *, est_rows: int | None = None,
    ) -> list[tuple]:
        """Quantile boundaries from a row sample (``SAMPLE``), ordered like the stream."""
        key_infos, is_text, dialect = await self._key_context(schema, table, key_columns)
        percent = sample_percent(est_rows)
        query = build_key_sample_query(
            qualified_table=f"{quote_identifier(schema)}.{quote_identifier(table)}",
            key_columns=key_columns, key_is_text=is_text, dialect=dialect,
            sample_clause="" if percent is None else f" SAMPLE ({percent:.6f})",
            limit=_rownum_limit,
            select_expressions=[select_expression(info) for info in key_infos])
        return quantile_boundaries(await self._query_rows(query.sql, query.params), count)

    async def explain_uses_index_range(
        self, schema: str, table: str, key_columns: list[str], interval: KeyInterval,
        columns: list[str] | None = None,
    ) -> bool | None:
        """``EXPLAIN PLAN`` of the range stream: an index range scan and no full table scan."""
        if self._stream is None:
            raise NotSupportedError("This accessor was created without streaming hooks")
        key_infos, is_text, dialect = await self._key_context(schema, table, key_columns)
        infos = await self._stream.column_types(schema, table)
        selected = resolve_columns(infos, columns or key_columns, "selected")
        query = build_key_stream_query(
            qualified_table=f"{quote_identifier(schema)}.{quote_identifier(table)}",
            columns=columns or key_columns, key_columns=key_columns, key_is_text=is_text,
            dialect=dialect, key_range=interval,
            select_expressions=[select_expression(info) for info in selected])
        statement_id = f"mvfd{uuid.uuid4().hex[:20]}"  # generated here, not user input
        cursor = self._stream.connection().cursor()
        try:
            await maybe_await(cursor.execute(
                f"EXPLAIN PLAN SET STATEMENT_ID = '{statement_id}' FOR {query.sql}",
                query.params))
        except Exception:
            return None  # no PLAN_TABLE or no privilege: unknown, not a refusal
        finally:
            with contextlib.suppress(Exception):
                await maybe_await(cursor.close())
        try:
            steps = (await self._fetch(
                "SELECT operation, options FROM plan_table WHERE statement_id = :sid "
                "ORDER BY id", {"sid": statement_id})).rows
            with contextlib.suppress(Exception):
                cleanup = self._stream.connection().cursor()
                try:
                    await maybe_await(cleanup.execute(
                        "DELETE FROM plan_table WHERE statement_id = :sid",
                        {"sid": statement_id}))
                finally:
                    await maybe_await(cleanup.close())
        except Exception:
            return None
        return plan_uses_index_range(steps)

    async def _database_charset(self) -> str:
        """``NLS_CHARACTERSET`` of the database, read once per connection ('' if unreadable)."""
        if self._charset_cache is None:
            result = await self._fetch(
                "SELECT value FROM nls_database_parameters WHERE parameter = 'NLS_CHARACTERSET'",
                None,
            )
            value = result.scalar()
            self._charset_cache = str(value).upper() if value is not None else ""
        return self._charset_cache

    async def _binary_sort_needed(self) -> bool:
        """Whether the session's collation is not already binary for ORDER BY and comparisons.

        Cached per connection; the adapter calls :meth:`reset_session_cache` whenever the
        connection is replaced or dropped.
        """
        if self._binary_sort_cache is None:
            result = await self._fetch(
                "SELECT parameter, value FROM nls_session_parameters "
                "WHERE parameter IN ('NLS_SORT', 'NLS_COMP')",
                None,
            )
            settings = {str(name).upper(): str(value).upper() for name, value in result.rows}
            self._binary_sort_cache = (
                settings.get("NLS_SORT") != "BINARY" or settings.get("NLS_COMP") != "BINARY"
            )
        return self._binary_sort_cache

    def reset_session_cache(self) -> None:
        self._binary_sort_cache = None
        self._charset_cache = None

    async def get_row_count(self, schema: str, table: str) -> int:
        # Identifiers come from the data dictionary and are quoted defensively.
        qualified = f"{quote_identifier(schema)}.{quote_identifier(table)}"
        result = await self._fetch(f"SELECT COUNT(*) FROM {qualified}", None)
        value = result.scalar()
        return int(value) if value is not None else 0

    async def get_row_count_estimate(self, schema: str, table: str) -> int | None:
        # NUM_ROWS is optimizer statistics: approximate, and NULL until stats are gathered.
        result = await self._fetch(
            "SELECT num_rows FROM all_tables WHERE owner = :owner AND table_name = :table_name",
            {"owner": schema, "table_name": table},
        )
        value = result.scalar()
        return int(value) if value is not None else None

    async def get_table_stats(self, schema: str, table: str) -> TableStats:
        result = await self._fetch(
            "SELECT num_rows, last_analyzed FROM all_tables "
            "WHERE owner = :owner AND table_name = :table_name",
            {"owner": schema, "table_name": table},
        )
        if not result.rows:
            return TableStats()
        rows, analyzed = result.rows[0][0], result.rows[0][1]
        return TableStats(int(rows) if rows is not None else None, analyzed)

    async def get_connection_limit(self) -> int | None:
        """Sessions this login can still open: the tighter of its profile limit and the instance.

        Each part needs data-dictionary access that a reader account may lack; unreadable parts
        are skipped, so ``None`` means "unknown", not "unlimited".
        """
        candidates: list[int] = []
        profile = await self._optional_scalar(
            "SELECT \"LIMIT\" FROM user_resource_limits WHERE resource_name = 'SESSIONS_PER_USER'")
        if profile is not None and str(profile).strip().isdigit():
            used = await self._optional_scalar(
                "SELECT COUNT(*) FROM v$session WHERE username = USER")
            candidates.append(int(profile) - int(used or 0))
        instance = await self._optional_scalar(
            "SELECT TO_NUMBER(value) FROM v$parameter WHERE name = 'sessions'")
        if instance is not None:
            total = await self._optional_scalar(
                "SELECT COUNT(*) FROM v$session WHERE type = 'USER'")
            candidates.append(int(instance) - int(total or 0))
        return max(min(candidates), 0) if candidates else None

    async def _optional_scalar(self, sql: str) -> Any | None:
        try:
            return (await self._fetch(sql, None)).scalar()
        except Exception:  # missing privilege or view: this part of the limit is unknown
            return None

    async def get_table_profile(
        self,
        schema: str,
        table: str,
        request: ProfileRequest,
        key_range: KeyRange | None = None,
    ) -> TableProfile:
        qualified = f"{quote_identifier(schema)}.{quote_identifier(table)}"
        return await run_profile(
            self._fetch, request, qualified, quote_identifier, "COUNT", key_range
        )

    async def get_key_range(self, schema: str, table: str, column: str):
        qualified = f"{quote_identifier(schema)}.{quote_identifier(table)}"
        return await run_key_range(self._fetch, qualified, quote_identifier(column))

    async def get_numeric_aggregates(
        self, schema: str, table: str, column: str
    ) -> dict[str, object]:
        qualified = f"{quote_identifier(schema)}.{quote_identifier(table)}"
        col = quote_identifier(column)
        sql = f"SELECT MIN({col}), MAX({col}), SUM({col}), COUNT({col}) FROM {qualified}"
        result = await self._fetch(sql, None)
        row = result.rows[0] if result.rows else (None, None, None, 0)
        return {"min": row[0], "max": row[1], "sum": row[2], "count": row[3]}

    async def fetch_rows(
        self,
        schema: str,
        table: str,
        columns: list[str],
        order_by: list[str],
        limit: int | None = None,
    ) -> list[tuple]:
        if not columns:
            return []
        qualified = f"{quote_identifier(schema)}.{quote_identifier(table)}"
        select = ", ".join(quote_identifier(c) for c in columns)
        order_cols = order_by or columns
        order = ", ".join(quote_identifier(c) for c in order_cols)
        sql = f"SELECT {select} FROM {qualified} ORDER BY {order}"
        if limit is not None:
            sql += f" FETCH FIRST {int(limit)} ROWS ONLY"
        result = await self._fetch(sql, None)
        return list(result.rows)

    async def count_orphans(
        self,
        child_schema: str,
        child_table: str,
        fk_columns: list[str],
        ref_schema: str | None,
        ref_table: str,
        ref_columns: list[str],
    ) -> int:
        sql = _orphan_sql(
            child_schema, child_table, fk_columns, ref_schema, ref_table, ref_columns
        )
        result = await self._fetch(sql, None)
        value = result.scalar()
        return int(value) if value is not None else 0


def _orphan_sql(
    child_schema: str,
    child_table: str,
    fk_columns: list[str],
    ref_schema: str | None,
    ref_table: str,
    ref_columns: list[str],
) -> str:
    """ANSI ``NOT EXISTS`` orphan-count query (identifiers quoted for Oracle)."""
    child = f"{quote_identifier(child_schema)}.{quote_identifier(child_table)}"
    parent_name = (
        f"{quote_identifier(ref_schema)}.{quote_identifier(ref_table)}"
        if ref_schema
        else quote_identifier(ref_table)
    )
    not_null = " AND ".join(f'c.{quote_identifier(c)} IS NOT NULL' for c in fk_columns)
    join = " AND ".join(
        f"p.{quote_identifier(rc)} = c.{quote_identifier(fc)}"
        for fc, rc in zip(fk_columns, ref_columns, strict=False)
    )
    return (
        f"SELECT COUNT(*) FROM {child} c "
        f"WHERE {not_null} "
        f"AND NOT EXISTS (SELECT 1 FROM {parent_name} p WHERE {join})"
    )
