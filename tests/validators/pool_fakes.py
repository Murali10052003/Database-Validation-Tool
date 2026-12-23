"""Fake adapters and a ledger for connection-pool tests: sessions, concurrency, health."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from app.core.enums import DatabaseType
from app.core.exceptions import ConnectionError as AdapterConnectionError
from tests.conftest import MockAdapter


class PoolLedger:
    """Counts sessions and records misuse (a violation is also raised, but the code under test
    may swallow it)."""

    def __init__(self) -> None:
        self.violations: list[str] = []
        self.adapters: list[PoolFake] = []
        self.opened = 0
        self.closed = 0
        self.fail_connect: set[str] = set()  # labels ("source"/"target") whose connect fails

    @property
    def open_sessions(self) -> int:
        return sum(1 for adapter in self.adapters if adapter.is_connected)

    def factory(self, label_config):
        adapter = PoolFake(self, label_config)
        self.adapters.append(adapter)
        return adapter

    def assert_clean(self) -> None:
        assert not self.violations, self.violations
        assert self.open_sessions == 0, "sessions were leaked"


class PoolFake(MockAdapter):
    def __init__(self, ledger: PoolLedger, label: str) -> None:
        super().__init__(DatabaseType.ORACLE, [])
        self.ledger = ledger
        self.label = label if isinstance(label, str) else "config"
        self._connection = None
        self.in_use = 0
        self.uses = 0
        self.pings = 0
        self.resets = 0
        self.ping_ok = True
        self.reset_error: Exception | None = None
        self.hang_on_close = False
        self.close_calls = 0

    async def connect(self) -> None:
        if self._connection is not None:
            return
        self._require_reconnect_allowed()
        if self.label in self.ledger.fail_connect:
            raise AdapterConnectionError("too many connections")
        self._connection = object()
        self._mark_connected()
        self.ledger.opened += 1

    async def close(self) -> None:
        self.close_calls += 1
        if self.hang_on_close:
            await asyncio.sleep(3600)
        if self._connection is not None:
            self._connection = None
            self.ledger.closed += 1

    async def ping(self, timeout: float = 5.0) -> bool:
        self.pings += 1
        return self.ping_ok and self.is_connected

    async def reset_session(self) -> None:
        self.resets += 1
        if self.reset_error is not None:
            raise self.reset_error

    def drop(self, reason: str = "network") -> None:
        """Lose the connection behind the pool's back."""
        self._connection = None
        self._mark_lost(reason)
        self.ledger.closed += 1

    @asynccontextmanager
    async def exclusive(self, operation: str = "work"):
        if self.in_use:
            message = f"{self.label}: {operation} while another call was running"
            self.ledger.violations.append(message)
            raise AssertionError(message)
        self.in_use += 1
        self.uses += 1
        try:
            yield
        finally:
            self.in_use -= 1

    async def work(self, seconds: float = 0.01) -> None:
        async with self.exclusive():
            await asyncio.sleep(seconds)
