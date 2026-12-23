"""Key-ordered streaming: generated SQL, argument checks and the column-type probe."""

from __future__ import annotations

import itertools
import sqlite3

import pytest

from app.adapters._key_stream import (
    ColumnTypeInfo,
    KeyDialect,
    KeyInterval,
    StreamHooks,
    build_key_stream_query,
)
from app.adapters.azure_postgresql import data as pg_data
from app.adapters.oracle import data as oracle_data
from app.core.enums import DatabaseType, LogicalType
from app.core.exceptions import NotSupportedError
from app.models.column import ColumnModel
from app.models.database import QueryResult

INT, TEXT = LogicalType.INTEGER, LogicalType.STRING


def info(name, logical=INT, native="NUMBER", **flags):
    return ColumnTypeInfo(name, native, logical, **flags)


class Cursor:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.executed = []
        self.closed = False
        self.arraysize = self.prefetchrows = None
        self.outputtypehandler = None
        self.handler_at_execute = None

    async def execute(self, sql, params=None):
        self.handler_at_execute = self.outputtypehandler
        self.executed.append((sql, params))

    async def fetchmany(self, size):
        batch, self.rows = self.rows[:size], self.rows[size:]
        return batch

    async def close(self):
        self.closed = True


class Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class Connection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self, name=None):
        return self._cursor

    def transaction(self):
        return Transaction()


def make(engine, infos, *, nls=(("NLS_SORT", "BINARY"), ("NLS_COMP", "BINARY")), rows=(),
         charset="AL32UTF8"):
    cursor = Cursor(rows)
    queries = []

    async def fetch(sql, params):
        queries.append(sql)
        if "nls_database_parameters" in sql:
            return QueryResult(rows=[(charset,)])
        return QueryResult(rows=list(nls))

    async def column_types(schema, table):
        return infos

    async def abandon():
        return None

    hooks = StreamHooks(lambda: Connection(cursor), abandon, column_types)
    module = oracle_data if engine == "oracle" else pg_data
    accessor = (oracle_data.OracleDataAccessor(fetch, hooks) if engine == "oracle"
                else pg_data.PostgreSQLDataAccessor(fetch, hooks))
    return accessor, cursor, queries, module


async def run(accessor, key_columns, columns, **kwargs):
    kwargs.setdefault("batch_size", 100)
    async for _ in accessor.stream_rows_by_key("S", "T", key_columns, columns, **kwargs):
        pass


# -- SQL text -------------------------------------------------------------------------


async def test_oracle_single_integer_key_without_bounds():
    accessor, cursor, queries, _ = make("oracle", [info("ID"), info("NAME", TEXT, "VARCHAR2")])
    await run(accessor, ["ID"], ["ID", "NAME"])
    assert cursor.executed == [('SELECT "ID", "NAME" FROM "S"."T" ORDER BY "ID"', {})]
    assert queries == []  # an integer key never needs the NLS probe


async def test_oracle_interval_and_after_key_are_ANDed_with_bind_variables_only():
    accessor, cursor, *_ = make("oracle", [info("ID"), info("V")])
    await run(accessor, ["ID"], ["V"], key_range=KeyInterval((10,), (20,)), after_key=(15,))
    sql, params = cursor.executed[0]
    assert sql == ('SELECT "V" FROM "S"."T" WHERE "ID" >= :k0 AND "ID" < :k1 AND "ID" > :k2 '
                   'ORDER BY "ID"')
    assert params == {"k0": 10, "k1": 20, "k2": 15}


async def test_composite_after_key_expands_lexicographically_without_row_values():
    accessor, cursor, *_ = make("oracle", [info("A"), info("B"), info("C"), info("V")])
    await run(accessor, ["A", "B", "C"], ["V"], after_key=(1, 2, 3))
    sql, params = cursor.executed[0]
    assert sql == (
        'SELECT "V" FROM "S"."T" WHERE ("A" >= :k0 AND (("A" > :k1) OR ("A" = :k2 AND "B" > :k3) '
        'OR ("A" = :k4 AND "B" = :k5 AND "C" > :k6))) ORDER BY "A", "B", "C"')
    assert params == {"k0": 1, "k1": 1, "k2": 1, "k3": 2, "k4": 1, "k5": 2, "k6": 3}


