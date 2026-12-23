"""Opt-in live check: an Oracle source with a non-Unicode character set (JA16SJIS).

Skipped unless MV_DATATYPE_ORACLE_SJIS_CONFIG points at a MigrationConfig YAML whose source is
an Oracle database with a JA16SJIS character set and whose target is a UTF8 PostgreSQL. Like
tests/integration/test_key_streaming.py it creates and drops ``MV_KS_*`` tables in the connected
users' default schemas. All keys use characters Shift-JIS can represent (kanji, hiragana,
half-width katakana, ASCII); characters it cannot convert are real mismatches by design.
"""

from __future__ import annotations

import os
from dataclasses import replace

import pytest

from app.adapters.factory import adapter_factory
from app.comparison.full_data import (
    ColumnSpec,
    KeyedMerger,
    KeyNormalizer,
    OrderViolation,
    build_hashers,
)
from app.core.config import MigrationConfig
from app.core.enums import LogicalType
from tests.integration.test_key_streaming import Case, Live, binary_order

SJIS_ENV = "MV_DATATYPE_ORACLE_SJIS_CONFIG"

TEXT_KEYS = (
    "漢字", "日本語", "東京", "あいう", "ひらがな", "ｱｲｳ", "ﾃｽﾄ", "abc", "ABC", "Z9", "日本abc",
    "ｱa", "カタカナ", "０１２", " 全角", "~",
)
TEXT_CASE = Case("sjis-text", (("K", "VARCHAR2(40)", "VARCHAR(40)"),),
                 tuple((key,) for key in TEXT_KEYS))
NAMES = ("山田太郎", "ﾔﾏﾀﾞ ﾀﾛｳ", "やまだ", "Yamada", "東京都千代田区", "ｱｲｳｴｵ", "漢字 and ASCII", "x")
NUMERIC_CASE = Case(
    "sjis-numeric", (("ID", "NUMBER(10)", "INTEGER"),), tuple((i,) for i in range(len(NAMES))),
    extra_columns=(("NAME", "VARCHAR2(80)", "VARCHAR(80)"),),
    extra_values=tuple((name,) for name in NAMES))


def _config() -> MigrationConfig:
    path = os.environ.get(SJIS_ENV)
    if not path:
        pytest.skip(f"Set {SJIS_ENV} to run the live Shift-JIS checks")
    return MigrationConfig.from_yaml(path)


async def _open(engine: str) -> Live:
    config = _config()
    adapter = adapter_factory.create(config.source if engine == "oracle" else config.target)
    await adapter.connect()
    if engine == "oracle":
        schema = (await adapter.get_database_info()).default_schema
    else:
        schema = (await adapter.execute_query("SELECT current_schema()")).scalar()
    return Live(engine, adapter, schema)


@pytest.fixture
async def pair():
    oracle, postgres = await _open("oracle"), await _open("postgres")
    charset = (await oracle.adapter.execute_query(
        "SELECT value FROM nls_database_parameters WHERE parameter = 'NLS_CHARACTERSET'")).scalar()
    if str(charset).upper() in {"AL32UTF8", "UTF8"}:
        await oracle.adapter.close()
        await postgres.adapter.close()
        pytest.skip(f"the Oracle database uses {charset}, not a non-Unicode character set")
    try:
        yield oracle, postgres
    finally:
        await oracle.adapter.close()
        await postgres.adapter.close()


async def _stream(live: Live, table: str, keys: list[str], columns: list[str]) -> list[tuple]:
    rows: list[tuple] = []
    async for batch in live.adapter.stream_rows_by_key(
        live.schema, table, keys, columns, batch_size=3
    ):
        rows.extend(batch)
    return rows


async def test_text_keys_stream_in_the_same_order_and_merge_without_an_order_violation(pair):
    oracle, postgres = pair
    async with oracle.table(TEXT_CASE) as o, postgres.table(TEXT_CASE) as p:
        ordering = await oracle.adapter.get_key_ordering(oracle.schema, o[0], o[1])
        assert (ordering.requires_sort, ordering.reason) == (True, "national_charset")
        o_rows = await _stream(oracle, o[0], o[1], [o[1][0], o[2]])
        p_rows = await _stream(postgres, p[0], p[1], [p[1][0], p[2]])

    expected = sorted(range(len(TEXT_KEYS)), key=lambda i: binary_order((TEXT_KEYS[i],)))
    assert [tag for _key, tag in o_rows] == [tag for _key, tag in p_rows] == expected
    assert [key for key, _tag in o_rows] == [key for key, _tag in p_rows]
    # the real comparison: merge the two normalised streams, no violation and no mismatch
    normalise = KeyNormalizer([False])
    merger = KeyedMerger()
    try:
        merger.push_source((normalise((key,)), b"") for key, _tag in o_rows)
        merger.push_target((normalise((key,)), b"") for key, _tag in p_rows)
        merger.end_source()
        merger.end_target()
    except OrderViolation as exc:  # pragma: no cover - the failure this test exists to catch
        pytest.fail(str(exc))
    assert merger.counts.matched == len(TEXT_KEYS) and merger.counts.mismatches == 0


async def test_numeric_keys_with_japanese_columns_hash_equal_on_both_sides(pair):
    oracle, postgres = pair
    async with oracle.table(NUMERIC_CASE) as o, postgres.table(NUMERIC_CASE) as p:
        name = oracle.name("NAME"), postgres.name("NAME")
        o_rows = await _stream(oracle, o[0], o[1], [o[1][0], name[0]])
        p_rows = await _stream(postgres, p[0], p[1], [p[1][0], name[1]])
    spec = ColumnSpec("NAME", LogicalType.STRING)
    source_hasher, target_hasher = build_hashers([spec], [replace(spec, name="name")])
    assert [key for key, _ in o_rows] == [key for key, _ in p_rows] == list(range(len(NAMES)))
    o_hashes = source_hasher.hash_batch([(value,) for _key, value in o_rows])
    p_hashes = target_hasher.hash_batch([(value,) for _key, value in p_rows])
    assert o_hashes == p_hashes
    assert [value for _key, value in o_rows] == list(NAMES)  # exact round trip, not just equal
