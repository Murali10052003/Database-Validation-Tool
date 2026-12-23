"""Parallel full-data comparison against REAL databases (non-CI, run by hand).

    $env:PYTHONPATH = "."
    .venv\\Scripts\\python.exe tests\\benchmarks\\bench_parallel_live.py --config config.yaml ^
        --table HR.ORDERS --matrix

    .venv\\Scripts\\python.exe tests\\benchmarks\\bench_parallel_live.py --config config.yaml ^
        --table HR.ORDERS --strategy key_ranges --workers 1 2 4 6 --hash-processes 0 2

``config.yaml`` is a normal migration configuration (source Oracle, target PostgreSQL, mapping).
``--table`` is one big table (10M+ rows is the point of the benchmark) given as ``SCHEMA.TABLE``;
only that table is compared. Every configuration runs in its own process, so its peak memory is its
own, and the databases get a pause between runs.

``--matrix`` runs the configurations that decide the defaults (the same set as
``bench_parallel_full_compare.py --matrix``): ``single_pair`` with 0/2/4/auto hash processes and 2/4/8
batches in flight, and ``key_ranges`` with 2 and 4 workers; ``--quick`` runs four of them. Otherwise
``--strategy``, ``--workers``, ``--hash-processes`` and ``--in-flight`` choose the runs.

Per configuration it prints wall time, rows/s, CPU of this process and of the hashing workers (as a
percentage of one core), peak memory, and the number of database sessions the run opened. **Database
load is not measured here**: watch each database's CPU, sessions and I/O in your monitoring tool while
the run goes, and note it next to the table (the script prints the start and end time of every run to
line them up).

The last lines name the smallest configuration within 10% of the best, and, for ``key_ranges`` runs,
apply the default rule of ``app.comparison.full_data.tuning`` (workers beyond 2 must earn at least
1.3x over 2). Hashing is CPU-bound in one Python process (the GIL): if rows/s stops growing while this
process sits near one core, try ``--hash-processes 2`` or ``auto`` with ``single_pair``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from app.comparison.full_data.tuning import choose_default_workers
from app.core.config import MigrationConfig, ValidationConfig
from app.services.validation_service import ValidationService
from tests.benchmarks.bench_parallel_full_compare import (
    FULL_MATRIX,
    QUICK_MATRIX,
    label,
    parse_processes,
    peak_memory_mb,
    smallest_within,
    watch_worker_cpu,
)

PAUSE_SECONDS = 10
ROOT = Path(__file__).resolve().parents[2]


async def run_once(config_path: str, table: str, strategy: str, workers: int,
                   hash_processes: int | str, in_flight: int) -> dict:
    config = MigrationConfig.from_yaml(config_path)
    config.validation = ValidationConfig.model_validate({
        **config.validation.model_dump(by_alias=True), "mode": "full_data",
        "profile": "standard", "selected_checks": None})
    config.mapping.included_objects = [table]
    full = config.validation.full_compare
    parallel = full.parallel
    parallel.strategy = strategy  # type: ignore[assignment]
    parallel.enabled = strategy == "key_ranges" and workers > 1
    parallel.max_total_workers = parallel.max_parallel_partitions = max(workers, 1)
    parallel.min_rows_for_parallel = 1
    parallel.hash_processes = hash_processes  # type: ignore[assignment]
    parallel.hash_in_flight_batches = in_flight or None
    pool = config.validation.connection_pool
    pool.max_source_connections = pool.max_target_connections = workers + 1
    worker_cpu = watch_worker_cpu()
    started_at = datetime.now().strftime("%H:%M:%S")
    started, cpu = time.perf_counter(), time.process_time()
    report = await ValidationService().validate(config, "b" * 12)
    wall, cpu = time.perf_counter() - started, time.process_time() - cpu
    result = next(r for r in report.results if r.full_compare is not None)
    detail = result.full_compare
    return {"strategy": strategy, "workers": workers, "hash_processes": hash_processes,
            "in_flight": in_flight, "status": result.status.value,
            "rows": detail.source_rows, "ranges": len(detail.partitions),
            "actual_workers": detail.workers, "fallback": detail.fallback_reason,
            "wall_s": round(wall, 1), "rows_per_sec": round(detail.source_rows / wall),
            "main_cpu_pct": round(100 * cpu / wall),
            "worker_cpu_pct": round(100 * worker_cpu["seconds"] / wall),
            "peak_mb": round(peak_memory_mb(), 1), "started": started_at,
            "ended": datetime.now().strftime("%H:%M:%S")}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", required=True)
    parser.add_argument("--table", required=True, help="SCHEMA.TABLE of one big table")
    parser.add_argument("--matrix", action="store_true",
                        help="run the single_pair / key_ranges matrix that decides the defaults")
    parser.add_argument("--quick", action="store_true", help="with --matrix: four configurations")
    parser.add_argument("--strategy", choices=["single_pair", "key_ranges"],
                        default="key_ranges")
    parser.add_argument("--workers", type=int, nargs="+", default=[1, 2, 4, 6])
    parser.add_argument("--hash-processes", type=parse_processes, nargs="+", default=[0])
    parser.add_argument("--in-flight", type=int, default=0)
    parser.add_argument("--json", help="also write the results to this file")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        print(json.dumps(asyncio.run(run_once(
            args.config, args.table, args.strategy, args.workers[0], args.hash_processes[0],
            args.in_flight))))
        return
    if args.matrix:
        specs = QUICK_MATRIX if args.quick else FULL_MATRIX
    else:
        specs = [(args.strategy, workers, processes, args.in_flight)
                 for processes in args.hash_processes for workers in args.workers]
    results = []
    for strategy, workers, processes, in_flight in specs:
        if results:
            time.sleep(PAUSE_SECONDS)
        print(f"running {strategy}, {workers} range worker(s), {processes} hash process(es), "
              f"{in_flight or 'default'} in flight ...", flush=True)
        command = [sys.executable, __file__, "--child", "--config", args.config,
                   "--table", args.table, "--strategy", strategy, "--workers", str(workers),
                   "--hash-processes", str(processes), "--in-flight", str(in_flight)]
        output = subprocess.run(command, capture_output=True, text=True, check=True,
                                env={**os.environ, "PYTHONPATH": str(ROOT)}).stdout
        results.append(json.loads(output.strip().splitlines()[-1]))
    print(f"\n{args.table}: {results[0]['rows']:,} source rows (CPU: 100% = one core)")
    print(f"{'configuration':<42} {'status':>7} {'wall s':>7} {'rows/s':>9} {'main CPU %':>10} "
          f"{'worker CPU %':>12} {'peak MB':>8}  window")
    for row in results:
        note = f"  (ran with {row['actual_workers']}: {row['fallback']})" if (
            row["strategy"] == "key_ranges" and row["actual_workers"] != max(row["workers"], 1)
            and row["fallback"]) else ""
        print(f"{label(row):<42} {row['status']:>7} {row['wall_s']:>7} {row['rows_per_sec']:>9,} "
              f"{row['main_cpu_pct']:>10} {row['worker_cpu_pct']:>12} {row['peak_mb']:>8}  "
              f"{row['started']}-{row['ended']}{note}")
    complete = [r for r in results if r["status"] in {"PASS", "FAIL", "WARNING"}]
    if complete:
        pick = smallest_within(complete)
        print(f"\nsmallest setup within 10% of the best: {label(pick)} "
              f"({pick['rows_per_sec']:,} rows/s)")
    rates = {r["workers"]: r["rows_per_sec"] for r in results
             if r["strategy"] == "key_ranges" and not r["hash_processes"]}
    if rates:
        print("default rule for key_ranges workers:", choose_default_workers(rates).reason)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as stream:
            json.dump(results, stream, indent=2)


if __name__ == "__main__":
    main()
