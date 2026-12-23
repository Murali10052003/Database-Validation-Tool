"""CPU work of the full-data comparison in worker processes (``parallel.hash_processes``).

Key normalisation and row hashing are CPU-bound (about 87,000 rows/s per core, the key normaliser
about 16% of that) and Python runs them on the event loop, so one process cannot go faster than one
core however fast the databases stream. With ``hash_processes > 0`` a batch is sent to a
``ProcessPoolExecutor``: the worker normalises the keys and hashes the other columns and returns
``(normalised keys, digests)``. The digests travel as one ``bytes`` object (32 bytes per row) to
keep pickling cheap.

One pool is shared by the whole run (all tables, all sides). ``InFlight`` bounds how many batches of
one side are in the pool, so reading continues while earlier batches are being encoded.

If the pool breaks (a worker crashed or was killed) it is recreated once; if it breaks again the
affected batches are encoded on the event loop and the run continues on one core. The result is the
same either way: both paths call :func:`encode_rows`.

Each worker builds the per-column encoders once per table side (cached by a token) from the
picklable column specs and rules; the encoders themselves are never pickled.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import Executor, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from typing import Any

from app.comparison.full_data import ColumnSpec, EncodingRules, KeyNormalizer, build_hashers

DIGEST_SIZE = 32  # SHA-256

# One side of one table, encoded: normalised keys and the row digests, in row order.
Encoded = tuple[list[tuple], list[bytes]]

# Per-process cache: token -> (RowHasher, KeyNormalizer) of one side of one table.
_CACHE: dict[str, tuple[Any, KeyNormalizer]] = {}
_CACHE_LIMIT = 64


def _warm() -> None:
    """Worker initializer: import the comparison package at start (Windows spawns workers)."""
    import app.comparison.full_data  # noqa: F401


def encode_rows(hasher: Any, normalizer: KeyNormalizer, width: int,
                rows: Sequence[Sequence[object]]) -> Encoded:
    """``(normalised keys, digests)`` of rows laid out as ``key columns + compared columns``."""
    keys = [normalizer(row[:width]) for row in rows]
    return keys, hasher.hash_batch([row[width:] for row in rows])


def _encode_in_process(
    token: str, side: int, source_specs: Sequence[ColumnSpec], target_specs: Sequence[ColumnSpec],
    rules: EncodingRules, key_width: int, key_rtrim: Sequence[bool], rows: list[tuple],
) -> tuple[list[tuple], bytes]:
    """Runs in a worker process: build (or reuse) the side's encoders and encode the batch."""
    entry = _CACHE.get(token)
    if entry is None:
        if len(_CACHE) >= _CACHE_LIMIT:
            _CACHE.clear()
        hasher = build_hashers(source_specs, target_specs, rules)[side]
        entry = _CACHE[token] = (hasher, KeyNormalizer(key_rtrim, rules))
    keys, digests = encode_rows(entry[0], entry[1], key_width, rows)
    return keys, b"".join(digests)


def split_digests(blob: bytes) -> list[bytes]:
    return [blob[start:start + DIGEST_SIZE] for start in range(0, len(blob), DIGEST_SIZE)]


class InlineEncoder:
    """Encodes a batch on the event loop (small tables, ``hash_processes=0`` and the fallback)."""

    pooled = False
    fell_back = False

    def __init__(self, hasher: Any, normalizer: KeyNormalizer, width: int) -> None:
        self._hasher, self._normalizer, self.width = hasher, normalizer, width

    def encode(self, rows: Sequence[Sequence[object]]) -> Encoded:
        return encode_rows(self._hasher, self._normalizer, self.width, rows)


class PoolEncoder:
    """Encodes the batches of one side of one table in the shared process pool."""

    pooled = True

    def __init__(
        self, pool: HashProcessPool, side: int, source_specs: Sequence[ColumnSpec],
        target_specs: Sequence[ColumnSpec], rules: EncodingRules, key_width: int,
        key_rtrim: Sequence[bool], fallback: InlineEncoder,
    ) -> None:
        self._pool = pool
        self._args = (uuid.uuid4().hex, side, list(source_specs), list(target_specs), rules,
                      key_width, list(key_rtrim))
        self._fallback = fallback
        self.width = key_width
        # Set when a batch of this side had to be encoded on the event loop.
        self.fell_back = False

    def submit(self, rows: list[tuple]) -> asyncio.Task[Encoded]:
        """Start encoding ``rows``; the task resolves to ``(keys, digests)``."""
        return asyncio.ensure_future(self._encode(rows))

    async def _encode(self, rows: list[tuple]) -> Encoded:
        loop = asyncio.get_running_loop()
        while True:
            current = self._pool.current()
            if current is None:
                self.fell_back = True
                return self._fallback.encode(rows)
            executor, generation = current
            try:
                keys, blob = await loop.run_in_executor(
                    executor, _encode_in_process, *self._args, rows)
            except (BrokenProcessPool, OSError):
                self._pool.broken(generation)
                continue
            return keys, split_digests(blob)


