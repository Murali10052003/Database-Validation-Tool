"""Encoding in worker processes: pipelining, strategy, fallback and cancellation (non-DB, fakes).

Real worker processes are used only where the process boundary itself is the subject; everything
else runs the same worker function in threads so the suite stays fast.
"""

from __future__ import annotations

import asyncio
import random
import time
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime
from decimal import Decimal

import pytest

from app.comparison.full_data import ColumnSpec, EncodingRules, KeyNormalizer, build_hashers
from app.core.enums import LogicalType as T
from app.core.enums import ValidationStatus
from app.validators import full_data_compare as fdc
from app.validators._hash_pool import (
    DIGEST_SIZE,
    HashProcessPool,
    InFlight,
    InlineEncoder,
    _encode_in_process,
    split_digests,
)
from app.validators.full_data_compare import HASH_FALLBACK_NOTE
from tests.validators.full_data_fakes import StreamingAdapter
from tests.validators.test_full_data_parallel import DIFFS, build, counters, mutated, rows

S = ValidationStatus


class ThreadExecutor(ThreadPoolExecutor):
    """Runs the real worker function in threads, with optional delays or a "dead" pool."""

    def __init__(self, workers, *, delay=None, broken=False):
        super().__init__(max_workers=workers)
        self._delay, self._broken = delay, broken
        self.submitted = 0

    def submit(self, fn, /, *args, **kwargs):
        self.submitted += 1
        if self._broken:
            future: Future = Future()
            future.set_exception(BrokenProcessPool("a worker died"))
            return future
        pause = self._delay() if self._delay else 0

        def run():
            if pause:
                time.sleep(pause)
            return fn(*args, **kwargs)

        return super().submit(run)


def executors(*behaviours):
    """A factory: the n-th executor made gets ``behaviours[n]`` (later ones behave normally)."""
    made: list[ThreadExecutor] = []

    def make(workers: int) -> Executor:
        options = behaviours[len(made)] if len(made) < len(behaviours) else {}
        made.append(ThreadExecutor(workers, **options))
        return made[-1]

    make.made = made  # type: ignore[attr-defined]
    return make


def install(monkeypatch, make=None):
    """Make the validator's process pool use ``make`` (``None`` = real processes)."""
    pools: list[HashProcessPool] = []

    def create(processes):
        pools.append(HashProcessPool(processes, executor_factory=make))
        return pools[-1]

    monkeypatch.setattr(fdc, "HashProcessPool", create)
    return pools


def mismatch_bytes(base):
    """The mismatch files of a run (name -> bytes): they must not depend on how it was computed."""
    root = base / "reports" / "mismatches"
    return {f.name: f.read_bytes() for f in sorted(root.rglob("*.jsonl"))}


async def run_case(monkeypatch, tmp_path, name, source, target, *, source_kw=None, **options):
    base = tmp_path / name
    base.mkdir()
    case = build(monkeypatch, base, {"T": (source, target)}, capacity=None,
                 source_kw=source_kw, **options)
    result = await case.one()
    detail = result.full_compare
    return result, mismatch_bytes(base), case, {
        "status": result.status, "counters": counters(detail), "samples": detail.sample_keys,
        "columns": detail.changed_column_counts, "drilled": detail.drill_down_rows,
        "problems": [p.model_dump() for p in detail.problem_rows],
        "keys_written": detail.keys_written, "ranges": len(detail.partitions),
        "complete": detail.complete, "failure": detail.failure}


# -- the result does not depend on how the encoding is done -------------------------------------


