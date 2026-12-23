"""Live check: the connection-pair pool leaks no database session (skipped without a database).

Needs both MV_DATATYPE_ORACLE_CONFIG and MV_DATATYPE_POSTGRES_CONFIG (see test_key_streaming).
"""

from __future__ import annotations

import asyncio
import contextlib

from app.adapters.factory import adapter_factory
from app.core.config import ConnectionPoolConfig
from app.validators._connection_pool import ConnectionPairPool
from tests.integration.test_key_streaming import _connection_config


async def _sessions(adapter, sql: str) -> int:
    return int((await adapter.execute_query(sql)).scalar())


async def test_leased_pairs_are_closed_and_no_session_is_left_behind():
    source_config = _connection_config("oracle")
    target_config = _connection_config("postgres")
    observer_source = adapter_factory.create(source_config)
    observer_target = adapter_factory.create(target_config)
    await observer_source.connect()
    await observer_target.connect()
    oracle_sql = "SELECT COUNT(*) FROM v$session WHERE username = USER"
    postgres_sql = "SELECT count(*) FROM pg_stat_activity WHERE usename = current_user"
    try:
        before = (await _sessions(observer_source, oracle_sql),
                  await _sessions(observer_target, postgres_sql))
        pool = ConnectionPairPool(
            source_config, target_config,
            ConnectionPoolConfig(acquire_timeout_seconds=30, close_timeout_seconds=10),
            capacity=3)

        async def job():
            async with pool.lease() as pair:
                await pair.source.execute_query("SELECT 1 FROM DUAL")
                await pair.target.execute_query("SELECT 1")
                await asyncio.sleep(0.1)

        await asyncio.gather(*(job() for _ in range(9)))
        assert pool.created <= 3 and pool.leased_pairs == 0
        # a cancelled lease must not leave its sessions open either
        stuck = asyncio.create_task(job())
        await asyncio.sleep(0.05)
        stuck.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stuck
        await pool.close()
        await asyncio.sleep(0.5)  # the databases need a moment to drop closed sessions
        after = (await _sessions(observer_source, oracle_sql),
                 await _sessions(observer_target, postgres_sql))
        assert after == before, (before, after)
    finally:
        await observer_source.close()
        await observer_target.close()
