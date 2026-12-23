"""Resuming a full data run: completed key ranges are reused, the rest is compared again."""

from __future__ import annotations

import json

from app.core.enums import ValidationStatus
from tests.validators.test_full_data_parallel import DIFFS, build, counters, mutated, rows

S = ValidationStatus
RUN1, RUN2, BASE = "a1" * 6, "b2" * 6, "c3" * 6


class Store:
    """The catalog's checkpoint table, in memory: ``{table: {partition_no: row}}``."""

    def __init__(self):
        self.tables: dict[str, dict[int, dict]] = {}
        self.writes = 0

    def sink(self, table, saved):
        self.writes += 1
        for row in saved:
            self.tables.setdefault(table, {})[row["partition_no"]] = dict(row)


def data():
    source = rows(2000)
    return {"T": (source, mutated(source, **DIFFS))}


def first_source_pair_breaks(side, index):
    return {"fail_after_batches": 0} if side == "source" and index == 0 else {}


def attach(case, store=None, resume=None, count=0):
    if store is not None:
        case.ctx.checkpoint_sink = store.sink
    if resume is not None:
        case.ctx.resume_checkpoints = resume
        case.ctx.resume_count = count
    return case


def streamed(case):
    adapters = [case.source, case.target, *case.created]
    return [call["key_range"] for adapter in adapters for call in adapter.stream_calls]


def mismatch_records(tmp_path, detail):
    root = tmp_path / "reports" / "mismatches"
    records = []
    for name in detail.mismatch_files:
        records += [json.loads(line) for line in (root / name).read_text("utf-8").splitlines()]
    return records


async def baseline(monkeypatch, tmp_path):
    (tmp_path / "base").mkdir()
    case = build(monkeypatch, tmp_path / "base", data(), capacity=3, run_id=BASE)
    return (await case.one()).full_compare


async def interrupted(monkeypatch, tmp_path, store):
    """A run whose first source pair dies: one range fails, the others complete."""
    case = attach(build(
        monkeypatch, tmp_path, data(), capacity=3, parallel={"retry_failed_partition": 0},
        pair_kw=first_source_pair_breaks, run_id=RUN1), store)
    result = await case.one()
    assert not result.full_compare.complete
    return result.full_compare


async def test_a_resumed_run_equals_an_uninterrupted_run(monkeypatch, tmp_path):
    expected = await baseline(monkeypatch, tmp_path)
    store = Store()
    first = await interrupted(monkeypatch, tmp_path, store)
    assert sum(p.status == "completed" for p in first.partitions) == 11
    statuses = {no: row["status"] for no, row in store.tables["HR.T"].items()}
    assert sorted(statuses.values()).count("completed") == 11 and "failed" in statuses.values()

    case = attach(build(monkeypatch, tmp_path, data(), capacity=3, run_id=RUN2),
                  Store(), resume=store.tables, count=1)
    result = await case.one()
    detail = result.full_compare
    assert detail.complete and result.status == S.FAIL
    assert counters(detail) == counters(expected)  # nothing lost, nothing counted twice
    assert detail.sample_keys == expected.sample_keys
    assert detail.problem_rows == expected.problem_rows and detail.problem_rows
    assert detail.problem_rows_total == expected.problem_rows_total == 8
    assert detail.changed_column_counts == expected.changed_column_counts == {"NAME": 3}
    assert detail.drill_down_rows == expected.drill_down_rows == 3
    assert detail.keys_written == expected.keys_written == 8
    assert detail.resumed and detail.resume_count == 1 and not detail.snapshot_consistent
    assert sum(p.reused for p in detail.partitions) == 11 and len(detail.partitions) == 12
    assert len(streamed(case)) == 2  # one range, both sides: nothing else was read again
    assert case.source.planning_calls == []  # the ranges of the first run are kept
    assert detail.rows_per_sec is not None


async def test_the_files_of_both_runs_hold_every_key_once(monkeypatch, tmp_path):
    expected = await baseline(monkeypatch, tmp_path)
    store = Store()
    await interrupted(monkeypatch, tmp_path, store)
    case = attach(build(monkeypatch, tmp_path, data(), capacity=3, run_id=RUN2),
                  Store(), resume=store.tables, count=1)
    detail = (await case.one()).full_compare
    records = mismatch_records(tmp_path, detail)
    by_kind: dict[str, int] = {}
    for record in records:
        by_kind[record["kind"]] = by_kind.get(record["kind"], 0) + 1
    assert by_kind == {"changed": 3, "missing_in_target": 3, "extra_in_target": 2,
                       "changed_columns": 3}
    assert RUN1 in "".join(detail.mismatch_files) and RUN2 in "".join(detail.mismatch_files)
    keys = [tuple(r["key"]) for r in records if r["kind"] != "changed_columns"]
    assert len(keys) == len(set(keys)) == expected.keys_written == detail.keys_written


