"""Throughput of the full-data comparison against synthetic streams (non-CI).

Run from the project folder with the project on the path:

    $env:PYTHONPATH = "."
    .venv\\Scripts\\python.exe tests\\benchmarks\\bench_parallel_full_compare.py --matrix
    .venv\\Scripts\\python.exe tests\\benchmarks\\bench_parallel_full_compare.py --matrix --quick \\
        --rows 1000000 10000000
    .venv\\Scripts\\python.exe tests\\benchmarks\\bench_parallel_full_compare.py --rows 2000000 \\
        --strategy key_ranges --workers 1 2 4 6 --latency-ms 30

Runs the real scheduler (ranges, pool, queues, encoding, merge, result building). There is **no
database**: every stream is generated in memory, optionally with a fixed delay per batch
(``--latency-ms``) that stands in for a database round trip. Each configuration runs in its own
process so its peak memory is its own.

Two strategies (``parallel.strategy``) are compared:

* ``single_pair`` - one connection pair; key normalisation and hashing run on the event loop
  (``hash_processes=0``) or in worker processes (``hash_processes`` 2, 4, ``auto``) with
  ``hash_in_flight_batches`` batches per side in the pool.
* ``key_ranges`` - the table is cut into ranges that run on 2 or 4 pooled connection pairs.

``--matrix`` runs the set that decides the defaults: single_pair with hash_processes 0, 2, 4 and
auto, each with 2, 4 and 8 batches in flight, plus key_ranges with 2 and 4 workers. It prints, per
configuration: rows/s (source rows), the CPU of the main process and of the hashing worker
processes as a percentage of one core (100% = one core busy for the whole run), and peak memory
of the main process. The last lines name the smallest configuration within 10% of the best.

The synthetic row generator runs in the main process, so main-process CPU includes what a driver
would spend decoding rows. A synthetic run says how much the scheduler and the encoding scale on
this machine; it cannot see database or network load. ``bench_parallel_live.py`` runs the same
configurations against real databases, and those numbers must decide the production defaults.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from app.adapters._key_stream import KeyInterval
from app.comparison.full_data.tuning import choose_default_workers
from app.core.config import ConnectionPoolConfig
from app.core.enums import LogicalType as T
from app.validators import _hash_pool
from app.validators._connection_pool import ConnectionPairPool
from app.validators.full_data_compare import FullDataCompareValidator
from tests.validators.full_data_fakes import (
    AMT,
    ID,
    NAME,
    ORACLE,
    POSTGRES,
    Col,
    StreamingAdapter,
    database_model,
    table_model,
)
from tests.validators.test_data_validators import _ctx

ROOT = Path(__file__).resolve().parents[2]
TS = Col("TS", T.TIMESTAMP, "TIMESTAMP(6)")
COLUMNS = (ID, NAME, AMT, TS)
BASE_TIME = datetime(2024, 1, 1, 12, 0, 0)

# strategy, key-range workers, hash_processes, batches in flight (0 = the default window)
FULL_MATRIX = (
    [("single_pair", 1, 0, 0)]
    + [("single_pair", 1, processes, window)
       for processes in (2, 4, "auto") for window in (2, 4, 8)]
    + [("key_ranges", workers, 0, 0) for workers in (2, 4)])
QUICK_MATRIX = [("single_pair", 1, 0, 0), ("single_pair", 1, 4, 4), ("single_pair", 1, "auto", 4),
                ("key_ranges", 4, 0, 0)]


def make_batch(start: int, count: int) -> list[tuple]:
    return [(i, f"customer-{i:09d}", Decimal(i % 1000) / 4, BASE_TIME + timedelta(seconds=i))
            for i in range(start, start + count)]


class SyntheticAdapter(StreamingAdapter):
    """Identical rows 1..total generated lazily, with an optional delay per batch."""

    def __init__(self, db_type, columns, total: int, latency: float) -> None:
        super().__init__(db_type, columns, [], estimate=total, bounds=((1,), (total,)))
        self.total, self.latency = total, latency

    def stream_rows_by_key(self, schema, table, key_columns, columns, *, batch_size,
                           key_range: KeyInterval | None = None, after_key=None):
        return self._generate(batch_size, key_range)

    async def _generate(self, batch_size, key_range):
        low = 1 if key_range is None or key_range.low is None else int(key_range.low[0])
        high = (self.total + 1 if key_range is None or key_range.high is None
                else min(int(key_range.high[0]), self.total + 1))
        for start in range(max(low, 1), high, batch_size):
            if self.latency:
                await asyncio.sleep(self.latency)
            yield make_batch(start, min(batch_size, high - start))


def peak_memory_mb() -> float:
    """Peak working set of this process (Windows) or peak RSS (POSIX)."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        *[(name, ctypes.c_size_t) for name in (
                            "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                            "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                            "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]]

        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        handle = ctypes.windll.kernel32.GetCurrentProcess()
        ctypes.windll.psapi.GetProcessMemoryInfo(
            ctypes.c_void_p(handle), ctypes.byref(counters), counters.cb)
        return counters.PeakWorkingSetSize / (1024 * 1024)
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


