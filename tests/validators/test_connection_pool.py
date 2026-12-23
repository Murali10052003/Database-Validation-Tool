"""ConnectionPairPool: capacity, exclusive leases, reuse, replacement, cancellation, closing."""

from __future__ import annotations

import asyncio
import time

import pytest

from app.core.config import ConnectionPoolConfig, DatabaseConnectionConfig, MigrationConfig
from app.core.enums import AuthMethod, DatabaseType
from app.core.exceptions import QueryError
from app.validators._connection_pool import (
    ConnectionPairPool,
    PoolAcquireTimeout,
    PoolClosedError,
    PoolError,
    PoolUnavailable,
    compute_capacity,
)
from tests.validators.pool_fakes import PoolLedger


def make_pool(ledger, *, capacity=2, clock=time.monotonic, source="source", target="target",
              **settings):
    defaults = {"acquire_timeout_seconds": 1, "close_timeout_seconds": 1, "idle_ping_seconds": 0}
    pool = ConnectionPairPool(
        source, target, ConnectionPoolConfig(**{**defaults, **settings}), capacity=capacity,
        factory=ledger.factory, clock=clock)
    return pool


# -- capacity --------------------------------------------------------------------------


@pytest.mark.parametrize("kwargs,expected", [
    # defaults: min(8, 8, 6) - 1 = 5 pairs besides the main one
    (dict(max_source=8, max_target=8, source_limit=None, target_limit=None, reserve=2,
          max_total_workers=6), 5),
    # the database limit minus the reserve is the tightest: 10 - 2 = 8 -> still 6 workers
    (dict(max_source=8, max_target=8, source_limit=10, target_limit=10, reserve=2,
          max_total_workers=6), 5),
    # a small limit wins: min(8, 8, 5 - 2, 6) - 1 = 2
    (dict(max_source=8, max_target=8, source_limit=5, target_limit=40, reserve=2,
          max_total_workers=6), 2),
    # the target limit can be the tight one
    (dict(max_source=8, max_target=8, source_limit=40, target_limit=4, reserve=2,
          max_total_workers=6), 1),
    # configured ceilings
    (dict(max_source=3, max_target=8, source_limit=None, target_limit=None, reserve=0,
          max_total_workers=6), 2),
    (dict(max_source=8, max_target=2, source_limit=None, target_limit=None, reserve=0,
          max_total_workers=6), 1),
    (dict(max_source=8, max_target=8, source_limit=None, target_limit=None, reserve=0,
          max_total_workers=1), 0),
    # no room at all: the run goes serial on the main pair
    (dict(max_source=8, max_target=8, source_limit=2, target_limit=None, reserve=2,
          max_total_workers=6), -1),
])
def test_capacity_keeps_the_main_pair_and_respects_every_limit(kwargs, expected):
    assert compute_capacity(**kwargs) == expected


# -- leasing ---------------------------------------------------------------------------


async def test_a_pair_is_never_held_by_two_leases_at_once():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=2)
    held = 0
    peak = 0

    async def job():
        nonlocal held, peak
        async with pool.lease() as pair:
            held += 1
            peak = max(peak, held)
            await asyncio.gather(pair.source.work(), pair.target.work())
            held -= 1

    await asyncio.gather(*(job() for _ in range(8)))
    assert peak == 2 and ledger.violations == []
    assert pool.created == 2 and pool.reused == 6 and pool.leased_pairs == 0
    await pool.close()
    ledger.assert_clean()


async def test_healthy_pairs_are_reused_across_tables_and_partitions():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=3)
    numbers = []
    for _table in range(4):
        for _partition in range(3):
            async with pool.lease() as pair:
                numbers.append(pair.number)
    assert set(numbers) == {1} and pool.created == 1 and pool.reused == 11
    assert ledger.opened == 2  # one source and one target session in total
    await pool.close()
    ledger.assert_clean()


async def test_sessions_open_lazily_only_when_demanded():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=4)
    assert pool.open_pairs == 0 and ledger.opened == 0
    async with pool.lease():
        assert pool.open_pairs == 1 and ledger.opened == 2
    await pool.close()


