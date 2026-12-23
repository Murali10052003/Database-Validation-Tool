"""Choosing the default number of parallel workers from benchmark results.

Pure. ``max_parallel_partitions`` defaults to 6, but extra workers only help while something other
than one CPU core limits the run. Hashing is CPU-bound and runs in one Python process (the GIL), so
beyond a point more key ranges just share the same core. The rule below turns measured rows/second
per worker count into the default to ship.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

# Workers beyond 2 must earn at least this speed-up over 2 workers to be worth their connections.
MIN_GAIN_OVER_TWO = 1.3
# Counts within this share of the best rate are "equally good"; the smallest of them wins.
TIE_SHARE = 0.97


@dataclass(frozen=True)
class WorkerChoice:
    recommended: int
    best_rate: float
    gain_over_two: float | None
    keeps_default: bool
    reason: str


def choose_default_workers(rates: Mapping[int, float], *, default: int = 6) -> WorkerChoice:
    """The default ``max_parallel_partitions`` for the measured ``{workers: rows_per_sec}``.

    * If 4 or 6 workers reach at least :data:`MIN_GAIN_OVER_TWO` x the rate of 2 workers, the
      configured ``default`` stays.
    * Otherwise the default becomes the smallest worker count that is within 3% of the best rate,
      and the reason says so.
    """
    usable = {w: r for w, r in rates.items() if w >= 1 and r > 0}
    if not usable:
        raise ValueError("No benchmark rate to choose from")
    best_rate = max(usable.values())
    best = min(w for w, r in usable.items() if r >= TIE_SHARE * best_rate)
    two = usable.get(2)
    wide = [r for w, r in usable.items() if w in {4, 6}]
    if two is None or not wide:
        return WorkerChoice(best, best_rate, None, False,
                            f"{best} worker(s) gave the best rate; 2, 4 and 6 are needed to judge "
                            "the default")
    gain = max(wide) / two
    if gain >= MIN_GAIN_OVER_TWO:
        return WorkerChoice(default, best_rate, gain, True,
                            f"4-6 workers are {gain:.2f}x faster than 2 (>= {MIN_GAIN_OVER_TWO}x): "
                            f"keep {default}")
    return WorkerChoice(
        best, best_rate, gain, False,
        f"4-6 workers are only {gain:.2f}x faster than 2 (< {MIN_GAIN_OVER_TWO}x): set the "
        f"default to {best}, the smallest count within 3% of the best rate")
