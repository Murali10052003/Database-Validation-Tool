"""The full-data validator: every Section 14 status, cancellation, row cap, stalls, no values."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field

import pytest

from app.core.enums import ValidationStatus
from app.core.exceptions import QueryError as QueryErrorFor
from app.core.progress import run_progress, run_progress_key
from app.validators import full_data_compare as fdc
from app.validators.base import ValidationContext
from app.validators.full_data_compare import FullDataCompareValidator
from tests.validators.full_data_fakes import (
    AMT,
    DOC,
    ID,
    NAME,
    ORACLE,
    POSTGRES,
    Col,
    StreamingAdapter,
    database_model,
    lowered,
    sample_rows,
    table_model,
)
from tests.validators.full_data_fakes import T as LT
from tests.validators.test_data_validators import _ctx

S = ValidationStatus


@dataclass
class Case:
    ctx: ValidationContext
    source: StreamingAdapter
    target: StreamingAdapter
    persisted: list = field(default_factory=list)
    events: list = field(default_factory=list)

    @property
    def config(self):
        return self.ctx.config.validation.full_compare

    async def run(self):
        return await FullDataCompareValidator().validate(self.ctx)

    async def one(self):
        results = await self.run()
        assert len(results) == 1, [r.check_id for r in results]
        return results[0]


@pytest.fixture
def make(monkeypatch, tmp_path):
    monkeypatch.setenv("MV_REPORT_DIR", str(tmp_path / "reports"))
    monkeypatch.setattr(fdc, "PROGRESS_INTERVAL_SECONDS", 0.0)

    def build(source_rows, target_rows=None, *, columns=(ID, NAME, AMT), target_columns=None,
              key=("ID",), unique=False, run_id=None, source_kw=None, target_kw=None,
              target_key="same", **config) -> Case:
        target_rows = source_rows if target_rows is None else target_rows
        target_columns = target_columns or columns
        source = StreamingAdapter(ORACLE, columns, source_rows, **(source_kw or {}))
        target = StreamingAdapter(
            POSTGRES, [c.renamed(True) for c in target_columns],
            [lowered(r) for r in target_rows], **(target_kw or {}))
        source_model = database_model(ORACLE, "HR", [
            table_model("HR", "T", columns, key, False, unique=unique)])
        target_model = database_model(POSTGRES, "hr", [table_model(
            "hr", "t", target_columns, key if target_key == "same" else target_key, True,
            unique=unique)])
        ctx = _ctx(source, target, source_model, target_model)
        ctx.run_id = run_id
        for name, value in config.items():
            setattr(ctx.config.validation.full_compare, name, value)
        case = Case(ctx, source, target)
        ctx.result_sink = lambda stage, result: case.persisted.append(result)
        monkeypatch.setattr(fdc, "_emit", lambda *a, **k: case.events.append((a, k)))
        return case

    return build


def detail(result):
    return result.full_compare


# -- PASS / FAIL -----------------------------------------------------------------------


async def test_identical_tables_pass_with_exact_counts_and_a_complete_detail(make):
    case = make(sample_rows(25), batch_size=7)
    result = await case.one()
    d = detail(result)
    assert result.status == S.PASS and result.check_id == "full_data_compare:HR.T"
    assert (d.source_rows, d.target_rows, d.matched) == (25, 25, 25)
    assert d.complete and d.rows_verified == 25 and not d.row_cap_hit and not d.cancelled
    assert d.key_columns == ["ID"] and d.key_kind == "primary_key"
    assert d.compared_columns == ["NAME", "AMT"] and d.omitted_columns == []
    assert d.encoding_version == "FDV-ENC v3"
    assert d.normalisation["timestamp_precision"] == 6 and d.normalisation[
        "empty_string_is_null"] is True
    assert d.snapshot_consistent is False and d.workers == 1
    assert [(p.no, p.status, p.rows) for p in d.partitions] == [(0, "completed", 25)]
    assert result.coverage.mode == "full_keyed" and result.coverage.source_rows_fetched == 25
    assert result.coverage.snapshot_consistent is False and not result.differences
    assert case.persisted and case.persisted[0].check_id == result.check_id  # via result_sink


async def test_changed_missing_extra_and_duplicate_rows_fail_with_exact_counters(make):
    source = sample_rows(20)
    target = [dict(r) for r in source if r["ID"] not in (3, 4)]
    target[0]["NAME"] = "different"  # ID 1 changed
    target[1]["AMT"] = 999  # ID 2 changed
    target += [{"ID": 100, "NAME": "x", "AMT": 1}, {"ID": 101, "NAME": "y", "AMT": 2}]
    case = make(source, target, batch_size=5, target_kw={"duplicate_every": 6})
    result = await case.one()
    d = detail(result)
    assert result.status == S.FAIL and result.severity.value == "HIGH"
    assert (d.changed, d.missing_in_target, d.extra_in_target) == (2, 2, 2)
    assert d.duplicate_target_keys > 0 and d.duplicate_source_keys == 0
    assert d.complete is True  # every row was reached: FAIL is about content, not coverage
    assert d.sample_keys["changed"] == [[1], [2]]
    assert d.sample_keys["missing_in_target"] == [[3], [4]]
    assert d.sample_keys["extra_in_target"] == [[100], [101]]
    assert "2 changed" in result.differences and "2 missing in target" in result.differences
    assert "of 20 source rows" in result.message


async def test_values_that_only_differ_by_driver_type_still_match(make):
    source = [{"ID": 1, "NAME": "ab   ", "AMT": 5}, {"ID": 2, "NAME": "", "AMT": None}]
    target = [{"ID": 1, "NAME": "ab", "AMT": 5.0}, {"ID": 2, "NAME": None, "AMT": None}]
    char = Col("NAME", LT.FIXED_STRING, "CHAR(5)", {"is_fixed_width": True})
    case = make(source, target, columns=(ID, char, AMT))
    assert (await case.one()).status == S.PASS


async def test_a_unique_not_null_constraint_is_used_when_there_is_no_primary_key(make):
    case = make(sample_rows(5), unique=True)
    result = await case.one()
    assert result.status == S.PASS and detail(result).key_kind == "unique"


async def test_composite_keys(make):
    key2 = Col("K2", LT.STRING, "VARCHAR2(10)", nullable=False)
    rows = [{"ID": i // 3, "K2": f"k{i % 3}", "NAME": f"n{i}", "AMT": i} for i in range(12)]
    target = [dict(r) for r in rows]
    target[5]["NAME"] = "changed"
    case = make(rows, target, columns=(ID, key2, NAME, AMT), key=("ID", "K2"), batch_size=4)
    d = detail(await case.one())
    assert d.key_columns == ["ID", "K2"] and (d.changed, d.matched) == (1, 11)
    assert d.sample_keys["changed"] == [[1, "k2"]]


async def test_the_streams_get_keys_first_then_the_compared_columns_in_source_order(make):
    case = make(sample_rows(3), batch_size=2)
    await case.one()
    call = case.source.stream_calls[0]
    assert call["keys"] == ["ID"] and call["columns"] == ["ID", "NAME", "AMT"]
    assert (call["schema"], call["table"]) == ("HR", "T")
    assert case.target.stream_calls[0]["columns"] == ["id", "name", "amt"]
    assert case.target.stream_calls[0]["table"] == "t" and call["batch_size"] == 2


# -- WARNING ---------------------------------------------------------------------------


async def test_omitted_lob_columns_give_a_warning_and_are_listed_with_a_reason(make):
    rows = [{**r, "DOC": f"clob-{r['ID']}"} for r in sample_rows(5)]
    target = [{**r, "DOC": "different clob"} for r in rows]
    case = make(rows, target, columns=(ID, NAME, DOC))
    result = await case.one()
    d = detail(result)
    assert result.status == S.WARNING and d.complete and d.matched == 5
    assert d.compared_columns == ["NAME"]
    assert [(c.name, c.reason) for c in d.omitted_columns] == [("DOC", "LOB column excluded (CLOB)")]
    assert result.coverage.omitted_source_columns == ["DOC"]
    assert case.source.stream_calls[0]["columns"] == ["ID", "NAME"]  # never selected


async def test_time_zone_columns_are_compared_as_utc_instants_and_a_shift_is_detected(make):
    from datetime import datetime, timedelta, timezone

    tstz = Col("TSTZ", LT.TIMESTAMP_TZ, "TIMESTAMP(6) WITH TIME ZONE")
    base = datetime(2022, 1, 1, 0, 0, 1)  # what SYS_EXTRACT_UTC / AT TIME ZONE 'UTC' deliver
    rows = [{"ID": i, "TSTZ": base + timedelta(seconds=i)} for i in range(1, 6)]
    same_instant = datetime(2022, 1, 1, 5, 30, 3, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    target = [dict(r) for r in rows]
    target[1] = {"ID": 2, "TSTZ": same_instant}  # 00:00:03 UTC written with an offset
    clean = await make(rows, target, columns=(ID, tstz)).one()
    assert clean.status == S.PASS and detail(clean).compared_columns == ["TSTZ"]
    assert detail(clean).omitted_columns == []

    target[2] = {"ID": 3, "TSTZ": rows[2]["TSTZ"] + timedelta(hours=1)}
    shifted = await make(rows, target, columns=(ID, tstz)).one()
    d = detail(shifted)
    assert shifted.status == S.FAIL and d.changed == 1 and d.matched == 4
    assert d.changed_column_counts == {"TSTZ": 1}


async def test_a_value_that_became_null_is_named_with_its_key_and_two_nulls_are_equal(make):
    rows = [{"ID": i, "NAME": f"n{i}", "AMT": i} for i in range(1, 7)]
    rows[2]["NAME"] = None  # ID 3: NULL in the source ...
    rows[3]["NAME"] = None  # ID 4: NULL on both sides
    target = [dict(r) for r in rows]
    target[1]["NAME"] = None  # ID 2: 'n2' in the source, NULL in the target
    target[2]["NAME"] = "xyz"  # ID 3: ... and a value in the target
    result = await make(rows, target).one()
    d = detail(result)
    assert result.status == S.FAIL and (d.changed, d.matched) == (2, 4)
    assert d.changed_column_counts == {"NAME": 2}
    assert d.null_differences == {"NAME": {"null_in_source": 1, "null_in_target": 1}}
    changed = {tuple(p.key): (p.columns, p.null_changes) for p in d.problem_rows
               if p.problem == "changed"}
    assert changed == {(2,): (["NAME"], {"NAME": "null_in_target"}),
                       (3,): (["NAME"], {"NAME": "null_in_source"})}


async def test_a_different_value_is_not_labelled_as_a_null_difference(make):
    rows = [{"ID": i, "NAME": f"n{i}", "AMT": i} for i in range(1, 4)]
    target = [dict(r) for r in rows]
    target[0]["NAME"] = "other"
    d = detail(await make(rows, target).one())
    assert d.changed == 1 and d.null_differences == {}
    assert d.problem_rows[0].null_changes == {}


async def test_a_column_missing_in_the_target_and_an_unknown_datatype_are_omitted(make):
    odd = Col("ODD", LT.UNKNOWN, "INTERVAL YEAR TO MONTH")
    rows = [{"ID": i, "NAME": "n", "ODD": 1, "GONE": 2} for i in range(1, 4)]
    gone = Col("GONE", LT.INTEGER, "NUMBER")
    case = make(rows, [{k: v for k, v in r.items() if k != "GONE"} for r in rows],
                columns=(ID, NAME, odd, gone),
                target_columns=(ID, NAME, odd))
    d = detail(await case.one())
    reasons = {c.name: c.reason for c in d.omitted_columns}
    assert reasons == {"ODD": "unsupported datatype (INTERVAL YEAR TO MONTH)",
                       "GONE": "column missing in the target"}


async def test_the_row_cap_compares_a_key_ordered_prefix_and_warns(make):
    source = sample_rows(30, secret=False)
    target = [dict(r) for r in source] + [{"ID": 500, "NAME": "x", "AMT": 1}]  # beyond the prefix
    case = make(source, target, batch_size=8, max_rows_per_table=20)
    result = await case.one()
    d = detail(result)
    assert result.status == S.WARNING
    assert d.row_cap_hit and not d.complete and d.rows_verified == 20
    assert (d.source_rows, d.target_rows, d.matched) == (20, 20, 20)
    assert d.extra_in_target == 0 and d.missing_in_target == 0  # the tail is not compared
    assert result.coverage.capped and result.coverage.limit == 20
    assert "row cap reached" in result.message


async def test_a_cap_equal_to_the_table_size_is_not_a_cap_hit(make):
    result = await make(sample_rows(12), batch_size=5, max_rows_per_table=12).one()
    assert result.status == S.PASS and not detail(result).row_cap_hit


async def test_target_rows_buffered_past_the_cap_prefix_are_dropped_not_reported_extra(make):
    source = sample_rows(10, secret=False)
    target = source + [{"ID": 50 + i, "NAME": "x", "AMT": 1} for i in range(40)]
    case = make(source, target, batch_size=10, max_rows_per_table=6, queue_batches=4)
    d = detail(await case.one())
    assert d.row_cap_hit and (d.matched, d.extra_in_target, d.target_rows) == (6, 0, 6)


async def test_mismatches_inside_the_capped_prefix_still_fail(make):
    source = sample_rows(30, secret=False)
    target = [dict(r) for r in source]
    target[2]["NAME"] = "changed"
    result = await make(source, target, batch_size=8, max_rows_per_table=10).one()
    assert result.status == S.FAIL and detail(result).changed == 1 and detail(result).row_cap_hit


# -- ERROR / incomplete ----------------------------------------------------------------


async def test_a_stream_that_goes_backwards_is_an_error_with_no_false_mismatches(make):
    case = make(sample_rows(10), target_kw={"scramble": True}, batch_size=3)
    result = await case.one()
    d = detail(result)
    assert result.status == S.ERROR and d.order_violation and not d.complete
    assert d.failure == "order_violation" and "key order mismatch between engines" in result.error
    assert (d.changed, d.missing_in_target, d.extra_in_target) == (0, 0, 0)
    assert d.partitions[0].status == "failed" and d.partitions[0].error == "order_violation"
    assert case.source.closed == case.source.opened == 1 == case.target.closed


async def test_keys_of_different_types_are_an_error_not_a_mismatch(make):
    target_key = Col("ID", LT.STRING, "VARCHAR(10)", nullable=False)
    rows = [{"ID": i, "NAME": "n", "AMT": 1} for i in range(1, 4)]
    case = make(rows, [{**r, "ID": str(r["ID"])} for r in rows],
                target_columns=(target_key, NAME, AMT))
    result = await case.one()
    assert result.status == S.ERROR and detail(result).failure == "key_type_mismatch"


async def test_a_failure_after_differences_were_found_is_fail_and_incomplete(make):
    source = sample_rows(20, secret=False)
    target = [dict(r) for r in source]
    target[0]["NAME"] = "changed"
    case = make(source, target, batch_size=4,
                target_kw={"fail_after_batches": 2, "error": QueryErrorFor("ORA-03113 lost")})
    result = await case.one()
    d = detail(result)
    assert result.status == S.FAIL and d.changed == 1 and d.complete is False
    assert d.failure == "error" and d.partitions[0].status == "failed"
    assert case.source.closed == case.source.opened and case.target.closed == case.target.opened


async def test_a_driver_failure_without_differences_is_an_error_and_never_echoes_driver_text(make):
    case = make(sample_rows(20), batch_size=4, source_kw={
        "fail_after_batches": 1,
        "error": QueryErrorFor("ORA-00942 table SECRET-NAME-3 does not exist")})
    result = await case.one()
    assert result.status == S.ERROR and result.error == "QueryError: ORA-00942"
    assert "SECRET" not in result.model_dump_json()


async def test_a_failure_on_one_side_is_seen_at_once_not_when_the_other_side_delivers(make):
    """The target fails on its first fetch while the source is still sorting (no first batch)."""
    case = make(sample_rows(20), batch_size=4, first_batch_timeout_seconds=3600,
                stall_timeout_seconds=3600, source_kw={"block_before_first": True},
                target_kw={"fail_after_batches": 0,
                           "error": QueryErrorFor("ORA-00942 table SECRET-NAME-3 missing")})
    started = asyncio.get_running_loop().time()
    result = await asyncio.wait_for(case.one(), 1)
    assert asyncio.get_running_loop().time() - started < 1
    d = detail(result)
    assert result.status == S.ERROR and d.failure == "error"
    assert result.error == "QueryError: ORA-00942" and "SECRET" not in result.model_dump_json()
    assert case.source.opened == case.source.closed == 1  # the stalled source cursor is closed
    assert case.target.opened == case.target.closed == 1


async def test_a_batch_that_arrives_while_the_other_side_waits_is_never_dropped(make):
    """The source is far behind the target; every target batch is still compared in order."""
    source = sample_rows(60, secret=False)
    case = make(source, batch_size=5, queue_batches=2, source_kw={"slow": 0.01})
    result = await case.one()
    assert result.status == S.PASS and detail(result).matched == 60
    assert detail(result).target_rows == 60


async def test_a_postgres_sqlstate_on_a_wrapped_cause_is_reported_without_the_message(make):
    class DriverError(Exception):
        sqlstate = "42P01"

    cause = DriverError('relation "SECRET_TABLE" does not exist')
    error = QueryErrorFor('PostgreSQL query failed: relation "SECRET_TABLE" does not exist')
    error.__cause__ = cause
    case = make(sample_rows(5), batch_size=2, target_kw={"fail_after_batches": 0, "error": error})
    result = await case.one()
    assert result.status == S.ERROR and result.error == "QueryError: SQLSTATE 42P01"
    assert "SECRET" not in result.model_dump_json()


def test_describe_prefers_a_five_character_sqlstate_and_otherwise_falls_back():
    from app.validators.full_data_compare import _describe

    class Coded(Exception):
        def __init__(self, sqlstate):
            super().__init__("row SECRET")
            self.sqlstate = sqlstate

    assert _describe(Coded("23505")) == "Coded: SQLSTATE 23505"
    assert _describe(Coded("bad")) == "Coded: DETAILS_WITHHELD"  # not a 5-character code
    assert _describe(Coded(None)) == "Coded: DETAILS_WITHHELD"
    wrapped = QueryErrorFor("ORA-00942: row SECRET")
    wrapped.__context__ = Coded("42P01")  # found on __context__ as well
    assert _describe(wrapped) == "QueryError: SQLSTATE 42P01"
    assert _describe(QueryErrorFor("ORA-00942: row SECRET")) == "QueryError: ORA-00942"
    loop = ValueError("loop")
    loop.__cause__ = loop
    assert _describe(loop) == "ValueError: DETAILS_WITHHELD"  # a cycle cannot hang it


async def test_a_key_sorted_via_the_national_charset_downgrades_a_pass_to_a_warning(make):
    from app.adapters._key_stream import KeyOrdering

    text_key = Col("CODE", LT.STRING, "VARCHAR2(20)", {"is_text": True}, nullable=False)
    rows = [{"CODE": f"SECRET-KEY-{i}", "NAME": "n", "AMT": i} for i in range(1, 6)]
    case = make(rows, columns=(text_key, NAME, AMT), key=("CODE",))

    async def national(schema, table, key_columns):
        return KeyOrdering(True, "national_charset")

    case.source.get_key_ordering = national
    case.target.get_key_ordering = national  # reported once, not per side
    result = await case.one()
    d = detail(result)
    assert result.status == S.WARNING and d.matched == 5 and d.complete
    assert d.notes == ["text key sorted via national charset; no index-ordered scan"]
    assert result.message.endswith("text key sorted via national charset; no index-ordered scan")
    assert "SECRET-KEY" not in result.model_dump_json()  # never key values


async def test_the_national_charset_note_never_hides_a_failure(make):
    from app.adapters._key_stream import KeyOrdering

    case = make(sample_rows(5), sample_rows(4))

    async def national(schema, table, key_columns):
        return KeyOrdering(True, "national_charset")

    case.source.get_key_ordering = national
    result = await case.one()
    assert result.status == S.FAIL and detail(result).missing_in_target == 1
    assert detail(result).notes and "no index-ordered scan" in result.message


async def test_other_ordering_reasons_and_a_failing_probe_add_no_note(make):
    from app.adapters._key_stream import KeyOrdering

    case = make(sample_rows(5))

    async def nlssort(schema, table, key_columns):
        return KeyOrdering(True, "nlssort")

    case.source.get_key_ordering = nlssort
    result = await case.one()
    assert result.status == S.PASS and detail(result).notes == []

    async def broken(schema, table, key_columns):
        raise RuntimeError("probe failed")

    case.source.get_key_ordering = broken
    assert (await case.one()).status == S.PASS  # an advisory probe never fails the table


async def test_a_key_only_table_keeps_the_ordering_note_with_the_key_presence_message(make):
    from app.adapters._key_stream import KeyOrdering

    case = make([{"ID": 1, "DOC": "x"}], columns=(ID, DOC))

    async def national(schema, table, key_columns):
        return KeyOrdering(True, "national_charset")

    case.source.get_key_ordering = national
    result = await case.one()
    assert result.message == ("only key presence compared; 1 column(s) omitted; "
                              "text key sorted via national charset; no index-ordered scan")


def _large_unindexed(**sides):
    """Source/target kwargs for a 20M-row table whose key has no index on the given sides."""
    kw = {"source_kw": {"estimate": 20_000_000}, "target_kw": {}}
    if sides.get("source"):
        kw["source_kw"]["indexed"] = False
    if sides.get("target"):
        kw["target_kw"]["indexed"] = False
    return kw


SKIP_ORACLE = ("Not compared: over 10,000,000 rows and the key has no index in Oracle. "
               "Allow it to compare with a full-table sort.")
NOTE_ORACLE = ("ID has no usable index in Oracle; the database read the whole table and sorted "
               "it. This can be slow and needs TEMP space.")


async def test_an_indexed_large_table_runs_without_a_warning(make):
    case = make(sample_rows(5), source_kw={"estimate": 20_000_000})
    result = await case.one()
    assert result.status == S.PASS and detail(result).notes == []


async def test_a_large_table_without_an_index_is_skipped_and_nothing_is_read(make):
    case = make(sample_rows(5), **_large_unindexed(source=True))
    result = await case.one()
    assert result.status == S.SKIPPED and result.message == SKIP_ORACLE
    assert case.source.opened == case.target.opened == 0 and case.source.stream_calls == []
    assert result.full_compare is None
    assert "SECRET" not in result.model_dump_json()
    assert [kw["table"] for args, kw in case.events if args[2] == "full_compare_table_blocked"] \
        == ["HR.T"]


async def test_the_missing_side_is_named_whichever_it_is(make):
    only_target = await make(sample_rows(5), **_large_unindexed(target=True)).one()
    assert only_target.status == S.SKIPPED
    assert "the key has no index in PostgreSQL. Allow it" in only_target.message
    both = await make(sample_rows(5), **_large_unindexed(source=True, target=True)).one()
    assert "no index in Oracle and PostgreSQL." in both.message


async def test_an_unknown_row_count_counts_as_large(make):
    case = make(sample_rows(5), source_kw={"indexed": False})

    async def unknown(schema, table):
        return None

    case.source.get_row_count_estimate = unknown
    case.target.get_row_count_estimate = unknown
    result = await case.one()
    assert result.status == S.SKIPPED
    assert result.message == ("Not compared: the number of rows is unknown and the key has no "
                              "index in Oracle. Allow it to compare with a full-table sort.")


async def test_an_allowed_table_runs_as_one_range_with_the_note(make):
    case = make(sample_rows(5), allow_unindexed_tables=["hr.t"],  # SCHEMA.TABLE, any case
                **_large_unindexed(source=True))
    result = await case.one()
    d = detail(result)
    assert result.status == S.PASS and d.matched == 5 and d.complete
    assert d.notes == [NOTE_ORACLE] and NOTE_ORACLE not in result.message
    assert (d.workers, len(d.partitions)) == (1, 1)
    assert d.fallback_reason == "the key has no usable index, so the table is read as one " \
                                "scan and sorted"
    assert len(case.source.stream_calls) == 1


async def test_only_the_listed_table_is_allowed(make):
    case = make(sample_rows(5), allow_unindexed_tables=["HR.OTHER"],
                **_large_unindexed(source=True))
    assert (await case.one()).status == S.SKIPPED


async def test_a_small_unindexed_table_that_matches_passes_and_keeps_the_note(make):
    case = make(sample_rows(5), source_kw={"indexed": False})  # 5 rows
    result = await case.one()
    assert result.status == S.PASS and detail(result).matched == 5
    assert detail(result).notes == [NOTE_ORACLE]


async def test_a_mismatch_still_fails_and_keeps_the_unindexed_note(make):
    case = make(sample_rows(5), sample_rows(4), source_kw={"indexed": False})
    result = await case.one()
    assert result.status == S.FAIL and detail(result).missing_in_target == 1
    assert detail(result).notes == [NOTE_ORACLE]


async def test_a_failing_index_probe_never_blocks_the_table(make):
    case = make(sample_rows(5), **_large_unindexed())

    async def broken(schema, table, key_columns):
        raise RuntimeError("no privilege")

    case.source.is_key_indexed = broken
    assert (await case.one()).status == S.PASS


async def test_the_threshold_decides_between_blocking_and_warning(make):
    small = make(sample_rows(5), source_kw={"indexed": False}, unindexed_block_rows=4)
    assert (await small.one()).status == S.SKIPPED
    edge = make(sample_rows(5), source_kw={"indexed": False}, unindexed_block_rows=5)
    assert (await edge.one()).status == S.PASS  # at the threshold: runs and passes


async def test_a_stream_that_stalls_after_the_first_batch_times_out(make):
    case = make(sample_rows(20), batch_size=4, stall_timeout_seconds=0.2,
                source_kw={"block_after_batches": 1})
    result = await asyncio.wait_for(case.one(), 5)
    d = detail(result)
    assert result.status == S.ERROR and d.failure == "stall_timeout"
    assert "source stream delivered no next batch" in result.error
    assert case.source.closed == case.source.opened and case.target.closed == case.target.opened


async def test_the_first_batch_gets_the_longer_timeout(make):
    stalled = make(sample_rows(5), stall_timeout_seconds=0.05, first_batch_timeout_seconds=0.3,
                   source_kw={"block_before_first": True})
    result = await asyncio.wait_for(stalled.one(), 5)
    assert detail(result).failure == "stall_timeout" and "first batch" in result.error
    slow_start = make(sample_rows(5), stall_timeout_seconds=0.05, first_batch_timeout_seconds=5)
    assert (await slow_start.one()).status == S.PASS


# -- NOT_SUPPORTED / SKIPPED ------------------------------------------------------------


async def test_a_table_without_a_usable_key_is_not_supported(make):
    result = await make(sample_rows(3), key=()).one()
    assert result.status == S.NOT_SUPPORTED and "no primary key or unique constraint" in (
        result.message)
    assert result.full_compare is None


async def test_a_pair_that_cannot_stream_in_key_order_is_not_supported(make):
    case = make(sample_rows(3), target_kw={"ordered": False})
    result = await case.one()
    assert result.status == S.NOT_SUPPORTED and not case.source.stream_calls


async def test_a_table_whose_only_other_columns_are_omitted_is_compared_by_key_presence(make):
    rows = [{"ID": i, "DOC": f"clob-{i}"} for i in range(1, 6)]
    case = make(rows, [{**r, "DOC": "something else"} for r in rows], columns=(ID, DOC))
    result = await case.one()
    d = detail(result)
    assert result.status == S.WARNING
    assert result.message == "only key presence compared; 1 column(s) omitted"
    assert (d.matched, d.missing_in_target, d.extra_in_target, d.changed) == (5, 0, 0, 0)
    assert d.compared_columns == [] and d.complete
    assert [(c.name, c.reason) for c in d.omitted_columns] == [("DOC", "LOB column excluded (CLOB)")]
    assert case.source.stream_calls[0]["columns"] == ["ID"]  # the LOB is never selected


async def test_a_missing_key_fails_even_when_every_other_column_is_omitted(make):
    rows = [{"ID": i, "DOC": "x"} for i in range(1, 6)]
    case = make(rows, [r for r in rows if r["ID"] != 3] + [{"ID": 9, "DOC": "x"}],
                columns=(ID, DOC))
    result = await case.one()
    d = detail(result)
    assert result.status == S.FAIL
    assert (d.missing_in_target, d.extra_in_target, d.matched) == (1, 1, 4)
    assert d.sample_keys["missing_in_target"] == [[3]] and d.sample_keys["extra_in_target"] == [[9]]
    assert "only key presence compared; 1 column(s) omitted" in result.message
    assert [c.name for c in d.omitted_columns] == ["DOC"]


async def test_key_presence_also_reports_duplicate_keys(make):
    rows = [{"ID": i, "DOC": "x"} for i in range(1, 7)]
    case = make(rows, columns=(ID, DOC), target_kw={"duplicate_every": 3})
    result = await case.one()
    assert result.status == S.FAIL and detail(result).duplicate_target_keys == 2


async def test_a_key_only_table_is_compared_by_key_presence(make):
    case = make([{"ID": i} for i in range(1, 6)], [{"ID": i} for i in (1, 2, 4, 5, 6)],
                columns=(ID,))
    d = detail(await case.one())
    assert (d.matched, d.missing_in_target, d.extra_in_target) == (4, 1, 1)


async def test_an_unorderable_key_is_not_supported(make):
    bad = Col("ID", LT.TEXT, "CLOB", {"lob_kind": "clob"}, nullable=False)
    result = await make([{"ID": "a", "NAME": "n"}], columns=(bad, NAME)).one()
    assert result.status == S.NOT_SUPPORTED and "cannot be ordered" in result.message


async def test_a_key_column_without_a_target_counterpart_is_not_supported(make):
    source_only = Col("ID2", LT.INTEGER, "NUMBER", nullable=False)
    case = make([{"ID2": 1, "NAME": "n"}], [{"ID": 1, "NAME": "n"}], columns=(source_only, NAME),
                target_columns=(ID, NAME), key=("ID2",), target_key=("ID",))
    result = await case.one()
    assert result.status == S.NOT_SUPPORTED and "has no counterpart" in result.message


async def test_a_missing_target_table_is_skipped(make):
    case = make(sample_rows(2))
    case.ctx.target_model.schemas[0].tables.clear()
    result = await case.one()
    assert result.status == S.SKIPPED and result.message == "target table not found"


async def test_a_probe_that_fails_is_an_error_and_one_that_is_missing_is_not_supported(make):
    case = make(sample_rows(2))

    async def broken(schema, table):
        raise RuntimeError("ORA-00942 row SECRET")

    case.source.get_column_type_info = broken
    result = await case.one()
    assert result.status == S.ERROR and result.error == "RuntimeError: ORA-00942"

    async def missing(schema, table):
        raise NotImplementedError

    case.source.get_column_type_info = missing
    assert (await case.one()).status == S.NOT_SUPPORTED


# -- cancellation and resource use -------------------------------------------------------


async def test_cancelling_mid_stream_closes_every_cursor_and_persists_the_partial_result(make):
    case = make(sample_rows(40), batch_size=4, source_kw={"block_after_batches": 2})
    task = asyncio.create_task(case.run())
    await asyncio.wait_for(case.source.blocked.wait(), 5)
    await asyncio.sleep(0.05)  # let the merge consume what the streams delivered
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert case.source.closed == case.source.opened == 1
    assert case.target.closed == case.target.opened == 1
    partial = case.persisted[-1]
    d = partial.full_compare
    assert partial.status == S.ERROR and d.cancelled and d.failure == "cancelled"
    assert d.complete is False and d.partitions[0].status == "cancelled"
    assert d.source_rows > 0  # the progress made before the cancel is kept


async def test_cancelled_after_differences_is_a_fail_with_the_incomplete_flag(make):
    source = sample_rows(40, secret=False)
    target = [dict(r) for r in source]
    target[0]["NAME"] = "changed"
    case = make(source, target, batch_size=4, source_kw={"block_after_batches": 3})
    task = asyncio.create_task(case.run())
    await asyncio.wait_for(case.source.blocked.wait(), 5)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    partial = case.persisted[-1]
    assert partial.status == S.FAIL and partial.full_compare.cancelled
    assert partial.full_compare.changed == 1 and not partial.full_compare.complete


async def test_each_side_runs_at_most_the_queue_depth_ahead_of_the_merge(make):
    case = make(sample_rows(400, secret=False), batch_size=5, queue_batches=2)
    assert (await case.one()).status == S.PASS
    for adapter in (case.source, case.target):
        assert adapter.batches_yielded == 80
        assert adapter.max_ahead <= 2 + 3  # queue depth plus the batches in flight


# -- progress and logs -------------------------------------------------------------------


async def test_progress_events_carry_counts_only_and_the_run_snapshot_is_published(make):
    case = make(sample_rows(30, secret=False), run_id="a" * 12, batch_size=5,
                source_kw={"estimate": 30})
    await case.one()
    progress = [kw for args, kw in case.events if args[2] == "full_compare_progress"]
    assert progress and all(set(kw) <= {
        "table", "rows_done", "est_rows", "rows_per_sec", "eta_seconds", "partitions_done",
        "partitions_total", "mismatches"} for kw in progress)
    assert progress[-1]["table"] == "HR.T" and progress[-1]["rows_done"] == 30
    assert progress[-1]["partitions_done"] == 1 and progress[-1]["partitions_total"] == 1
    snapshot = run_progress.get(run_progress_key("a" * 12))
    assert snapshot["stage"] == "full_data_compare"
    assert snapshot["tables"]["HR.T"]["state"] == "completed"
    assert snapshot["tables"]["HR.T"]["rows_done"] == 30 and snapshot["tables"]["HR.T"][
        "est_rows"] == 30


async def test_every_table_is_queued_first_and_a_skipped_one_is_settled(make):
    case = make(sample_rows(5), run_id="c" * 12, target_kw={"indexed": False},
                source_kw={"indexed": False}, unindexed_block_rows=1)
    result = await case.one()
    assert result.status == S.SKIPPED
    names = [args[2] for args, _kw in case.events]
    assert names.index("full_compare_table_queued") < names.index("full_compare_table_skipped")
    snapshot = run_progress.get(run_progress_key("c" * 12))
    assert snapshot["tables"]["HR.T"]["state"] == "skipped"

async def test_progress_events_are_throttled(make, monkeypatch):
    monkeypatch.setattr(fdc, "PROGRESS_INTERVAL_SECONDS", 3600.0)
    case = make(sample_rows(60, secret=False), batch_size=5)
    await case.one()
    progress = [kw for args, kw in case.events if args[2] == "full_compare_progress"]
    assert len(progress) == 2  # the first sample and the forced final one


# -- no row values anywhere ---------------------------------------------------------------


async def test_no_row_value_reaches_results_events_logs_or_mismatch_files(make, tmp_path):
    source = sample_rows(12)
    target = [dict(r) for r in source if r["ID"] != 5]
    target[0]["NAME"] = "SECRET-OTHER-VALUE"
    target.append({"ID": 99, "NAME": "SECRET-EXTRA", "AMT": 12345})
    case = make(source, target, run_id="b" * 12, batch_size=4)
    result = await case.one()
    d = detail(result)
    assert result.status == S.FAIL and d.keys_written == 3
    serialised = [result.model_dump_json(), *(r.model_dump_json() for r in case.persisted),
                  json.dumps(case.events, default=str)]
    files = list((tmp_path / "reports" / "mismatches").rglob("*.jsonl"))
    assert len(files) == 1 and d.mismatch_files == [
        files[0].relative_to(tmp_path / "reports" / "mismatches").as_posix()]
    serialised.append(files[0].read_text(encoding="utf-8"))
    for text in serialised:
        assert "SECRET" not in text and "12345" not in text.replace("[12345]", "")
    records = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    assert sorted((r["kind"], r["key"][0]) for r in records) == [
        ("changed", 1), ("changed_columns", 1), ("extra_in_target", 99),
        ("missing_in_target", 5)]
    by_kind = {r["kind"]: r for r in records}
    assert by_kind["changed_columns"]["differing_columns"] == ["NAME"]  # names only, no values
    assert all(set(r) == {"kind", "key", "partition"}
               for r in records if r["kind"] not in {"changed_columns"})
    assert set(by_kind["changed_columns"]) == {"kind", "key", "partition", "differing_columns"}


async def test_a_clean_table_leaves_no_mismatch_file_and_no_run_means_no_files(make, tmp_path):
    case = make(sample_rows(5), run_id="c" * 12)
    d = detail(await case.one())
    assert d.mismatch_files == [] and not (tmp_path / "reports").exists()
    anonymous = make(sample_rows(3), sample_rows(2))  # differences but no run id
    d = detail(await anonymous.one())
    assert d.missing_in_target == 1 and d.keys_written == 0 and d.mismatch_files == []
    assert d.sample_keys["missing_in_target"] == [[3]]


async def test_the_mismatch_key_cap_truncates_the_file_but_never_the_counters(make, tmp_path):
    source = sample_rows(50, secret=False)
    case = make(source, [], run_id="d" * 12, max_mismatch_keys_per_table=5)
    d = detail(await case.one())
    assert d.missing_in_target == 50 and d.keys_written == 5 and d.keys_truncated
    assert d.keys_truncation_reason == "max_keys"
    file = next((tmp_path / "reports" / "mismatches").rglob("*.jsonl"))
    assert len(file.read_text().splitlines()) == 5
    assert len(d.sample_keys["missing_in_target"]) == 20  # samples are independent of the cap


async def test_tables_are_reported_in_source_order_and_each_result_is_persisted(make):
    case = make(sample_rows(3))
    case.ctx.source_model.schemas[0].tables.append(
        table_model("HR", "U", (ID, NAME, AMT), ("ID",), False))
    case.ctx.target_model.schemas[0].tables.append(
        table_model("hr", "u", (ID, NAME, AMT), ("ID",), True))
    case.source.rows = case.source.rows  # both tables stream the same fake rows
    results = await case.run()
    assert [r.check_id for r in results] == ["full_data_compare:HR.T", "full_data_compare:HR.U"]
    assert [r.check_id for r in case.persisted] == [r.check_id for r in results]


def test_the_validator_is_registered_but_belongs_to_no_profile_and_is_not_a_check():
    from app.core.config import ValidationConfig
    from app.validators.engine import _PROFILE_VALIDATORS, ValidationEngine

    assert "full_data_compare" in ValidationEngine()._registry
    assert all("full_data_compare" not in names for names in _PROFILE_VALIDATORS.values())
    with pytest.raises(ValueError):
        ValidationConfig(selected_checks=["full_data_compare"])


def test_saved_configurations_that_still_list_the_removed_null_count_check_load():
    from app.core.config import ValidationConfig

    config = ValidationConfig(selected_checks=["row_count", "null_count"])
    assert config.selected_checks == ["row_count"]
    with pytest.raises(ValueError):
        ValidationConfig(selected_checks=["null_count"])
