"""Opt-in live checks of key-ordered streaming (Oracle and Azure PostgreSQL).

Skipped unless MV_DATATYPE_ORACLE_CONFIG (source: Oracle, target: PostgreSQL) and/or
MV_DATATYPE_POSTGRES_CONFIG (source: PostgreSQL) point at a MigrationConfig YAML. Each test
creates its own ``MV_KS_<hex>`` table in the connected user's default schema, so that user
needs CREATE TABLE there; the table is dropped afterwards. The Oracle database is expected to
use a UTF-8 character set (the accented and supplementary-plane keys must be insertable).
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import os
import uuid
from dataclasses import dataclass
from decimal import Decimal

import pytest

from app.adapters._helpers import maybe_await
from app.adapters._key_stream import KeyInterval
from app.adapters.factory import adapter_factory
from app.core.config import DatabaseConnectionConfig, MigrationConfig

ORACLE_ENV = "MV_DATATYPE_ORACLE_CONFIG"
POSTGRES_ENV = "MV_DATATYPE_POSTGRES_CONFIG"


def _config(env: str) -> MigrationConfig:
    path = os.environ.get(env)
    if not path:
        pytest.skip(f"Set {env} to run the live key-streaming checks")
    return MigrationConfig.from_yaml(path)


def _connection_config(engine: str) -> DatabaseConnectionConfig:
    if engine == "oracle":
        config = _config(ORACLE_ENV).source
        assert config.type.value == "oracle"
        return config
    if os.environ.get(POSTGRES_ENV):
        return _config(POSTGRES_ENV).source
    return _config(ORACLE_ENV).target


@dataclass(frozen=True)
class Case:
    name: str
    columns: tuple[tuple[str, str, str], ...]  # (name, oracle type, postgres type)
    keys: tuple[tuple, ...]
    # Non-key columns (name, oracle type, postgres type) and one value tuple per key.
    extra_columns: tuple[tuple[str, str, str], ...] = ()
    extra_values: tuple[tuple, ...] = ()


KEY38 = tuple(Decimal(v) for v in (
    "99999999999999999999999999999999999999", "12345678901234567890123456789012345678",
    "12345678901234567890123456789012345679", "10000000000000000000000000000000000000",
    "-12345678901234567890123456789012345678", "9007199254740993", "9007199254740992", "0"))
TEXT_KEYS = (
    "b", "B", "a", "A", "Z", "z", "é", "e", "É", "ä", " a", "a ", "aa", "ab", "Ab", "日本",
    "~", "_", "0", "ｚ", "\U0001F600",
)
CASES = [
    Case("int", (("K", "NUMBER(10)", "INTEGER"),),
         tuple((v,) for v in (5, -3, 100, 0, 42, 7, 1000, -50, 8))),
    Case("numeric", (("K", "NUMBER(12,3)", "NUMERIC(12,3)"),),
         tuple((Decimal(v),) for v in (
             "1.500", "-2.250", "1.499", "10.000", "0.001", "-0.001", "999999.999", "2.000"))),
    Case("varchar", (("K", "VARCHAR2(40)", "VARCHAR(40)"),), tuple((v,) for v in TEXT_KEYS)),
    Case("date", (("K", "DATE", "DATE"),),
         tuple((dt.date(*v),) for v in (
             (2020, 1, 1), (1999, 12, 31), (2020, 1, 2), (2000, 2, 29), (1970, 1, 1),
             (2038, 1, 19), (2020, 12, 31), (1985, 7, 4)))),
    Case("timestamp", (("K", "TIMESTAMP(6)", "TIMESTAMP(6)"),),
         tuple((dt.datetime(2020, 1, 1, 0, 0, 0, micro) if day == 0 else
                dt.datetime(2020, 1, 1 + day, 12, 30, 15, micro),)
               for day, micro in ((0, 1), (0, 0), (1, 999999), (1, 5), (2, 0), (3, 123456),
                                  (0, 999999), (10, 1)))),
    Case("composite", (("K1", "NUMBER(10)", "INTEGER"), ("K2", "VARCHAR2(40)", "VARCHAR(40)")),
         ((1, "b"), (1, "B"), (1, "a"), (2, "A"), (2, "a "), (2, "a"), (0, "é"), (0, "z"),
          (3, "Z"), (1, "é"))),
    # 38-digit integer keys beyond double precision, with a NUMBER(38,10) value per row
    Case("key38", (("K", "NUMBER(38)", "NUMERIC(38)"),), tuple((v,) for v in KEY38),
         extra_columns=(("V", "NUMBER(38,10)", "NUMERIC(38,10)"),),
         extra_values=tuple((Decimal(f"{i}2345678901234567890.123456789{i}"),)
                            for i in range(len(KEY38)))),
]


def binary_order(key: tuple) -> tuple:
    """Byte order of UTF-8 text, natural order otherwise (what both engines must produce)."""
    return tuple(v.encode("utf-8") if isinstance(v, str) else v for v in key)


class Live:
    def __init__(self, engine: str, adapter, schema: str) -> None:
        self.engine, self.adapter, self.schema = engine, adapter, schema

    def name(self, identifier: str) -> str:
        return identifier if self.engine == "oracle" else identifier.lower()

    async def execute(self, sql: str) -> None:
        connection = self.adapter._connection
        if self.engine == "oracle":
            cursor = connection.cursor()
            try:
                await cursor.execute(sql)
            finally:
                await maybe_await(cursor.close())
        else:
            await connection.execute(sql)

    async def insert(self, table: str, columns: list[str], rows: list[tuple]) -> None:
        connection = self.adapter._connection
        quoted = ", ".join(f'"{c}"' for c in columns)
        if self.engine == "oracle":
            binds = ", ".join(f":{i}" for i in range(1, len(columns) + 1))
            cursor = connection.cursor()
            try:
                await cursor.executemany(
                    f'INSERT INTO "{self.schema}"."{table}" ({quoted}) VALUES ({binds})', rows)
                await connection.commit()
            finally:
                await maybe_await(cursor.close())
        else:
            binds = ", ".join(["%s"] * len(columns))
            async with connection.cursor() as cursor:
                await cursor.executemany(
                    f'INSERT INTO "{self.schema}"."{table}" ({quoted}) VALUES ({binds})', rows)

    @contextlib.asynccontextmanager
    async def table(self, case: Case):
        """A table holding ``case.keys`` with ``tag`` = position in the insertion list."""
        table = self.name(f"MV_KS_{uuid.uuid4().hex[:8]}".upper())
        key_names = [self.name(c[0]) for c in case.columns]
        extra_names = [self.name(c[0]) for c in case.extra_columns]
        tag = self.name("TAG")
        types = [c[1] if self.engine == "oracle" else c[2] for c in case.columns]
        extra_types = [c[1] if self.engine == "oracle" else c[2] for c in case.extra_columns]
        definitions = ", ".join(
            [f'"{n}" {t} NOT NULL' for n, t in zip(key_names, types, strict=True)]
            + [f'"{n}" {t}' for n, t in zip(extra_names, extra_types, strict=True)]
            + [f'"{tag}" {"NUMBER(10)" if self.engine == "oracle" else "INTEGER"} NOT NULL'])
        keys = ", ".join(f'"{n}"' for n in key_names)
        await self.execute(
            f'CREATE TABLE "{self.schema}"."{table}" ({definitions}, '
            f'CONSTRAINT "PK_{table}" PRIMARY KEY ({keys}))')
        try:
            extras = case.extra_values or [()] * len(case.keys)
            await self.insert(
                table, [*key_names, *extra_names, tag],
                [(*key, *extra, index)
                 for index, (key, extra) in enumerate(zip(case.keys, extras, strict=True))])
            yield table, key_names, tag
        finally:
            with contextlib.suppress(Exception):
                await self.execute(f'DROP TABLE "{self.schema}"."{table}"')

    async def tags(self, table, key_names, tag, **kwargs) -> list[int]:
        out: list[int] = []
        async for batch in self.adapter.stream_rows_by_key(
            self.schema, table, key_names, [tag], batch_size=3, **kwargs
        ):
            assert len(batch) <= 3
            out.extend(row[0] for row in batch)
        return out


async def _open(engine: str) -> Live:
    adapter = adapter_factory.create(_connection_config(engine))
    await adapter.connect()
    if engine == "oracle":
        schema = (await adapter.get_database_info()).default_schema
    else:
        schema = (await adapter.execute_query("SELECT current_schema()")).scalar()
    return Live(engine, adapter, schema)


@pytest.fixture(params=["oracle", "postgres"])
async def live(request):
    session = await _open(request.param)
    try:
        yield session
    finally:
        await session.adapter.close()


def _expected(case: Case, start: int | None = None, stop: int | None = None) -> list[int]:
    ordered = sorted(range(len(case.keys)), key=lambda i: binary_order(case.keys[i]))
    return ordered[start:stop]


def _ordered_keys(case: Case) -> list[tuple]:
    return sorted(case.keys, key=binary_order)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
async def test_stream_order_is_binary_key_order(live, case):
    async with live.table(case) as (table, keys, tag):
        assert await live.tags(table, keys, tag) == _expected(case)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
async def test_oracle_and_postgres_stream_the_same_order(case):
    oracle, postgres = await _open("oracle"), await _open("postgres")
    try:
        async with oracle.table(case) as o, postgres.table(case) as p:
            assert await oracle.tags(*o) == await postgres.tags(*p) == _expected(case)
    finally:
        await oracle.adapter.close()
        await postgres.adapter.close()


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.name)
async def test_interval_is_half_open_and_after_key_is_exclusive(live, case):
    ordered = _ordered_keys(case)
    low, high, after = ordered[2], ordered[6], ordered[3]
    async with live.table(case) as (table, keys, tag):
        run = lambda **kw: live.tags(table, keys, tag, **kw)  # noqa: E731
        assert await run(key_range=KeyInterval(low, high)) == _expected(case, 2, 6)
        assert await run(key_range=KeyInterval(low=low)) == _expected(case, 2, None)
        assert await run(key_range=KeyInterval(high=high)) == _expected(case, None, 6)
        assert await run(after_key=after) == _expected(case, 4, None)
        assert await run(key_range=KeyInterval(low, high), after_key=after) == _expected(case, 4, 6)
        assert await run(after_key=ordered[-1]) == []


async def test_numbers_keep_every_digit_through_the_stream(live):
    """NUMBER(38) keys and NUMBER(38,10) values come back as exact Decimals (Oracle driver
    default would deliver floats / lose digits)."""
    case = next(c for c in CASES if c.name == "key38")
    async with live.table(case) as (table, keys, tag):
        value = live.name("V")
        rows = []
        async for batch in live.adapter.stream_rows_by_key(
            live.schema, table, keys, [keys[0], value, tag], batch_size=3
        ):
            rows.extend(batch)
    expected = {index: (case.keys[index][0], case.extra_values[index][0])
                for index in range(len(case.keys))}
    assert len(rows) == len(case.keys)
    for key, number, index in rows:
        assert isinstance(key, (Decimal, int)) and isinstance(number, Decimal), (
            type(key), type(number))
        assert (Decimal(key), number) == expected[index]
        assert str(Decimal(key)) == str(expected[index][0])


async def test_oracle_timestamp9_is_rounded_to_microseconds_like_postgres():
    """The migrated PostgreSQL value is the half-up rounding; the stream must deliver the same."""
    oracle, postgres = await _open("oracle"), await _open("postgres")
    literals = ["2020-01-01 00:00:00.0000005", "2020-01-01 00:00:00.0000004",
                "2020-01-01 23:59:59.9999996", "2020-01-01 12:00:00.123456789"]
    try:
        o_table = oracle.name(f"MV_KS_{uuid.uuid4().hex[:8]}".upper())
        p_table = postgres.name(f"MV_KS_{uuid.uuid4().hex[:8]}".upper())
        await oracle.execute(f'CREATE TABLE "{oracle.schema}"."{o_table}" '
                             '("K" NUMBER(10) PRIMARY KEY, "TS" TIMESTAMP(9) NOT NULL)')
        await postgres.execute(f'CREATE TABLE "{postgres.schema}"."{p_table}" '
                               '("k" INTEGER PRIMARY KEY, "ts" TIMESTAMP(6) NOT NULL)')
        try:
            for index, literal in enumerate(literals):
                await oracle.execute(
                    f'INSERT INTO "{oracle.schema}"."{o_table}" VALUES ({index}, '
                    f"TIMESTAMP '{literal}')")
                await postgres.execute(
                    f'INSERT INTO "{postgres.schema}"."{p_table}" VALUES ({index}, '
                    f"'{literal}'::timestamp(6))")
            await oracle.execute("COMMIT")
            seen = {}
            for live_db, table, names in ((oracle, o_table, ("K", "TS")),
                                          (postgres, p_table, ("k", "ts"))):
                rows = []
                async for batch in live_db.adapter.stream_rows_by_key(
                    live_db.schema, table, [names[0]], [names[1]], batch_size=2
                ):
                    rows.extend(row[0] for row in batch)
                seen[live_db.engine] = rows
            assert seen["oracle"] == seen["postgres"], seen
        finally:
            for live_db, table in ((oracle, o_table), (postgres, p_table)):
                with contextlib.suppress(Exception):
                    await live_db.execute(f'DROP TABLE "{live_db.schema}"."{table}"')
    finally:
        await oracle.adapter.close()
        await postgres.adapter.close()


async def test_time_zone_columns_are_streamed_as_the_same_utc_instant_on_both_engines():
    """Oracle WITH TIME ZONE / WITH LOCAL TIME ZONE and PostgreSQL timestamptz deliver the UTC
    instant as a plain timestamp, whatever offset the value was written with."""
    oracle, postgres = await _open("oracle"), await _open("postgres")
    literals = ["2022-01-01 00:00:00 +05:30", "2022-06-30 23:59:59.123457 -08:00",
                "2022-03-13 02:30:00 +00:00"]
    try:
        o_table = oracle.name(f"MV_KS_{uuid.uuid4().hex[:8]}".upper())
        p_table = postgres.name(f"MV_KS_{uuid.uuid4().hex[:8]}".upper())
        await oracle.execute(
            f'CREATE TABLE "{oracle.schema}"."{o_table}" ("K" NUMBER(10) PRIMARY KEY, '
            '"TZ" TIMESTAMP(6) WITH TIME ZONE NOT NULL, '
            '"LTZ" TIMESTAMP(6) WITH LOCAL TIME ZONE NOT NULL)')
        await postgres.execute(
            f'CREATE TABLE "{postgres.schema}"."{p_table}" ("k" INTEGER PRIMARY KEY, '
            '"tz" TIMESTAMPTZ NOT NULL, "ltz" TIMESTAMPTZ NOT NULL)')
        try:
            for index, literal in enumerate(literals):
                await oracle.execute(
                    f'INSERT INTO "{oracle.schema}"."{o_table}" VALUES ({index}, '
                    f"TIMESTAMP '{literal}', TIMESTAMP '{literal}')")
                await postgres.execute(
                    f'INSERT INTO "{postgres.schema}"."{p_table}" VALUES ({index}, '
                    f"'{literal}'::timestamptz, '{literal}'::timestamptz)")
            await oracle.execute("COMMIT")
            seen = {}
            for live_db, table, names in ((oracle, o_table, ("K", "TZ", "LTZ")),
                                          (postgres, p_table, ("k", "tz", "ltz"))):
                rows = []
                async for batch in live_db.adapter.stream_rows_by_key(
                    live_db.schema, table, [names[0]], [names[1], names[2]], batch_size=2
                ):
                    rows.extend(tuple(row[1:]) for row in batch)
                seen[live_db.engine] = rows
            assert seen["oracle"] == seen["postgres"], seen
            assert all(value.tzinfo is None for row in seen["oracle"] for value in row)
            assert seen["oracle"][0][0] == dt.datetime(2021, 12, 31, 18, 30)
        finally:
            for live_db, table in ((oracle, o_table), (postgres, p_table)):
                with contextlib.suppress(Exception):
                    await live_db.execute(f'DROP TABLE "{live_db.schema}"."{table}"')
    finally:
        await oracle.adapter.close()
        await postgres.adapter.close()


async def test_a_char_key_is_found_by_its_raw_driver_value_not_by_the_trimmed_one():
    """Oracle CHAR(10) keys are blank-padded; a VARCHAR2 bind without the padding never matches.

    The validator therefore looks rows up with the raw key each side's driver delivered.
    """
    oracle, postgres = await _open("oracle"), await _open("postgres")
    try:
        o_table = oracle.name(f"MV_KS_{uuid.uuid4().hex[:8]}".upper())
        p_table = postgres.name(f"MV_KS_{uuid.uuid4().hex[:8]}".upper())
        await oracle.execute(f'CREATE TABLE "{oracle.schema}"."{o_table}" '
                             '("CODE" CHAR(10) PRIMARY KEY, "NAME" VARCHAR2(20))')
        await postgres.execute(f'CREATE TABLE "{postgres.schema}"."{p_table}" '
                               '("code" VARCHAR(10) PRIMARY KEY, "name" VARCHAR(20))')
        try:
            await oracle.insert(o_table, ["CODE", "NAME"], [("A", "same"), ("B", "left")])
            await postgres.insert(p_table, ["code", "name"], [("A", "same"), ("B", "right")])
            raw = {}
            for db, table, names in ((oracle, o_table, ("CODE", "NAME")),
                                     (postgres, p_table, ("code", "name"))):
                keys = []
                async for batch in db.adapter.stream_rows_by_key(
                    db.schema, table, [names[0]], [names[1]], batch_size=10
                ):
                    keys.extend((row[0],) for row in batch)
                raw[db.engine] = keys
            assert raw["oracle"][1] == ("B         ",) and raw["postgres"][1] == ("B",)

            async def rows(db, table, names, key):
                return await db.adapter.fetch_rows_by_keys(
                    db.schema, table, [names[0]], list(names), [key])

            o_names, p_names = ("CODE", "NAME"), ("code", "name")
            assert [r[1] for r in await rows(oracle, o_table, o_names, raw["oracle"][1])] == [
                "left"]
            assert [r[1] for r in await rows(postgres, p_table, p_names, raw["postgres"][1])] == [
                "right"]
            # the trimmed key is what a normalised lookup would bind: Oracle does not match it
            assert await rows(oracle, o_table, o_names, ("B",)) == []
        finally:
            for db, table in ((oracle, o_table), (postgres, p_table)):
                with contextlib.suppress(Exception):
                    await db.execute(f'DROP TABLE "{db.schema}"."{table}"')
    finally:
        await oracle.adapter.close()
        await postgres.adapter.close()


async def test_oracle_composite_key_lookup_of_200_keys_uses_the_primary_key_index():
    """EXPLAIN PLAN of the real lookup statement must not full-scan the table."""
    from app.adapters._key_stream import LOOKUP_KEYS_PER_STATEMENT, build_keys_lookup_query
    from app.adapters.oracle import data as oracle_data

    oracle = await _open("oracle")
    table = oracle.name(f"MV_KS_{uuid.uuid4().hex[:8]}".upper())
    try:
        await oracle.execute(f'CREATE TABLE "{oracle.schema}"."{table}" ("A" NUMBER(10) NOT NULL, '
                             '"B" NUMBER(10) NOT NULL, "V" VARCHAR2(20), '
                             f'CONSTRAINT "PK_{table}" PRIMARY KEY ("A", "B"))')
        await oracle.insert(table, ["A", "B", "V"],
                            [(i // 100, i % 100, "x") for i in range(20000)])
        await oracle.execute(
            f"BEGIN DBMS_STATS.GATHER_TABLE_STATS('{oracle.schema}', '{table}'); END;")
        query = build_keys_lookup_query(
            qualified_table=f'"{oracle.schema}"."{table}"', columns=["A", "B", "V"],
            key_columns=["A", "B"], key_is_text=[False, False],
            keys=[(i, i % 100) for i in range(LOOKUP_KEYS_PER_STATEMENT)],
            dialect=oracle_data._PLAIN, select_expressions=['"A"', '"B"', '"V"'],
            composite=oracle_data.COMPOSITE_LOOKUP)
        # literals instead of binds: EXPLAIN PLAN needs no bind values and the test data is ours
        explain_sql = query.sql
        for name in sorted(query.params, key=len, reverse=True):
            explain_sql = explain_sql.replace(f":{name}", str(query.params[name]))
        await oracle.execute(f"EXPLAIN PLAN FOR {explain_sql}")
        connection = oracle.adapter._connection
        cursor = connection.cursor()
        try:
            await cursor.execute("SELECT plan_table_output FROM TABLE(DBMS_XPLAN.DISPLAY())")
            plan = "\n".join(row[0] for row in await cursor.fetchall())
        finally:
            await maybe_await(cursor.close())
        print(plan)  # recorded in the README after the first live run
        assert "TABLE ACCESS FULL" not in plan, plan
        assert "INDEX" in plan, plan
    finally:
        with contextlib.suppress(Exception):
            await oracle.execute(f'DROP TABLE "{oracle.schema}"."{table}"')
        await oracle.adapter.close()


async def test_cursor_is_released_after_early_exit_and_cancellation(live):
    big = Case("big", (("K", "NUMBER(10)", "INTEGER"),), tuple((i,) for i in range(5000)))
    async with live.table(big) as (table, keys, tag):
        stream = live.adapter.stream_rows_by_key(live.schema, table, keys, [tag], batch_size=10)
        async with contextlib.aclosing(stream):
            assert len(await anext(stream)) == 10

        async def consume():
            async for _ in live.adapter.stream_rows_by_key(
                live.schema, table, keys, [tag], batch_size=10
            ):
                await asyncio.sleep(0)

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        # Either the session was kept clean or it was discarded and reconnects lazily.
        assert await live.adapter.get_row_count(live.schema, table) == 5000
        if live.engine == "postgres":
            open_cursors = await live.adapter.execute_query(
                "SELECT count(*) FROM pg_cursors WHERE name LIKE 'mv_key_stream_%'")
            assert open_cursors.scalar() == 0
