"""Column drill-down in the validator: names of differing columns for the first changed rows."""

from __future__ import annotations

import contextlib
import json

from app.core.enums import LogicalType, ValidationStatus
from app.core.exceptions import QueryError
from tests.validators import test_full_data_compare as base
from tests.validators.full_data_fakes import (
    AMT,
    DOC,
    ID,
    NAME,
    Col,
    sample_rows,
)

S = ValidationStatus
T = LogicalType
make = base.make  # the shared fixture (aliased, not redefined)
detail = base.detail


def changed_target(source, changes):
    """Target rows equal to the source except for ``{id: {column: new value}}``."""
    return [{**row, **changes.get(row["ID"], {})} for row in source]


def records(tmp_path):
    files = list((tmp_path / "reports" / "mismatches").rglob("*.jsonl"))
    assert len(files) == 1
    return [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]


NFC, NFD = "caf\u00e9", "cafe\u0301"


async def test_a_unicode_normalisation_difference_is_named_by_default(make, tmp_path):
    source = [{**row, "NAME": NFC} for row in sample_rows(6)]
    case = make(source, changed_target(source, {3: {"NAME": NFD}}), run_id="c3" * 6)
    result = await case.one()
    d = detail(result)
    assert result.status == S.FAIL and d.changed == 1 and d.matched == 5
    assert d.normalisation["unicode_nfc"] is False
    assert d.changed_column_counts == {"NAME": 1}
    named = [r for r in records(tmp_path) if r["kind"] == "changed_columns"]
    assert [(r["key"], r["differing_columns"]) for r in named] == [([3], ["NAME"])]


async def test_unicode_nfc_makes_the_same_difference_equal_and_the_drill_down_agrees(
    make, tmp_path
):
    source = [{**row, "NAME": NFC} for row in sample_rows(6)]
    case = make(source, changed_target(source, {3: {"NAME": NFD}, 4: {"NAME": "other"}}),
                run_id="c4" * 6, unicode_nfc=True)
    d = detail(await case.one())
    # only the real difference is reported, by the hash and by the column drill-down alike
    assert d.changed == 1 and d.matched == 5 and d.normalisation["unicode_nfc"] is True
    assert d.changed_column_counts == {"NAME": 1}
    named = [r for r in records(tmp_path) if r["kind"] == "changed_columns"]
    assert [r["key"] for r in named] == [[4]]


async def test_keys_are_never_unicode_normalised(make):
    rows = [{"ID": NFC, "NAME": "a", "AMT": 1}]
    target = [{"ID": NFD, "NAME": "a", "AMT": 1}]
    string_id = Col("ID", T.STRING, "VARCHAR2(20)", nullable=False)
    for nfc in (False, True):
        case = make(rows, target, columns=(string_id, NAME, AMT), unicode_nfc=nfc)
        d = detail(await case.one())
        assert (d.missing_in_target, d.extra_in_target, d.matched) == (1, 1, 0), nfc


async def test_the_differing_columns_of_changed_rows_are_named_counted_and_logged(make, tmp_path):
    source = sample_rows(20)
    target = changed_target(source, {1: {"NAME": "other"}, 2: {"AMT": 999},
                                     3: {"NAME": "x", "AMT": 5}})
    case = make(source, target, run_id="e" * 12, batch_size=6)
    result = await case.one()
    d = detail(result)
    assert result.status == S.FAIL and d.changed == 3
    assert d.changed_column_counts == {"AMT": 2, "NAME": 2} and d.drill_down_rows == 3
    by_key = {r["key"][0]: r for r in records(tmp_path) if r["kind"] == "changed_columns"}
    assert by_key[1]["differing_columns"] == ["NAME"]
    assert by_key[2]["differing_columns"] == ["AMT"]
    assert by_key[3]["differing_columns"] == ["NAME", "AMT"]
    assert all(set(r) == {"kind", "key", "partition", "differing_columns"} for r in by_key.values())
    changed = [r for r in records(tmp_path) if r["kind"] == "changed"]
    assert all(set(r) == {"kind", "key", "partition"} for r in changed)
    assert d.sample_keys["changed"] == [[1], [2], [3]]
    assert d.keys_written == 3 and d.notes == []  # changed_columns records are not counted


async def test_the_rows_are_fetched_by_key_from_both_sides_once_with_the_compared_columns(make):
    source = sample_rows(10)
    case = make(source, changed_target(source, {4: {"NAME": "z"}, 7: {"AMT": 1}}))
    await case.one()
    assert len(case.source.lookup_calls) == len(case.target.lookup_calls) == 1
    call = case.source.lookup_calls[0]
    assert [list(k) for k in call["keys"]] == [[4], [7]]
    assert call["columns"] == ["ID", "NAME", "AMT"]  # keys first, then the compared columns
    assert case.target.lookup_calls[0]["columns"] == ["id", "name", "amt"]


