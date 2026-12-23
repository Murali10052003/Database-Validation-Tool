"""Fakes for full-data comparison tests: adapters that stream rows in key order."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from app.adapters._key_stream import ColumnTypeInfo
from app.core.enums import DatabaseType, LogicalType
from app.core.exceptions import QueryError
from app.models.capabilities import DatabaseCapabilities
from app.models.column import ColumnModel
from app.models.constraint import ConstraintModel, ConstraintType
from app.models.database import DatabaseModel
from app.models.schema import SchemaModel
from app.models.table import TableModel
from tests.conftest import MockAdapter

T = LogicalType


@dataclass(frozen=True)
class Col:
    name: str
    logical: LogicalType = T.STRING
    native: str = "VARCHAR2(40)"
    flags: dict = field(default_factory=dict)
    nullable: bool = True

    def info(self) -> ColumnTypeInfo:
        return ColumnTypeInfo(self.name, self.native, self.logical, **self.flags)

    def model(self, position: int, lower: bool) -> ColumnModel:
        return ColumnModel(name=self.name.lower() if lower else self.name,
                           ordinal_position=position, native_type=self.native,
                           logical_type=self.logical, nullable=self.nullable)

    def renamed(self, lower: bool) -> Col:
        return Col(self.name.lower() if lower else self.name, self.logical, self.native,
                   self.flags, self.nullable)


ID = Col("ID", T.INTEGER, "NUMBER(10)", nullable=False)
NAME = Col("NAME", T.STRING)
AMT = Col("AMT", T.DECIMAL, "NUMBER(12,2)")
DOC = Col("DOC", T.TEXT, "CLOB", {"lob_kind": "clob"})


def order(value: Any) -> Any:
    return value.encode("utf-8") if isinstance(value, str) else value


class StreamingAdapter(MockAdapter):
    """Streams in-memory rows (dicts keyed by column name) ordered by the requested key."""

    def __init__(self, db_type, columns, rows, *, ordered=True, scramble=False,
                 fail_after_batches=None, block_after_batches=None, block_before_first=False,
                 duplicate_every=None, error=None, infos=None, estimate=None, slow=0.0,
                 lookup_error=None, vanished=(), lookup_overrides=None, bounds=None, sample=(),
                 explain=True, ordering=None, planning_error=None, tables=None, indexed=True):
        super().__init__(db_type, [], capabilities=DatabaseCapabilities(
            ordered_key_streaming=ordered))
        # ``{table name lower: (columns, rows)}`` for tests with several tables.
        self.tables = {k.lower(): v for k, v in (tables or {}).items()}
        # Whether a usable index serves the key: one answer, or ``{table name lower: bool}``.
        self.indexed = indexed
        self.bounds, self.sample, self.explain = bounds, list(sample), explain
        self.ordering, self.planning_error = ordering, planning_error
        self.planning_calls: list[Any] = []
        self._connection = None
        self.slow = slow
        self.lookup_error, self.vanished = lookup_error, set(vanished)
        self.lookup_overrides = lookup_overrides or {}
        self.lookup_calls: list[dict] = []
        self.columns, self.rows = list(columns), list(rows)
        self.scramble, self.fail_after_batches = scramble, fail_after_batches
        self.block_after_batches, self.block_before_first = block_after_batches, block_before_first
        self.duplicate_every, self.error = duplicate_every, error
        self.infos = infos
        self.estimate = estimate
        self.opened = self.closed = 0
        self.sessions_opened = self.sessions_closed = 0
        self.active_streams = 0
        self.violations: list[str] = []
        self.label = "adapter"
        self.batches_yielded = self.max_ahead = 0
        self.consumed = 0
        self.blocked = asyncio.Event()
        self.stream_calls: list[dict] = []

    def _rows_of(self, table):
        return self.tables[table.lower()][1] if self.tables else self.rows

    def _columns_of(self, table):
        return self.tables[table.lower()][0] if self.tables else self.columns

    async def get_column_type_info(self, schema, table):
        if self.infos is not None:
            return self.infos
        return [c.info() for c in self._columns_of(table)]

    async def is_key_indexed(self, schema, table, key_columns):
        if isinstance(self.indexed, dict):
            return self.indexed.get(table.lower(), True)
        return self.indexed

    async def get_key_ordering(self, schema, table, key_columns):
        from app.adapters._key_stream import KeyOrdering

        return self.ordering or KeyOrdering()

    async def get_key_bounds(self, schema, table, key_columns):
        self.planning_calls.append("bounds")
        if self.planning_error:
            raise self.planning_error
        return self.bounds

    async def sample_key_boundaries(self, schema, table, key_columns, count, *, est_rows=None):
        self.planning_calls.append(("sample", count))
        if self.planning_error:
            raise self.planning_error
        return list(self.sample)

    async def explain_uses_index_range(self, schema, table, key_columns, interval, columns=None):
        self.planning_calls.append(("explain", interval))
        return self.explain

    async def fetch_rows_by_keys(self, schema, table, key_columns, columns, keys):
        self.lookup_calls.append({"table": table, "keys": list(keys), "columns": list(columns)})
        if self.lookup_error is not None:
            raise self.lookup_error
        wanted = set(keys)
        rows_all = self._rows_of(table)
        found = [row for row in rows_all
                 if tuple(row[k] for k in key_columns) in wanted
                 and tuple(row[k] for k in key_columns) not in self.vanished]
        rows = [{**row, **self.lookup_overrides.get(tuple(row[k] for k in key_columns), {})}
                for row in found]
        return [tuple(row[name] for name in columns) for row in rows]

    async def get_row_count_estimate(self, schema, table):
        if isinstance(self.estimate, dict):
            return self.estimate.get(table.lower())
        return self.estimate if self.estimate is not None else len(self._rows_of(table))

    def stream_rows_by_key(self, schema, table, key_columns, columns, *, batch_size,
                           key_range=None, after_key=None):
        self.stream_calls.append({"schema": schema, "table": table, "keys": key_columns,
                                  "columns": columns, "batch_size": batch_size,
                                  "key_range": key_range})
        return self._stream(key_columns, columns, batch_size, key_range, after_key,
                            self._rows_of(table))

    async def connect(self):
        if self._connection is None:
            self._require_reconnect_allowed()
            self._connection = object()
            self._mark_connected()
            self.sessions_opened += 1

    async def close(self):
        if self._connection is not None:
            self._connection = None
            self.sessions_closed += 1

    async def _stream(self, key_columns, columns, batch_size, key_range=None, after_key=None,
                      rows=None):
        self.opened += 1
        self.active_streams += 1
        if self.active_streams > 1:
            self.violations.append(f"{self.label}: two streams on one connection")
        try:
            def position(row):
                return tuple(order(row[k]) for k in key_columns)

            ordered = sorted(self.rows if rows is None else rows, key=position)
            if key_range is not None:
                low = None if key_range.low is None else tuple(order(v) for v in key_range.low)
                high = None if key_range.high is None else tuple(order(v) for v in key_range.high)
                ordered = [r for r in ordered
                           if (low is None or position(r) >= low)
                           and (high is None or position(r) < high)]
            if after_key is not None:
                ordered = [r for r in ordered if position(r) > tuple(order(v) for v in after_key)]
            if self.scramble:
                ordered = list(reversed(ordered))
            if self.duplicate_every:
                ordered = [r for i, r in enumerate(ordered) for _ in
                           range(2 if i % self.duplicate_every == 0 else 1)]
            if self.block_before_first:
                self.blocked.set()
                await asyncio.Event().wait()
            for number, start in enumerate(range(0, len(ordered), batch_size)):
                if self.fail_after_batches is not None and number >= self.fail_after_batches:
                    raise self.error or QueryError("ORA-03113: connection lost")
                if self.block_after_batches is not None and number >= self.block_after_batches:
                    self.blocked.set()
                    await asyncio.Event().wait()
                chunk = ordered[start:start + batch_size]
                if self.slow:
                    await asyncio.sleep(self.slow)
                self.batches_yielded += 1
                self.max_ahead = max(self.max_ahead, self.batches_yielded - self.consumed)
                yield [tuple(row[name] for name in columns) for row in chunk]
                self.consumed += 1
        finally:
            self.active_streams -= 1
            self.closed += 1


def table_model(schema, name, columns, key, lower, *, unique=False):
    kind = ConstraintType.UNIQUE if unique else ConstraintType.PRIMARY_KEY
    constraints = [ConstraintModel(
        name="K", constraint_type=kind,
        columns=[k.lower() if lower else k for k in key])] if key else []
    return TableModel(
        schema_name=schema, name=name,
        columns=[c.model(i + 1, lower) for i, c in enumerate(columns)],
        constraints=constraints)


def database_model(db_type, schema, tables) -> DatabaseModel:
    return DatabaseModel(database_type=db_type, schemas=[SchemaModel(name=schema, tables=tables)])


def lowered(row: dict) -> dict:
    return {k.lower(): v for k, v in row.items()}


def sample_rows(count=10, *, secret=True):
    return [{"ID": i, "NAME": f"SECRET-NAME-{i}" if secret else f"n{i}", "AMT": i * 10}
            for i in range(1, count + 1)]


ORACLE, POSTGRES = DatabaseType.ORACLE, DatabaseType.AZURE_POSTGRESQL
