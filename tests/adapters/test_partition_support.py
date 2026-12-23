"""Partition planning support in the adapters: key bounds, quantile samples, plan checks."""

from __future__ import annotations

import pytest

from app.adapters._key_stream import (
    KeyDialect,
    KeyInterval,
    KeyOrdering,
    StreamHooks,
    build_key_edge_query,
    build_key_sample_query,
    quantile_boundaries,
    sample_percent,
)
from app.adapters.azure_postgresql import data as pg_data
from app.adapters.base import DatabaseAdapter
from app.adapters.oracle import data as oracle_data
from app.core.enums import LogicalType
from app.models.database import QueryResult
from tests.adapters.test_key_stream_sql import TEXT_K, info

INT = LogicalType.INTEGER


# -- shared helpers --------------------------------------------------------------------------


def test_sample_percent_aims_for_about_twenty_thousand_keys_and_skips_small_tables():
    assert sample_percent(None) is None and sample_percent(20_000) is None
    assert sample_percent(10_000_000) == pytest.approx(0.2)
    assert sample_percent(10**15) == pytest.approx(0.000001)  # the smallest Oracle allows
    assert sample_percent(30_000) == pytest.approx(66.6666, rel=1e-3)
    assert sample_percent(20_001) <= 99.99


def test_quantile_boundaries_are_evenly_spaced_and_never_empty_ranges():
    keys = [(i,) for i in range(100)]
    assert quantile_boundaries(keys, 4) == [(25,), (50,), (75,)]
    assert quantile_boundaries(keys, 1) == [] and quantile_boundaries([], 4) == []
    # many equal keys: repeated boundaries and one equal to the smallest key are dropped
    skewed = [(1,)] * 90 + [(2,)] * 5 + [(3,)] * 5
    assert quantile_boundaries(skewed, 20) == [(2,), (3,)]
    assert quantile_boundaries([(7,)] * 20, 4) == []
    assert quantile_boundaries([(1, "a"), (1, "b"), (2, "a"), (2, "b")], 2) == [(2, "a")]


PLAIN = KeyDialect(quote=lambda n: f'"{n}"', placeholder=lambda n: f":{n}",
                   binary_column=lambda e: e, binary_bind=lambda p: p)
COLLATED = KeyDialect(quote=lambda n: f'"{n}"', placeholder=lambda n: f":{n}",
                      binary_column=lambda e: f'{e} COLLATE "C"', binary_bind=lambda p: p)


def test_the_edge_query_orders_like_the_stream_and_reads_one_row():
    limit = lambda sql, n: f"{sql} LIMIT {n}"  # noqa: E731
    first = build_key_edge_query(qualified_table='"S"."T"', key_columns=["A", "K"],
                                 key_is_text=[False, True], dialect=COLLATED, descending=False,
                                 limit=limit)
    last = build_key_edge_query(qualified_table='"S"."T"', key_columns=["A", "K"],
                                key_is_text=[False, True], dialect=COLLATED, descending=True,
                                limit=limit)
    assert first.sql == 'SELECT "A", "K" FROM "S"."T" ORDER BY "A", "K" COLLATE "C" LIMIT 1'
    assert last.sql == 'SELECT "A", "K" FROM "S"."T" ORDER BY "A" DESC, "K" COLLATE "C" DESC LIMIT 1'
    assert first.params == {}


def test_the_sample_query_aliases_keys_and_orders_the_sample():
    query = build_key_sample_query(
        qualified_table='"S"."T"', key_columns=["K"], key_is_text=[True], dialect=COLLATED,
        sample_clause=" SAMPLE (0.5)", limit=lambda sql, n: f"{sql} LIMIT {n}", row_cap=500,
        select_expressions=['CAST("K" AS TIMESTAMP(6))'])
    assert query.sql == (
        'SELECT "K" FROM (SELECT CAST("K" AS TIMESTAMP(6)) AS "K" FROM "S"."T" SAMPLE (0.5)) '
        'sampled_keys ORDER BY "K" COLLATE "C" LIMIT 500')