async def test_pairs_are_opened_without_auto_reconnect_and_with_a_binary_session_request():
    ledger = PoolLedger()
    pool = make_pool(ledger)
    async with pool.lease() as pair:
        assert pair.source.auto_reconnect is False and pair.target.auto_reconnect is False
        assert pair.source.force_binary_session is True
    await pool.close()


async def test_an_invalidated_pair_is_closed_and_replaced_by_a_new_one():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=1)
    async with pool.lease() as first:
        pool.invalidate(first)
    assert pool.open_pairs == 0 and pool.discarded == 1 and ledger.open_sessions == 0
    async with pool.lease() as second:
        assert second.number == 2 and second is not first
    assert pool.created == 2
    await pool.close()
    ledger.assert_clean()


async def test_a_pair_that_lost_its_connection_while_idle_is_replaced_lazily():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=1)
    async with pool.lease() as pair:
        pass
    pair.target.drop("network")
    assert pool.idle_pairs == 1  # not noticed until it is needed
    async with pool.lease() as replacement:
        assert replacement is not pair and replacement.healthy
    assert pool.discarded == 1
    await pool.close()
    ledger.assert_clean()


async def test_a_lost_connection_is_never_silently_reconnected():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=1)
    async with pool.lease() as pair:
        pair.source.drop("call timeout")
        with pytest.raises(Exception, match="automatic reconnection is disabled"):
            await pair.source.connect()
    assert pool.discarded == 1  # the pair was unhealthy at release
    await pool.close()


async def test_a_connection_level_error_discards_the_pair_but_a_sql_error_keeps_it():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=1)
    with pytest.raises(QueryError):
        async with pool.lease() as pair:
            raise QueryError("Oracle query failed: ORA-03113: end-of-file on communication channel")
    assert pool.discarded == 1
    with pytest.raises(QueryError):
        async with pool.lease() as kept:
            raise QueryError("Oracle query failed: ORA-00942: table or view does not exist")
    assert pool.discarded == 1 and kept.number == 2
    async with pool.lease() as again:
        assert again is kept  # reused after a plain SQL error
    await pool.close()
    assert pair.number == 1


async def test_a_failing_session_reset_discards_the_pair():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=1)
    async with pool.lease() as pair:
        pair.target.reset_error = RuntimeError("cannot roll back")
    assert pool.discarded == 1 and ledger.open_sessions == 0
    async with pool.lease() as fresh:
        assert fresh is not pair
    await pool.close()


async def test_a_released_pair_is_reset_on_both_sides():
    ledger = PoolLedger()
    pool = make_pool(ledger)
    async with pool.lease() as pair:
        pass
    assert (pair.source.resets, pair.target.resets) == (1, 1)
    await pool.close()


# -- waiting, timeouts, capacity ---------------------------------------------------------


async def test_a_job_waits_for_a_free_pair_and_gets_it_when_one_is_released():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=1)
    order = []

    async def holder():
        async with pool.lease() as pair:
            order.append("first")
            await asyncio.sleep(0.1)
            return pair

    async def waiter():
        await asyncio.sleep(0.02)
        async with pool.lease() as pair:
            order.append("second")
            return pair

    first, second = await asyncio.gather(holder(), waiter())
    assert order == ["first", "second"] and first is second
    await pool.close()


async def test_waiting_for_a_pair_times_out():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=1, acquire_timeout_seconds=0.1)
    async with pool.lease():
        started = time.monotonic()
        with pytest.raises(PoolAcquireTimeout):
            async with pool.lease():
                pass
        assert 0.05 < time.monotonic() - started < 1
    await pool.close()
    ledger.assert_clean()


async def test_zero_capacity_means_no_pairs_and_the_caller_goes_serial():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=0)
    with pytest.raises(PoolUnavailable):
        async with pool.lease():
            pass
    assert ledger.opened == 0
    await pool.close()


async def test_a_failed_open_frees_its_slot_and_closes_the_half_open_pair():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=1)
    ledger.fail_connect.add("target")
    with pytest.raises(Exception, match="too many connections"):
        async with pool.lease():
            pass
    assert ledger.open_sessions == 0 and pool.open_pairs == 0  # the source session was closed
    ledger.fail_connect.clear()
    async with pool.lease() as pair:  # the slot is usable again
        assert pair.healthy
    await pool.close()
    ledger.assert_clean()


