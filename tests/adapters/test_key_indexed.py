"""Is the comparison key served by a usable index? Catalog rows to a verdict, per engine."""

from __future__ import annotations

import pytest

from app.adapters._key_index import key_served_by_index, oracle_key_indexed
from app.core.enums import DatabaseType
from tests.adapters.test_key_stream_sql import info
from tests.adapters.test_partition_support import oracle, postgres

VALID, UNUSABLE, NA = "VALID", "UNUSABLE", "N/A"


def row(column, *, name="PK_T", index="PK_T_IX", kind="NORMAL", status=VALID, unusable=0):
    return (name, "S", index, kind, status, unusable, column)


# -- Oracle: enabled constraint -> its index -> status and leading columns -----------------


@pytest.mark.parametrize(("rows", "key", "expected"), [
    ([row("ID")], ["ID"], True),
    ([row("ID", kind="IOT - TOP")], ["ID"], True),  # an index-organised table's own index
    ([row("A"), row("B")], ["A", "B"], True),
    ([row("A"), row("B"), row("C")], ["A", "B"], True),  # a longer index still serves the key
    ([row("B"), row("A")], ["A", "B"], False),  # same columns, other order
    ([row("B"), row("A")], ["A"], False),  # the key must be the leading column
    ([row("ID", status=UNUSABLE)], ["ID"], False),
    ([row("ID", status=NA, unusable=0)], ["ID"], True),  # partitioned, every partition usable
    ([row("ID", status=NA, unusable=2)], ["ID"], False),  # partitioned, a partition is unusable
    ([row("ID", kind="NORMAL/REV")], ["ID"], False),  # reverse-key cannot serve an ordered read
    ([row("ID", kind="FUNCTION-BASED NORMAL")], ["ID"], False),
    ([], ["ID"], False),  # disabled, or RELY DISABLE NOVALIDATE: no enabled constraint with an index
])
def test_oracle_key_is_indexed_only_by_an_enabled_constraint_with_a_usable_leading_index(
    rows, key, expected
):
    assert oracle_key_indexed(key, rows) is expected


def test_oracle_any_one_usable_constraint_index_is_enough():
    rows = [row("ID", name="PK_T", index="PK_IX", status=UNUSABLE),
            row("ID", name="UQ_T", index="UQ_IX")]
    assert oracle_key_indexed(["ID"], rows) is True
    assert oracle_key_indexed(["ID"], rows[:1]) is False


async def test_oracle_probe_reads_only_enabled_constraints_with_an_index_and_checks_partitions():
    rows = [row("ID")]
    accessor, _cursor, fetched = oracle([info("ID")], [], fetch_rows=rows)
    assert await accessor.key_indexed("S", "T", ["ID"]) is True
    sql, params = fetched[-1]
    assert params == {"owner": "S", "table_name": "T"}
    for fragment in ("all_constraints", "constraint_type IN ('P', 'U')", "c.status = 'ENABLED'",
                     "c.index_name IS NOT NULL", "all_indexes", "all_ind_columns",
                     "all_ind_partitions", "all_ind_subpartitions", "'USABLE'"):
        assert fragment in sql
    assert '"S"."T"' not in sql  # catalog views only, never the table itself


async def test_oracle_probe_says_not_indexed_when_no_constraint_has_an_index():
    accessor, *_ = oracle([info("ID")], [], fetch_rows=[])
    assert await accessor.key_indexed("S", "T", ["ID"]) is False


# -- PostgreSQL: a valid, ready B-tree index starting with the key -------------------------


@pytest.mark.parametrize(("rows", "key", "expected"), [
    ([("7", "ID")], ["ID"], True),
    ([("7", "ID"), ("7", "N")], ["ID"], True),
    ([("7", "N"), ("7", "ID")], ["ID"], False),  # ID is not the leading column
    ([("7", "ID"), ("8", "N")], ["ID", "N"], False),  # two separate indexes are not one
    ([], ["ID"], False),
])
async def test_postgres_key_is_indexed_by_a_btree_index_that_starts_with_it(rows, key, expected):
    accessor, fetch = postgres([info("ID"), info("N")], {"pg_index": rows})
    assert await accessor.key_indexed("S", "T", key) is expected
    sql, params = fetch.calls[0]
    assert params == {"schema": "S", "table": "T"}
    for fragment in ("amname = 'btree'", "indisvalid", "indisready", "indpred IS NULL",
                     "indexprs IS NULL", "indnkeyatts"):
        assert fragment in sql


def test_the_plain_index_rule_ignores_everything_but_the_leading_columns():
    assert key_served_by_index(["A"], [("1", "A"), ("1", "B"), ("2", "B")]) is True
    assert key_served_by_index(["B"], [("1", "A"), ("1", "B")]) is False


async def test_an_adapter_without_the_probe_never_blocks():
    from tests.conftest import MockAdapter

    assert await MockAdapter(DatabaseType.ORACLE, []).is_key_indexed("S", "T", ["K"]) is True