async def test_composite_low_bound_is_inclusive_and_high_bound_exclusive():
    accessor, cursor, *_ = make("postgres", [info("A"), info("B"), info("V")])
    await run(accessor, ["A", "B"], ["V"], key_range=KeyInterval((1, 2), (5, 6)))
    sql, params = cursor.executed[0]
    assert sql == (
        'SELECT "V" FROM "S"."T" WHERE '
        '("A" >= %(k0)s AND (("A" > %(k1)s) OR ("A" = %(k2)s AND "B" > %(k3)s) '
        'OR ("A" = %(k4)s AND "B" = %(k5)s))) '
        'AND ("A" <= %(k6)s AND (("A" < %(k7)s) OR ("A" = %(k8)s AND "B" < %(k9)s))) '
        'ORDER BY "A", "B"')
    assert params == {"k0": 1, "k1": 1, "k2": 1, "k3": 2, "k4": 1, "k5": 2,
                      "k6": 5, "k7": 5, "k8": 5, "k9": 6}


async def test_one_sided_intervals():
    accessor, cursor, *_ = make("oracle", [info("ID"), info("V")])
    await run(accessor, ["ID"], ["V"], key_range=KeyInterval(low=(3,)))
    await run(accessor, ["ID"], ["V"], key_range=KeyInterval(high=(9,)))
    assert 'WHERE "ID" >= :k0 ORDER BY' in cursor.executed[0][0]
    assert 'WHERE "ID" < :k0 ORDER BY' in cursor.executed[1][0]


async def test_values_and_identifiers_are_never_interpolated_into_sql():
    accessor, cursor, *_ = make("postgres", [info("K", TEXT, "TEXT", is_text=True), info("V")])
    await run(accessor, ["K"], ["V"], after_key=("x'; DROP TABLE t; --",))
    assert "DROP" not in cursor.executed[0][0]
    assert cursor.executed[0][1] == {"k0": "x'; DROP TABLE t; --"}


async def test_identifiers_are_quoted_with_the_engine_helper():
    accessor, cursor, *_ = make("oracle", [info('we"ird'), info("V")])
    async for _ in accessor.stream_rows_by_key('S"x', 'T"y', ['we"ird'], ["V"], batch_size=5):
        pass
    assert cursor.executed[0][0] == 'SELECT "V" FROM "S""x"."T""y" ORDER BY "we""ird"'


# -- binary collation -----------------------------------------------------------------


async def test_postgres_text_keys_use_collate_c_in_order_by_and_predicates_only_for_text():
    accessor, cursor, *_ = make("postgres", [
        info("K", TEXT, "CHARACTER VARYING(20)", is_text=True), info("N"), info("V")])
    await run(accessor, ["K", "N"], ["V"], after_key=("a", 1))
    sql, _ = cursor.executed[0]
    assert sql == (
        'SELECT "V" FROM "S"."T" WHERE ("K" COLLATE "C" >= %(k0)s AND (("K" COLLATE "C" > %(k1)s) '
        'OR ("K" COLLATE "C" = %(k2)s AND "N" > %(k3)s))) ORDER BY "K" COLLATE "C", "N"')


@pytest.mark.parametrize("settings", [
    (("NLS_SORT", "BINARY"), ("NLS_COMP", "BINARY")),
])
async def test_oracle_text_keys_stay_plain_when_the_session_is_already_binary(settings):
    accessor, cursor, queries, _ = make(
        "oracle", [info("K", TEXT, "VARCHAR2(20)", is_text=True), info("V")], nls=settings)
    await run(accessor, ["K"], ["V"], after_key=("a",))
    assert cursor.executed[0][0] == (
        'SELECT "V" FROM "S"."T" WHERE "K" > :k0 ORDER BY "K"')
    assert len(queries) == 2 and "nls_database_parameters" in queries[0]
    assert "nls_session_parameters" in queries[1]


