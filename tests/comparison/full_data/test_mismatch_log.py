"""Mismatch log: JSONL records, per-table cap, disk guard, truncation flags and samples."""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal

from app.comparison.full_data.keyed_merge import MergeKind, merge
from app.comparison.full_data.mismatch_log import (
    MismatchLimits,
    MismatchLog,
    TableMismatchBudget,
    key_to_json,
)

K = MergeKind


class ListSink:
    def __init__(self):
        self.lines: list[str] = []
        self.flushes = 0
        self.closed = False

    def write(self, line):
        self.lines.append(line)

    def flush(self):
        self.flushes += 1
        return sum(len(line) + 1 for line in self.lines)

    def close(self):
        self.closed = True

    @property
    def records(self):
        return [json.loads(line) for line in self.lines]


def make(limits=None, *, partition=0, budget=None, sink="new", free_disk=None):
    limits = limits or MismatchLimits(min_free_disk_mb=0)
    budget = budget or TableMismatchBudget(limits)
    sink = ListSink() if sink == "new" else sink
    return MismatchLog(partition=partition, budget=budget, sink=sink, free_disk_mb=free_disk), sink


def test_each_mismatch_is_one_json_record_with_kind_key_and_partition_only():
    log, sink = make(partition=3)
    assert log.record(K.MISSING_IN_TARGET, (42,))
    log.record(K.CHANGED, (Decimal("7"), "ab"))
    assert sink.records == [
        {"kind": "missing_in_target", "key": [42], "partition": 3},
        {"kind": "changed", "key": [7, "ab"], "partition": 3},
    ]
    assert all("\n" not in line for line in sink.lines)


def test_differing_columns_are_names_only_and_only_present_after_drill_down():
    log, sink = make()
    log.record(K.CHANGED, (1,))
    log.record(K.CHANGED, (2,), ["NAME", "AMOUNT"])
    assert "differing_columns" not in sink.records[0]
    assert sink.records[1]["differing_columns"] == ["NAME", "AMOUNT"]
    assert set(sink.records[1]) == {"kind", "key", "partition", "differing_columns"}


def test_changed_columns_records_are_bounded_by_the_drill_down_not_the_key_cap():
    log, sink = make(MismatchLimits(max_keys_per_table=2, min_free_disk_mb=0))
    log.record(K.CHANGED, (1,))
    log.record(K.MISSING_IN_TARGET, (2,))
    assert not log.record(K.MISSING_IN_TARGET, (3,))  # the cap is reached
    assert log.record_columns((1,), ["NAME", "AMOUNT"])  # still written
    assert sink.records[-1] == {"kind": "changed_columns", "key": [1], "partition": 0,
                                "differing_columns": ["NAME", "AMOUNT"]}
    assert log.keys_written == 2 and log.column_records_written == 1


def test_changed_columns_records_stop_at_the_low_disk_guard():
    free = [100.0]
    log, sink = make(MismatchLimits(min_free_disk_mb=50, disk_check_every=1),
                     free_disk=lambda: free[0])
    log.record(K.CHANGED, (1,))
    free[0] = 1.0
    assert not log.record_columns((1,), ["NAME"])
    assert len(sink.lines) == 1 and log.budget.truncation_reason == "low_disk"


def test_flush_if_dirty_flushes_only_when_something_was_written():
    log, sink = make()
    log.flush_if_dirty()
    assert sink.flushes == 0
    log.record(K.CHANGED, (1,))
    log.flush_if_dirty()
    log.flush_if_dirty()
    assert sink.flushes == 1


def test_keys_render_as_json_without_precision_loss():
    huge = Decimal("123456789012345678901234567890")
    rendered = key_to_json((huge, Decimal("1.50"), datetime(2020, 1, 2, 3, 4, 5), b"\x01\xff",
                            "text"))
    assert rendered == ["123456789012345678901234567890", "1.50", "2020-01-02T03:04:05",
                        "0x01ff", "text"]
    json.dumps(rendered)


def test_a_38_digit_key_round_trips_exactly_through_json():
    key = Decimal("12345678901234567890123456789012345678")
    stored = json.loads(json.dumps(key_to_json((key,))))
    assert stored == ["12345678901234567890123456789012345678"]
    assert Decimal(stored[0]) == key and str(Decimal(stored[0])) == str(key)
    negative = Decimal("-99999999999999999999999999999999999999")
    assert Decimal(json.loads(json.dumps(key_to_json((negative,))))[0]) == negative


def test_integers_beyond_double_precision_and_non_integral_decimals_render_as_strings():
    safe = 2**53 - 1
    assert key_to_json((safe, -safe, Decimal(safe))) == [safe, -safe, safe]
    assert key_to_json((safe + 1, -safe - 1, Decimal(safe + 1))) == [
        str(safe + 1), str(-safe - 1), str(safe + 1)]
    assert key_to_json((Decimal("0.5"), Decimal("-1.25"))) == ["0.5", "-1.25"]
    assert key_to_json((5, Decimal("7"))) == [5, 7]


