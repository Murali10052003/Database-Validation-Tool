"""Fake adapters that fail when one connection is used by two coroutines at once."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from tests.validators.test_profiler import FakeDb


class ConcurrencyViolation(AssertionError):
    pass


class ConnectionLedger:
    """Shared by every adapter of one test; violations are recorded because the code under
    test may swallow the exception raised at the point of misuse."""

    def __init__(self) -> None:
        self.violations: list[str] = []
        self.adapters: list[ConcurrencyRecordingAdapter] = []
        self.active = 0
        self.peak = 0

    def assert_clean(self) -> None:
        assert not self.violations, self.violations
        assert self.active == 0, "a call is still running"


class ConcurrencyRecordingAdapter(FakeDb):
    def __init__(self, db_type, ledger: ConnectionLedger, label: str, **kwargs) -> None:
        super().__init__(db_type, **kwargs)
        self.ledger, self.label = ledger, label
        self.in_use = 0
        self.uses = 0
        self.close_calls = 0
        self.hang_on_close = False
        ledger.adapters.append(self)

    @asynccontextmanager
    async def _exclusive(self, operation: str):
        if self.in_use:
            message = f"{self.label}: {operation} while another call was running"
            self.ledger.violations.append(message)
            raise ConcurrencyViolation(message)
        self.in_use += 1
        self.uses += 1
        self.ledger.active += 1
        self.ledger.peak = max(self.ledger.peak, self.ledger.active)
        try:
            yield
        finally:
            self.in_use -= 1
            self.ledger.active -= 1

    async def close(self) -> None:
        self.close_calls += 1
        if self.hang_on_close:
            await asyncio.sleep(3600)
        self.closed = True

    async def get_table_profile(self, schema, table, request, key_range=None):
        async with self._exclusive("get_table_profile"):
            return await super().get_table_profile(schema, table, request, key_range)

    async def get_row_count(self, schema, table):
        async with self._exclusive("get_row_count"):
            return await super().get_row_count(schema, table)

    async def get_row_count_estimate(self, schema, table):
        async with self._exclusive("get_row_count_estimate"):
            return await super().get_row_count_estimate(schema, table)

    async def get_key_range(self, schema, table, column):
        async with self._exclusive("get_key_range"):
            return await super().get_key_range(schema, table, column)
