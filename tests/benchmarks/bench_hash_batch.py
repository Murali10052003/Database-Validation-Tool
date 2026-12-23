"""Throughput of RowHasher.hash_batch (non-CI: run it by hand, it is not collected by pytest).

    .venv\\Scripts\\python.exe tests\\benchmarks\\bench_hash_batch.py [--rows 200000] [--repeat 3]

Prints rows/s for a mixed ten-column row (text, numbers, a timestamp, bytes) and for a wide
thirty-column row. The Phase 7 worker benchmark (1/2/4/6 workers, hashing on the event loop vs.
an optional ProcessPoolExecutor via ``hash_processes``) must use this measured rate for its ETA.
"""

from __future__ import annotations

import argparse
import statistics
import time
from datetime import datetime
from decimal import Decimal

from app.comparison.full_data.encoding import ColumnSpec, RowHasher
from app.core.enums import LogicalType as T

NARROW_COLUMNS = (
    [ColumnSpec(f"S{i}", T.STRING) for i in range(4)]
    + [ColumnSpec(f"N{i}", T.DECIMAL) for i in range(4)]
    + [ColumnSpec("D", T.TIMESTAMP), ColumnSpec("B", T.BINARY)]
)
NARROW_ROW = ("alpha", "beta", "gamma", "delta", 1, 22, Decimal("333.25"), 4444,
              datetime(2024, 5, 1, 12, 30, 15, 123456), b"\x00\x01\x02\x03")
WIDE_COLUMNS = NARROW_COLUMNS * 3
WIDE_ROW = NARROW_ROW * 3


def measure(columns, row, rows: int, repeat: int) -> list[float]:
    hasher = RowHasher(columns)
    batch = [row] * 10_000
    rates = []
    for _ in range(repeat):
        done, start = 0, time.perf_counter()
        while done < rows:
            hasher.hash_batch(batch)
            done += len(batch)
        rates.append(done / (time.perf_counter() - start))
    return rates


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rows", type=int, default=200_000)
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()
    for label, columns, row in (("10 columns", NARROW_COLUMNS, NARROW_ROW),
                                ("30 columns", WIDE_COLUMNS, WIDE_ROW)):
        rates = measure(columns, row, args.rows, args.repeat)
        print(f"hash_batch, {label}: median {statistics.median(rates):,.0f} rows/s "
              f"(best {max(rates):,.0f}, runs {', '.join(f'{r:,.0f}' for r in rates)})")


if __name__ == "__main__":
    main()
