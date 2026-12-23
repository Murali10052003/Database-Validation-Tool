"""Single-worker throughput of the full-data comparison (non-CI: run it by hand).

    .venv\\Scripts\\python.exe tests\\benchmarks\\bench_full_compare.py
    .venv\\Scripts\\python.exe tests\\benchmarks\\bench_full_compare.py --rows 1000000 --batch-size 10000

For each row count (default 1M and 10M identical rows per side, generated lazily) it prints:

1. **stage split** - the pure pipeline run sequentially in one thread, with the wall time spent
   producing the batches ("fetch": here a synthetic generator, so it is a lower bound for what
   a database round trip costs), normalising keys, hashing and merging, as a share of the
   total. This shows where one core goes.
2. **end to end** - the real ``FullDataCompareValidator`` (bounded queues, both streams as
   tasks, drill-down and result building) against synthetic adapters: rows/s per side. Use this
   rate, not the stage-split one, as ``default_rows_per_sec`` and for ETA.

There is no database in the loop, so real runs are bounded by the slower of the two databases,
not by this number.

``--matrix`` compares the two parallel strategies instead (``single_pair`` with 0/2/4/auto hash
processes and 2/4/8 batches in flight, against ``key_ranges`` with 2 and 4 workers) and prints
rows/s and CPU use of the main process and of the hashing workers; see
``bench_parallel_full_compare.py``.
"""

from __future__ import annotations

import argparse
import asyncio
import time
from datetime import datetime, timedelta
from decimal import Decimal

from app.comparison.full_data import (
    ColumnSpec,
    EncodingRules,
    KeyedMerger,
    KeyNormalizer,
    build_hashers,
)
from app.core.enums import LogicalType as T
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

TS = Col("TS", T.TIMESTAMP, "TIMESTAMP(6)")
COLUMNS = (ID, NAME, AMT, TS)
BASE_TIME = datetime(2024, 1, 1, 12, 0, 0)


def make_batch(start: int, count: int) -> list[tuple]:
    """``count`` rows ``(id, name, amount, timestamp)`` beginning at ``start``."""
    return [(i, f"customer-{i:09d}", Decimal(i % 1000) / 4, BASE_TIME + timedelta(seconds=i))
            for i in range(start, start + count)]


def stage_split(rows: int, batch_size: int) -> dict[str, float]:
    key_specs = [ColumnSpec("NAME", T.STRING), ColumnSpec("AMT", T.DECIMAL),
                 ColumnSpec("TS", T.TIMESTAMP)]
    hasher, _ = build_hashers(key_specs, key_specs, EncodingRules())
    normalise = KeyNormalizer([False])
    merger = KeyedMerger()
    spent = {"fetch": 0.0, "normalise": 0.0, "hash": 0.0, "merge": 0.0}
    cpu_start, wall_start = time.process_time(), time.perf_counter()
    for start in range(0, rows, batch_size):
        count = min(batch_size, rows - start)
        side_rows: list[list[tuple]] = []
        for _side in range(2):
            t = time.perf_counter()
            batch = make_batch(start, count)
            spent["fetch"] += time.perf_counter() - t
            t = time.perf_counter()
            keys = [normalise((row[0],)) for row in batch]
            spent["normalise"] += time.perf_counter() - t
            t = time.perf_counter()
            hashes = hasher.hash_batch([row[1:] for row in batch])
            spent["hash"] += time.perf_counter() - t
            side_rows.append(list(zip(keys, hashes, strict=True)))
        t = time.perf_counter()
        merger.push_source(side_rows[0])
        merger.push_target(side_rows[1])
        spent["merge"] += time.perf_counter() - t
    merger.end_source()
    merger.end_target()
    wall = time.perf_counter() - wall_start
    assert merger.counts.matched == rows and merger.counts.mismatches == 0
    spent["wall"], spent["cpu"] = wall, time.process_time() - cpu_start
    return spent


class SyntheticAdapter(StreamingAdapter):
    """Streams generated rows lazily, so a 10M-row table never sits in memory."""

    def __init__(self, db_type, columns, rows: int):
        super().__init__(db_type, columns, [])
        self.total = rows

    async def get_row_count_estimate(self, schema, table):
        return self.total

    async def _stream(self, key_columns, columns, batch_size):
        self.opened += 1
        try:
            for start in range(0, self.total, batch_size):
                yield make_batch(start, min(batch_size, self.total - start))
                await asyncio.sleep(0)
        finally:
            self.closed += 1


async def end_to_end(rows: int, batch_size: int) -> float:
    from app.validators.full_data_compare import FullDataCompareValidator

    source = SyntheticAdapter(ORACLE, COLUMNS, rows)
    target = SyntheticAdapter(POSTGRES, [c.renamed(True) for c in COLUMNS], rows)
    ctx = _ctx(source, target,
               database_model(ORACLE, "HR", [table_model("HR", "T", COLUMNS, ("ID",), False)]),
               database_model(POSTGRES, "hr", [table_model("hr", "t", COLUMNS, ("ID",), True)]))
    ctx.config.validation.full_compare.batch_size = batch_size
    started = time.perf_counter()
    (result,) = await FullDataCompareValidator().validate(ctx)
    elapsed = time.perf_counter() - started
    assert result.status.value == "PASS" and result.full_compare.matched == rows, result.message
    return rows / elapsed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rows", type=int, nargs="+", default=[1_000_000, 10_000_000])
    parser.add_argument("--batch-size", type=int, default=10_000)
    parser.add_argument("--skip-split", action="store_true")
    parser.add_argument("--skip-end-to-end", action="store_true")
    parser.add_argument("--matrix", action="store_true",
                        help="instead: compare single_pair (hash processes, in-flight batches) "
                             "with key_ranges 2/4 and print rows/s and CPU %% (see "
                             "bench_parallel_full_compare.py)")
    parser.add_argument("--quick", action="store_true", help="with --matrix: four configurations")
    args = parser.parse_args()
    if args.matrix:
        from tests.benchmarks import bench_parallel_full_compare as matrix

        matrix.run_matrix(args.rows, args.batch_size, 0.0,
                          matrix.QUICK_MATRIX if args.quick else matrix.FULL_MATRIX)
        return
    for rows in args.rows:
        print(f"\n== {rows:,} rows per side, batches of {args.batch_size:,} ==")
        if not args.skip_split:
            spent = stage_split(rows, args.batch_size)
            total = spent["fetch"] + spent["normalise"] + spent["hash"] + spent["merge"]
            shares = ", ".join(f"{name} {spent[name] / total:5.1%}"
                               for name in ("fetch", "normalise", "hash", "merge"))
            print(f"stage split : {rows / spent['wall']:>9,.0f} rows/s per side "
                  f"(wall {spent['wall']:.1f}s, cpu {spent['cpu']:.1f}s)")
            print(f"  CPU split  : {shares}")
        if not args.skip_end_to_end:
            rate = asyncio.run(end_to_end(rows, args.batch_size))
            print(f"end to end  : {rate:>9,.0f} rows/s per side (real validator, one worker)")


if __name__ == "__main__":
    main()