async def test_only_the_first_drill_down_limit_changed_rows_are_drilled(make, tmp_path):
    source = sample_rows(30)
    target = changed_target(source, {i: {"NAME": "other"} for i in range(1, 11)})
    case = make(source, target, run_id="f" * 12, drill_down_limit=3, batch_size=4)
    d = detail(await case.one())
    assert d.changed == 10 and d.drill_down_rows == 3 and d.changed_column_counts == {"NAME": 3}
    assert [list(k) for k in case.source.lookup_calls[0]["keys"]] == [[1], [2], [3]]
    rows = records(tmp_path)
    changed = [r for r in rows if r["kind"] == "changed"]
    assert len(changed) == 10  # every changed key is logged ...
    named = [r for r in rows if r["kind"] == "changed_columns"]
    assert sorted(r["key"][0] for r in named) == [1, 2, 3]  # ... only 3 get a names record
    assert d.keys_written == 10 and d.notes == []


async def test_a_zero_limit_turns_the_drill_down_off(make, tmp_path):
    source = sample_rows(10)
    case = make(source, changed_target(source, {2: {"NAME": "z"}}), run_id="a1" * 6,
                drill_down_limit=0)
    d = detail(await case.one())
    assert d.changed == 1 and d.changed_column_counts == {} and d.drill_down_rows == 0
    assert case.source.lookup_calls == [] and case.target.lookup_calls == []
    assert [r["kind"] for r in records(tmp_path)] == ["changed"]


async def test_tables_without_changed_rows_never_look_anything_up(make):
    case = make(sample_rows(10), sample_rows(8))
    d = detail(await case.one())
    assert d.missing_in_target == 2 and case.source.lookup_calls == []
    assert case.target.lookup_calls == []


async def test_a_row_that_vanished_or_changed_back_is_not_counted_as_drilled(make, tmp_path):
    source = sample_rows(10)
    target = changed_target(source, {1: {"NAME": "a"}, 2: {"NAME": "b"}, 3: {"NAME": "c"}})
    case = make(source, target, run_id="b2" * 6,
                target_kw={"vanished": {(2,)},  # gone when fetched
                           "lookup_overrides": {(3,): {"name": source[2]["NAME"]}}})  # reverted
    d = detail(await case.one())
    assert d.changed == 3 and d.drill_down_rows == 1 and d.changed_column_counts == {"NAME": 1}
    assert d.notes == ["1 changed row(s) were equal when re-read (concurrent writes?)"]
    rows = records(tmp_path)
    assert sorted(r["key"][0] for r in rows if r["kind"] == "changed") == [1, 2, 3]
    named = {r["key"][0]: r for r in rows if r["kind"] == "changed_columns"}
    assert named[1]["differing_columns"] == ["NAME"]
    assert named[3]["differing_columns"] == [] and 2 not in named  # vanished: no record


async def test_a_failed_lookup_keeps_the_keys_adds_a_note_and_never_fails_the_table(
    make, tmp_path
):
    class Driver(Exception):
        sqlstate = "42P01"

    error = QueryError('relation "SECRET_TABLE" does not exist')
    error.__cause__ = Driver("x")
    source = sample_rows(10)
    case = make(source, changed_target(source, {1: {"NAME": "z"}, 2: {"AMT": 0}}),
                run_id="c3" * 6, target_kw={"lookup_error": error})
    result = await case.one()
    d = detail(result)
    assert result.status == S.FAIL and d.changed == 2 and d.complete
    assert d.notes == ["column drill-down failed (QueryError: SQLSTATE 42P01)"]
    assert d.changed_column_counts == {} and d.sample_keys["changed"] == [[1], [2]]
    assert all(r["kind"] == "changed" for r in records(tmp_path))
    assert "SECRET" not in result.model_dump_json() and "column drill-down failed" in result.message


async def test_a_database_without_a_lookup_adds_a_note(make):
    source = sample_rows(5)
    case = make(source, changed_target(source, {1: {"NAME": "z"}}))

    async def missing(*args, **kwargs):
        raise NotImplementedError

    case.target.fetch_rows_by_keys = missing
    d = detail(await case.one())
    assert d.changed == 1 and d.notes == ["column drill-down is not supported by this database pair"]


