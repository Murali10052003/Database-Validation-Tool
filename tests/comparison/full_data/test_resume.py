"""Pure helpers of resuming: value codec, plan hash, checkpoint rows."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from app.comparison.full_data.encoding import EncodingRules
from app.comparison.full_data.resume import (
    TABLE_META,
    PartitionCheckpoint,
    UnencodableValue,
    config_hash,
    decode_tuple,
    encode_tuple,
    encode_value,
    plan_hash,
    reusable,
)
from app.core.config import FullCompareConfig

VALUES = (
    None, "x", "", True, False, 0, -7, 2**70, Decimal("12345678901234567890.1234567891"),
    Decimal("1.50"), 1.5, float("inf"), datetime(2024, 1, 2, 3, 4, 5, 123456),
    datetime(2024, 1, 2, tzinfo=UTC), date(2024, 2, 29), time(1, 2, 3, 4),
    timedelta(days=3, seconds=4, microseconds=5), b"\x00\xff", UUID(int=7),
)


def test_every_key_value_type_round_trips_exactly():
    decoded = decode_tuple(json.loads(json.dumps(encode_tuple(VALUES))))
    assert decoded == VALUES
    assert [type(v) for v in decoded] == [type(v) for v in VALUES]  # True is not 1, Decimal not int


def test_a_38_digit_integer_survives_without_rounding():
    big = 12345678901234567890123456789012345678
    assert decode_tuple(json.loads(json.dumps(encode_tuple((big,))))) == (big,)


def test_an_unknown_type_is_refused_instead_of_guessed():
    with pytest.raises(UnencodableValue):
        encode_value(object())


def plan(**kw):
    values = dict(
        full_compare=FullCompareConfig(), source_table="HR.T", target_table="hr.t",
        source_key=["ID"], target_key=["id"], source_columns=["A"], target_columns=["a"],
        omitted=[], encoding_version="FDV-ENC v2", rules={"x": 1},
        boundaries=[(None, (10,)), ((10,), None)])
    values.update(kw)
    return plan_hash(**values)


def test_the_plan_hash_is_stable_and_sees_every_input():
    assert plan() == plan() and len(plan()) == 64
    changed = [
        plan(source_table="HR.U"), plan(target_table="hr.u"), plan(source_key=["ID", "X"]),
        plan(target_columns=["a", "b"]), plan(omitted=["C"]), plan(encoding_version="FDV-ENC v3"),
        plan(rules={"x": 2}), plan(boundaries=[(None, (11,)), ((11,), None)]),
        plan(boundaries=[(None, None)]),
        plan(full_compare=FullCompareConfig(timestamp_precision=3)),
        plan(full_compare=FullCompareConfig(max_rows_per_table=5)),
        plan(full_compare=FullCompareConfig(unicode_nfc=True)),
        plan(rules=EncodingRules().as_dict()), plan(rules=EncodingRules(unicode_nfc=True).as_dict()),
    ]
    assert len({plan(), *changed}) == len(changed) + 1
    assert EncodingRules().as_dict() != EncodingRules(unicode_nfc=True).as_dict()


def test_settings_that_do_not_change_the_result_do_not_change_the_hash():
    tuned = FullCompareConfig(batch_size=5, drill_down_limit=3, queue_batches=1)
    assert plan(full_compare=tuned) == plan()
    assert config_hash(tuned) == config_hash(FullCompareConfig())
    assert config_hash(FullCompareConfig(fixed_string_rtrim=False)) != config_hash(
        FullCompareConfig())
    assert config_hash(FullCompareConfig(unicode_nfc=True)) != config_hash(FullCompareConfig())


def test_a_checkpoint_survives_the_catalog_row_form():
    cp = PartitionCheckpoint(
        partition_no=2, low=(10,), high=(Decimal("20.5"),), status="completed",
        counts={"source_rows": 5, "matched": 4, "changed": 1}, notes=["n"], attempts=2,
        keys_written=1, keys_truncated=True, truncation_reason="max_keys",
        samples={"changed": [[11]]}, pending_changed=[((11,), ("11",), (11,))],
        mismatch_file="run/t/partition-0002.jsonl", plan_hash="h")
    row = cp.to_row()
    assert row["last_key"] is None and set(row) >= {"low", "high", "counters_json", "plan_hash"}
    restored = PartitionCheckpoint.from_row(row)
    assert restored == cp


def test_changed_rows_that_cannot_be_encoded_are_dropped_and_flagged():
    cp = PartitionCheckpoint(partition_no=0, status="completed", pending_changed=[
        ((1,), (1,), (1,)), ((2,), (object(),), (2,))])
    restored = PartitionCheckpoint.from_row(cp.to_row())
    assert restored.pending_changed == [((1,), (1,), (1,))] and restored.pending_lost


def test_a_checkpoint_with_a_removed_third_changed_row_field_still_loads():
    row = PartitionCheckpoint(partition_no=-1, status="completed").to_row()
    counters = json.loads(row["counters_json"])
    counters["changed_rows"] = [[[7], ["NAME"], {"NAME": "other"}], [[8], ["AMT"]]]
    row["counters_json"] = json.dumps(counters)
    assert PartitionCheckpoint.from_row(row).changed_rows == [([7], ["NAME"]), ([8], ["AMT"])]


def test_old_reports_and_configs_with_removed_text_damage_fields_still_load():
    from app.models.result import FullCompareDetail, ProblemRow

    row = ProblemRow.model_validate(
        {"key": [1], "problem": "changed", "columns": ["N"], "text_damage": {"N": "other"}})
    assert row.columns == ["N"] and "text_damage" not in row.model_dump()
    detail = FullCompareDetail.model_validate(
        {"encoding_version": "FDV-ENC v3", "changed_column_labels": {"N": {"other": 1}}})
    assert "changed_column_labels" not in detail.model_dump()
    config = FullCompareConfig.model_validate({"text_checks": {"sjis_variants_equal": True}})
    assert config == FullCompareConfig()


def test_a_checkpoint_of_another_version_is_refused():
    row = PartitionCheckpoint(partition_no=0, status="completed").to_row()
    row["counters_json"] = json.dumps({"version": 99})
    with pytest.raises(ValueError):
        PartitionCheckpoint.from_row(row)


def test_only_completed_ranges_are_reusable_and_the_table_row_is_not_a_range():
    rows = {0: PartitionCheckpoint(0, status="completed"), 1: PartitionCheckpoint(1, status="failed"),
            2: PartitionCheckpoint(2), TABLE_META: PartitionCheckpoint(TABLE_META, status="completed")}
    assert list(reusable(rows)) == [0]