@pytest.mark.parametrize("source_kw", [None, {"duplicate_every": 7}])
async def test_every_hash_setting_gives_byte_identical_results(monkeypatch, tmp_path, source_kw):
    source = rows(1200)
    target = mutated(source, **DIFFS)
    _r, expected_files, _c, expected = await run_case(
        monkeypatch, tmp_path, "inline", source, target, source_kw=source_kw)
    assert expected["counters"]["missing_in_target"] == 2 and expected_files
    for processes, in_flight in [(1, 1), (1, 2), (1, 8), (4, 1), (4, 2), (4, 8)]:
        make = executors({})
        pools = install(monkeypatch, make)
        _r, files, _c, actual = await run_case(
            monkeypatch, tmp_path, f"p{processes}-f{in_flight}", source, target,
            source_kw=source_kw, hash_processes=processes, hash_in_flight_batches=in_flight,
            min_rows_for_hash_pool=0)
        assert pools and make.made[0].submitted > 0  # the pool really did the work
        assert actual == expected and files == expected_files, (processes, in_flight)


async def test_decimal_38_keys_give_identical_results_with_the_pool(monkeypatch, tmp_path):
    base_id = 10 ** 37
    source = [{"ID": Decimal(base_id + i), "NAME": f"n{i}", "AMT": i} for i in range(1, 401)]
    target = [dict(r) for r in source if r["ID"] != Decimal(base_id + 9)]
    target[20] = {**target[20], "NAME": "changed"}
    _r, expected_files, _c, expected = await run_case(
        monkeypatch, tmp_path, "inline", source, target)
    install(monkeypatch, executors({}))
    _r, files, _c, actual = await run_case(
        monkeypatch, tmp_path, "pool", source, target, hash_processes=2,
        min_rows_for_hash_pool=0)
    assert actual == expected and files == expected_files
    assert expected["counters"]["missing_in_target"] == 1 and expected["counters"]["changed"] == 1


def exotic_rows():
    """Composite key (38-digit decimal, CHAR, int) plus compared columns; duplicates included."""
    big = Decimal("12345678901234567890123456789012345678")
    stamp = datetime(2024, 5, 6, 7, 8, 9, 123456)
    base = [
        (big, "AB   ", 1, "x", Decimal("1.50"), stamp),
        (big, "AB", 1, "x", Decimal("1.5"), stamp),  # same key once the CHAR is rtrimmed
        (big + 1, "é  ", 2, "日本", Decimal("0"), stamp),
        (big + 2, "Z", 3, None, None, None),
        (big + 2, "Z", 3, "dup", Decimal("7"), stamp),  # duplicate key
    ]
    return base * 40


SPECS = [ColumnSpec("NAME", T.STRING), ColumnSpec("AMT", T.DECIMAL), ColumnSpec("TS", T.TIMESTAMP)]
RTRIM = [False, True, False]


def reference():
    rules = EncodingRules()
    hasher = build_hashers(SPECS, SPECS, rules)[0]
    return InlineEncoder(hasher, KeyNormalizer(RTRIM, rules), 3), rules


def test_the_worker_function_returns_what_the_inline_encoder_returns():
    inline, rules = reference()
    keys, digests = inline.encode(exotic_rows())
    worker_keys, blob = _encode_in_process("tok", 0, SPECS, SPECS, rules, 3, RTRIM, exotic_rows())
    assert worker_keys == keys and split_digests(blob) == digests
    assert len(blob) == DIGEST_SIZE * len(keys) and all(len(d) == DIGEST_SIZE for d in digests)


async def test_an_encoder_in_a_real_worker_process_equals_the_inline_one_and_leaves_no_process():
    inline, rules = reference()
    pool = HashProcessPool(2)
    encoder = pool.encoders(SPECS, SPECS, rules, 3, RTRIM, (inline, inline))[0]
    try:
        batch = exotic_rows()
        assert await encoder.submit(batch) == inline.encode(batch)
        processes = pool.worker_processes()
        assert processes and any(p.is_alive() for p in processes)
    finally:
        await pool.aclose()
    assert all(not p.is_alive() for p in processes)
    assert not encoder.fell_back


# -- ordering and backpressure ------------------------------------------------------------------


