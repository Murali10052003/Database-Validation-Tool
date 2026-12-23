"""Key health: which tables run, warn or are blocked when a key has no usable index."""

from __future__ import annotations

import pytest

from app.core.enums import DatabaseType
from app.validators import _key_health as kh

NAMES = ("Oracle", "PostgreSQL")
THRESHOLD = 10_000_000


def assess(source=True, target=True, rows=1_000, **kwargs):
    return kh.assess_key("HR.ORDERS", ("ORDER_ID",), source, target, rows,
                         kwargs.pop("threshold", THRESHOLD), NAMES)


@pytest.mark.parametrize("rows", [0, 1_000, 500_000_000, None])
def test_an_indexed_key_is_ok_at_any_size_even_when_the_size_is_unknown(rows):
    health = assess(rows=rows)
    assert (health.level, health.reason, health.unindexed_in) == ("ok", None, ())
    assert not health.unindexed


@pytest.mark.parametrize(("rows", "level"), [
    (1_000, "warning"),
    (THRESHOLD, "warning"),  # "over" the threshold means strictly more
    (THRESHOLD + 1, "blocked"),
    (None, "blocked"),  # an unknown size counts as large
])
def test_a_missing_index_warns_up_to_the_threshold_and_blocks_above_it(rows, level):
    assert assess(source=False, rows=rows).level == level


def test_a_threshold_of_zero_blocks_every_unindexed_table_with_rows():
    assert assess(source=False, rows=1, threshold=0).level == "blocked"
    assert assess(source=False, rows=0, threshold=0).level == "warning"


def test_the_side_without_an_index_is_named():
    only_source = assess(source=False, rows=THRESHOLD + 1)
    assert only_source.unindexed_in == ("Oracle",)
    assert (only_source.indexed_source, only_source.indexed_target) == (False, True)
    only_target = assess(target=False, rows=THRESHOLD + 1)
    assert only_target.unindexed_in == ("PostgreSQL",)
    assert (only_target.indexed_source, only_target.indexed_target) == (True, False)
    both = assess(source=False, target=False, rows=THRESHOLD + 1)
    assert both.unindexed_in == ("Oracle", "PostgreSQL")


def test_messages_say_why_in_plain_words_with_counts_and_names_only():
    blocked = assess(source=False, rows=THRESHOLD + 1)
    assert blocked.reason == "over 10,000,000 rows and the key has no index in Oracle"
    assert kh.skipped_message(blocked) == (
        "Not compared: over 10,000,000 rows and the key has no index in Oracle. "
        "Allow it to compare with a full-table sort.")
    unknown = assess(target=False, rows=None)
    assert kh.skipped_message(unknown) == (
        "Not compared: the number of rows is unknown and the key has no index in PostgreSQL. "
        "Allow it to compare with a full-table sort.")
    both = assess(source=False, target=False, rows=THRESHOLD + 1)
    assert "no index in Oracle and PostgreSQL" in both.reason


def test_the_result_note_names_the_key_and_the_side():
    assert kh.run_note(assess(source=False)) == (
        "ORDER_ID has no usable index in Oracle; the database read the whole table and sorted "
        "it. This can be slow and needs TEMP space.")
    composite = kh.assess_key("HR.T", ("A", "B"), True, False, 10, THRESHOLD, NAMES)
    assert kh.run_note(composite).startswith("A, B have no usable index in PostgreSQL;")


def test_the_estimate_message_depends_on_blocked_allowed_and_size():
    blocked = assess(source=False, rows=20_000_000)
    assert kh.estimate_message(blocked, allowed=False) == (
        "Blocked: over 10,000,000 rows and the key has no index in Oracle. It is not compared "
        "unless you allow a full-table sort.")
    allowed = kh.estimate_message(blocked, allowed=True)
    assert allowed == "No index on the key in Oracle, so it takes longer than usual."


def test_engine_names_fall_back_to_source_and_target_for_one_engine():
    assert kh.engine_names(DatabaseType.ORACLE, DatabaseType.AZURE_POSTGRESQL) == NAMES
    assert kh.engine_names(DatabaseType.ORACLE, DatabaseType.ORACLE) == ("source", "target")


def test_the_allow_list_matches_schema_table_case_insensitively():
    assert kh.is_allowed(["hr.orders"], "HR.ORDERS") and kh.is_allowed(["HR.Orders"], "hr.orders")
    assert not kh.is_allowed(["HR.OTHER"], "HR.ORDERS") and not kh.is_allowed([], "HR.ORDERS")


async def test_a_failing_probe_counts_as_indexed_and_never_blocks():
    class Side:
        def __init__(self, answer):
            self.answer = answer

        async def is_key_indexed(self, schema, table, columns):
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

    class Key:
        source_columns, target_columns = ("ID",), ("id",)

    class Table:
        name = "T"

    class Plan:
        schema, target_schema, target_name, table, key = "HR", "hr", "t", Table(), Key()

    class Ctx:
        source_type, target_type = DatabaseType.ORACLE, DatabaseType.AZURE_POSTGRESQL
        source_adapter, target_adapter = Side(RuntimeError("no privilege")), Side(False)

    assert await kh.probe_key_indexed(Ctx(), Plan()) == (True, False)
    health = await kh.key_health(Ctx(), Plan(), 20_000_000, THRESHOLD)
    assert health.level == "blocked" and health.unindexed_in == ("PostgreSQL",)
