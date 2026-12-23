"""fetch_rows_by_keys: batched, bind-only lookups of the rows behind changed keys."""

from __future__ import annotations

import pytest

from app.adapters._key_stream import LOOKUP_KEYS_PER_STATEMENT
from app.adapters.azure_postgresql.data import PostgreSQLDataAccessor
from app.core.enums import DatabaseType, LogicalType
from app.core.exceptions import NotSupportedError, QueryError
from app.models.database import QueryResult
from tests.adapters.test_key_stream_sql import TEXT_K, info, make
from tests.conftest import MockAdapter


async def lookup(accessor, keys, key_columns=("ID",), columns=("ID", "V")):
    return await accessor.fetch_rows_by_keys("S", "T", list(key_columns), list(columns), keys)


# -- Oracle ----------------------------------------------------------------------------------


async def test_oracle_single_column_keys_use_an_in_list_of_binds():
    accessor, cursor, *_ = make("oracle", [info("ID"), info("V")], rows=[(1, 10), (3, 30)])
    rows = await lookup(accessor, [(1,), (2,), (3,)])
    assert rows == [(1, 10), (3, 30)]
    assert cursor.executed == [
        ('SELECT "ID", "V" FROM "S"."T" WHERE "ID" IN (:k0, :k1, :k2)', {"k0": 1, "k1": 2, "k2": 3})]


async def test_oracle_composite_keys_use_or_groups_of_equalities():
    accessor, cursor, *_ = make("oracle", [info("A"), info("B"), info("V")])
    await lookup(accessor, [(1, 2), (3, 4)], ("A", "B"), ("A", "B", "V"))
    assert cursor.executed == [(
        'SELECT "A", "B", "V" FROM "S"."T" WHERE ("A" = :k0 AND "B" = :k1) OR '
        '("A" = :k2 AND "B" = :k3)', {"k0": 1, "k1": 2, "k2": 3, "k3": 4})]


def test_the_tuple_in_style_is_available_as_a_one_constant_switch():
    from app.adapters._key_stream import KeyDialect, build_keys_lookup_query

    dialect = KeyDialect(
        quote=lambda name: f'"{name}"', placeholder=lambda name: f":{name}",
        binary_column=lambda expression: f"B({expression})",
        binary_bind=lambda placeholder: f"B({placeholder})")
    query = build_keys_lookup_query(
        qualified_table='"S"."T"', columns=["A", "N"], key_columns=["A", "N"],
        key_is_text=[True, False], keys=[("x", 1), ("y", 2)], dialect=dialect,
        composite="tuple_in")
    assert query.sql == ('SELECT "A", "N" FROM "S"."T" WHERE (B("A"), "N") IN '
                         '((B(:k0), :k1), (B(:k2), :k3))')
    assert query.params == {"k0": "x", "k1": 1, "k2": "y", "k3": 2}
    with pytest.raises(ValueError):
        build_keys_lookup_query(
            qualified_table='"S"."T"', columns=["A"], key_columns=["A", "N"],
            key_is_text=[False, False], keys=[(1, 2)], dialect=dialect, composite="nope")


async def test_oracle_keys_are_fetched_in_statements_of_bounded_size_and_never_inlined():
    accessor, cursor, *_ = make("oracle", [info("ID"), info("V")])
    keys = [(i,) for i in range(LOOKUP_KEYS_PER_STATEMENT * 2 + 5)]
    await lookup(accessor, keys)
    assert len(cursor.executed) == 3
    binds = [len(params) for _sql, params in cursor.executed]
    assert binds == [LOOKUP_KEYS_PER_STATEMENT, LOOKUP_KEYS_PER_STATEMENT, 5]
    assert all(" 7" not in sql and "(7" not in sql for sql, _ in cursor.executed)  # binds only


async def test_oracle_text_keys_stay_plain_on_a_binary_session_and_use_nlssort_otherwise():
    plain, cursor, *_ = make("oracle", [TEXT_K, info("V")])
    await lookup(plain, [("a",)], ("K",), ("K", "V"))
    assert cursor.executed[0][0] == 'SELECT "K", "V" FROM "S"."T" WHERE "K" IN (:k0)'
    linguistic, cursor, *_ = make(
        "oracle", [TEXT_K, info("V")], nls=(("NLS_SORT", "GERMAN"), ("NLS_COMP", "LINGUISTIC")))
    await lookup(linguistic, [("a",)], ("K",), ("K", "V"))
    assert cursor.executed[0][0] == (
        "SELECT \"K\", \"V\" FROM \"S\".\"T\" WHERE NLSSORT(\"K\", 'NLS_SORT=BINARY') IN "
        "(NLSSORT(:k0, 'NLS_SORT=BINARY'))")


async def test_oracle_equality_does_not_need_the_national_charset_wrapper():
    accessor, cursor, *_ = make("oracle", [TEXT_K, info("V")], charset="JA16SJIS")
    await lookup(accessor, [("あ",)], ("K",), ("K", "V"))
    assert "TO_NCHAR" not in cursor.executed[0][0] and cursor.executed[0][1] == {"k0": "あ"}


