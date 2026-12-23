"""Parallel key-range comparison: scheduler, retries, aggregation, cancellation, worker caps."""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import dataclass, field

import pytest

from app.core.config import ConnectionPoolConfig
from app.core.enums import ValidationStatus
from app.core.exceptions import QueryError
from app.validators import full_data_compare as fdc
from app.validators._connection_pool import ConnectionPairPool
from app.validators.full_data_compare import FullDataCompareValidator
from tests.validators.full_data_fakes import (
    AMT,
    ID,
    NAME,
    ORACLE,
    POSTGRES,
    StreamingAdapter,
    database_model,
    lowered,
    table_model,
)
from tests.validators.test_data_validators import _ctx

S = ValidationStatus
RUN = "ab" * 6


def rows(count, *, start=1):
    return [{"ID": i, "NAME": f"n{i}", "AMT": i * 10} for i in range(start, start + count)]


def mutated(source, *, missing=(), changed=(), extra=()):
    """Target rows: the source without ``missing``, with ``changed`` names altered, plus extras."""
    out = []
    for row in source:
        if row["ID"] in missing:
            continue
        out.append({**row, "NAME": "other"} if row["ID"] in changed else dict(row))
    out.extend({"ID": i, "NAME": f"x{i}", "AMT": 1} for i in extra)
    return out


@dataclass
class Case:
    ctx: object
    source: StreamingAdapter
    target: StreamingAdapter
    pool: ConnectionPairPool | None
    created: list = field(default_factory=list)
    persisted: list = field(default_factory=list)
    events: list = field(default_factory=list)

    async def run(self):
        return await FullDataCompareValidator().validate(self.ctx)

    async def one(self):
        results = await self.run()
        assert len(results) == 1
        return results[0]

    def records(self, tmp_path):
        files = sorted((tmp_path / "reports" / "mismatches").rglob("*.jsonl"))
        return {f.name: [json.loads(line) for line in f.read_text("utf-8").splitlines()]
                for f in files}

    @property
    def pair_adapters(self):
        return self.created


def build(monkeypatch, tmp_path, tables, *, capacity=4, pair_kw=None, parallel=None, bounds=None,
          pool_settings=None, run_id=RUN, source_kw=None, **config):
    """``tables``: ``{name: (source rows, target rows)}``, all with the ID/NAME/AMT columns."""
    monkeypatch.setenv("MV_REPORT_DIR", str(tmp_path / "reports"))
    monkeypatch.setattr(fdc, "PROGRESS_INTERVAL_SECONDS", 0.0)
    columns = (ID, NAME, AMT)
    estimates = {name.lower(): len(src) for name, (src, _t) in tables.items()}
    source_tables = {name: (columns, src) for name, (src, _t) in tables.items()}
    target_tables = {name: ([c.renamed(True) for c in columns], [lowered(r) for r in tgt])
                     for name, (_s, tgt) in tables.items()}
    largest = max(len(src) for src, _t in tables.values())
    source = StreamingAdapter(ORACLE, [], [], tables=source_tables, estimate=estimates,
                              bounds=bounds or ((1,), (largest,)), **(source_kw or {}))
    target = StreamingAdapter(POSTGRES, [], [], tables=target_tables, estimate=estimates)
    source.label, target.label = "main-source", "main-target"
    source_model = database_model(ORACLE, "HR", [
        table_model("HR", name, columns, ("ID",), False) for name in tables])
    target_model = database_model(POSTGRES, "hr", [
        table_model("hr", name.lower(), columns, ("ID",), True) for name in tables])
    ctx = _ctx(source, target, source_model, target_model)
    ctx.run_id = run_id
    ctx.config.validation.mode = "full_data"
    settings = ctx.config.validation.full_compare
    settings.batch_size = 100
    settings.parallel.min_rows_for_parallel = 500
    settings.parallel.strategy = "key_ranges"  # these tests exercise ranges on pooled pairs
    settings.parallel.retry_failed_partition = 1
    for name, value in {**(parallel or {}), **config}.items():
        target_object = (settings.parallel if name in type(settings.parallel).model_fields
                         else settings)
        setattr(target_object, name, value)
    created: list[StreamingAdapter] = []

    def factory(label):
        index = len(created)
        kw = (pair_kw or (lambda label, index: {}))(label, index) or {}
        adapter = StreamingAdapter(
            ORACLE if label == "source" else POSTGRES, [], [],
            tables=source_tables if label == "source" else target_tables,
            estimate=estimates, **kw)
        adapter.label = f"{label}-{index}"
        created.append(adapter)
        return adapter

    pool = None
    if capacity is not None:
        defaults = {"acquire_timeout_seconds": 5, "close_timeout_seconds": 1,
                    "idle_ping_seconds": 0}
        pool = ConnectionPairPool("source", "target", ConnectionPoolConfig(
            **{**defaults, **(pool_settings or {})}), capacity=capacity, factory=factory)
        ctx.connection_pool = pool
    case = Case(ctx, source, target, pool, created)
    ctx.result_sink = lambda stage, result: case.persisted.append(result)
    monkeypatch.setattr(fdc, "_emit", lambda *a, **k: case.events.append((a, k)))
    return case