class HashProcessPool:
    """A process pool owned by one run, closed when the run ends."""

    def __init__(self, processes: int,
                 executor_factory: Callable[[int], Executor] | None = None) -> None:
        self.processes = processes
        self._factory = executor_factory or _process_executor
        self._executor: Executor = self._factory(processes)
        self.generation = 0
        self.rebuilds = 0
        # True once the pool broke a second time: every batch is encoded on the event loop.
        self.degraded = False
        self._closed = False

    def encoders(
        self, source_specs: Sequence[ColumnSpec], target_specs: Sequence[ColumnSpec],
        rules: EncodingRules, key_width: int, key_rtrim: Sequence[bool],
        fallbacks: tuple[InlineEncoder, InlineEncoder],
    ) -> tuple[PoolEncoder, PoolEncoder]:
        return (
            PoolEncoder(self, 0, source_specs, target_specs, rules, key_width, key_rtrim,
                        fallbacks[0]),
            PoolEncoder(self, 1, source_specs, target_specs, rules, key_width, key_rtrim,
                        fallbacks[1]))

    def current(self) -> tuple[Executor, int] | None:
        """The executor to use and its generation, or ``None`` when the pool is out of service."""
        if self.degraded or self._closed:
            return None
        return self._executor, self.generation

    def broken(self, generation: int) -> None:
        """A batch found generation ``generation`` of the pool broken.

        The first time the pool is recreated; the second time it is given up. Batches that were
        in the same broken pool report it too: only the first report counts.
        """
        if generation != self.generation or self.degraded:
            return
        with contextlib.suppress(Exception):
            self._executor.shutdown(wait=False)
        if self.rebuilds < 1:
            self.rebuilds += 1
            self.generation += 1
            try:
                self._executor = self._factory(self.processes)
            except Exception:
                self.degraded = True
        else:
            self.degraded = True

    def worker_processes(self) -> list[Any]:
        """The worker processes that exist now (for tests and diagnostics)."""
        return list((getattr(self._executor, "_processes", None) or {}).values())

    async def aclose(self) -> None:
        """Stop the pool and wait until its worker processes have exited."""
        self._closed = True
        executor = self._executor
        await asyncio.to_thread(lambda: executor.shutdown(wait=True, cancel_futures=True))


def _process_executor(processes: int) -> Executor:
    return ProcessPoolExecutor(max_workers=processes, initializer=_warm)


class InFlight:
    """The batches of one side that are in the pool, oldest first, at most ``limit`` of them.

    The reader calls :meth:`wait_for_room` before fetching, so reading pauses while the pool holds
    ``limit`` batches; the deliverer takes the *oldest* batch only after its result was handed to
    the merge, which keeps the order of the stream. End-of-stream and failure markers are added
    with ``marker=True``: they carry no rows and do not count against the limit.
    """

    def __init__(self, limit: int) -> None:
        self.limit = max(limit, 1)
        self.peak = 0
        self._items: deque[tuple[bool, Any]] = deque()
        self._rows = 0
        self._added = asyncio.Event()
        self._removed = asyncio.Event()

    def __len__(self) -> int:
        return self._rows

    async def wait_for_room(self) -> None:
        while self._rows >= self.limit:
            self._removed.clear()
            await self._removed.wait()

    def add(self, item: Any, *, marker: bool = False) -> None:
        self._items.append((marker, item))
        if not marker:
            self._rows += 1
            self.peak = max(self.peak, self._rows)
        self._added.set()

    async def oldest(self) -> tuple[bool, Any]:
        """``(is_marker, item)`` of the oldest entry, which stays until :meth:`pop`."""
        while not self._items:
            self._added.clear()
            await self._added.wait()
        return self._items[0]

    def pop(self) -> None:
        marker, _item = self._items.popleft()
        if not marker:
            self._rows -= 1
        self._removed.set()

    def pending(self) -> list[Any]:
        """Items not delivered yet (cancelled on shutdown)."""
        return [item for marker, item in self._items if not marker]