async def test_oracle_lookups_fetch_numbers_as_decimal_and_round_fine_timestamps_in_sql():
    from app.adapters.oracle.data import number_as_decimal

    accessor, cursor, *_ = make("oracle", [
        info("ID"), info("TS", LogicalType.TIMESTAMP, "TIMESTAMP(9)")])
    await lookup(accessor, [(1,)], columns=("ID", "TS"))
    assert cursor.handler_at_execute is number_as_decimal
    assert cursor.executed[0][0].startswith('SELECT "ID", CAST("TS" AS TIMESTAMP(6)) FROM')


async def test_time_zone_columns_are_looked_up_as_utc_instants_on_both_engines():
    tz = info("TSTZ", LogicalType.TIMESTAMP_TZ, "TIMESTAMP(6) WITH TIME ZONE")
    oracle, cursor, *_ = make("oracle", [info("ID"), tz])
    await lookup(oracle, [(1,)], columns=("ID", "TSTZ"))
    assert cursor.executed[0][0].startswith(
        'SELECT "ID", SYS_EXTRACT_UTC(CAST("TSTZ" AS TIMESTAMP(6) WITH TIME ZONE)) FROM')
    postgres, _cursor, queries, _module = make("postgres", [info("ID"), tz])
    await lookup(postgres, [(1,)], columns=("ID", "TSTZ"))
    assert queries[0].startswith('SELECT "ID", "TSTZ" AT TIME ZONE \'UTC\' FROM')


async def test_oracle_lookups_refuse_lobs_unknown_columns_and_bad_keys_before_any_sql():
    lob = info("DOC", LogicalType.BLOB, "BLOB", lob_kind="blob")
    accessor, cursor, *_ = make("oracle", [info("ID"), lob])
    with pytest.raises(NotSupportedError, match="LOB"):
        await lookup(accessor, [(1,)], columns=("ID", "DOC"))
    with pytest.raises(ValueError, match="Unknown selected column"):
        await lookup(accessor, [(1,)], columns=("ID", "NOPE"))
    with pytest.raises(ValueError, match="one or more|tuple with 1"):
        await lookup(accessor, [(1, 2)])
    with pytest.raises(ValueError, match="NULL"):
        await lookup(accessor, [(None,)])
    with pytest.raises(ValueError, match="column"):
        await lookup(accessor, [(1,)], columns=())
    assert await lookup(accessor, []) == [] and cursor.executed == []


async def test_a_failed_oracle_lookup_closes_the_cursor_and_discards_the_connection():
    accessor, cursor, *_ = make("oracle", [info("ID"), info("V")])

    async def boom(sql, params=None):
        raise RuntimeError("ORA-00942")

    cursor.execute = boom
    abandoned = []

    async def abandon():
        abandoned.append(1)

    accessor._stream = type(accessor._stream)(
        accessor._stream.connection, abandon, accessor._stream.column_types)
    with pytest.raises(QueryError, match="key lookup failed"):
        await lookup(accessor, [(1,)])
    assert cursor.closed and abandoned == [1]


# -- PostgreSQL ------------------------------------------------------------------------------


def pg_accessor():
    seen = []

    async def fetch(sql, params):
        seen.append((sql, params))
        return QueryResult(rows=[(1, "x")])

    return PostgreSQLDataAccessor(fetch), seen


async def test_postgres_lookups_use_named_binds_and_no_collate():
    accessor, seen = pg_accessor()
    rows = await lookup(accessor, [(1,), (2,)])
    assert rows == [(1, "x")]
    assert seen == [('SELECT "ID", "V" FROM "S"."T" WHERE "ID" IN (%(k0)s, %(k1)s)',
                     {"k0": 1, "k1": 2})]
    await lookup(accessor, [("a",)], ("K",), ("K", "V"))
    assert "COLLATE" not in seen[-1][0] and seen[-1][1] == {"k0": "a"}


async def test_postgres_composite_lookups_and_batching():
    accessor, seen = pg_accessor()
    await lookup(accessor, [(1, "a"), (2, "b")], ("A", "B"), ("A", "B"))
    assert seen[0][0] == ('SELECT "A", "B" FROM "S"."T" WHERE ("A" = %(k0)s AND "B" = %(k1)s) '
                          'OR ("A" = %(k2)s AND "B" = %(k3)s)')
    seen.clear()
    await lookup(accessor, [(i,) for i in range(LOOKUP_KEYS_PER_STATEMENT + 1)])
    assert [len(params) for _sql, params in seen] == [LOOKUP_KEYS_PER_STATEMENT, 1]
    assert await lookup(accessor, []) == [] and len(seen) == 2  # nothing sent for no keys


async def test_postgres_lookup_validates_its_arguments():
    accessor, _ = pg_accessor()
    with pytest.raises(ValueError):
        await lookup(accessor, [(None,)])
    with pytest.raises(ValueError):
        await lookup(accessor, [(1,)], key_columns=())


async def test_adapters_without_a_lookup_raise_not_implemented():
    adapter = MockAdapter(DatabaseType.ORACLE, [])
    with pytest.raises(NotImplementedError):
        await adapter.fetch_rows_by_keys("S", "T", ["ID"], ["ID"], [(1,)])