def counters(detail):
    return {key: getattr(detail, key) for key in (
        "source_rows", "target_rows", "matched", "missing_in_target", "extra_in_target",
        "changed", "duplicate_source_keys", "duplicate_target_keys")}


DIFFS = dict(missing={10, 500, 1500}, changed={5, 700, 1999}, extra={3000, 3001})


async def test_an_unindexed_table_is_read_as_one_range_not_split(monkeypatch, tmp_path):
    source = rows(2000)
    data = {"T": (source, mutated(source, **DIFFS))}
    indexed = await build(monkeypatch, tmp_path / "indexed", data, capacity=4).one()
    unindexed = await build(monkeypatch, tmp_path / "unindexed", data, capacity=4,
                            source_kw={"indexed": False}).one()
    d1, d2 = indexed.full_compare, unindexed.full_compare
    assert (d1.workers, len(d1.partitions)) == (4, 16)  # an indexed key splits into ranges
    assert (d2.workers, len(d2.partitions)) == (1, 1)  # one scan, one sort, not one per range
    assert any("no usable index in Oracle" in note for note in d2.notes)
    assert d2.matched == d1.matched and d2.changed == d1.changed == 3
    assert d2.missing_in_target == d1.missing_in_target == 3


async def test_a_blocked_table_is_skipped_while_the_other_tables_still_run(monkeypatch, tmp_path):
    tables = {"BIG": (rows(2000), rows(2000)), "FINE": (rows(100), rows(100))}
    case = build(monkeypatch, tmp_path, tables, unindexed_block_rows=1000,
                 source_kw={"indexed": {"big": False}})
    results = {r.source_object: r for r in await case.run()}
    assert results["HR.BIG"].status == S.SKIPPED and "Not compared: over 1,000 rows" in \
        results["HR.BIG"].message
    assert results["HR.FINE"].status == S.PASS
    streamed = {call["table"].upper() for adapter in (case.source, *case.created)
                for call in adapter.stream_calls}
    assert streamed == {"FINE"}
    assert {r.check_id for r in case.persisted} == {r.check_id for r in results.values()}


async def test_allowing_the_blocked_table_compares_it_too(monkeypatch, tmp_path):
    tables = {"BIG": (rows(2000), rows(2000)), "FINE": (rows(100), rows(100))}
    case = build(monkeypatch, tmp_path, tables, unindexed_block_rows=1000,
                 allow_unindexed_tables=["HR.BIG"], source_kw={"indexed": {"big": False}})
    results = {r.source_object: r for r in await case.run()}
    assert results["HR.BIG"].status == S.PASS and results["HR.BIG"].full_compare.matched == 2000
    assert results["HR.FINE"].status == S.PASS


@pytest.fixture
def data():
    source = rows(2000)
    return {"T": (source, mutated(source, **DIFFS))}


# -- the parallel result equals the single-worker result ---------------------------------------