async def test_no_drill_down_runs_after_a_failed_stream_and_the_keys_are_still_logged(
    make, tmp_path
):
    source = sample_rows(20)
    case = make(source, changed_target(source, {1: {"NAME": "z"}}), run_id="d4" * 6, batch_size=4,
                target_kw={"fail_after_batches": 2})
    result = await case.one()
    d = detail(result)
    assert result.status == S.FAIL and d.changed == 1 and not d.complete
    assert case.source.lookup_calls == [] and d.notes == []
    assert d.sample_keys["changed"] == [[1]] and records(tmp_path)[0]["key"] == [1]


async def test_cancelling_keeps_every_changed_key_already_found(make, tmp_path):
    import asyncio

    source = sample_rows(40)
    case = make(source, changed_target(source, {1: {"NAME": "z"}}), run_id="e5" * 6,
                batch_size=4, source_kw={"block_after_batches": 3})
    task = asyncio.create_task(case.run())
    await asyncio.wait_for(case.source.blocked.wait(), 5)
    await asyncio.sleep(0.05)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    partial = case.persisted[-1].full_compare
    assert partial.cancelled and partial.changed == 1
    assert partial.sample_keys["changed"] == [[1]]
    assert [(r["kind"], r["key"]) for r in records(tmp_path)] == [("changed", [1])]
    assert case.source.lookup_calls == []


async def test_the_changed_key_is_in_the_file_before_the_drill_down_runs(make, tmp_path):
    """A crash during the lookup (even a BaseException) must not lose the changed keys."""

    class Crash(BaseException):
        pass

    source = sample_rows(10)
    case = make(source, changed_target(source, {2: {"NAME": "z"}, 4: {"AMT": 7}}),
                run_id="a7" * 6, target_kw={"lookup_error": Crash()})
    try:
        await case.one()
    except BaseException as exc:  # noqa: BLE001 - the simulated hard crash
        assert isinstance(exc, Crash)
    assert [(r["kind"], r["key"][0]) for r in records(tmp_path)] == [
        ("changed", 2), ("changed", 4)]


async def test_a_cap_filled_by_missing_keys_still_holds_the_first_changed_keys(make, tmp_path):
    source = sample_rows(30, secret=False)
    target = changed_target(source[:6], {1: {"NAME": "z"}, 2: {"NAME": "y"}})  # 24 missing
    case = make(source, target, run_id="b8" * 6, batch_size=4, max_mismatch_keys_per_table=5)
    d = detail(await case.one())
    assert d.changed == 2 and d.missing_in_target == 24 and d.keys_truncated
    rows = records(tmp_path)
    assert [r["key"][0] for r in rows if r["kind"] == "changed"] == [1, 2]
    assert d.keys_written == 5  # 2 changed + 3 missing; the cap counts keys as found
    assert sorted(r["key"][0] for r in rows if r["kind"] == "changed_columns") == [1, 2]


async def test_an_oracle_char_key_is_looked_up_with_the_raw_padded_value(make):
    """CHAR(10) 'A' is stored as 'A         '; a lookup with 'A' would not match it."""
    char = Col("CODE", T.STRING, "CHAR(10)", {"is_fixed_width": True})
    pad = "{:<10}"
    source = [{"CODE": pad.format(c), "NAME": "n"} for c in "ABC"]
    target = [{"code": c, "name": "n" if c != "B" else "other"} for c in "ABC"]
    case = make(source, target, columns=(char, NAME), key=("CODE",))
    # fakes compare lookup keys by equality, like an unpadded VARCHAR bind against CHAR
    d = detail(await case.one())
    assert (d.matched, d.changed, d.missing_in_target, d.extra_in_target) == (2, 1, 0, 0), d.notes
    assert d.changed_column_counts == {"NAME": 1} and d.drill_down_rows == 1
    assert case.source.lookup_calls[0]["keys"] == [(pad.format("B"),)]
    assert case.target.lookup_calls[0]["keys"] == [("B",)]


async def test_row_values_never_reach_the_result_events_or_files_during_a_drill_down(
    make, tmp_path
):
    source = sample_rows(12)
    target = changed_target(source, {5: {"NAME": "SECRET-TARGET-VALUE", "AMT": 987654}})
    case = make(source, target, run_id="f6" * 6)
    result = await case.one()
    files = list((tmp_path / "reports" / "mismatches").rglob("*.jsonl"))
    text = " ".join([result.model_dump_json(), json.dumps(case.events, default=str),
                     *(f.read_text(encoding="utf-8") for f in files)])
    assert "SECRET" not in text and "987654" not in text
    assert detail(result).changed_column_counts == {"AMT": 1, "NAME": 1}


async def test_a_key_only_table_has_nothing_to_drill_into(make):
    rows = [{"ID": i, "DOC": "x"} for i in range(1, 4)]
    case = make(rows, [{"ID": i, "DOC": "y"} for i in range(1, 4)], columns=(ID, DOC))
    d = detail(await case.one())
    assert d.changed == 0 and case.source.lookup_calls == [] and d.drill_down_rows == 0