@pytest.mark.parametrize("settings", [
    (("NLS_SORT", "GERMAN"), ("NLS_COMP", "BINARY")),
    (("NLS_SORT", "BINARY"), ("NLS_COMP", "LINGUISTIC")),
    (),
])
async def test_oracle_text_keys_use_nlssort_binary_when_the_session_collation_is_not_binary(
    settings,
):
    accessor, cursor, *_ = make(
        "oracle", [info("K", TEXT, "VARCHAR2(20)", is_text=True), info("N"), info("V")],
        nls=settings)
    await run(accessor, ["K", "N"], ["V"], after_key=("a", 1))
    sql, params = cursor.executed[0]
    nls = "NLSSORT(\"K\", 'NLS_SORT=BINARY')"
    assert sql == (
        f'SELECT "V" FROM "S"."T" WHERE ({nls} >= NLSSORT(:k0, \'NLS_SORT=BINARY\') AND '
        f"(({nls} > NLSSORT(:k1, 'NLS_SORT=BINARY')) OR "
        f"({nls} = NLSSORT(:k2, 'NLS_SORT=BINARY') AND \"N\" > :k3))) "
        f'ORDER BY {nls}, "N"')
    assert params == {"k0": "a", "k1": "a", "k2": "a", "k3": 1}


# -- argument and type checks ---------------------------------------------------------


@pytest.mark.parametrize(("kwargs", "message"), [
    ({"batch_size": 0}, "batch_size"),
    ({"after_key": (1, 2)}, "after_key"),
    ({"after_key": (None,)}, "NULL"),
    ({"key_range": KeyInterval((1, 2), None)}, "key_range.low"),
])
async def test_invalid_arguments_are_rejected_before_any_sql(kwargs, message):
    accessor, cursor, *_ = make("oracle", [info("ID"), info("V")])
    with pytest.raises(ValueError, match=message):
        await run(accessor, ["ID"], ["V"], **kwargs)
    assert cursor.executed == []


async def test_unknown_and_empty_columns_are_rejected():
    accessor, *_ = make("oracle", [info("ID"), info("V")])
    with pytest.raises(ValueError, match="Unknown key column"):
        await run(accessor, ["NOPE"], ["V"])
    with pytest.raises(ValueError, match="Unknown selected column"):
        await run(accessor, ["ID"], ["NOPE"])
    with pytest.raises(ValueError, match="key column"):
        await run(accessor, [], ["V"])


async def test_unorderable_key_columns_are_not_supported():
    for engine, bad in (("oracle", info("K", LogicalType.TEXT, "CLOB", lob_kind="clob")),
                        ("postgres", info("K", LogicalType.JSON, "JSONB", is_json=True))):
        accessor, cursor, *_ = make(engine, [bad, info("V")])
        with pytest.raises(NotSupportedError, match="cannot be ordered"):
            await run(accessor, ["K"], ["V"])
        assert cursor.executed == []


async def test_oracle_refuses_lob_columns_in_the_stream_but_postgres_streams_bytea():
    lob = info("DOC", LogicalType.BLOB, "BLOB", lob_kind="blob")
    accessor, *_ = make("oracle", [info("ID"), lob])
    with pytest.raises(NotSupportedError, match="LOB"):
        await run(accessor, ["ID"], ["DOC"])
    bytea = info("DOC", LogicalType.BLOB, "BYTEA", lob_kind="bytea")
    accessor, cursor, *_ = make("postgres", [info("ID"), bytea])
    await run(accessor, ["ID"], ["DOC"])
    assert cursor.executed


@pytest.mark.parametrize(("native", "logical", "expected"), [
    ("TIMESTAMP(9)", LogicalType.TIMESTAMP, 'CAST("TS" AS TIMESTAMP(6))'),
    ("TIMESTAMP(6) WITH TIME ZONE", LogicalType.TIMESTAMP_TZ,
     'SYS_EXTRACT_UTC(CAST("TS" AS TIMESTAMP(6) WITH TIME ZONE))'),
    ("TIMESTAMP(9) WITH TIME ZONE", LogicalType.TIMESTAMP_TZ,
     'SYS_EXTRACT_UTC(CAST("TS" AS TIMESTAMP(6) WITH TIME ZONE))'),
    ("TIMESTAMP(6) WITH LOCAL TIME ZONE", LogicalType.TIMESTAMP_TZ,
     'SYS_EXTRACT_UTC(CAST("TS" AS TIMESTAMP(6) WITH TIME ZONE))'),
    ("TIMESTAMP(6)", LogicalType.TIMESTAMP, '"TS"'),
    ("TIMESTAMP(3)", LogicalType.TIMESTAMP, '"TS"'),
    ("DATE", LogicalType.TIMESTAMP, '"TS"'),
    ("NUMBER(38,10)", LogicalType.DECIMAL, '"TS"'),
])
async def test_oracle_rounds_timestamps_and_reads_time_zone_columns_as_utc(
    native, logical, expected
):
    accessor, cursor, *_ = make("oracle", [info("ID"), info("TS", logical, native)])
    await run(accessor, ["ID"], ["TS"])
    assert cursor.executed[0][0] == f'SELECT {expected} FROM "S"."T" ORDER BY "ID"'


