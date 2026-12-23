"""Combining the ranges of a table, the memory guard, and discarding a retried attempt."""

from __future__ import annotations

import pytest

from app.comparison.full_data.aggregate import (
    dedupe_notes,
    first_failure,
    merge_sample_keys,
    sum_counts,
)
from app.comparison.full_data.keyed_merge import MergeCounts, MergeKind
from app.comparison.full_data.memory_guard import fit_memory, projected_mb
from app.comparison.full_data.mismatch_log import (
    MismatchLimits,
    MismatchLog,
    TableMismatchBudget,
)
from app.validators._mismatch_files import FileSink

K = MergeKind


# -- aggregation ---------------------------------------------------------------------------------


def test_counters_of_the_table_are_the_sum_of_its_ranges():
    a = MergeCounts(source_rows=10, target_rows=9, matched=7, missing_in_target=2, changed=1)
    b = MergeCounts(source_rows=5, target_rows=7, matched=5, extra_in_target=2,
                    duplicate_source_keys=1, duplicate_target_keys=3)
    total = sum_counts([a, b])
    assert total.as_dict() == dict(
        source_rows=15, target_rows=16, matched=12, missing_in_target=2, extra_in_target=2,
        changed=1, duplicate_source_keys=1, duplicate_target_keys=3)
    assert total.mismatches == 9
    assert a.source_rows == 10  # the inputs are untouched
    assert sum_counts([]).as_dict() == MergeCounts().as_dict()


def test_sample_keys_are_the_first_n_per_kind_in_range_order():
    merged = merge_sample_keys([
        {"changed": [[1], [2]], "missing_in_target": [[5]]},
        {},
        {"changed": [[10], [11], [12]], "extra_in_target": [[99]]},
    ], limit=4)
    assert merged == {"changed": [[1], [2], [10], [11]], "missing_in_target": [[5]],
                      "extra_in_target": [[99]]}
    assert merge_sample_keys([{"changed": [[1]]}], limit=0) == {"changed": []}
    assert merge_sample_keys([], 5) == {}


def test_the_first_failure_in_range_order_wins():
    assert first_failure([(None, None), ("error", "QueryError: ORA-03113"),
                          ("order_violation", "x")]) == ("error", "QueryError: ORA-03113")
    assert first_failure([(None, None)]) == (None, None) and first_failure([]) == (None, None)


def test_notes_keep_their_order_without_repeats():
    assert dedupe_notes(["b", "a", "b", "c", "a"]) == ["b", "a", "c"]


# -- memory guard -----------------------------------------------------------------------------------


def test_projection_grows_with_workers_and_batch_size():
    small = projected_mb(1, 1_000, 4)
    assert projected_mb(2, 1_000, 4) == pytest.approx(2 * small)
    assert projected_mb(1, 2_000, 4) == pytest.approx(2 * small)
    assert projected_mb(6, 10_000, 4) > 250  # about 290 MB for six workers at the default batch


def test_a_budget_that_fits_changes_nothing_and_zero_disables_the_guard():
    plan = fit_memory(6, 10_000, 4, 1024)
    assert (plan.workers, plan.batch_size, plan.reduced) == (6, 10_000, False)
    off = fit_memory(6, 10_000, 4, 0)
    assert (off.workers, off.batch_size, off.reduced) == (6, 10_000, False)


def test_a_tight_budget_halves_the_batch_before_removing_workers():
    plan = fit_memory(6, 10_000, 4, 200)
    assert plan.reduced and plan.workers == 6 and plan.batch_size == 5_000
    assert plan.projected_mb <= 200
    tighter = fit_memory(6, 10_000, 4, 25)
    assert tighter.batch_size == 1_000 and tighter.workers == 5 and tighter.projected_mb <= 25


def test_the_guard_never_goes_below_one_worker_or_the_batch_floor():
    plan = fit_memory(6, 10_000, 4, 1)
    assert (plan.workers, plan.batch_size) == (1, 1_000) and plan.reduced
    small = fit_memory(3, 200, 4, 1)  # already below the floor: never raised, never lowered
    assert small.batch_size == 200 and small.workers == 1


def test_batches_in_the_hash_pool_count_against_the_memory_budget():
    # per side: (queue_batches + in_flight) batches; in_flight=1 is the old "+ 1"
    assert projected_mb(1, 10_000, 4, in_flight=1) == projected_mb(1, 10_000, 4)
    assert projected_mb(1, 10_000, 4, in_flight=8) == pytest.approx(
        projected_mb(1, 10_000, 4) * 12 / 5)
    plan = fit_memory(1, 10_000, 4, 100, in_flight=8)
    assert plan.reduced and plan.batch_size < 10_000 and plan.projected_mb <= 100
    assert not fit_memory(1, 10_000, 4, 100, in_flight=1).reduced


# -- a retried attempt is forgotten -------------------------------------------------------------------


class ListSink:
    def __init__(self):
        self.lines, self.discarded, self.closed = [], 0, 0

    def write(self, line):
        self.lines.append(line)

    def flush(self):
        return 0

    def close(self):
        self.closed += 1

    def discard(self):
        self.discarded += 1
        self.lines.clear()


def log_with(sink, budget):
    return MismatchLog(partition=1, budget=budget, sink=sink)


def test_discarding_a_log_gives_its_keys_back_and_removes_its_records():
    budget = TableMismatchBudget(MismatchLimits(max_keys_per_table=5, min_free_disk_mb=0))
    kept, discarded = ListSink(), ListSink()
    first, second = log_with(kept, budget), log_with(discarded, budget)
    first.record(K.MISSING_IN_TARGET, (1,))
    for i in range(3):
        second.record(K.CHANGED, (10 + i,))
    second.record_columns((10,), ["NAME"])
    assert budget.keys_written == 4
    second.discard()
    assert budget.keys_written == 1 and discarded.discarded == 1 and discarded.lines == []
    assert second.keys_written == 0 and second.column_records_written == 0
    assert second.samples == {} and first.samples == {"missing_in_target": [[1]]}
    assert len(kept.lines) == 1  # the other partition is untouched


def test_a_sink_without_discard_is_closed_instead():
    class Plain:
        closed = 0

        def write(self, line):
            pass

        def flush(self):
            return 0

        def close(self):
            Plain.closed += 1

    log = MismatchLog(partition=0, budget=TableMismatchBudget(MismatchLimits()), sink=Plain())
    log.record(K.CHANGED, (1,))
    log.discard()
    assert Plain.closed == 1
    MismatchLog(partition=0, budget=TableMismatchBudget(MismatchLimits())).discard()  # no sink


def test_the_budget_never_goes_negative_and_keeps_its_truncation_flags():
    budget = TableMismatchBudget(MismatchLimits(max_keys_per_table=1, min_free_disk_mb=0))
    log = log_with(ListSink(), budget)
    log.record(K.CHANGED, (1,))
    log.record(K.CHANGED, (2,))  # dropped: the cap is reached
    assert budget.keys_truncated
    log.discard()
    budget.release(10)
    assert budget.keys_written == 0 and budget.keys_truncated  # an over-statement, never a loss


def test_the_file_sink_deletes_its_file_on_discard(tmp_path):
    sink = FileSink(tmp_path / "a" / "partition-0001.jsonl")
    sink.write('{"kind":"changed"}')
    sink.flush()
    assert sink.path.exists()
    sink.discard()
    assert not sink.path.exists()
    sink.discard()  # a second discard is harmless
    sink.write('{"kind":"again"}')  # a new attempt starts a fresh file
    sink.close()
    assert sink.path.read_text() == '{"kind":"again"}\n'
