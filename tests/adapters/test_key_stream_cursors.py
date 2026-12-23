"""Key-ordered streaming: batching, cursor/transaction cleanup and capability flags."""

from __future__ import annotations

import asyncio
import contextlib
import decimal

import pytest

from app.adapters._key_stream import ColumnTypeInfo, KeyInterval, StreamHooks
from app.adapters.azure_postgresql.adapter import AzurePostgreSQLAdapter
from app.adapters.azure_postgresql.capabilities import AZURE_POSTGRESQL_CAPABILITIES
from app.adapters.azure_postgresql.data import PostgreSQLDataAccessor
from app.adapters.factory import adapter_factory
from app.adapters.oracle.adapter import OracleAdapter
from app.adapters.oracle.capabilities import ORACLE_CAPABILITIES
from app.adapters.oracle.data import OracleDataAccessor, number_as_decimal
from app.core.config import DatabaseConnectionConfig
from app.core.enums import DatabaseType, LogicalType
from app.core.exceptions import QueryError
from app.models.column import ColumnModel
from app.models.database import QueryResult
from tests.conftest import MockAdapter

INT_KEY = ColumnTypeInfo("ID", "NUMBER", LogicalType.INTEGER)
VALUE = ColumnTypeInfo("V", "NUMBER", LogicalType.INTEGER)
ROWS = [(i, i * 10) for i in range(10)]


class Cursor:
    """No ``fetchall``: any attempt to materialise the result set fails the test."""

    def __init__(self, rows, *, fail_with=None, block=False, close_fails=False):
        self.rows = list(rows)
        self.fail_with, self.block, self.close_fails = fail_with, block, close_fails
        self.fetch_sizes: list[int] = []
        self.executed: list[tuple] = []
        self.closed = False
        self.waiting = asyncio.Event()
        self.arraysize = self.prefetchrows = None
        self.outputtypehandler = None
        self.handler_at_execute = "not executed"
        self.name: str | None = None

    def var(self, python_type, arraysize=None):
        return ("var", python_type, arraysize)

    async def execute(self, sql, params=None):
        self.handler_at_execute = self.outputtypehandler
        self.executed.append((sql, params))

    async def fetchmany(self, size):
        self.fetch_sizes.append(size)
        if self.fail_with is not None:
            raise self.fail_with
        if self.block:
            self.waiting.set()
            await asyncio.Event().wait()
        batch, self.rows = self.rows[:size], self.rows[size:]
        return batch

    async def close(self):
        self.closed = True
        if self.close_fails:
            raise RuntimeError("close failed")


class Transaction:
    def __init__(self):
        self.entered = self.exited = 0
        self.exit_args = None

    async def __aenter__(self):
        self.entered += 1
        return self

    async def __aexit__(self, *args):
        self.exited += 1
        self.exit_args = args
        return False


class Connection:
    def __init__(self, cursor):
        self._cursor, self.tx = cursor, Transaction()

    def cursor(self, name=None):
        self._cursor.name = name
        return self._cursor

    def transaction(self):
        return self.tx


class Rig:
    def __init__(self, engine, **cursor_kwargs):
        self.cursor = Cursor(ROWS, **cursor_kwargs)
        self.connection = Connection(self.cursor)
        self.abandoned = 0

        async def abandon():
            self.abandoned += 1

        async def column_types(schema, table):
            return [INT_KEY, VALUE]

        async def fetch(sql, params):
            raise AssertionError("integer keys must not need a catalog probe")

        hooks = StreamHooks(lambda: self.connection, abandon, column_types)
        self.accessor = (OracleDataAccessor(fetch, hooks) if engine == "oracle"
                         else PostgreSQLDataAccessor(fetch, hooks))

    def stream(self, batch_size=4):
        return self.accessor.stream_rows_by_key(
            "S", "T", ["ID"], ["ID", "V"], batch_size=batch_size)


ENGINES = pytest.mark.parametrize("engine", ["oracle", "postgres"])


@ENGINES
async def test_streams_in_bounded_batches_until_exhausted_and_releases_everything(engine):
    rig = Rig(engine)
    batches = [batch async for batch in rig.stream(batch_size=4)]
    assert [len(b) for b in batches] == [4, 4, 2]
    assert [row for batch in batches for row in batch] == ROWS
    assert all(isinstance(b, list) and all(isinstance(r, tuple) for r in b) for b in batches)
    assert rig.cursor.fetch_sizes == [4, 4, 4, 4]  # three batches and the empty final fetch
    assert rig.cursor.closed and rig.abandoned == 0
    if engine == "oracle":
        assert rig.cursor.arraysize == rig.cursor.prefetchrows == 4
    else:
        assert rig.cursor.name.startswith("mv_key_stream_")
        assert (rig.connection.tx.entered, rig.connection.tx.exited) == (1, 1)
        assert rig.connection.tx.exit_args == (None, None, None)