async def test_postgres_reads_timestamptz_as_a_utc_timestamp_in_the_stream():
    accessor, cursor, *_ = make("postgres", [
        info("ID"), info("TSTZ", LogicalType.TIMESTAMP_TZ, "timestamp with time zone"),
        info("TS", LogicalType.TIMESTAMP, "timestamp without time zone")])
    await run(accessor, ["ID"], ["TSTZ", "TS"])
    assert cursor.executed[0][0] == (
        'SELECT "TSTZ" AT TIME ZONE \'UTC\', "TS" FROM "S"."T" ORDER BY "ID"')


def test_key_interval_validation():
    assert KeyInterval().unbounded and not KeyInterval((1,)).unbounded
    for bad in ((), [1], (None,)):
        with pytest.raises(ValueError):
            KeyInterval(low=bad)
        with pytest.raises(ValueError):
            KeyInterval(high=bad)


# -- column-type probe ----------------------------------------------------------------


def column(native, logical, **extra):
    return ColumnModel(name="C", ordinal_position=1, native_type=native, logical_type=logical,
                       extra=extra)


@pytest.mark.parametrize(("native", "logical", "expected"), [
    ("VARCHAR2(30)", LogicalType.STRING, {"is_text": True, "orderable": True}),
    ("NVARCHAR2(30)", LogicalType.STRING, {"is_text": True, "orderable": True}),
    ("CHAR(5)", LogicalType.FIXED_STRING,
     {"is_text": True, "is_fixed_width": True, "orderable": True}),
    ("NUMBER(10)", LogicalType.DECIMAL, {"is_text": False, "orderable": True}),
    ("TIMESTAMP", LogicalType.TIMESTAMP, {"orderable": True}),
    ("RAW(16)", LogicalType.BINARY, {"orderable": True, "is_lob": False}),
    ("BINARY_FLOAT", LogicalType.FLOAT, {"is_float32": True}),
    ("BINARY_DOUBLE", LogicalType.DOUBLE, {"is_float32": False}),
    ("FLOAT", LogicalType.FLOAT, {"is_float32": False}),  # Oracle FLOAT/REAL are NUMBER types
    ("CLOB", LogicalType.TEXT, {"lob_kind": "clob", "is_lob": True, "orderable": False}),
    ("NCLOB", LogicalType.TEXT, {"lob_kind": "clob", "orderable": False}),
    ("BLOB", LogicalType.BLOB, {"lob_kind": "blob", "orderable": False}),
    ("BFILE", LogicalType.BLOB, {"lob_kind": "bfile", "orderable": False}),
    ("LONG", LogicalType.TEXT, {"lob_kind": "long", "orderable": False}),
    ("LONG RAW", LogicalType.BLOB, {"lob_kind": "long_raw", "orderable": False}),
    ("XMLTYPE", LogicalType.XML, {"is_xml": True, "orderable": False}),
    ("JSON", LogicalType.JSON, {"is_json": True, "orderable": False}),
    ("INTERVAL DAY TO SECOND", LogicalType.UNKNOWN, {"orderable": False}),
])
def test_oracle_column_classification(native, logical, expected):
    result = oracle_data.classify_column(column(native, logical))
    assert result.logical_type == logical
    for field, value in expected.items():
        assert getattr(result, field) == value, field


@pytest.mark.parametrize(("native", "logical", "extra", "expected"), [
    ("CHARACTER VARYING(50)", LogicalType.STRING, {}, {"is_text": True, "orderable": True}),
    ("CHARACTER(10)", LogicalType.FIXED_STRING, {},
     {"is_text": True, "is_fixed_width": True, "orderable": True}),
    ("TEXT", LogicalType.TEXT, {}, {"is_text": True, "is_lob": False, "orderable": True}),
    ("INTEGER", LogicalType.INTEGER, {}, {"is_text": False, "orderable": True}),
    ("REAL", LogicalType.FLOAT, {}, {"is_float32": True}),
    ("DOUBLE PRECISION", LogicalType.DOUBLE, {}, {"is_float32": False}),
    ("BYTEA", LogicalType.BLOB, {}, {"lob_kind": "bytea", "is_lob": True, "orderable": True}),
    ("JSON", LogicalType.JSON, {}, {"is_json": True, "orderable": False}),
    ("JSONB", LogicalType.JSON, {}, {"is_json": True, "orderable": False}),
    ("XML", LogicalType.XML, {}, {"is_xml": True, "orderable": False}),
    ("USER-DEFINED (citext)", LogicalType.UNKNOWN, {"udt_name": "citext"},
     {"is_text": True, "orderable": False}),
    ("ARRAY (_int4)", LogicalType.UNKNOWN, {"udt_name": "_int4"}, {"orderable": False}),
])
def test_postgres_column_classification(native, logical, extra, expected):
    result = pg_data.classify_column(column(native, logical, **extra))
    for field, value in expected.items():
        assert getattr(result, field) == value, field