async def test_a_parallel_run_gives_the_same_result_as_one_worker(monkeypatch, tmp_path, data):
    single_dir = tmp_path / "single"
    single_dir.mkdir()
    single = build(monkeypatch, single_dir, data, parallel={"enabled": False})
    expected = await single.one()
    parallel = build(monkeypatch, tmp_path, data, capacity=4)
    actual = await parallel.one()
    d1, d2 = expected.full_compare, actual.full_compare
    assert (d1.workers, len(d1.partitions)) == (1, 1)
    assert d2.workers == 4 and len(d2.partitions) == 16
    assert counters(d1) == counters(d2) == dict(
        source_rows=2000, target_rows=1999, matched=1994, missing_in_target=3,
        extra_in_target=2, changed=3, duplicate_source_keys=0, duplicate_target_keys=0)
    assert actual.status == expected.status == S.FAIL and d2.complete
    assert d1.sample_keys == d2.sample_keys  # smallest keys first, like a single worker
    assert d1.changed_column_counts == d2.changed_column_counts == {"NAME": 3}
    assert d1.drill_down_rows == d2.drill_down_rows == 3
    assert d1.keys_written == d2.keys_written == 8
    assert not parallel.source.violations and not parallel.target.violations
    assert all(not a.violations for a in parallel.created)


async def test_the_mismatch_files_hold_the_same_keys_split_over_partition_files(
    monkeypatch, tmp_path, data
):
    single_dir = tmp_path / "single"
    single_dir.mkdir()
    single = build(monkeypatch, single_dir, data, parallel={"enabled": False})
    await single.one()
    parallel = build(monkeypatch, tmp_path, data, capacity=4)
    result = await parallel.one()

    def flatten(case, base):
        found = [(r["kind"], tuple(r["key"]), tuple(r.get("differing_columns", ())))
                 for records in case.records(base).values() for r in records]
        return sorted(found)

    assert flatten(single, single_dir) == flatten(parallel, tmp_path)
    files = parallel.records(tmp_path)
    assert len(files) > 1 and all(name.startswith("partition-") for name in files)
    assert sorted(result.full_compare.mismatch_files) == sorted(
        result.full_compare.mismatch_files) and len(result.full_compare.mismatch_files) == len(
        files)
    # every record states the partition it came from; a changed_columns record sits with its key
    for name, records in files.items():
        assert {r["partition"] for r in records} == {int(name[10:14])}


async def test_each_partition_is_a_half_open_range_and_together_they_cover_everything(
    monkeypatch, tmp_path, data
):
    case = build(monkeypatch, tmp_path, data, capacity=4)
    detail = (await case.one()).full_compare
    parts = detail.partitions
    assert parts[0].low is None and parts[-1].high is None
    for left, right in zip(parts, parts[1:], strict=False):
        assert left.high == right.low
    assert [p.no for p in parts] == list(range(16)) and {p.status for p in parts} == {"completed"}
    assert sum(p.rows for p in parts) == 2000 and sum(p.mismatches for p in parts) == 8
    assert all(p.attempts == 1 and p.error is None for p in parts)


async def test_a_clean_table_passes_in_parallel_and_leaves_no_files(monkeypatch, tmp_path):
    source = rows(2000)
    case = build(monkeypatch, tmp_path, {"T": (source, [dict(r) for r in source])})
    result = await case.one()
    assert result.status == S.PASS and result.full_compare.complete
    assert result.full_compare.workers == 4 and case.records(tmp_path) == {}
    assert result.message.startswith("all rows match of 2,000")


async def test_the_pairs_are_pooled_reused_and_every_session_is_closed(monkeypatch, tmp_path, data):
    case = build(monkeypatch, tmp_path, data, capacity=4)
    await case.one()
    assert case.pool.created <= 4 and case.pool.reused > 0
    assert case.pool.leased_pairs == 0
    await case.ctx.close_connection_pool()
    assert all(a.sessions_opened == a.sessions_closed for a in case.created)
    assert all(a.opened == a.closed for a in case.created)  # every cursor was released
    assert case.source.stream_calls == []  # the main pair streamed nothing