class Gated:
    """A pool-style encoder whose batches finish only when allowed (and in any order)."""

    pooled = True
    fell_back = False

    def __init__(self, delays=None):
        self.release = asyncio.Event()
        self.delays = delays
        self.submitted = 0
        self.open_tasks: set[asyncio.Task] = set()

    def submit(self, batch):
        number = self.submitted
        self.submitted += 1

        async def work():
            await self.release.wait()
            if self.delays:
                await asyncio.sleep(self.delays[number % len(self.delays)])
            return [(row[0],) for row in batch], [bytes([row[0] % 256]) * 32 for row in batch]

        task = asyncio.ensure_future(work())
        self.open_tasks.add(task)
        task.add_done_callback(self.open_tasks.discard)
        return task


def fake_stream(total, batch):
    """An adapter streaming ids 1..total in batches of ``batch``; counts the batches fetched."""
    from tests.validators.full_data_fakes import ID, ORACLE

    return StreamingAdapter(ORACLE, [ID], [{"ID": i} for i in range(1, total + 1)])


def config_with(**kw):
    from app.core.config import FullCompareConfig

    config = FullCompareConfig(batch_size=100)
    for name, value in kw.items():
        setattr(config, name, value)
    return config


async def drain(queue):
    items = []
    while True:
        item = await queue.get()
        items.append(item)
        if item is fdc._END or isinstance(item, fdc._Failure):
            return items


async def test_results_reach_the_merge_in_fetch_order_whatever_order_they_finish(monkeypatch):
    adapter = fake_stream(3000, 100)
    delays = random.Random(7)
    delay_list = [delays.random() * 0.02 for _ in range(30)]
    encoder = Gated(delays=delay_list)
    encoder.release.set()
    queue: asyncio.Queue = asyncio.Queue(maxsize=100)
    await fdc._produce("source", adapter, queue, "HR", "T", ["ID"], [], encoder, 1,
                       config_with(), True, in_flight=8)
    items = await drain(queue)
    assert items[-1] is fdc._END
    keys = [pair[0][0] for rows_, _raw in items[:-1] for pair in rows_]
    assert keys == list(range(1, 3001))  # the merge sees keys exactly in fetch order
    assert [raw[0][0] for _rows, raw in items[:-1]] == list(range(1, 3001, 100))


async def test_the_pool_holds_at_most_in_flight_batches_and_fetching_pauses_when_full(
    monkeypatch,
):
    created: list[InFlight] = []

    class Recording(InFlight):
        def __init__(self, limit):
            super().__init__(limit)
            created.append(self)

    monkeypatch.setattr(fdc, "InFlight", Recording)
    adapter = fake_stream(2000, 100)
    encoder = Gated()
    queue: asyncio.Queue = asyncio.Queue(maxsize=100)
    task = asyncio.create_task(fdc._produce(
        "source", adapter, queue, "HR", "T", ["ID"], [], encoder, 1, config_with(), False,
        in_flight=3))
    for _ in range(50):
        await asyncio.sleep(0.01)
    # reading ran ahead of the encoding, then stopped: 3 batches fetched, none finished
    assert adapter.batches_yielded == 3 and encoder.submitted == 3 and queue.empty()
    encoder.release.set()
    await task
    assert adapter.batches_yielded == 20 and created[0].peak == 3
    assert (await drain(queue))[-1] is fdc._END


async def test_waiting_for_room_is_not_a_stall(monkeypatch):
    adapter = fake_stream(400, 100)
    encoder = Gated()
    queue: asyncio.Queue = asyncio.Queue(maxsize=100)
    config = config_with(stall_timeout_seconds=0.05, first_batch_timeout_seconds=0.05)
    task = asyncio.create_task(fdc._produce(
        "source", adapter, queue, "HR", "T", ["ID"], [], encoder, 1, config, False, in_flight=1))
    await asyncio.sleep(0.3)  # far longer than the stall timeout, with the pool full
    encoder.release.set()
    await task
    assert (await drain(queue))[-1] is fdc._END