# -- non-Unicode Oracle database character set (for example JA16SJIS) -------------------------

NATIONAL = "NLSSORT(TO_NCHAR({}), 'NLS_SORT=BINARY')"
TEXT_K = info("K", TEXT, "VARCHAR2(20)", is_text=True)


async def test_a_non_unicode_charset_orders_text_keys_via_the_national_charset():
    accessor, cursor, queries, _ = make("oracle", [TEXT_K, info("V")], charset="JA16SJIS")
    await run(accessor, ["K"], ["V"], after_key=("あ",))
    sql, params = cursor.executed[0]
    column, bind = NATIONAL.format('"K"'), NATIONAL.format(":k0")
    assert sql == f'SELECT "V" FROM "S"."T" WHERE {column} > {bind} ORDER BY {column}'
    assert params == {"k0": "あ"}  # the value stays a Python str bind variable
    assert "あ" not in sql
    assert [q for q in queries if "nls_session_parameters" in q] == []  # charset decides alone


async def test_a_composite_key_mixing_text_and_number_wraps_only_the_text_column():
    accessor, cursor, *_ = make("oracle", [TEXT_K, info("N"), info("V")], charset="JA16SJIS")
    await run(accessor, ["K", "N"], ["V"], after_key=("あ", 7),
              key_range=KeyInterval(("a", 1), ("z", 9)))
    sql, params = cursor.executed[0]
    k = NATIONAL.format('"K"')

    def b(name):
        return NATIONAL.format(f":{name}")

    assert sql == (
        'SELECT "V" FROM "S"."T" WHERE '
        # low bound: leading column bound, then the expansion with its inclusive tail
        f'({k} >= {b("k0")} AND (({k} > {b("k1")}) OR ({k} = {b("k2")} AND "N" > :k3) '
        f'OR ({k} = {b("k4")} AND "N" = :k5))) '
        # high bound
        f'AND ({k} <= {b("k6")} AND (({k} < {b("k7")}) OR ({k} = {b("k8")} AND "N" < :k9))) '
        # after_key
        f'AND ({k} >= {b("k10")} AND (({k} > {b("k11")}) OR ({k} = {b("k12")} AND "N" > :k13))) '
        f'ORDER BY {k}, "N"')
    assert params == {"k0": "a", "k1": "a", "k2": "a", "k3": 1, "k4": "a", "k5": 1, "k6": "z",
                      "k7": "z", "k8": "z", "k9": 9, "k10": "あ", "k11": "あ", "k12": "あ",
                      "k13": 7}


async def test_numeric_keys_on_a_non_unicode_database_keep_the_plain_path_without_probing():
    accessor, cursor, queries, _ = make("oracle", [info("ID"), info("V")], charset="JA16SJIS")
    await run(accessor, ["ID"], ["V"], after_key=(5,))
    assert cursor.executed[0][0] == 'SELECT "V" FROM "S"."T" WHERE "ID" > :k0 ORDER BY "ID"'
    assert queries == []  # neither the charset nor the NLS settings were read


@pytest.mark.parametrize("charset", ["JA16SJIS", "JA16SJISTILDE", "WE8MSWIN1252", "ZHS16GBK",
                                     "US7ASCII", "ja16sjis"])
async def test_every_non_unicode_charset_uses_the_national_dialect_whatever_the_nls_settings(
    charset,
):
    accessor, cursor, *_ = make("oracle", [TEXT_K, info("V")], charset=charset)  # NLS is binary
    await run(accessor, ["K"], ["V"])
    assert cursor.executed[0][0].endswith(f"ORDER BY {NATIONAL.format(chr(34) + 'K' + chr(34))}")