async def test_a_finished_table_is_reused_whole_without_reading_or_drilling_again(
    monkeypatch, tmp_path
):
    store = Store()
    first_case = attach(build(monkeypatch, tmp_path, data(), capacity=3, run_id=RUN1), store)
    first = (await first_case.one()).full_compare
    assert first.complete and -1 in store.tables["HR.T"]  # the table-level row is there

    case = attach(build(monkeypatch, tmp_path, data(), capacity=3, run_id=RUN2),
                  Store(), resume=store.tables, count=1)
    detail = (await case.one()).full_compare
    assert streamed(case) == [] and case.source.lookup_calls == []
    assert counters(detail) == counters(first) and detail.sample_keys == first.sample_keys
    assert detail.problem_rows == first.problem_rows  # read back from the table-level checkpoint
    assert [r.columns for r in detail.problem_rows if r.problem == "changed"] == [["NAME"]] * 3
    assert detail.changed_column_counts == first.changed_column_counts
    assert detail.drill_down_rows == first.drill_down_rows == 3
    assert all(p.reused for p in detail.partitions)
    columns = [r for r in mismatch_records(tmp_path, detail) if r["kind"] == "changed_columns"]
    assert len(columns) == 3  # the drill-down records are not written a second time


async def test_a_resumed_run_hands_its_own_checkpoints_on_for_another_resume(
    monkeypatch, tmp_path
):
    store = Store()
    await interrupted(monkeypatch, tmp_path, store)
    second = Store()
    case = attach(build(monkeypatch, tmp_path, data(), capacity=3, run_id=RUN2,
                        pair_kw=first_source_pair_breaks, parallel={"retry_failed_partition": 0}),
                  second, resume=store.tables, count=1)
    await case.one()
    saved = second.tables["HR.T"]
    completed = [row["status"] for no, row in saved.items() if no >= 0].count("completed")
    assert completed == 11  # the 11 reused ranges are carried into this run's own checkpoints
    third = attach(build(monkeypatch, tmp_path, data(), capacity=3, run_id="d4" * 6),
                   Store(), resume=second.tables, count=2)
    detail = (await third.one()).full_compare
    assert detail.complete and detail.resume_count == 2
    assert counters(detail) == counters(await baseline(monkeypatch, tmp_path))


async def test_a_changed_plan_is_refused_for_that_table(monkeypatch, tmp_path):
    store = Store()
    await interrupted(monkeypatch, tmp_path, store)
    case = attach(build(monkeypatch, tmp_path, data(), capacity=3, run_id=RUN2,
                        timestamp_precision=3), Store(), resume=store.tables, count=1)
    result = await case.one()
    assert result.status == S.ERROR and "resume refused" in result.error
    assert streamed(case) == []


async def test_a_table_that_was_not_split_restarts_from_its_beginning(monkeypatch, tmp_path):
    expected = await baseline(monkeypatch, tmp_path)
    store = Store()
    broken = attach(build(monkeypatch, tmp_path, data(), capacity=None, run_id=RUN1,
                          source_kw={"fail_after_batches": 1}), store)
    first = (await broken.one()).full_compare
    assert not first.complete and len(first.partitions) == 1
    assert [row["status"] for row in store.tables["HR.T"].values()] == ["failed"]

    case = attach(build(monkeypatch, tmp_path, data(), capacity=None, run_id=RUN2),
                  Store(), resume=store.tables, count=1)
    detail = (await case.one()).full_compare
    assert detail.complete and counters(detail) == counters(expected)
    assert detail.sample_keys == expected.sample_keys and not detail.partitions[0].reused
    assert len(streamed(case)) == 2


async def test_checkpoints_are_written_before_the_comparison_and_after_each_range(
    monkeypatch, tmp_path
):
    store = Store()
    case = attach(build(monkeypatch, tmp_path, data(), capacity=3, run_id=RUN1), store)
    await case.one()
    # the plan (12 ranges pending), one write per completed range, and the table result
    assert store.writes == 1 + 12 + 1
    assert len({row["plan_hash"] for row in store.tables["HR.T"].values()}) == 1


async def test_a_failing_checkpoint_store_never_fails_the_comparison(monkeypatch, tmp_path):
    def broken(table, saved):
        raise OSError("disk full")

    case = build(monkeypatch, tmp_path, data(), capacity=3, run_id=RUN1)
    case.ctx.checkpoint_sink = broken
    result = await case.one()
    assert result.full_compare.complete
    warnings = [e for e in case.events if e[0][2] == "full_compare_checkpoint_failed"]
    assert len(warnings) == 1  # reported once, not per range


async def test_unreadable_checkpoints_are_ignored_and_the_table_is_compared_again(
    monkeypatch, tmp_path
):
    store = Store()
    await interrupted(monkeypatch, tmp_path, store)
    for row in store.tables["HR.T"].values():
        row["counters_json"] = json.dumps({"version": 99})
    case = attach(build(monkeypatch, tmp_path, data(), capacity=3, run_id=RUN2),
                  Store(), resume=store.tables, count=1)
    detail = (await case.one()).full_compare
    assert detail.complete and not any(p.reused for p in detail.partitions)