async def test_the_base_adapter_does_not_support_planning_reads_but_can_skip_the_index_check():
    from app.core.enums import DatabaseType
    from tests.conftest import MockAdapter

    adapter = MockAdapter(DatabaseType.ORACLE, [])
    assert isinstance(adapter, DatabaseAdapter)
    with pytest.raises(NotImplementedError):
        await adapter.get_key_bounds("S", "T", ["ID"])
    with pytest.raises(NotImplementedError):
        await adapter.sample_key_boundaries("S", "T", ["ID"], 4)
    assert await adapter.explain_uses_index_range("S", "T", ["ID"], KeyInterval()) is None


# -- Oracle --------------------------------------------------------------------------------


class ScriptedCursor:
    """Answers each ``execute`` with the next scripted row list; records every statement."""

    def __init__(self, answers, fail_on=None):
        self.answers = list(answers)
        self.executed = []
        self.rows = []
        self.fail_on = fail_on
        self.arraysize = self.prefetchrows = None
        self.outputtypehandler = None

    async def execute(self, sql, params=None):
        self.executed.append((sql, params))
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("ORA-00942: table or view does not exist")
        self.rows = self.answers.pop(0) if self.answers else []

    async def fetchmany(self, size):
        batch, self.rows = self.rows[:size], self.rows[size:]
        return batch

    async def close(self):
        return None


class Connection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self, name=None):
        return self._cursor


def oracle(infos, answers, *, fetch_rows=None, nls_binary=True, fail_on=None):
    cursor = ScriptedCursor(answers, fail_on)
    fetched = []

    async def fetch(sql, params):
        fetched.append((sql, params))
        if "nls_database_parameters" in sql:
            return QueryResult(rows=[("AL32UTF8",)])
        if "nls_session_parameters" in sql:
            value = "BINARY" if nls_binary else "GERMAN"
            return QueryResult(rows=[("NLS_SORT", value), ("NLS_COMP", value)])
        return QueryResult(rows=list(fetch_rows or []))

    async def column_types(schema, table):
        return infos

    async def abandon():
        return None

    accessor = oracle_data.OracleDataAccessor(
        fetch, StreamHooks(lambda: Connection(cursor), abandon, column_types))
    return accessor, cursor, fetched


async def test_oracle_key_bounds_read_the_first_and_last_key_with_rownum():
    accessor, cursor, _ = oracle([info("ID")], [[(1,)], [(99,)]])
    assert await accessor.get_key_bounds("S", "T", ["ID"]) == ((1,), (99,))
    assert [sql for sql, _ in cursor.executed] == [
        'SELECT * FROM (SELECT "ID" FROM "S"."T" ORDER BY "ID") WHERE ROWNUM <= 1',
        'SELECT * FROM (SELECT "ID" FROM "S"."T" ORDER BY "ID" DESC) WHERE ROWNUM <= 1']
    empty, _, _ = oracle([info("ID")], [[]])
    assert await empty.get_key_bounds("S", "T", ["ID"]) is None


async def test_oracle_text_key_bounds_follow_the_session_collation():
    binary, cursor, _ = oracle([TEXT_K], [[("a",)], [("z",)]])
    await binary.get_key_bounds("S", "T", ["K"])
    assert 'ORDER BY "K")' in cursor.executed[0][0]  # a binary session keeps the plain path
    linguistic, cursor, _ = oracle([TEXT_K], [[("a",)], [("z",)]], nls_binary=False)
    await linguistic.get_key_bounds("S", "T", ["K"])
    assert "NLSSORT(\"K\", 'NLS_SORT=BINARY')" in cursor.executed[0][0]


async def test_oracle_rounds_high_precision_timestamp_keys_in_the_bounds_query():
    stamp = info("TS", LogicalType.TIMESTAMP, "TIMESTAMP(9)")
    accessor, cursor, _ = oracle([stamp], [[(1,)], [(2,)]])
    await accessor.get_key_bounds("S", "T", ["TS"])
    assert 'CAST("TS" AS TIMESTAMP(6))' in cursor.executed[0][0]


async def test_oracle_sample_uses_the_sample_clause_for_big_tables_only():
    sampled = [(i,) for i in range(1000)]
    accessor, cursor, _ = oracle([info("ID")], [sampled])
    boundaries = await accessor.sample_key_boundaries("S", "T", ["ID"], 4, est_rows=10_000_000)
    assert boundaries == [(250,), (500,), (750,)]
    sql = cursor.executed[0][0]
    assert ' SAMPLE (0.200000)' in sql and sql.endswith("WHERE ROWNUM <= 100000")
    assert 'AS "ID"' in sql and "sampled_keys ORDER BY \"ID\"" in sql
    small, cursor, _ = oracle([info("ID")], [sampled])
    await small.sample_key_boundaries("S", "T", ["ID"], 4, est_rows=5_000)
    assert "SAMPLE" not in cursor.executed[0][0]