async def test_the_workers_stream_ranges_not_the_whole_table(monkeypatch, tmp_path, data):
    case = build(monkeypatch, tmp_path, data, capacity=4)
    await case.one()
    calls = [c for a in case.created for c in a.stream_calls if a.label.startswith("source")]
    assert len(calls) == 16 and all(c["key_range"] is not None for c in calls)
    assert [c["key_range"].low is None for c in calls].count(True) == 1


# -- fallbacks ----------------------------------------------------------------------------------


@pytest.mark.parametrize("capacity,parallel,reason", [
    (None, {}, "no spare connections"),
    (0, {}, "no spare connections"),
    (4, {"enabled": False}, "parallel comparison is disabled"),
    (4, {"min_rows_for_parallel": 10_000}, "below the 10,000"),
    (1, {}, "no spare connections"),
])
async def test_a_table_that_is_not_split_runs_on_the_main_pair_with_a_reason(
    monkeypatch, tmp_path, data, capacity, parallel, reason
):
    case = build(monkeypatch, tmp_path, data, capacity=capacity, parallel=parallel)
    result = await case.one()
    detail = result.full_compare
    assert detail.workers == 1 and len(detail.partitions) == 1 and reason in detail.fallback_reason
    assert counters(detail)["matched"] == 1994 and result.status == S.FAIL
    assert len(case.source.stream_calls) == 1 and case.source.stream_calls[0]["key_range"] is None
    assert case.pool is None or case.pool.created == 0 or capacity == 4


async def test_a_row_limit_keeps_one_worker_because_it_compares_a_prefix(
    monkeypatch, tmp_path, data
):
    case = build(monkeypatch, tmp_path, data, max_rows_per_table=1000)
    result = await case.one()
    assert result.full_compare.workers == 1 and result.full_compare.row_cap_hit
    assert "row limit" in result.full_compare.fallback_reason and result.status == S.FAIL


async def test_a_pool_that_cannot_open_connections_falls_back_to_the_main_pair(
    monkeypatch, tmp_path, data
):
    case = build(monkeypatch, tmp_path, data, capacity=4)

    async def refuse():
        raise QueryError("too many connections")

    from app.core.exceptions import ConnectionError as AdapterConnectionError

    def broken(label):
        raise AdapterConnectionError("Failed to connect to Oracle: ORA-12541")

    case.pool._factory = broken
    result = await case.one()
    detail = result.full_compare
    assert detail.workers == 1 and "could not open extra connections" in detail.fallback_reason
    assert counters(detail)["matched"] == 1994  # the run still completed, serially


async def test_a_database_without_planning_reads_is_compared_by_one_worker(
    monkeypatch, tmp_path, data
):
    case = build(monkeypatch, tmp_path, data)

    async def unsupported(*args, **kwargs):
        raise NotImplementedError

    case.source.get_key_bounds = unsupported
    detail = (await case.one()).full_compare
    assert detail.workers == 1 and "partition planning failed" in detail.fallback_reason
    assert counters(detail)["changed"] == 3


# -- failures and retries ------------------------------------------------------------------------


def break_first_source_pair(label, index):
    return {"fail_after_batches": 0} if (label, index) == ("source", 0) else {}


async def test_a_connection_error_retries_the_partition_on_a_fresh_pair(
    monkeypatch, tmp_path, data
):
    clean_dir = tmp_path / "clean"
    clean_dir.mkdir()
    expected = (await build(monkeypatch, clean_dir, data).one()).full_compare
    case = build(monkeypatch, tmp_path, data, capacity=2, pair_kw=break_first_source_pair)
    result = await case.one()
    detail = result.full_compare
    assert counters(detail) == counters(expected)  # nothing lost, nothing counted twice
    assert detail.complete and result.status == S.FAIL
    attempts = [p.attempts for p in detail.partitions]
    assert max(attempts) == 2 and attempts.count(2) == 1
    assert detail.keys_written == expected.keys_written == 8
    assert detail.sample_keys == expected.sample_keys
    retry = [e for e in case.events if e[0][2] == "full_compare_partition_retry"]
    assert len(retry) == 1 and retry[0][1]["attempt"] == 1
    flat = [r for records in case.records(tmp_path).values() for r in records]
    assert sorted(r["kind"] for r in flat).count("changed") == 3  # the failed file was removed


