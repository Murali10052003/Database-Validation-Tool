"""One pool of source/target connection pairs per full data run.

A full data run compares many key ranges at once; each concurrent job needs its own pair of
database sessions (a session serves one coroutine at a time) and the validators keep the *main*
pair for themselves. The pool opens pairs lazily, hands each out to one job at a time
(:meth:`ConnectionPairPool.lease`), reuses them across partitions **and** tables, and replaces
broken ones. It exists only for ``mode="full_data"`` runs (standard runs never create it).

Rules:

* a pair is never held by two leases;
* on release a pair is reset (rollback, timeouts restored, stray cursors closed); a pair idle for
  longer than ``idle_ping_seconds`` is pinged before it is handed out again;
* pairs open with ``auto_reconnect=False``: a lost connection marks the pair unhealthy and the
  pair is closed and replaced, never silently reconnected half-way through a table;
* any error that classifies as a connection loss or a timeout, any cancellation and any failed
  reset discard the pair; plain SQL errors keep it;
* :meth:`close` waits for outstanding leases up to ``close_timeout_seconds`` and then closes every
  session, so no session leaks, also when the run is cancelled.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

from app.adapters._errors import classify_error, is_transient
from app.adapters.base import DatabaseAdapter
from app.adapters.factory import adapter_factory
from app.core.config import ConnectionPoolConfig, DatabaseConnectionConfig
from app.core.enums import AuthMethod
from app.core.logging import get_logger

logger = get_logger(__name__)

# Entra tokens last about an hour and are needed only when a connection is opened. A pair opened
# from the credential chain is recycled after this age so the next connect gets a fresh token.
ENTRA_MAX_PAIR_AGE_SECONDS = 40 * 60
# A browser-supplied token cannot be refreshed here: no new pair is opened this close to expiry.
ENTRA_EXPIRY_MARGIN_SECONDS = 120
PING_TIMEOUT_SECONDS = 5.0
RESET_TIMEOUT_SECONDS = 10.0


class PoolError(Exception):
    """The pool could not provide a connection pair."""


class PoolClosedError(PoolError):
    pass


class PoolAcquireTimeout(PoolError):
    pass


class PoolUnavailable(PoolError):
    """The pool has no capacity (the run uses the main pair serially)."""


def compute_capacity(
    *, max_source: int, max_target: int, source_limit: int | None, target_limit: int | None,
    reserve: int, max_total_workers: int,
) -> int:
    """Pairs the pool may hold besides the main pair; zero or less means "no extra pairs".

    ``min(max_source, max_target, discovered limits - reserve, max_total_workers) - 1``, where the
    ``- 1`` keeps the main pair for the validators. A limit of ``None`` is unknown and ignored.
    """
    ceilings = [max_source, max_target, max_total_workers]
    for limit in (source_limit, target_limit):
        if limit is not None:
            ceilings.append(limit - reserve)
    return min(ceilings) - 1


@dataclass(eq=False)
class ConnectionPair:
    """One source and one target session, used by one job at a time."""

    source: DatabaseAdapter
    target: DatabaseAdapter
    number: int
    opened_at: float
    last_used: float
    leased: bool = False
    invalid: bool = False

    @property
    def adapters(self) -> tuple[DatabaseAdapter, DatabaseAdapter]:
        return self.source, self.target

    @property
    def healthy(self) -> bool:
        return not self.invalid and self.source.healthy and self.target.healthy


AdapterFactory = Callable[[DatabaseConnectionConfig], DatabaseAdapter]


class ConnectionPairPool:
    def __init__(
        self,
        source_config: DatabaseConnectionConfig | None,
        target_config: DatabaseConnectionConfig | None,
        settings: ConnectionPoolConfig,
        *,
        capacity: int,
        factory: AdapterFactory | None = None,
        clock: Callable[[], float] = time.monotonic,
        entra_max_age: float = ENTRA_MAX_PAIR_AGE_SECONDS,
    ) -> None:
        self._source_config = source_config
        self._target_config = target_config
        self._settings = settings
        self._capacity = max(int(capacity), 0)
        self._factory = factory or adapter_factory.create
        self._clock = clock
        self._entra_max_age = entra_max_age
        self._cond = asyncio.Condition()
        self._idle: list[ConnectionPair] = []
        self._all: set[ConnectionPair] = set()
        self._creating = 0
        self._closed = False
        self._number = 0
        self._background: set[asyncio.Task] = set()
        self.created = self.reused = self.discarded = 0

    # -- state ---------------------------------------------------------------------

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def open_pairs(self) -> int:
        return len(self._all)

    @property
    def idle_pairs(self) -> int:
        return len(self._idle)

    @property
    def leased_pairs(self) -> int:
        return sum(1 for pair in self._all if pair.leased)

    # -- leasing -------------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def lease(self) -> AsyncIterator[ConnectionPair]:
        """Exclusive use of one pair; it goes back to the pool (or is discarded) on exit."""
        pair = await self._acquire()
        broken = False
        try:
            yield pair
        except BaseException as exc:
            broken = not isinstance(exc, Exception) or is_transient(classify_error(exc))
            raise
        finally:
            task = asyncio.ensure_future(self._release(pair, broken=broken))
            self._background.add(task)
            task.add_done_callback(self._background.discard)
            # The release completes even when the lease holder is cancelled right now.
            await asyncio.shield(task)

    def invalidate(self, pair: ConnectionPair) -> None:
        """Mark a pair unusable (after a connection-level error); release will replace it."""
        pair.invalid = True

    async def _acquire(self) -> ConnectionPair:
        timeout = self._settings.acquire_timeout_seconds
        deadline = self._clock() + timeout if timeout else None
        while True:
            pair: ConnectionPair | None = None
            async with self._cond:
                if self._closed:
                    raise PoolClosedError("The connection pool is closed")
                if self._capacity < 1:
                    raise PoolUnavailable("The connection pool has no capacity")
                if self._idle:
                    pair = self._idle.pop()
                    pair.leased = True
                elif len(self._all) + self._creating < self._capacity:
                    self._creating += 1
                else:
                    remaining = None if deadline is None else deadline - self._clock()
                    if remaining is not None and remaining <= 0:
                        raise PoolAcquireTimeout(
                            f"No connection pair became free within {timeout:g}s")
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._cond.wait(), remaining)
                    continue
            if pair is not None:
                if await self._ready(pair):
                    self.reused += 1
                    return pair
                await self._discard(pair)
                continue
            return await self._create()

    async def _create(self) -> ConnectionPair:
        try:
            pair = await self._open_pair()
        except BaseException:
            async with self._cond:
                self._creating -= 1
                self._cond.notify_all()
            raise
        async with self._cond:
            self._creating -= 1
            if self._closed:
                self._cond.notify_all()
                closed = True
            else:
                closed = False
                pair.leased = True
                self._all.add(pair)
                self.created += 1
        if closed:
            await self._close_pair(pair)
            raise PoolClosedError("The connection pool is closed")
        return pair

    async def _open_pair(self) -> ConnectionPair:
        self._check_tokens()
        source = self._factory(self._source_config)
        target = self._factory(self._target_config)
        for adapter in (source, target):
            adapter.auto_reconnect = False
            adapter.force_binary_session = True
        try:
            await source.connect()
            await target.connect()
        except BaseException:
            await asyncio.shield(self._close_pair_adapters(source, target))
            raise
        self._number += 1
        now = self._clock()
        return ConnectionPair(source, target, self._number, now, now)

    def _check_tokens(self) -> None:
        for config in (self._source_config, self._target_config):
            expires = getattr(config, "entra_token_expires_at", None)
            if (config is not None and getattr(config, "entra_browser_auth", False) and expires
                    and expires <= time.time() + ENTRA_EXPIRY_MARGIN_SECONDS):
                raise PoolError(
                    "The Microsoft sign-in is about to expire; no more connections can be opened")

    async def _ready(self, pair: ConnectionPair) -> bool:
        """Whether an idle pair can be handed out (healthy, token fresh, answers a ping)."""
        if not pair.healthy or self._token_stale(pair):
            return False
        idle_ping = self._settings.idle_ping_seconds
        if idle_ping and self._clock() - pair.last_used > idle_ping:
            results = await asyncio.gather(
                pair.source.ping(PING_TIMEOUT_SECONDS), pair.target.ping(PING_TIMEOUT_SECONDS))
            return all(results)
        return True

    def _token_stale(self, pair: ConnectionPair) -> bool:
        for config in (self._source_config, self._target_config):
            if (config is not None and getattr(config, "auth_method", None) == AuthMethod.ENTRA
                    and not getattr(config, "entra_browser_auth", False)
                    and self._clock() - pair.opened_at > self._entra_max_age):
                return True
        return False

    # -- release and discard ---------------------------------------------------------

    async def _release(self, pair: ConnectionPair, *, broken: bool) -> None:
        if not broken and pair.healthy and not self._closed:
            try:
                await asyncio.wait_for(
                    asyncio.gather(pair.source.reset_session(), pair.target.reset_session()),
                    RESET_TIMEOUT_SECONDS)
            except Exception:  # includes the timeout: a pair that cannot reset is not reusable
                broken = True
        else:
            broken = True
        if broken:
            await self._discard(pair)
            return
        pair.last_used = self._clock()
        async with self._cond:
            pair.leased = False
            self._idle.append(pair)
            self._cond.notify()

    async def _discard(self, pair: ConnectionPair) -> None:
        async with self._cond:
            self._all.discard(pair)
            if pair in self._idle:
                self._idle.remove(pair)
            pair.leased = False
            self.discarded += 1
            self._cond.notify_all()  # capacity is free again
        await self._close_pair(pair)

    async def _close_pair(self, pair: ConnectionPair) -> None:
        await self._close_pair_adapters(pair.source, pair.target)

    async def _close_pair_adapters(self, *adapters: DatabaseAdapter) -> None:
        timeout = max(self._settings.close_timeout_seconds, 1.0)

        async def close(adapter: DatabaseAdapter) -> None:
            try:
                await asyncio.wait_for(adapter.close(), timeout)
            except Exception as exc:  # includes the timeout; never mask the real error
                logger.warning("pool_adapter_close_failed", extra={"error": repr(exc)})

        await asyncio.gather(*(close(adapter) for adapter in adapters))

    # -- closing -------------------------------------------------------------------

    async def close(self) -> None:
        """Wait for leases (up to ``close_timeout_seconds``), then close every session."""
        async with self._cond:
            self._closed = True
            self._cond.notify_all()
        grace = self._settings.close_timeout_seconds
        if grace > 0:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(grace), self._cond:
                    await self._cond.wait_for(lambda: self.leased_pairs == 0)
        # Close everything left, leased or not, even if this coroutine is cancelled meanwhile.
        await asyncio.shield(self._force_close())

    async def _force_close(self) -> None:
        async with self._cond:
            pairs = list(self._all)
            self._all.clear()
            self._idle.clear()
            self._cond.notify_all()
        await asyncio.gather(*(self._close_pair(pair) for pair in pairs))
        if self._background:
            await asyncio.gather(*list(self._background), return_exceptions=True)