# -- idle ping -------------------------------------------------------------------------


async def test_a_pair_idle_for_long_is_pinged_and_a_dead_one_is_replaced():
    ledger = PoolLedger()
    now = [0.0]
    pool = make_pool(ledger, capacity=1, clock=lambda: now[0], idle_ping_seconds=30)
    async with pool.lease() as pair:
        pass
    now[0] = 10  # used recently: no ping
    async with pool.lease():
        pass
    assert pair.source.pings == 0
    now[0] = 100  # idle for 90 s
    async with pool.lease() as pinged:
        assert pinged is pair and pair.source.pings == 1 and pair.target.pings == 1
    now[0] = 200
    pair.target.ping_ok = False
    async with pool.lease() as fresh:
        assert fresh is not pair
    assert pool.discarded == 1
    await pool.close()
    ledger.assert_clean()


# -- cancellation and closing ----------------------------------------------------------


async def test_cancelling_a_job_during_a_lease_releases_its_pair_and_leaks_no_session():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=2)

    async def job():
        async with pool.lease() as pair:
            await pair.source.work(30)

    task = asyncio.create_task(job())
    await asyncio.sleep(0.05)
    assert pool.leased_pairs == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert pool.leased_pairs == 0 and pool.open_pairs == 0 and ledger.open_sessions == 0
    assert pool.discarded == 1  # a pair that was cancelled mid-call is never reused
    await pool.close()
    ledger.assert_clean()


async def test_close_waits_for_leases_within_the_grace_period():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=1, close_timeout_seconds=2)
    finished = []

    async def job():
        async with pool.lease():
            await asyncio.sleep(0.15)
            finished.append(True)

    task = asyncio.create_task(job())
    await asyncio.sleep(0.03)
    await pool.close()
    await task
    assert finished == [True]  # the lease completed before sessions were force-closed
    ledger.assert_clean()


async def test_close_with_outstanding_leases_force_closes_after_the_grace_period():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=2, close_timeout_seconds=0.1)
    entered = asyncio.Event()

    async def job():
        async with pool.lease() as pair:
            entered.set()
            await pair.source.work(30)

    task = asyncio.create_task(job())
    await entered.wait()
    started = time.monotonic()
    await pool.close()
    assert time.monotonic() - started < 1.5
    assert ledger.open_sessions == 0 and pool.closed
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(PoolClosedError):
        async with pool.lease():
            pass
    ledger.assert_clean()


async def test_close_is_bounded_when_a_session_will_not_close_and_is_idempotent():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=1, close_timeout_seconds=0.1)
    async with pool.lease() as pair:
        pass
    pair.source.hang_on_close = True
    started = time.monotonic()
    await pool.close()
    assert time.monotonic() - started < 2.5
    await pool.close()  # a second close is harmless
    assert pair.target.close_calls == 1


async def test_close_survives_being_cancelled_and_still_closes_every_session():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=2, close_timeout_seconds=5)

    async def job():
        async with pool.lease() as pair:
            await pair.source.work(30)

    task = asyncio.create_task(job())
    await asyncio.sleep(0.05)
    closing = asyncio.create_task(pool.close())
    await asyncio.sleep(0.05)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.05)
    assert ledger.open_sessions == 0


async def test_waiters_are_woken_with_an_error_when_the_pool_closes():
    ledger = PoolLedger()
    pool = make_pool(ledger, capacity=1, acquire_timeout_seconds=30, close_timeout_seconds=0.1)
    entered = asyncio.Event()

    async def holder():
        async with pool.lease() as pair:
            entered.set()
            await pair.source.work(30)

    hold = asyncio.create_task(holder())
    await entered.wait()
    waiting = asyncio.create_task(pool.lease().__aenter__())
    await asyncio.sleep(0.05)
    await pool.close()
    with pytest.raises(PoolClosedError):
        await waiting
    hold.cancel()
    with pytest.raises(asyncio.CancelledError):
        await hold


# -- tokens ----------------------------------------------------------------------------


def entra_config(**extra):
    return DatabaseConnectionConfig(type=DatabaseType.AZURE_POSTGRESQL, host="h", database="d",
                                    username="u", auth_method=AuthMethod.ENTRA, **extra)