async def test_oracle_explain_reads_the_plan_and_cleans_up():
    plan = [("SELECT STATEMENT", None), ("SORT", "ORDER BY"), ("TABLE ACCESS", "BY INDEX ROWID"),
            ("INDEX", "RANGE SCAN")]
    accessor, cursor, fetched = oracle(
        [info("ID"), info("V", LogicalType.STRING, "VARCHAR2")], [[], []], fetch_rows=plan)
    used = await accessor.explain_uses_index_range(
        "S", "T", ["ID"], KeyInterval((10,), (20,)), columns=["ID", "V"])
    assert used is True
    statement, params = cursor.executed[0]
    assert statement.startswith("EXPLAIN PLAN SET STATEMENT_ID = 'mvfd")
    assert statement.endswith(
        'FOR SELECT "ID", "V" FROM "S"."T" WHERE "ID" >= :k0 AND "ID" < :k1 ORDER BY "ID"')
    assert params == {"k0": 10, "k1": 20}
    assert fetched[-1][0].startswith("SELECT operation, options FROM plan_table")
    assert cursor.executed[1][0] == "DELETE FROM plan_table WHERE statement_id = :sid"


async def test_oracle_explain_reports_a_full_scan_and_tolerates_missing_privileges():
    full = [("TABLE ACCESS", "FULL")]
    accessor, _, _ = oracle([info("ID")], [[], []], fetch_rows=full)
    assert await accessor.explain_uses_index_range("S", "T", ["ID"], KeyInterval((1,), (9,))) is False
    denied, _, _ = oracle([info("ID")], [[]], fail_on="EXPLAIN PLAN")
    assert await denied.explain_uses_index_range("S", "T", ["ID"], KeyInterval((1,), (9,))) is None


@pytest.mark.parametrize("steps,expected", [
    ([("INDEX", "RANGE SCAN")], True),
    ([("SORT", "ORDER BY"), ("TABLE ACCESS", "BY INDEX ROWID"), ("INDEX", "RANGE SCAN")], True),
    ([("INDEX", "UNIQUE SCAN")], False),            # a point lookup, not a range
    ([("INDEX", "FULL SCAN")], False),              # whole index
    ([("TABLE ACCESS", "FULL")], False),
    ([("INDEX", "RANGE SCAN"), ("TABLE ACCESS", "FULL")], False),
    ([], False),
])
def test_oracle_plan_check(steps, expected):
    assert oracle_data.plan_uses_index_range(steps) is expected


# -- PostgreSQL ----------------------------------------------------------------------------------


class PgFetch:
    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    async def __call__(self, sql, params):
        self.calls.append((sql, params))
        for fragment, rows in self.answers.items():
            if fragment in sql:
                return QueryResult(rows=list(rows))
        return QueryResult(rows=[])


def postgres(infos, answers):
    fetch = PgFetch(answers)

    async def column_types(schema, table):
        return infos

    async def abandon():
        return None

    accessor = pg_data.PostgreSQLDataAccessor(fetch, StreamHooks(lambda: None, abandon, column_types))
    return accessor, fetch


async def test_postgres_text_key_with_a_linguistic_collation_needs_a_sort():
    accessor, fetch = postgres([TEXT_K, info("N")], {"pg_attribute": [("K", "en_US.utf8")]})
    ordering = await accessor.key_ordering("S", "T", ["K", "N"])
    assert ordering == KeyOrdering(requires_sort=True, reason="collation")
    sql, params = fetch.calls[0]
    assert "pg_collation" in sql and params == {"schema": "S", "table": "T", "columns": ["K"]}


@pytest.mark.parametrize("collation", ["C", "POSIX", "c"])
async def test_postgres_binary_collations_keep_the_index_path(collation):
    accessor, _ = postgres([TEXT_K], {"pg_attribute": [("K", collation)]})
    assert await accessor.key_ordering("S", "T", ["K"]) == KeyOrdering()


async def test_postgres_non_text_keys_never_probe_the_collation():
    accessor, fetch = postgres([info("ID")], {})
    assert await accessor.key_ordering("S", "T", ["ID"]) == KeyOrdering()
    assert fetch.calls == []