async def test_a_failing_batch_is_reported_in_order_and_stops_the_reader():
    adapter = fake_stream(1000, 100)

    class Failing(Gated):
        def submit(self, batch):
            if batch[0][0] == 301:
                async def boom():
                    raise ValueError("bad value")
                return asyncio.ensure_future(boom())
            return super().submit(batch)

    encoder = Failing()
    encoder.release.set()
    queue: asyncio.Queue = asyncio.Queue(maxsize=100)
    await fdc._produce("source", adapter, queue, "HR", "T", ["ID"], [], encoder, 1,
                       config_with(), False, in_flight=4)
    items = await drain(queue)
    assert [len(i[0]) for i in items[:-1]] == [100, 100, 100]  # the batches before it arrive
    assert isinstance(items[-1], fdc._Failure) and isinstance(items[-1].error, ValueError)
    assert adapter.active_streams == 0


# -- one strategy per table ---------------------------------------------------------------------


async def test_single_pair_never_creates_the_connection_pool_nor_extra_connections(
    monkeypatch, tmp_path
):
    source = rows(2000)
    target = mutated(source, **DIFFS)
    case = build(monkeypatch, tmp_path, {"T": (source, target)}, capacity=4,
                 parallel={"strategy": "single_pair"})

    async def forbidden():
        raise AssertionError("the connection pool must not be created")

    case.ctx.get_connection_pool = forbidden
    result = await case.one()
    detail = result.full_compare
    assert case.created == [] and case.pool is not None and case.pool.capacity == 4
    assert detail.workers == 1 and len(detail.partitions) > 1  # split, but one range at a time
    ranges = [c["key_range"] for c in case.source.stream_calls]
    assert len(ranges) > 1 and all(r is not None for r in ranges)
    assert not case.source.violations and not case.target.violations
    assert detail.source_rows == 2000 and detail.missing_in_target == 3


async def test_single_pair_gives_the_result_of_key_ranges(monkeypatch, tmp_path):
    source = rows(2000)
    target = mutated(source, **DIFFS)
    _r, single_files, _c, single = await run_case(
        monkeypatch, tmp_path, "single", source, target)
    ranges_dir = tmp_path / "ranges"
    ranges_dir.mkdir()
    ranged = build(monkeypatch, ranges_dir, {"T": (source, target)}, capacity=4,
                   parallel={"strategy": "key_ranges"})
    detail = (await ranged.one()).full_compare
    assert detail.workers == 4 and ranged.created  # the other strategy does use pooled pairs
    assert counters(detail) == single["counters"]
    assert detail.sample_keys == single["samples"]


async def test_several_tables_in_progress_use_one_pooled_pair_each(monkeypatch, tmp_path):
    source = rows(800)
    case = build(monkeypatch, tmp_path, {"A": (source, source), "B": (source, source)},
                 capacity=4, parallel={"strategy": "single_pair", "max_parallel_tables": 2})
    results = await case.run()
    assert len(results) == 2 and all(r.status == S.PASS for r in results)
    assert case.created  # tables overlap: each runs on a leased pair, ranges one after another
    assert all(r.full_compare.workers == 1 for r in results)


# -- when the pool is used ----------------------------------------------------------------------


async def test_a_table_below_min_rows_for_hash_pool_is_encoded_inline(monkeypatch, tmp_path):
    make = executors({})
    pools = install(monkeypatch, make)
    source = rows(1200)
    await run_case(monkeypatch, tmp_path, "small", source, source, hash_processes=4,
                   min_rows_for_hash_pool=5_000)
    assert pools == [] and make.made == []


async def test_one_pool_is_created_lazily_and_shared_by_every_table(monkeypatch, tmp_path):
    make = executors({})
    pools = install(monkeypatch, make)
    big, small = rows(1200), rows(50)
    base = tmp_path / "shared"
    base.mkdir()
    case = build(monkeypatch, base, {"A": (big, big), "B": (big, big), "C": (small, small)},
                 capacity=None, hash_processes=2, min_rows_for_hash_pool=1_000)
    assert pools == []  # nothing is created before a table qualifies
    results = await case.run()
    assert all(r.status == S.PASS for r in results)
    assert len(pools) == 1 and len(make.made) == 1 and make.made[0].submitted > 0
    assert pools[0]._closed  # closed when the run ended


