"""Keeping parallel comparison inside a memory budget.

Pure arithmetic. Each concurrent range holds, per side, a few batches of hashed rows in its queue
plus the raw batches being encoded, so the memory of a run grows with ``workers * batch_size``. When
the projected memory exceeds ``memory_budget_mb`` the batch size is halved (down to a floor) and
then workers are removed, never below one.
"""

from __future__ import annotations

from dataclasses import dataclass

# A rough upper bound of what one row costs while it is queued or being hashed (the normalised
# key tuple, a 32-byte hash and the transient raw row); measured values vary with column widths.
ROW_BYTES = 512
MIN_BATCH_SIZE = 1_000


@dataclass(frozen=True)
class MemoryPlan:
    workers: int
    batch_size: int
    projected_mb: float
    reduced: bool


def projected_mb(workers: int, batch_size: int, queue_batches: int, *,
                 row_bytes: int = ROW_BYTES, in_flight: int = 1) -> float:
    """Memory of ``workers`` ranges: two sides x (queued batches + batches being encoded).

    ``in_flight`` is the number of batches per side that may be in the hashing process pool at
    once (1 = the batch being hashed on the event loop). The bound per side is therefore
    ``(queue_batches + in_flight) * batch_size`` rows, plus the one batch being read.
    """
    rows = (max(workers, 1) * 2 * (max(queue_batches, 1) + max(in_flight, 1))
            * max(batch_size, 1))
    return rows * row_bytes / (1024 * 1024)


def fit_memory(workers: int, batch_size: int, queue_batches: int, budget_mb: int, *,
               row_bytes: int = ROW_BYTES, min_batch_size: int = MIN_BATCH_SIZE,
               in_flight: int = 1) -> MemoryPlan:
    """Shrink the batch size, then the worker count, until the projection fits the budget.

    A budget of 0 disables the guard. The result never drops below one worker and never goes
    below ``min_batch_size`` unless the configured batch size was already smaller.
    """
    original = (workers, batch_size)
    workers = max(workers, 1)

    def projection() -> float:
        return projected_mb(workers, batch_size, queue_batches, row_bytes=row_bytes,
                            in_flight=in_flight)

    if budget_mb > 0:
        floor = min(batch_size, min_batch_size)
        while projection() > budget_mb:
            if batch_size > floor:
                batch_size = max(floor, batch_size // 2)
            elif workers > 1:
                workers -= 1
            else:
                break
    return MemoryPlan(workers, batch_size, round(projection(), 1),
                      (workers, batch_size) != original)