@pytest.mark.parametrize("charset", ["AL32UTF8", "UTF8", "al32utf8", ""])
async def test_unicode_or_unreadable_charsets_keep_the_existing_paths(charset):
    plain, cursor, *_ = make("oracle", [TEXT_K, info("V")], charset=charset)
    await run(plain, ["K"], ["V"], after_key=("a",))
    assert cursor.executed[0][0] == 'SELECT "V" FROM "S"."T" WHERE "K" > :k0 ORDER BY "K"'
    german, cursor, *_ = make("oracle", [TEXT_K, info("V")], charset=charset,
                              nls=(("NLS_SORT", "GERMAN"), ("NLS_COMP", "BINARY")))
    await run(german, ["K"], ["V"])
    assert "TO_NCHAR" not in cursor.executed[0][0] and "NLSSORT" in cursor.executed[0][0]


async def test_the_charset_is_read_once_per_accessor_until_the_session_cache_is_reset():
    accessor, _cursor, queries, _ = make("oracle", [TEXT_K, info("V")], charset="JA16SJIS")
    await run(accessor, ["K"], ["V"])
    await run(accessor, ["K"], ["V"])
    assert sum("nls_database_parameters" in q for q in queries) == 1
    accessor.reset_session_cache()
    await run(accessor, ["K"], ["V"])
    assert sum("nls_database_parameters" in q for q in queries) == 2


@pytest.mark.parametrize(("charset", "nls", "key", "expected"), [
    ("JA16SJIS", (("NLS_SORT", "BINARY"), ("NLS_COMP", "BINARY")), TEXT_K, (True, "national_charset")),
    ("AL32UTF8", (("NLS_SORT", "GERMAN"), ("NLS_COMP", "BINARY")), TEXT_K, (True, "nlssort")),
    ("AL32UTF8", (("NLS_SORT", "BINARY"), ("NLS_COMP", "BINARY")), TEXT_K, (False, None)),
    ("JA16SJIS", (("NLS_SORT", "GERMAN"), ("NLS_COMP", "BINARY")), info("K"), (False, None)),
])
async def test_key_ordering_tells_the_planner_when_the_order_needs_a_full_sort(
    charset, nls, key, expected
):
    accessor, *_ = make("oracle", [key, info("V")], charset=charset, nls=nls)
    ordering = await accessor.key_ordering("S", "T", ["K"])
    assert (ordering.requires_sort, ordering.reason) == expected


async def test_adapters_without_a_special_ordering_path_report_an_index_ordered_scan():
    from tests.conftest import MockAdapter

    ordering = await MockAdapter(DatabaseType.ORACLE, []).get_key_ordering("S", "T", ["K"])
    assert (ordering.requires_sort, ordering.reason) == (False, None)


# -- the redundant leading bound never changes the result ------------------------------


def _executed_in_sqlite(width, keys, key_range, after_key):
    """Run the generated predicate in SQLite (named binds and quoted identifiers match)."""
    names = [f"K{i}" for i in range(width)]
    dialect = KeyDialect(quote=lambda n: f'"{n}"', placeholder=lambda n: f":{n}",
                         binary_column=lambda e: e, binary_bind=lambda p: p)
    query = build_key_stream_query(
        qualified_table='"T"', columns=names, key_columns=names, key_is_text=[False] * width,
        dialect=dialect, key_range=key_range, after_key=after_key)
    database = sqlite3.connect(":memory:")
    database.execute(f'CREATE TABLE "T" ({", ".join(f"{n} INTEGER" for n in names)})')
    database.executemany(f'INSERT INTO "T" VALUES ({", ".join("?" * width)})', keys)
    return [tuple(row) for row in database.execute(query.sql, query.params)]


@pytest.mark.parametrize("width", [2, 3])
def test_composite_predicates_select_exactly_the_lexicographic_slice(width):
    grid = list(itertools.product(range(4), repeat=width))
    bounds = grid[::3 if width == 2 else 9]
    for low, high, after in itertools.product([None, *bounds], [None, *bounds], [None, *bounds]):
        interval = KeyInterval(low, high) if (low or high) else None
        expected = [k for k in grid
                    if (low is None or k >= low) and (high is None or k < high)
                    and (after is None or k > after)]
        assert _executed_in_sqlite(width, grid, interval, after) == expected, (low, high, after)