async def test_the_pair_that_failed_is_closed_and_replaced(monkeypatch, tmp_path, data):
    case = build(monkeypatch, tmp_path, data, capacity=2, pair_kw=break_first_source_pair)
    await case.one()
    await case.ctx.close_connection_pool()
    assert case.pool.discarded >= 1 and len(case.created) > 2  # a replacement pair was opened
    assert all(a.sessions_opened == a.sessions_closed for a in case.created)


async def test_exhausted_retries_fail_the_partition_and_keep_the_other_results(
    monkeypatch, tmp_path, data
):
    case = build(monkeypatch, tmp_path, data, capacity=3,
                 parallel={"retry_failed_partition": 0},
                 pair_kw=lambda side, i: ({"fail_after_batches": 0}
                                          if side == "source" and i == 0 else {}))
    result = await case.one()
    detail = result.full_compare
    total = len(detail.partitions)  # 3 workers x 4 ranges
    failed = [p for p in detail.partitions if p.status == "failed"]
    assert total == 12 and len(failed) == 1 and failed[0].attempts == 1
    assert failed[0].error == "error"
    assert not detail.complete and detail.failure == "error"
    assert result.status in {S.FAIL, S.ERROR}
    assert "1 of 12 ranges did not finish" in result.message
    assert sum(1 for p in detail.partitions if p.status == "completed") == total - 1


async def test_a_failed_partition_without_differences_is_an_error_with_incomplete_data(
    monkeypatch, tmp_path
):
    source = rows(2000)
    case = build(monkeypatch, tmp_path, {"T": (source, [dict(r) for r in source])}, capacity=3,
                 parallel={"retry_failed_partition": 0},
                 pair_kw=lambda side, i: ({"fail_after_batches": 0}
                                          if side == "source" and i == 0 else {}))
    result = await case.one()
    assert result.status == S.ERROR and not result.full_compare.complete
    assert result.full_compare.rows_verified < 2000
    assert result.error.startswith("QueryError")


async def test_a_sql_error_is_not_retried(monkeypatch, tmp_path, data):
    def sql_error(label, index):
        # the first pair's target fails every stream it is given
        if (label, index) == ("target", 1):
            return {"fail_after_batches": 0, "error": QueryError("ORA-00942: no such table")}
        return {}

    case = build(monkeypatch, tmp_path, data, capacity=3, pair_kw=sql_error)
    detail = (await case.one()).full_compare
    failed = [p for p in detail.partitions if p.status == "failed"]
    assert failed and all(p.attempts == 1 for p in failed)  # a SQL error is never retried
    assert not [e for e in case.events if e[0][2] == "full_compare_partition_retry"]
    assert not detail.complete


async def test_an_order_violation_in_one_range_is_not_retried(monkeypatch, tmp_path, data):
    case = build(monkeypatch, tmp_path, data, capacity=3,
                 pair_kw=lambda side, i: {"scramble": True} if (side, i) == ("target", 1) else {})
    result = await case.one()
    detail = result.full_compare
    assert detail.order_violation and detail.failure == "order_violation"
    assert not [e for e in case.events if e[0][2] == "full_compare_partition_retry"]


# -- cancellation --------------------------------------------------------------------------------


