"""PostgreSQL data access (row counts and sampling)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable

from app.adapters._key_index import key_served_by_index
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
from app.adapters.azure_postgresql.type_mapping import quote_identifier
from app.core.enums import LogicalType
from app.core.exceptions import NotSupportedError, QueryError
from app.models.column import ColumnModel
from app.models.database import QueryResult

Fetch = Callable[[str, dict | None], Awaitable[QueryResult]]

_TEXT_TYPES = frozenset({"CHARACTER VARYING", "VARCHAR", "CHARACTER", "CHAR", "BPCHAR", "TEXT",
                         "NAME"})
_FIXED_TYPES = frozenset({"CHARACTER", "CHAR", "BPCHAR"})

# Binary (byte-wise for UTF-8) order for text keys, in ORDER BY and in the predicates.
_DIALECT = KeyDialect(
    quote=quote_identifier,
    placeholder=lambda name: f"%({name})s",
    binary_column=lambda expression: f'{expression} COLLATE "C"',
    binary_bind=lambda placeholder: placeholder,
)
_LOOKUP = KeyDialect(
    quote=quote_identifier,
    placeholder=lambda name: f"%({name})s",
    binary_column=lambda expression: expression,
    binary_bind=lambda placeholder: placeholder,
)


def _limit(sql: str, rows: int) -> str:
    return f"{sql} LIMIT {int(rows)}"


def select_expression(info: ColumnTypeInfo) -> str:
    """The SELECT item of a column; ``timestamptz`` is read as the UTC instant.

    ``col AT TIME ZONE 'UTC'`` gives a plain timestamp, the same value Oracle's
    ``SYS_EXTRACT_UTC`` delivers, whatever the session time zone is.
    """
    quoted = quote_identifier(info.name)
    if info.logical_type == LogicalType.TIMESTAMP_TZ:
        return f"{quoted} AT TIME ZONE 'UTC'"
    return quoted


_INDEX_NODES = frozenset({
    "Index Scan", "Index Only Scan", "Bitmap Index Scan", "Parallel Index Scan",
    "Parallel Index Only Scan"})
_SEQUENTIAL_NODES = frozenset({"Seq Scan", "Parallel Seq Scan", "Sample Scan"})


def plan_uses_index_range(plan: object) -> bool:
    """Whether an ``EXPLAIN (FORMAT JSON)`` plan reads through an index and never scans the table.

    A sort of the range is acceptable: each range sorts only its own slice.
    """
    nodes: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, dict):
            if "Node Type" in node:
                nodes.append(str(node["Node Type"]))
            for value in node.values():
                if isinstance(value, (dict, list)):
                    walk(value)

    walk(plan)
    return not any(n in _SEQUENTIAL_NODES for n in nodes) and any(n in _INDEX_NODES for n in nodes)


def classify_column(column: ColumnModel) -> ColumnTypeInfo:
    """Map a PostgreSQL column to its ordering/LOB flags."""
    base = base_type_name(column.native_type)
    return ColumnTypeInfo(
        name=column.name,
        native_type=column.native_type,
        logical_type=column.logical_type,
        lob_kind="bytea" if base == "BYTEA" else None,
        is_xml=base == "XML",
        is_json=base in {"JSON", "JSONB"},
        is_text=base in _TEXT_TYPES or column.extra.get("udt_name", "").lower() == "citext",
        is_fixed_width=base in _FIXED_TYPES,
        is_float32=base in {"REAL", "FLOAT4"},
    )


class PostgreSQLDataAccessor:
    """Reads data-level facts from PostgreSQL."""

    def __init__(self, fetch: Fetch, stream: StreamHooks | None = None) -> None:
        self._fetch = fetch
        self._stream = stream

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
        qualified = f"{quote_identifier(schema)}.{quote_identifier(table)}"
        expressions = None
        if self._stream is not None:  # the same SELECT items as the stream (UTC instants)
            infos = await self._stream.column_types(schema, table)
            expressions = [select_expression(info)
                           for info in resolve_columns(infos, columns, "selected")]
        rows: list[tuple] = []
        for start in range(0, len(keys), LOOKUP_KEYS_PER_STATEMENT):
            # Collations are deterministic, so equality is byte equality and no COLLATE is
            # needed (it would also stop an index on the key from serving the lookup).
            query = build_keys_lookup_query(
                qualified_table=qualified, columns=columns, key_columns=key_columns,
                key_is_text=[False] * len(key_columns),
                keys=keys[start:start + LOOKUP_KEYS_PER_STATEMENT], dialect=_LOOKUP,
                select_expressions=expressions)
            rows.extend((await self._fetch(query.sql, query.params)).rows)
        return rows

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
        """Key-ordered batches from a named server-side cursor inside a transaction."""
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
        selected = resolve_columns(infos, columns, "selected")
        query = build_key_stream_query(
            qualified_table=f"{quote_identifier(schema)}.{quote_identifier(table)}",
            columns=columns, key_columns=key_columns,
            key_is_text=[info.is_text for info in key_infos], dialect=_DIALECT,
            key_range=key_range, after_key=after_key,
            select_expressions=[select_expression(info) for info in selected],
        )

        connection = self._stream.connection()
        broken = False
        transaction = connection.transaction()
        try:
            # Server-side cursors only exist inside a transaction; the connection autocommits.
            await transaction.__aenter__()
            cursor = connection.cursor(name=f"mv_key_stream_{uuid.uuid4().hex[:12]}")
            try:
                await cursor.execute(query.sql, query.params)
                while True:
                    rows = await cursor.fetchmany(batch_size)
                    if not rows:
                        return
                    yield [tuple(row) for row in rows]
            finally:
                with contextlib.suppress(Exception):
                    await cursor.close()
        except asyncio.CancelledError:
            broken = True
            raise
        except Exception as exc:
            broken = True
            raise QueryError(f"PostgreSQL key stream failed: {exc}") from exc
        finally:
            if broken:
                # An interrupted call can leave the session mid-request; the transaction dies
                # with the connection, which reconnects lazily.
                await self._stream.abandon()
            else:
                try:
                    await transaction.__aexit__(None, None, None)
                except Exception as exc:
                    await self._stream.abandon()
                    raise QueryError(f"PostgreSQL key stream failed: {exc}") from exc

    async def key_ordering(
        self, schema: str, table: str, key_columns: list[str]
    ) -> KeyOrdering:
        """A text key under a collation other than ``C``/``POSIX`` needs a full sort.

        The stream orders text with ``COLLATE "C"``; an index built with the column's own
        (linguistic) collation cannot serve that order, so every ordered read, and every range
        of a split table, would sort first.
        """
        if self._stream is None:
            raise NotSupportedError("This accessor was created without streaming hooks")
        infos = await self._stream.column_types(schema, table)
        text = [info.name for info in resolve_columns(infos, key_columns, "key")
                if info.is_text]
        if not text:
            return KeyOrdering()
        result = await self._fetch(
            """
            SELECT a.attname, COALESCE(NULLIF(co.collname, 'default'), d.datcollate)
            FROM pg_attribute a
            JOIN pg_class c ON c.oid = a.attrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            LEFT JOIN pg_collation co ON co.oid = a.attcollation
            CROSS JOIN pg_database d
            WHERE d.datname = current_database() AND n.nspname = %(schema)s
              AND c.relname = %(table)s AND a.attnum > 0 AND a.attname = ANY(%(columns)s)
            """,
            {"schema": schema, "table": table, "columns": text},
        )
        if any(str(collation).upper() not in {"C", "POSIX"} for _name, collation in result.rows):
            return KeyOrdering(requires_sort=True, reason="collation")
        return KeyOrdering()

    async def key_indexed(self, schema: str, table: str, key_columns: list[str]) -> bool:
        """Whether a valid B-tree index starts with the key columns, in the key's order.

        Metadata only. Partial and expression indexes cannot serve an unfiltered ordered read,
        and ``INCLUDE`` columns are payload, not part of the order, so both are left out.
        """
        result = await self._fetch(
            """
            SELECT ix.indexrelid::text, a.attname
            FROM pg_index ix
            JOIN pg_class c ON c.oid = ix.indrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_class ic ON ic.oid = ix.indexrelid
            JOIN pg_am am ON am.oid = ic.relam
            CROSS JOIN LATERAL unnest(ix.indkey::int2[]) WITH ORDINALITY AS k(attnum, ord)
            JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum
            WHERE n.nspname = %(schema)s AND c.relname = %(table)s AND am.amname = 'btree'
              AND ix.indisvalid AND ix.indisready AND ix.indpred IS NULL
              AND ix.indexprs IS NULL AND k.ord <= ix.indnkeyatts
            ORDER BY ix.indexrelid, k.ord
            """,
            {"schema": schema, "table": table},
        )
        return key_served_by_index(key_columns, result.rows)

    async def _key_context(self, schema: str, table: str, key_columns: list[str]):
        if self._stream is None:
            raise NotSupportedError("This accessor was created without streaming hooks")
        infos = await self._stream.column_types(schema, table)
        key_infos = resolve_columns(infos, key_columns, "key")
        for info in key_infos:
            if not info.orderable:
                raise NotSupportedError(
                    f"Key column {info.name} ({info.native_type}) cannot be ordered")
        return infos, [info.is_text for info in key_infos]

    async def get_key_bounds(
        self, schema: str, table: str, key_columns: list[str]
    ) -> tuple[tuple, tuple] | None:
        """Smallest and largest key in key order (two index-served one-row queries)."""
        _infos, is_text = await self._key_context(schema, table, key_columns)
        edges = []
        for descending in (False, True):
            query = build_key_edge_query(
                qualified_table=f"{quote_identifier(schema)}.{quote_identifier(table)}",
                key_columns=key_columns, key_is_text=is_text, dialect=_DIALECT,
                descending=descending, limit=_limit)
            rows = (await self._fetch(query.sql, query.params)).rows
            if not rows:
                return None
            edges.append(tuple(rows[0]))
        return edges[0], edges[1]

    async def sample_key_boundaries(
        self, schema: str, table: str, key_columns: list[str], count: int,
        *, est_rows: int | None = None,
    ) -> list[tuple]:
        """Quantile boundaries from a page sample (``TABLESAMPLE SYSTEM``), ordered like the
        stream."""
        _infos, is_text = await self._key_context(schema, table, key_columns)
        percent = sample_percent(est_rows)
        query = build_key_sample_query(
            qualified_table=f"{quote_identifier(schema)}.{quote_identifier(table)}",
            key_columns=key_columns, key_is_text=is_text, dialect=_DIALECT,
            sample_clause="" if percent is None else f" TABLESAMPLE SYSTEM ({percent:.6f})",
            limit=_limit)
        rows = (await self._fetch(query.sql, query.params)).rows
        return quantile_boundaries(rows, count)

    async def explain_uses_index_range(
        self, schema: str, table: str, key_columns: list[str], interval: KeyInterval,
        columns: list[str] | None = None,
    ) -> bool | None:
        """``EXPLAIN (FORMAT JSON)`` of the range stream: an index scan and no sequential scan."""
        infos, is_text = await self._key_context(schema, table, key_columns)
        resolve_columns(infos, columns or key_columns, "selected")
        query = build_key_stream_query(
            qualified_table=f"{quote_identifier(schema)}.{quote_identifier(table)}",
            columns=columns or key_columns, key_columns=key_columns, key_is_text=is_text,
            dialect=_DIALECT, key_range=interval)
        assert self._stream is not None
        try:
            # EXPLAIN cannot take server-side bind parameters, so the driver substitutes the
            # (escaped) values on the client for this one statement.
            cursor = self._explain_cursor(self._stream.connection())
            try:
                await cursor.execute("EXPLAIN (FORMAT JSON) " + query.sql, query.params)
                row = await cursor.fetchone()
            finally:
                with contextlib.suppress(Exception):
                    await cursor.close()
        except Exception:
            return None  # cannot explain: unknown, not a refusal
        if not row:
            return None
        plan = row[0]
        return plan_uses_index_range(json.loads(plan) if isinstance(plan, str) else plan)

    @staticmethod
    def _explain_cursor(connection):
        import psycopg

        return psycopg.AsyncClientCursor(connection)

    async def get_row_count(self, schema: str, table: str) -> int:
        qualified = f"{quote_identifier(schema)}.{quote_identifier(table)}"
        result = await self._fetch(f"SELECT COUNT(*) FROM {qualified}", None)
        value = result.scalar()
        return int(value) if value is not None else 0

    async def get_row_count_estimate(self, schema: str, table: str) -> int | None:
        # reltuples is planner statistics: approximate, and negative until the first ANALYZE.
        # For a partitioned table the parent has no statistics, so sum its partitions.
        result = await self._fetch(
            """
            SELECT CASE WHEN c.relkind = 'p' THEN (
                       SELECT sum(GREATEST(ch.reltuples, 0))::bigint
                       FROM pg_inherits i JOIN pg_class ch ON ch.oid = i.inhrelid
                       WHERE i.inhparent = c.oid)
                   ELSE c.reltuples::bigint END
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = %(schema)s AND c.relname = %(table)s
            """,
            {"schema": schema, "table": table},
        )
        value = result.scalar()
        return int(value) if value is not None and int(value) >= 0 else None

    async def get_table_stats(self, schema: str, table: str) -> TableStats:
        # The oldest ANALYZE of the table (or of its partitions); NULL if any part never had one.
        result = await self._fetch(
            """
            SELECT CASE WHEN count(*) = count(GREATEST(s.last_analyze, s.last_autoanalyze))
                        THEN min(GREATEST(s.last_analyze, s.last_autoanalyze)) END
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_stat_all_tables s ON s.relid = ANY (CASE WHEN c.relkind = 'p'
                 THEN ARRAY(SELECT i.inhrelid FROM pg_inherits i WHERE i.inhparent = c.oid)
                 ELSE ARRAY[c.oid] END)
            WHERE n.nspname = %(schema)s AND c.relname = %(table)s
            """,
            {"schema": schema, "table": table},
        )
        analyzed = result.scalar()
        return TableStats(await self.get_row_count_estimate(schema, table), analyzed)

    async def get_connection_limit(self) -> int | None:
        """Sessions this login can still open: server, role and database limits, minus usage.

        PostgreSQL reserves ``superuser_reserved_connections`` slots for administrators.
        """
        candidates: list[int] = []
        server = await self._optional_scalar(
            "SELECT current_setting('max_connections')::int "
            "- current_setting('superuser_reserved_connections')::int "
            "- (SELECT count(*) FROM pg_stat_activity)")
        if server is not None:
            candidates.append(int(server))
        role = await self._optional_scalar(
            "SELECT CASE WHEN r.rolconnlimit < 0 THEN NULL ELSE r.rolconnlimit "
            "- (SELECT count(*) FROM pg_stat_activity WHERE usename = current_user) END "
            "FROM pg_roles r WHERE r.rolname = current_user")
        if role is not None:
            candidates.append(int(role))
        database = await self._optional_scalar(
            "SELECT CASE WHEN d.datconnlimit < 0 THEN NULL ELSE d.datconnlimit "
            "- (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()) END "
            "FROM pg_database d WHERE d.datname = current_database()")
        if database is not None:
            candidates.append(int(database))
        return max(min(candidates), 0) if candidates else None

    async def _optional_scalar(self, sql: str):
        try:
            return (await self._fetch(sql, None)).scalar()
        except Exception:  # a restricted view: this part of the limit is unknown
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
            sql += f" LIMIT {int(limit)}"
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
    """ANSI ``NOT EXISTS`` orphan-count query (identifiers quoted for PostgreSQL)."""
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