async def test_columns_with_a_different_driver_type_are_not_reported_as_differences(make):
    """Only the hash decides that a row changed; per column the same encoders then decide."""
    source = [{"ID": i, "NAME": "n", "AMT": i} for i in range(1, 6)]
    target = [{"ID": i, "NAME": "n", "AMT": float(i)} for i in range(1, 6)]
    target[1]["NAME"] = "changed"
    d = detail(await make(source, target, columns=(ID, NAME, AMT)).one())
    assert d.changed == 1 and d.changed_column_counts == {"NAME": 1}


def problems(d):
    return [(r.key, r.problem, r.columns) for r in d.problem_rows]


async def test_problem_rows_list_changed_rows_with_their_columns_then_the_other_problems(make):
    source = sample_rows(20)
    target = changed_target(source, {3: {"NAME": "x", "AMT": 5}, 1: {"NAME": "other"}})
    target = [r for r in target if r["ID"] != 7] + [{"ID": 100, "NAME": "n", "AMT": 1}]
    d = detail(await make(source, target).one())
    assert problems(d) == [([1], "changed", ["NAME"]), ([3], "changed", ["NAME", "AMT"]),
                           ([7], "missing_in_target", []), ([100], "extra_in_target", [])]
    assert d.problem_rows_total == 4


async def test_duplicate_keys_become_problem_rows_without_columns(make):
    source = sample_rows(12)
    d = detail(await make(source, source, target_kw={"duplicate_every": 6}).one())
    assert d.problem_rows and {r.problem for r in d.problem_rows} == {"duplicate_key"}
    assert all(r.columns == [] for r in d.problem_rows)
    assert d.problem_rows_total == d.duplicate_target_keys


async def test_problem_rows_only_hold_the_drilled_changed_rows_in_key_order(make):
    source = sample_rows(30)
    target = changed_target(source, {i: {"NAME": "other"} for i in range(1, 11)})
    d = detail(await make(source, target, drill_down_limit=3, batch_size=4).one())
    assert problems(d) == [([1], "changed", ["NAME"]), ([2], "changed", ["NAME"]),
                           ([3], "changed", ["NAME"])]
    assert d.problem_rows_total == 10


async def test_changed_rows_that_were_equal_when_read_again_are_left_out(make):
    source = sample_rows(10)
    target = changed_target(source, {1: {"NAME": "a"}, 2: {"NAME": "b"}, 3: {"NAME": "c"}})
    case = make(source, target, target_kw={
        "vanished": {(2,)}, "lookup_overrides": {(3,): {"name": source[2]["NAME"]}}})
    d = detail(await case.one())
    assert problems(d) == [([1], "changed", ["NAME"]), ([2], "changed", [])]


async def test_a_failed_drill_down_still_lists_the_changed_keys_without_columns(make):
    source = sample_rows(10)
    case = make(source, changed_target(source, {1: {"NAME": "z"}, 2: {"AMT": 0}}),
                target_kw={"lookup_error": QueryError("boom")})
    d = detail(await case.one())
    assert problems(d) == [([1], "changed", []), ([2], "changed", [])]


async def test_without_a_drill_down_the_changed_samples_are_listed_without_columns(make):
    source = sample_rows(10)
    d = detail(await make(source, changed_target(source, {2: {"NAME": "z"}}),
                          drill_down_limit=0).one())
    assert problems(d) == [([2], "changed", [])]


async def test_the_problem_list_is_capped_and_the_total_stays_exact(make):
    source = sample_rows(1010, secret=False)
    target = changed_target(source[:1005], {i: {"NAME": "other"} for i in range(1, 1006)})
    d = detail(await make(source, target).one())
    assert len(d.problem_rows) == 1000 and d.problem_rows_total == 1010
    assert d.problem_rows[0].key == [1] and d.problem_rows[-1].key == [1000]


async def test_problem_rows_hold_keys_and_column_names_never_values(make):
    source = sample_rows(12)
    target = changed_target(source, {5: {"NAME": "SECRET-TARGET-VALUE", "AMT": 987654}})
    result = await make(source, target[:-1]).one()
    d = detail(result)
    assert d.problem_rows
    dumped = json.dumps([r.model_dump() for r in d.problem_rows])
    assert "SECRET" not in dumped and "987654" not in dumped
    assert "SECRET" not in result.model_dump_json()


async def test_a_clean_table_has_no_problem_rows_in_its_json(make):
    d = detail(await make(sample_rows(5)).one())
    dumped = d.model_dump()
    assert d.problem_rows == [] and "problem_rows" not in dumped
    assert "problem_rows_total" not in dumped

