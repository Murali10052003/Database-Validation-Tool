"""Live checks of the partition-planning reads (skipped without MV_DATATYPE_* configs).

Creates and drops ``MV_KS_*`` tables in the connected user's schema, like test_key_streaming.
"""

from __future__ import annotations

import contextlib
import uuid

import pytest

from app.adapters._key_stream import KeyInterval
from tests.integration.test_key_streaming import Case, _open


@pytest.fixture(params=["oracle", "postgres"])
async def live(request):
    from tests.integration import test_key_streaming as base

    session = await base._open(request.param)
    try:
        yield session
    finally:
        await session.adapter.close()


def numbers(count: int) -> Case:
    return Case("planning", (("K", "NUMBER(10)", "INTEGER"),), tuple((i,) for i in range(count)))


async def test_key_bounds_are_the_smallest_and_largest_key(live):
    async with live.table(numbers(2000)) as (table, keys, _tag):
        bounds = await live.adapter.get_key_bounds(live.schema, table, keys)
        assert [int(v) for v in bounds[0]] == [0] and [int(v) for v in bounds[1]] == [1999]


async def test_an_empty_table_has_no_bounds(live):
    async with live.table(numbers(1)) as (table, keys, _tag):
        await live.execute(f'DELETE FROM "{live.schema}"."{table}"')
        if live.engine == "oracle":
            await live.execute("COMMIT")
        assert await live.adapter.get_key_bounds(live.schema, table, keys) is None


async def test_sampled_boundaries_are_increasing_keys_of_the_table(live):
    async with live.table(numbers(5000)) as (table, keys, _tag):
        boundaries = await live.adapter.sample_key_boundaries(
            live.schema, table, keys, 8, est_rows=10_000_000)
        values = [int(b[0]) for b in boundaries]
        assert values == sorted(set(values)) and 0 < len(values) <= 7
        assert all(0 < v < 5000 for v in values)


async def test_a_primary_key_range_uses_an_index_range_scan(live):
    big = Case("planning_big", (("K", "NUMBER(10)", "INTEGER"),),
               tuple((i,) for i in range(20000)))
    async with live.table(big) as (table, keys, _tag):
        if live.engine == "oracle":
            await live.execute(
                f"BEGIN DBMS_STATS.GATHER_TABLE_STATS('{live.schema}', '{table}'); END;")
        else:
            await live.execute(f'ANALYZE "{live.schema}"."{table}"')
        verdict = await live.adapter.explain_uses_index_range(
            live.schema, table, keys, KeyInterval((100,), (200,)))
        assert verdict is True


async def test_a_text_key_reports_whether_its_order_needs_a_sort():
    postgres = await _open("postgres")
    try:
        table = postgres.name(f"MV_KS_{uuid.uuid4().hex[:8]}".upper())
        await postgres.execute(f'CREATE TABLE "{postgres.schema}"."{table}" '
                               '("k" VARCHAR(20) PRIMARY KEY, "c" VARCHAR(20) COLLATE "C")')
        try:
            default = await postgres.adapter.get_key_ordering(postgres.schema, table, ["k"])
            assert default.requires_sort == (default.reason == "collation")
        finally:
            with contextlib.suppress(Exception):
                await postgres.execute(f'DROP TABLE "{postgres.schema}"."{table}"')
        binary = postgres.name(f"MV_KS_{uuid.uuid4().hex[:8]}".upper())
        await postgres.execute(f'CREATE TABLE "{postgres.schema}"."{binary}" '
                               '("k" VARCHAR(20) COLLATE "C" PRIMARY KEY)')
        try:
            ordering = await postgres.adapter.get_key_ordering(postgres.schema, binary, ["k"])
            assert ordering.requires_sort is False
        finally:
            with contextlib.suppress(Exception):
                await postgres.execute(f'DROP TABLE "{postgres.schema}"."{binary}"')
    finally:
        await postgres.adapter.close()