@ENGINES
async def test_consumer_stopping_early_closes_the_cursor_and_ends_the_transaction(engine):
    rig = Rig(engine)
    stream = rig.stream()
    async with contextlib.aclosing(stream):
        first = await anext(stream)
        assert len(first) == 4 and not rig.cursor.closed
    assert rig.cursor.closed and rig.abandoned == 0
    assert rig.cursor.fetch_sizes == [4]  # nothing was read ahead
    if engine == "postgres":
        assert (rig.connection.tx.entered, rig.connection.tx.exited) == (1, 1)


@ENGINES
async def test_a_driver_error_closes_the_cursor_and_discards_the_connection(engine):
    rig = Rig(engine, fail_with=RuntimeError("boom"))
    with pytest.raises(QueryError, match="boom"):
        async for _ in rig.stream():
            pass
    assert rig.cursor.closed and rig.abandoned == 1
    if engine == "postgres":
        assert rig.connection.tx.entered == 1 and rig.connection.tx.exited == 0


@ENGINES
async def test_cancellation_closes_the_cursor_discards_the_connection_and_propagates(engine):
    rig = Rig(engine, block=True)

    async def consume():
        async for _ in rig.stream():
            pass

    task = asyncio.create_task(consume())
    await asyncio.wait_for(rig.cursor.waiting.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert rig.cursor.closed and rig.abandoned == 1
    if engine == "postgres":
        assert rig.connection.tx.exited == 0  # no rollback attempt on a half-read connection


@ENGINES
async def test_a_failing_cursor_close_does_not_mask_the_result(engine):
    rig = Rig(engine, close_fails=True)
    assert [row for batch in [b async for b in rig.stream()] for row in batch] == ROWS


async def test_oracle_fetches_numbers_as_decimal_on_the_stream_cursor_only():
    rig = Rig("oracle")
    _ = [batch async for batch in rig.stream()]
    handler = rig.cursor.handler_at_execute
    assert handler is number_as_decimal  # installed before the statement runs

    class Type:
        def __init__(self, name):
            self.name = name

    class Meta:
        def __init__(self, name):
            self.type_code = Type(name)

    cursor = Cursor([])
    cursor.arraysize = 250
    assert handler(cursor, Meta("DB_TYPE_NUMBER")) == ("var", decimal.Decimal, 250)
    for other in ("DB_TYPE_BINARY_FLOAT", "DB_TYPE_BINARY_DOUBLE", "DB_TYPE_VARCHAR",
                  "DB_TYPE_TIMESTAMP"):
        assert handler(cursor, Meta(other)) is None  # floats and everything else stay default


async def test_postgres_streams_install_no_output_handler():
    rig = Rig("postgres")
    _ = [batch async for batch in rig.stream()]
    assert rig.cursor.handler_at_execute is None


# -- through the adapters -------------------------------------------------------------


class RawConnection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.tx = Transaction()
        self.close_calls = 0

    def cursor(self, name=None):
        return self._cursor

    def transaction(self):
        return self.tx

    def close(self):
        self.close_calls += 1


def _config(db_type):
    return DatabaseConnectionConfig(
        type=db_type, host="h", database="d", service="s", username="u", password="p")


@pytest.mark.parametrize(("adapter_cls", "db_type"), [
    (OracleAdapter, DatabaseType.ORACLE), (AzurePostgreSQLAdapter, DatabaseType.AZURE_POSTGRESQL),
])
async def test_adapter_stream_closes_the_inner_generator_when_the_consumer_stops(
    adapter_cls, db_type, monkeypatch
):
    adapter = adapter_cls(_config(db_type))
    cursor = Cursor(ROWS)
    raw = RawConnection(cursor)

    async def create():
        return raw

    async def columns(schema, table):
        return [ColumnModel(name="ID", ordinal_position=1, native_type="NUMBER",
                            logical_type=LogicalType.INTEGER),
                ColumnModel(name="V", ordinal_position=2, native_type="NUMBER",
                            logical_type=LogicalType.INTEGER)]

    monkeypatch.setattr(adapter, "_create_connection", create)
    monkeypatch.setattr(adapter._metadata, "get_columns", columns)
    stream = adapter.stream_rows_by_key("S", "T", ["ID"], ["V"], batch_size=3,
                                        key_range=KeyInterval((0,), (9,)))
    async with contextlib.aclosing(stream):
        assert [r[0] for r in await anext(stream)] == [0, 1, 2]
    assert cursor.closed and raw.close_calls == 0 and adapter._connection is raw


@pytest.mark.parametrize(("adapter_cls", "db_type", "native", "nls_queries_per_connection"), [
    (OracleAdapter, DatabaseType.ORACLE, "VARCHAR2(10)", 1),
    (AzurePostgreSQLAdapter, DatabaseType.AZURE_POSTGRESQL, "CHARACTER VARYING(10)", 0),
])
async def test_stream_setup_queries_are_cached_per_connection(
    adapter_cls, db_type, native, nls_queries_per_connection, monkeypatch
):
    adapter = adapter_cls(_config(db_type))
    raw = RawConnection(Cursor([]))
    calls = {"columns": 0, "nls": 0, "charset": 0}

    async def create():
        return raw

    async def columns(schema, table):
        calls["columns"] += 1
        return [ColumnModel(name="K", ordinal_position=1, native_type=native,
                            logical_type=LogicalType.STRING),
                ColumnModel(name="V", ordinal_position=2, native_type="INTEGER",
                            logical_type=LogicalType.INTEGER)]

    async def fetch(sql, params):
        if "nls_database_parameters" in sql:
            calls["charset"] += 1
            return QueryResult(rows=[("AL32UTF8",)])
        calls["nls"] += 1
        return QueryResult(rows=[("NLS_SORT", "GERMAN"), ("NLS_COMP", "BINARY")])

    monkeypatch.setattr(adapter, "_create_connection", create)
    monkeypatch.setattr(adapter._metadata, "get_columns", columns)
    monkeypatch.setattr(adapter._data, "_fetch", fetch)

    async def stream_twice():
        for _ in range(2):
            async for _batch in adapter.stream_rows_by_key("S", "T", ["K"], ["V"], batch_size=5):
                pass

    per_connection = {"columns": 1, "nls": nls_queries_per_connection,
                      "charset": nls_queries_per_connection}
    await stream_twice()
    assert calls == per_connection
    await adapter._abandon_connection()  # a dropped connection invalidates the cache
    await stream_twice()
    assert calls == {k: 2 * v for k, v in per_connection.items()}
    await adapter.close()
    await stream_twice()
    assert calls == {k: 3 * v for k, v in per_connection.items()}


async def test_adapter_discards_the_connection_after_a_failed_stream(monkeypatch):
    adapter = AzurePostgreSQLAdapter(_config(DatabaseType.AZURE_POSTGRESQL))
    raw = RawConnection(Cursor(ROWS, fail_with=RuntimeError("lost")))

    async def create():
        return raw

    async def columns(schema, table):
        return [ColumnModel(name="ID", ordinal_position=1, native_type="INTEGER",
                            logical_type=LogicalType.INTEGER)]

    monkeypatch.setattr(adapter, "_create_connection", create)
    monkeypatch.setattr(adapter._metadata, "get_columns", columns)
    with pytest.raises(QueryError):
        async for _ in adapter.stream_rows_by_key("S", "T", ["ID"], ["ID"], batch_size=3):
            pass
    assert adapter._connection is None and raw.close_calls == 1  # the next call reconnects


# -- capabilities and defaults --------------------------------------------------------


def test_only_oracle_and_postgres_declare_ordered_key_streaming():
    assert ORACLE_CAPABILITIES.ordered_key_streaming
    assert AZURE_POSTGRESQL_CAPABILITIES.ordered_key_streaming
    for db_type in (DatabaseType.MYSQL, DatabaseType.SQLSERVER, DatabaseType.AZURE_SQL,
                    DatabaseType.AZURE_MYSQL):
        adapter = adapter_factory.create(_config(db_type))
        assert adapter.capabilities().ordered_key_streaming is False, db_type


async def test_base_adapters_raise_not_implemented_for_streaming_and_the_probe():
    adapter = MockAdapter(DatabaseType.ORACLE, [])
    with pytest.raises(NotImplementedError):
        adapter.stream_rows_by_key("S", "T", ["ID"], ["V"], batch_size=10)
    with pytest.raises(NotImplementedError):
        await adapter.get_column_type_info("S", "T")
    mysql = adapter_factory.create(_config(DatabaseType.MYSQL))
    with pytest.raises(NotImplementedError):
        mysql.stream_rows_by_key("S", "T", ["ID"], ["V"], batch_size=10)
