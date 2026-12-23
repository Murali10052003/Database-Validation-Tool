"""Throughput smoothing and ETA for a full-data table.

Pure: the caller supplies timestamps, so this is testable without a clock.
"""

from __future__ import annotations


class EtaEstimator:
    """EWMA of rows/second over successive progress samples.

    ``eta_seconds`` is ``(estimated rows - rows done) / smoothed rate`` and stays ``None``
    until ``min_samples`` intervals have been measured (or when there is no estimate).
    """

    def __init__(self, est_rows: int | None, *, alpha: float = 0.3, min_samples: int = 3) -> None:
        if not 0 < alpha <= 1:
            raise ValueError("alpha must be in (0, 1]")
        self.est_rows = est_rows
        self._alpha = alpha
        self._min_samples = min_samples
        self._rate: float | None = None
        self._samples = 0
        self._last_rows: int | None = None
        self._last_time: float | None = None
        self.rows_done = 0

    def update(self, rows_done: int, now: float) -> None:
        """Record the total rows done at time ``now`` (seconds, any monotonic origin)."""
        self.rows_done = rows_done
        if self._last_time is not None and now > self._last_time and rows_done >= self._last_rows:
            instant = (rows_done - self._last_rows) / (now - self._last_time)
            self._rate = (instant if self._rate is None
                          else self._alpha * instant + (1 - self._alpha) * self._rate)
            self._samples += 1
        if self._last_time is None or now > self._last_time:
            self._last_rows, self._last_time = rows_done, now

    @property
    def rows_per_sec(self) -> float | None:
        return self._rate if self._samples >= self._min_samples else None

    def eta_seconds(self) -> float | None:
        rate = self.rows_per_sec
        if rate is None or rate <= 0 or not self.est_rows or self.est_rows <= 0:
            return None
        return max(0.0, (self.est_rows - self.rows_done) / rate)