async def test_cancelling_leaks_no_lease_cursor_or_session_and_keeps_a_partial_result(
    monkeypatch, tmp_path, data
):
    case = build(monkeypatch, tmp_path, data, capacity=3,
                 pair_kw=lambda side, i: {"block_after_batches": 1} if side == "source" else {})
    task = asyncio.create_task(case.run())
    for _ in range(100):
        await asyncio.sleep(0.02)
        if case.pool.leased_pairs >= 3 and all(a.active_streams for a in case.created
                                               if a.label.startswith("source")):
            break
    assert case.pool.leased_pairs == 3
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert case.pool.leased_pairs == 0 and case.pool.open_pairs == 0
    assert all(a.active_streams == 0 and a.opened == a.closed for a in case.created)
    assert all(a.sessions_opened == a.sessions_closed for a in case.created)
    partial = case.persisted[-1].full_compare
    assert partial.cancelled and not partial.complete
    assert any(p.status == "cancelled" for p in partial.partitions)
    assert any(p.status == "pending" for p in partial.partitions)
    await case.ctx.close_connection_pool()


async def test_a_user_cancel_reports_every_table_the_run_never_reached(monkeypatch, tmp_path):
    from app.core.progress import run_cancellations, run_progress, run_progress_key

    run_id = "cd" * 6
    source_a, source_b = rows(300), rows(300)
    case = build(monkeypatch, tmp_path,
                 {"A": (source_a, [dict(r) for r in source_a]),
                  "B": (source_b, [dict(r) for r in source_b])},
                 capacity=None, run_id=run_id, source_kw={"block_after_batches": 1},
                 batch_size=50)
    task = asyncio.create_task(case.run())
    for _ in range(100):
        await asyncio.sleep(0.02)
        state = (run_progress.get(run_progress_key(run_id)) or {}).get("tables", {})
        if state.get("HR.A", {}).get("rows_done"):
            break
    run_cancellations.request(run_id)
    try:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    finally:
        run_cancellations.clear(run_id)
    by_table = {r.source_object: r for r in case.persisted}
    assert by_table["HR.A"].full_compare.cancelled
    assert by_table["HR.B"].status == S.SKIPPED and "cancelled" in by_table["HR.B"].message
    tables = run_progress.get(run_progress_key(run_id))["tables"]
    assert {name: snapshot["state"] for name, snapshot in tables.items()} == {
        "HR.A": "cancelled", "HR.B": "cancelled"}


# -- tables, workers and the global cap -----------------------------------------------------------


async def test_two_tables_together_never_exceed_the_global_pair_cap(monkeypatch, tmp_path):
    source_a, source_b = rows(2000), rows(2000)
    case = build(
        monkeypatch, tmp_path,
        {"A": (source_a, mutated(source_a, changed={5})), "B": (source_b, [dict(r) for r in source_b])},
        capacity=3, parallel={"max_parallel_tables": 2},
        pair_kw=lambda side, i: {"slow": 0.002})
    peak = 0

    async def watch():
        nonlocal peak
        while True:
            peak = max(peak, case.pool.leased_pairs)
            await asyncio.sleep(0.001)

    watcher = asyncio.create_task(watch())
    try:
        results = await case.run()
    finally:
        watcher.cancel()
    assert [r.source_object for r in results] == ["HR.A", "HR.B"]  # table order, not finish order
    assert results[0].status == S.FAIL and results[1].status == S.PASS
    assert case.pool.created <= 3 and peak <= 3
    assert all(not a.violations for a in case.created)
    assert len(case.persisted) >= 2  # each table was persisted as it finished
    await case.ctx.close_connection_pool()
    assert all(a.sessions_opened == a.sessions_closed for a in case.created)


async def test_tables_run_one_after_another_without_pool_capacity(monkeypatch, tmp_path):
    source = rows(300)
    case = build(monkeypatch, tmp_path, {"A": (source, [dict(r) for r in source]),
                                          "B": (source, [dict(r) for r in source])},
                 capacity=0, parallel={"max_parallel_tables": 4})
    results = await case.run()
    assert [r.status for r in results] == [S.PASS, S.PASS]
    assert not case.source.violations


async def test_workers_per_table_and_total_are_capped(monkeypatch, tmp_path, data):
    case = build(monkeypatch, tmp_path, data, capacity=5,
                 parallel={"max_parallel_partitions": 2, "max_total_workers": 2})
    detail = (await case.one()).full_compare
    assert detail.workers == 2 and len(detail.partitions) == 8
    active_peak = max(a.max_ahead for a in case.created) >= 0
    assert active_peak and case.pool.created <= 2