async def test_a_pair_opened_from_the_credential_chain_is_recycled_before_its_token_ages_out():
    ledger = PoolLedger()
    now = [0.0]
    pool = ConnectionPairPool(
        "source", entra_config(), ConnectionPoolConfig(idle_ping_seconds=0), capacity=1,
        factory=ledger.factory, clock=lambda: now[0], entra_max_age=100)
    async with pool.lease() as first:
        pass
    now[0] = 50
    async with pool.lease() as same:
        assert same is first
    now[0] = 150  # older than the allowed age: reconnect to get a fresh token
    async with pool.lease() as fresh:
        assert fresh is not first
    await pool.close()
    ledger.assert_clean()


async def test_no_new_pair_is_opened_when_a_browser_token_is_about_to_expire():
    ledger = PoolLedger()
    config = entra_config()
    config.entra_browser_auth = True
    config.entra_token_expires_at = int(time.time()) + 30
    pool = ConnectionPairPool("source", config, ConnectionPoolConfig(), capacity=2,
                              factory=ledger.factory)
    with pytest.raises(PoolError, match="about to expire"):
        async with pool.lease():
            pass
    assert ledger.opened == 0
    await pool.close()


# -- the context ------------------------------------------------------------------------


def _context(monkeypatch, mode, source_limit=None, target_limit=None):
    from tests.validators.full_data_fakes import ORACLE, POSTGRES, StreamingAdapter, database_model
    from tests.validators.test_data_validators import _ctx

    source = StreamingAdapter(ORACLE, [], [])
    target = StreamingAdapter(POSTGRES, [], [])

    async def limit(value):
        return value

    source.get_connection_limit = lambda: limit(source_limit)
    target.get_connection_limit = lambda: limit(target_limit)
    ctx = _ctx(source, target, database_model(ORACLE, "HR", []), database_model(POSTGRES, "hr", []))
    ctx.config.validation.mode = mode
    return ctx


async def test_the_pool_exists_only_for_full_data_runs():
    ctx = _context(None, "standard")
    with pytest.raises(RuntimeError, match="only available for full data"):
        await ctx.get_connection_pool()
    assert ctx.connection_pool is None
    await ctx.close_connection_pool()  # nothing to close


async def test_the_context_creates_one_pool_sized_from_the_discovered_limits():
    ctx = _context(None, "full_data", source_limit=5, target_limit=50)
    ctx.source_adapter.config = ctx.target_adapter.config = object()
    pool = await ctx.get_connection_pool()
    assert await ctx.get_connection_pool() is pool  # one pool per run
    assert pool.capacity == 2  # min(8, 8, 5 - 2, 6) - 1
    assert ctx.connection_pool is pool
    await ctx.close_connection_pool()
    assert pool.closed and ctx.connection_pool is None


async def test_a_context_without_connection_settings_has_no_pool_capacity():
    ctx = _context(None, "full_data")  # fake adapters carry no connection config
    pool = await ctx.get_connection_pool()
    assert pool.capacity == 0
    await ctx.close_connection_pool()


async def test_the_engine_closes_the_pool_after_the_run_even_when_profiling_close_fails(
    monkeypatch,
):
    from app.core.enums import ValidationProfile
    from app.validators.engine import ValidationEngine

    ctx = _context(monkeypatch, "full_data")
    ctx.source_adapter.config = ctx.target_adapter.config = object()
    pool = await ctx.get_connection_pool()

    async def broken_close():
        raise RuntimeError("profiling close failed")

    async def stop(self, context, profile, progress=None):
        return []

    monkeypatch.setattr(ValidationEngine, "_run", stop)
    ctx.close_profiling = broken_close
    with pytest.raises(RuntimeError, match="profiling close failed"):
        await ValidationEngine().run(ctx, ValidationProfile.STANDARD)
    assert pool.closed and ctx.connection_pool is None


def test_a_standard_configuration_carries_the_pool_settings_without_using_them():
    config = MigrationConfig(
        migration={"name": "x"}, source={"type": "oracle", "host": "h", "service": "s",
                                         "username": "u"},
        target={"type": "azure_postgresql", "host": "h", "database": "d", "username": "u"})
    assert config.validation.mode == "standard"
    assert config.validation.connection_pool.max_source_connections == 8