def process_cpu_seconds(pid: int) -> float:
    """User + kernel CPU time of a live process (Windows); 0 when it cannot be read."""
    if sys.platform != "win32":
        return 0.0
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return 0.0
    try:
        created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not kernel32.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                        ctypes.byref(kernel), ctypes.byref(user)):
            return 0.0
        return sum(((t.dwHighDateTime << 32) | t.dwLowDateTime) / 1e7 for t in (kernel, user))
    finally:
        kernel32.CloseHandle(handle)


def watch_worker_cpu() -> dict[str, float]:
    """Add up the CPU of the hashing workers just before the run closes its pool."""
    total = {"seconds": 0.0}
    original = _hash_pool.HashProcessPool.aclose

    async def measuring(self) -> None:
        total["seconds"] += sum(process_cpu_seconds(p.pid) for p in self.worker_processes())
        await original(self)

    _hash_pool.HashProcessPool.aclose = measuring  # type: ignore[method-assign]
    return total


def children_cpu_seconds() -> float:
    """CPU of finished child processes (POSIX); Windows is read from the live workers."""
    if sys.platform == "win32":
        return 0.0
    import resource

    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def parse_processes(value: str) -> int | str:
    return value if value == "auto" else int(value)


async def run_once(rows: int, strategy: str, workers: int, hash_processes: int | str,
                   in_flight: int, batch_size: int, latency_ms: float) -> dict:
    latency = latency_ms / 1000
    source = SyntheticAdapter(ORACLE, COLUMNS, rows, latency)
    target = SyntheticAdapter(POSTGRES, [c.renamed(True) for c in COLUMNS], rows, latency)
    ctx = _ctx(source, target,
               database_model(ORACLE, "HR", [table_model("HR", "BIG", COLUMNS, ("ID",), False)]),
               database_model(POSTGRES, "hr", [table_model("hr", "big", COLUMNS, ("ID",), True)]))
    ctx.run_id = None  # no mismatch files: the data is identical
    ctx.config.validation.mode = "full_data"
    config = ctx.config.validation.full_compare
    config.batch_size = batch_size
    parallel = config.parallel
    parallel.strategy = strategy  # type: ignore[assignment]
    ranged = strategy == "key_ranges" and workers > 1
    parallel.enabled = ranged
    parallel.max_total_workers = parallel.max_parallel_partitions = max(workers, 1)
    parallel.min_rows_for_parallel = 1
    parallel.require_index_range_scan = False
    parallel.hash_processes = hash_processes  # type: ignore[assignment]
    parallel.hash_in_flight_batches = in_flight or None
    if ranged:
        ctx.connection_pool = ConnectionPairPool(
            "source", "target", ConnectionPoolConfig(), capacity=workers,
            factory=lambda label: SyntheticAdapter(
                ORACLE if label == "source" else POSTGRES,
                COLUMNS if label == "source" else [c.renamed(True) for c in COLUMNS],
                rows, latency))
    worker_cpu = watch_worker_cpu()
    children_before = children_cpu_seconds()
    started, cpu = time.perf_counter(), time.process_time()
    results = await FullDataCompareValidator().validate(ctx)
    wall, cpu = time.perf_counter() - started, time.process_time() - cpu
    detail = results[0].full_compare
    assert results[0].status.value == "PASS", results[0].message
    if ctx.connection_pool is not None:
        await ctx.close_connection_pool()
    workers_cpu = worker_cpu["seconds"] or (children_cpu_seconds() - children_before)
    return {"strategy": strategy, "workers": workers, "hash_processes": hash_processes,
            "in_flight": in_flight, "rows": detail.source_rows,
            "ranges": len(detail.partitions), "wall_s": round(wall, 2),
            "rows_per_sec": round(detail.source_rows / wall),
            "main_cpu_pct": round(100 * cpu / wall), "worker_cpu_pct": round(
                100 * workers_cpu / wall), "peak_mb": round(peak_memory_mb(), 1)}


def label(row: dict) -> str:
    if row["strategy"] == "key_ranges":
        return f"key_ranges x{row['workers']}"
    if not row["hash_processes"]:
        return "single_pair, inline"
    window = row["in_flight"] or "default"
    return f"single_pair, hash={row['hash_processes']}, in-flight={window}"