# -- cap -------------------------------------------------------------------------------


def test_the_per_table_cap_stops_writing_and_flags_truncation_only_when_a_key_is_dropped():
    budget = TableMismatchBudget(MismatchLimits(max_keys_per_table=3, min_free_disk_mb=0))
    log, sink = make(budget=budget)
    written = [log.record(K.CHANGED, (i,)) for i in range(3)]
    assert written == [True] * 3 and not budget.keys_truncated  # exactly at the cap: complete
    assert log.record(K.CHANGED, (3,)) is False
    assert budget.keys_truncated and budget.truncation_reason == "max_keys"
    assert (budget.keys_written, log.keys_written, len(sink.lines)) == (3, 3, 3)


def test_the_cap_is_shared_by_all_partitions_of_a_table():
    budget = TableMismatchBudget(MismatchLimits(max_keys_per_table=5, min_free_disk_mb=0))
    first, first_sink = make(budget=budget, partition=0)
    second, second_sink = make(budget=budget, partition=1)
    for i in range(4):
        first.record(K.CHANGED, (i,))
    results = [second.record(K.CHANGED, (i,)) for i in range(4)]
    assert results == [True, False, False, False]
    assert budget.keys_written == 5 and budget.keys_truncated
    assert (len(first_sink.lines), len(second_sink.lines)) == (4, 1)


def test_zero_means_unlimited():
    budget = TableMismatchBudget(MismatchLimits(max_keys_per_table=0, min_free_disk_mb=0))
    log, sink = make(budget=budget)
    for i in range(500):
        log.record(K.CHANGED, (i,))
    assert len(sink.lines) == 500 and not budget.keys_truncated


def test_counters_are_never_capped_by_the_log():
    source = [((i,), b"a") for i in range(1000)]
    counts, events = merge(source, [])
    budget = TableMismatchBudget(MismatchLimits(max_keys_per_table=10, min_free_disk_mb=0))
    log, sink = make(budget=budget)
    for event in events:
        log.record(event.kind, event.key)
    assert counts.missing_in_target == 1000  # exact
    assert len(sink.lines) == 10 and budget.keys_truncated and budget.keys_written == 10


# -- disk guard ------------------------------------------------------------------------


def test_low_free_disk_stops_writing_for_the_whole_table():
    free = iter([5000, 5000, 100])
    limits = MismatchLimits(min_free_disk_mb=1024, disk_check_every=2)
    budget = TableMismatchBudget(limits)
    log, sink = make(limits, budget=budget, free_disk=lambda: next(free))
    results = [log.record(K.CHANGED, (i,)) for i in range(6)]
    # probes: before write 1, 3 (still fine) and 5 (low) -> 4 writes, then it stops
    assert results == [True, True, True, True, False, False]
    assert budget.keys_truncated and budget.truncation_reason == "low_disk"
    other, other_sink = make(limits, budget=budget, partition=1, free_disk=lambda: 10_000)
    assert other.record(K.CHANGED, (99,)) is False and not other_sink.lines  # stays stopped
    assert budget.truncation_reason == "low_disk" and len(sink.lines) == 4


def test_the_free_space_probe_is_throttled():
    calls = []
    limits = MismatchLimits(min_free_disk_mb=10, disk_check_every=100)
    log, _ = make(limits, free_disk=lambda: calls.append(1) or 10_000)
    for i in range(250):
        log.record(K.CHANGED, (i,))
    assert len(calls) == 3  # first write, then every 100 writes


def test_a_zero_minimum_disables_the_guard():
    called = []
    limits = MismatchLimits(min_free_disk_mb=0)
    log, sink = make(limits, free_disk=lambda: called.append(1) or 0)
    log.record(K.CHANGED, (1,))
    assert called == [] and len(sink.lines) == 1


# -- samples and sinks -----------------------------------------------------------------


def test_samples_keep_the_first_n_keys_per_kind_whatever_happens_to_the_file():
    limits = MismatchLimits(max_keys_per_table=1, min_free_disk_mb=0, sample_keys_per_kind=3)
    log, sink = make(limits)
    for i in range(10):
        log.record(K.CHANGED, (i,))
    for i in range(10, 12):
        log.record(K.MISSING_IN_TARGET, (i,))
    assert log.samples == {"changed": [[0], [1], [2]], "missing_in_target": [[10], [11]]}
    assert len(sink.lines) == 1


def test_without_a_sink_only_samples_are_kept():
    log, _ = make(sink=None)
    assert log.record(K.CHANGED, (1,)) is False
    assert log.samples == {"changed": [[1]]} and log.flush() == 0
    log.close()


def test_flush_reports_the_durable_size_and_close_closes_the_sink():
    log, sink = make()
    log.record(K.CHANGED, (1,))
    assert log.flush() == len(sink.lines[0]) + 1 and sink.flushes == 1
    log.close()
    assert sink.closed