async def test_the_memory_guard_shrinks_batches_and_workers_and_says_so(
    monkeypatch, tmp_path, data
):
    case = build(monkeypatch, tmp_path, data, capacity=4, parallel={"memory_budget_mb": 1},
                 batch_size=10_000)
    result = await case.one()
    detail = result.full_compare
    assert detail.workers == 1 or detail.notes
    batch_sizes = {c["batch_size"] for a in [case.source, *case.created] for c in a.stream_calls}
    assert max(batch_sizes) < 10_000
    assert any("memory budget" in note for note in detail.notes)
    assert counters(detail)["matched"] == 1994  # smaller batches, same result


async def test_progress_reports_the_ranges_done_and_total(monkeypatch, tmp_path, data):
    from app.core.progress import run_progress, run_progress_key

    case = build(monkeypatch, tmp_path, data, capacity=4)
    await case.one()
    snapshot = run_progress.get(run_progress_key(RUN))["tables"]["HR.T"]
    assert snapshot["state"] == "completed"
    assert (snapshot["partitions_done"], snapshot["partitions_total"]) == (16, 16)
    assert snapshot["rows_done"] == 2000 and snapshot["mismatches"] == 8
    emitted = [e[1] for e in case.events if e[0][2] == "full_compare_progress"]
    assert emitted and emitted[-1]["partitions_total"] == 16


# -- the mismatch cap and the drill-down limit apply to the whole table -----------------------------


async def test_the_key_cap_is_shared_by_all_partitions_and_counters_are_never_capped(
    monkeypatch, tmp_path
):
    source = rows(2000)
    target = [r for r in source if r["ID"] % 40 != 0]  # 50 missing keys over every range
    case = build(monkeypatch, tmp_path, {"T": (source, target)}, capacity=4,
                 max_mismatch_keys_per_table=7)
    detail = (await case.one()).full_compare
    assert detail.missing_in_target == 50 and detail.keys_written == 7 and detail.keys_truncated
    written = sum(len(records) for records in case.records(tmp_path).values())
    assert written == 7


async def test_only_the_first_drill_down_limit_changed_rows_of_the_table_are_drilled(
    monkeypatch, tmp_path
):
    source = rows(2000)
    target = mutated(source, changed={30, 400, 800, 1200, 1600, 1900})
    case = build(monkeypatch, tmp_path, {"T": (source, target)}, capacity=4,
                 drill_down_limit=3)
    detail = (await case.one()).full_compare
    assert detail.changed == 6 and detail.drill_down_rows == 3
    assert detail.changed_column_counts == {"NAME": 3}
    assert [list(k) for k in case.source.lookup_calls[0]["keys"]] == [[30], [400], [800]]
    named = [r["key"][0] for records in case.records(tmp_path).values() for r in records
             if r["kind"] == "changed_columns"]
    assert sorted(named) == [30, 400, 800]
    assert detail.sample_keys["changed"][:3] == [[30], [400], [800]]


# -- hashing in worker processes ----------------------------------------------------------------------


async def test_hashing_in_worker_processes_gives_the_same_result(monkeypatch, tmp_path):
    source = rows(1200)
    target = mutated(source, changed={7, 600}, missing={900})
    base_dir = tmp_path / "loop"
    base_dir.mkdir()
    expected = (await build(monkeypatch, base_dir, {"T": (source, target)}, capacity=2).one()
                ).full_compare
    case = build(monkeypatch, tmp_path, {"T": (source, target)}, capacity=2,
                 parallel={"hash_processes": 2, "min_rows_for_parallel": 400,
                           "min_rows_for_hash_pool": 0})
    actual = (await case.one()).full_compare
    assert counters(actual) == counters(expected)
    assert actual.sample_keys == expected.sample_keys
    assert actual.changed_column_counts == expected.changed_column_counts == {"NAME": 2}