def cost(row: dict) -> tuple:
    """Resources a configuration needs, smallest first: pairs, then processes, then window."""
    processes = row["hash_processes"]
    if processes == "auto":
        processes = 99
    pairs = row["workers"] if row["strategy"] == "key_ranges" else 1
    return pairs, processes, row["in_flight"]


def smallest_within(results: list[dict], tolerance: float = 0.10) -> dict:
    """The cheapest configuration whose rows/s is within ``tolerance`` of the best."""
    best = max(row["rows_per_sec"] for row in results)
    return min((r for r in results if r["rows_per_sec"] >= best * (1 - tolerance)), key=cost)


def run_child(rows: int, spec: tuple, batch_size: int, latency_ms: float) -> dict:
    strategy, workers, processes, window = spec
    command = [sys.executable, __file__, "--child", "--rows", str(rows),
               "--strategy", strategy, "--workers", str(workers),
               "--hash-processes", str(processes), "--in-flight", str(window),
               "--batch-size", str(batch_size), "--latency-ms", str(latency_ms)]
    output = subprocess.run(command, capture_output=True, text=True, check=True,
                            env={**os.environ, "PYTHONPATH": str(ROOT)}).stdout
    return json.loads(output.strip().splitlines()[-1])


def print_matrix(rows: int, results: list[dict], batch_size: int, latency_ms: float) -> None:
    print(f"\n{rows:,} rows per side, batch {batch_size:,}, simulated latency "
          f"{latency_ms:g} ms per batch (CPU: 100% = one core)")
    print(f"{'configuration':<42} {'rows/s':>9} {'vs inline':>9} {'main CPU %':>10} "
          f"{'worker CPU %':>12} {'peak MB':>8} {'wall s':>7}")
    base = next((r["rows_per_sec"] for r in results
                 if r["strategy"] == "single_pair" and not r["hash_processes"]), None)
    for row in results:
        ratio = f"{row['rows_per_sec'] / base:.2f}x" if base else "-"
        print(f"{label(row):<42} {row['rows_per_sec']:>9,} {ratio:>9} {row['main_cpu_pct']:>10} "
              f"{row['worker_cpu_pct']:>12} {row['peak_mb']:>8} {row['wall_s']:>7}")
    pick = smallest_within(results)
    print(f"smallest setup within 10% of the best: {label(pick)} ({pick['rows_per_sec']:,} rows/s)")


def run_matrix(row_counts: list[int], batch_size: int, latency_ms: float,
               specs: list[tuple]) -> None:
    for rows in row_counts:
        results = [run_child(rows, spec, batch_size, latency_ms) for spec in specs]
        print_matrix(rows, results, batch_size, latency_ms)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--rows", type=int, nargs="+", default=[1_000_000])
    parser.add_argument("--matrix", action="store_true",
                        help="run the single_pair / key_ranges matrix that decides the defaults")
    parser.add_argument("--quick", action="store_true", help="with --matrix: four configurations")
    parser.add_argument("--strategy", choices=["single_pair", "key_ranges"],
                        default="key_ranges")
    parser.add_argument("--workers", type=int, nargs="+", default=[1, 2, 4, 6],
                        help="key ranges run in parallel (key_ranges only)")
    parser.add_argument("--hash-processes", type=parse_processes, nargs="+", default=[0])
    parser.add_argument("--in-flight", type=int, default=0)
    parser.add_argument("--batch-size", type=int, default=10_000)
    parser.add_argument("--latency-ms", type=float, default=0.0,
                        help="delay per batch per stream, standing in for a database round trip")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        print(json.dumps(asyncio.run(run_once(
            args.rows[0], args.strategy, args.workers[0], args.hash_processes[0], args.in_flight,
            args.batch_size, args.latency_ms))))
        return
    if args.matrix:
        run_matrix(args.rows, args.batch_size, args.latency_ms,
                   QUICK_MATRIX if args.quick else FULL_MATRIX)
        return
    for rows in args.rows:
        specs = [(args.strategy, workers, processes, args.in_flight)
                 for processes in args.hash_processes for workers in args.workers]
        results = [run_child(rows, spec, args.batch_size, args.latency_ms) for spec in specs]
        print_matrix(rows, results, args.batch_size, args.latency_ms)
        on_loop = {r["workers"]: r["rows_per_sec"] for r in results if not r["hash_processes"]}
        if args.strategy == "key_ranges" and on_loop:
            print("default rule (hashing on the event loop):",
                  choose_default_workers(on_loop).reason)


if __name__ == "__main__":
    main()