# -- failure and cancellation -------------------------------------------------------------------


async def test_a_pool_that_breaks_once_is_recreated_and_the_result_is_unchanged(
    monkeypatch, tmp_path
):
    source = rows(1200)
    target = mutated(source, **DIFFS)
    _r, expected_files, _c, expected = await run_case(
        monkeypatch, tmp_path, "inline", source, target)
    make = executors({"broken": True}, {})
    pools = install(monkeypatch, make)
    result, files, _c, actual = await run_case(
        monkeypatch, tmp_path, "broken-once", source, target, hash_processes=2,
        min_rows_for_hash_pool=0)
    assert pools[0].rebuilds == 1 and not pools[0].degraded and len(make.made) == 2
    assert make.made[1].submitted > 0
    assert actual == expected and files == expected_files
    assert HASH_FALLBACK_NOTE not in result.full_compare.notes


async def test_a_pool_that_breaks_twice_falls_back_to_one_core_with_the_same_result(
    monkeypatch, tmp_path
):
    source = rows(1200)
    target = mutated(source, **DIFFS)
    _r, expected_files, _c, expected = await run_case(
        monkeypatch, tmp_path, "inline", source, target)
    make = executors({"broken": True}, {"broken": True})
    pools = install(monkeypatch, make)
    result, files, _c, actual = await run_case(
        monkeypatch, tmp_path, "broken-twice", source, target, hash_processes=2,
        min_rows_for_hash_pool=0)
    assert pools[0].degraded and pools[0].rebuilds == 1
    assert actual == expected and files == expected_files
    assert HASH_FALLBACK_NOTE in result.full_compare.notes
    assert result.status == S.FAIL  # the differences, not the hashing, decide the status


async def test_a_fetch_stall_still_ends_the_table_with_the_pool_on(monkeypatch, tmp_path):
    install(monkeypatch, executors({}))
    source = rows(1200)
    result, _f, _c, actual = await run_case(
        monkeypatch, tmp_path, "stall", source, source, source_kw={"block_after_batches": 3},
        hash_processes=2, min_rows_for_hash_pool=0, stall_timeout_seconds=0.2)
    assert result.status == S.ERROR and actual["failure"] == "stall_timeout"


async def test_cancelling_leaves_no_task_future_cursor_or_pool(monkeypatch, tmp_path):
    delays = random.Random(3)
    make = executors({"delay": lambda: delays.random() * 0.03})
    pools = install(monkeypatch, make)
    source = rows(3000)
    base = tmp_path / "cancel"
    base.mkdir()
    case = build(monkeypatch, base, {"T": (source, source)}, capacity=None, hash_processes=3,
                 min_rows_for_hash_pool=0, hash_in_flight_batches=4)
    task = asyncio.create_task(case.run())
    for _ in range(200):
        await asyncio.sleep(0.01)
        if make.made and make.made[0].submitted >= 6:
            break
    assert make.made and make.made[0].submitted >= 6
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    leftovers = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    assert leftovers == []  # no producer, deliverer or encode task is still around
    assert case.source.active_streams == 0 and case.target.active_streams == 0
    assert pools[0]._closed and make.made[0]._shutdown  # the pool was shut down at run end
    assert case.persisted  # the partial result survived the cancellation


async def test_cancelling_with_real_processes_leaves_no_orphan_process(monkeypatch, tmp_path):
    pools = install(monkeypatch)
    source = rows(6000)
    base = tmp_path / "real"
    base.mkdir()
    case = build(monkeypatch, base, {"T": (source, source)}, capacity=None, hash_processes=2,
                 min_rows_for_hash_pool=0, hash_in_flight_batches=2)
    task = asyncio.create_task(case.run())
    seen: list = []
    for _ in range(600):
        await asyncio.sleep(0.05)
        if pools and pools[0].worker_processes():
            seen = pools[0].worker_processes()
            break
    assert seen, "worker processes never started"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert all(not p.is_alive() for p in seen)