async def test_postgres_key_bounds_use_limit_and_the_binary_collation():
    accessor, fetch = postgres([TEXT_K, info("N")], {"ASC": []})
    fetch.answers = {'ORDER BY "K" COLLATE "C", "N" LIMIT 1': [("a", 1)],
                     'ORDER BY "K" COLLATE "C" DESC, "N" DESC LIMIT 1': [("z", 9)]}
    assert await accessor.get_key_bounds("S", "T", ["K", "N"]) == (("a", 1), ("z", 9))
    assert fetch.calls[0][0] == 'SELECT "K", "N" FROM "S"."T" ORDER BY "K" COLLATE "C", "N" LIMIT 1'
    empty, _ = postgres([info("ID")], {})
    assert await empty.get_key_bounds("S", "T", ["ID"]) is None


async def test_postgres_sample_uses_tablesample_system_for_big_tables():
    accessor, fetch = postgres([info("ID")], {"sampled_keys": [(i,) for i in range(100)]})
    assert await accessor.sample_key_boundaries("S", "T", ["ID"], 4, est_rows=50_000_000) == [
        (25,), (50,), (75,)]
    assert " TABLESAMPLE SYSTEM (0.040000)" in fetch.calls[0][0]
    assert fetch.calls[0][0].endswith("ORDER BY \"ID\" LIMIT 100000")
    await accessor.sample_key_boundaries("S", "T", ["ID"], 4, est_rows=100)
    assert "TABLESAMPLE" not in fetch.calls[1][0]


class ExplainCursor:
    def __init__(self, plan, error=None):
        self.plan, self.error = plan, error
        self.executed = []

    async def execute(self, sql, params=None):
        if self.error:
            raise self.error
        self.executed.append((sql, params))

    async def fetchone(self):
        return (self.plan,)

    async def close(self):
        return None


async def test_postgres_explain_reads_the_json_plan_with_client_side_parameters(monkeypatch):
    plan = [{"Plan": {"Node Type": "Index Scan", "Plans": []}}]
    accessor, _ = postgres([info("ID"), info("V", LogicalType.STRING, "VARCHAR")], {})
    cursor = ExplainCursor(plan)
    monkeypatch.setattr(accessor, "_explain_cursor", lambda connection: cursor)
    assert await accessor.explain_uses_index_range(
        "S", "T", ["ID"], KeyInterval((1,), (9,)), columns=["ID", "V"]) is True
    sql, params = cursor.executed[0]
    assert sql == ('EXPLAIN (FORMAT JSON) SELECT "ID", "V" FROM "S"."T" '
                   'WHERE "ID" >= %(k0)s AND "ID" < %(k1)s ORDER BY "ID"')
    assert params == {"k0": 1, "k1": 9}


async def test_postgres_explain_is_unknown_when_it_cannot_run(monkeypatch):
    accessor, _ = postgres([info("ID")], {})
    monkeypatch.setattr(accessor, "_explain_cursor",
                        lambda connection: ExplainCursor(None, RuntimeError("denied")))
    assert await accessor.explain_uses_index_range("S", "T", ["ID"], KeyInterval((1,), (9,))) is None


@pytest.mark.parametrize("plan,expected", [
    ([{"Plan": {"Node Type": "Index Scan"}}], True),
    ([{"Plan": {"Node Type": "Index Only Scan"}}], True),
    ([{"Plan": {"Node Type": "Sort", "Plans": [{"Node Type": "Bitmap Heap Scan", "Plans": [
        {"Node Type": "Bitmap Index Scan"}]}]}}], True),
    ([{"Plan": {"Node Type": "Append", "Plans": [{"Node Type": "Index Scan"},
                                                   {"Node Type": "Index Scan"}]}}], True),
    ([{"Plan": {"Node Type": "Seq Scan"}}], False),
    ([{"Plan": {"Node Type": "Gather", "Plans": [{"Node Type": "Parallel Seq Scan"}]}}], False),
    ([{"Plan": {"Node Type": "Append", "Plans": [{"Node Type": "Index Scan"},
                                                   {"Node Type": "Seq Scan"}]}}], False),
    ([], False),
])
def test_postgres_plan_check(plan, expected):
    assert pg_data.plan_uses_index_range(plan) is expected
