"""ProfileRunner connection ownership: dedicated pairs, serial fallback and cleanup."""

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace

import pytest

from app.adapters.factory import adapter_factory
from app.core.enums import DatabaseType, ValidationCategory, ValidationProfile, ValidationStatus
from app.validators import profiling
from app.validators.base import Validator
from app.validators.engine import ValidationEngine
from app.validators.profiling import ensure_profiles, job_outcome
from tests.validators.concurrency_fakes import (
    ConcurrencyRecordingAdapter,
    ConnectionLedger,
)
from tests.validators.test_profiler import _setup

ORACLE, POSTGRES = DatabaseType.ORACLE, DatabaseType.AZURE_POSTGRESQL


class Harness:
    def __init__(self, monkeypatch, *, tables=6, workers=3, pairs_available=None, delay=0.02,
                 selected=("row_count",)):
        self.ledger = ConnectionLedger()
        self.extras: list[ConcurrencyRecordingAdapter] = []
        self.pairs_created = 0
        self.names = [f"T{i}" for i in range(1, tables + 1)]

        def make(db_type):
            if db_type == ORACLE:
                if pairs_available is not None and self.pairs_created >= pairs_available:
                    raise OSError("too many connections")
                self.pairs_created += 1
            adapter = ConcurrencyRecordingAdapter(
                db_type, self.ledger, f"extra-{len(self.extras)}", delay=delay)
            self.extras.append(adapter)
            return adapter

        monkeypatch.setattr(adapter_factory, "create", lambda config: config.make())
        self.source = ConcurrencyRecordingAdapter(ORACLE, self.ledger, "main-source", delay=delay)
        self.target = ConcurrencyRecordingAdapter(POSTGRES, self.ledger, "main-target",
                                                  delay=delay)
        self.source.config = SimpleNamespace(make=lambda: make(ORACLE))
        self.target.config = SimpleNamespace(make=lambda: make(POSTGRES))
        self.ctx = _setup(self.source, self.target, selected, names=self.names)
        self.ctx.config.validation.data.parallel_workers = workers

    async def profile_all(self):
        await ensure_profiles(self.ctx)
        return [await job_outcome(self.ctx, "HR", name) for name in self.names]


async def test_main_pair_is_never_used_when_dedicated_pairs_are_available(monkeypatch):
    h = Harness(monkeypatch, workers=3)
    outcomes = await h.profile_all()
    assert all(o.source.row_count == 100 for o in outcomes)
    assert h.source.uses == 0 and h.target.uses == 0
    assert len(h.extras) == 6 and all(a.uses > 0 for a in h.extras)
    assert h.ledger.peak >= 4  # pairs really overlap, each connection one call at a time
    h.ledger.assert_clean()
    await h.ctx.close_profiling()


async def test_a_pair_is_never_leased_twice_when_jobs_outnumber_workers(monkeypatch):
    h = Harness(monkeypatch, tables=12, workers=2)
    await h.profile_all()
    h.ledger.assert_clean()
    assert len(h.extras) == 4 and sum(a.uses for a in h.extras) == 24
    await h.ctx.close_profiling()


async def test_fewer_pairs_than_requested_still_leave_the_main_pair_alone(monkeypatch):
    h = Harness(monkeypatch, workers=4, pairs_available=1)
    await h.profile_all()
    assert h.pairs_created == 1 and h.source.uses == 0 and h.target.uses == 0
    h.ledger.assert_clean()
    await h.ctx.close_profiling()


async def test_without_dedicated_pairs_the_main_pair_is_used_strictly_serially(
    monkeypatch, caplog
):
    h = Harness(monkeypatch, workers=4, pairs_available=0)
    with caplog.at_level(logging.WARNING):
        await ensure_profiles(h.ctx)
    assert any("profile_main_pair_fallback" in r.getMessage() for r in caplog.records)
    runner = h.ctx.profile_runner
    assert runner.serial_fallback
    # every profiling task finished before control returned: nothing else can touch the pair
    assert all(task.done() for task in runner.tasks.values())
    assert h.ledger.active == 0
    outcomes = [await job_outcome(h.ctx, "HR", name) for name in h.names]
    assert all(o.source.row_count == 100 for o in outcomes)
    assert h.source.uses == 6 and h.target.uses == 6 and h.ledger.peak == 2  # source+target
    h.ledger.assert_clean()
    await h.ctx.close_profiling()
    assert h.source.close_calls == 0  # nothing was interrupted, so the main pair stays open


async def test_close_profiling_cancels_drains_and_closes_every_pair(monkeypatch):
    h = Harness(monkeypatch, tables=6, workers=2, delay=5.0)
    await ensure_profiles(h.ctx)
    await asyncio.sleep(0.05)
    runner = h.ctx.profile_runner
    tasks = list(runner.tasks.values())
    assert any(not t.done() for t in tasks)
    await h.ctx.close_profiling()
    assert all(t.done() for t in tasks)
    assert all(a.close_calls == 1 and a.closed for a in h.extras)
    assert h.source.uses == 0 and h.ledger.active == 0
    assert h.ctx.profiles is None and h.ctx.profile_runner is None
    h.ledger.assert_clean()


async def test_close_profiling_is_bounded_when_a_connection_will_not_close(monkeypatch):
    monkeypatch.setattr(profiling, "CLOSE_TIMEOUT_SECONDS", 0.05)
    h = Harness(monkeypatch, tables=2, workers=2)
    await h.profile_all()
    h.extras[0].hang_on_close = True
    started = time.monotonic()
    await h.ctx.close_profiling()
    assert time.monotonic() - started < 2
    assert all(a.close_calls == 1 for a in h.extras)
    assert all(a.closed for a in h.extras[1:])


async def test_cancelled_serial_fallback_resets_the_main_connections(monkeypatch):
    h = Harness(monkeypatch, tables=3, workers=2, pairs_available=0, delay=5.0)
    starting = asyncio.create_task(ensure_profiles(h.ctx))
    await asyncio.sleep(0.05)
    assert h.source.in_use == 1
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting
    await h.ctx.close_profiling()
    assert h.source.close_calls == 1 and h.target.close_calls == 1
    assert h.ledger.active == 0
    h.ledger.assert_clean()


class _Stub(Validator):
    category = ValidationCategory.TABLE

    def __init__(self, name, action):
        self.name, self._action = name, action

    async def validate(self, ctx):
        return await self._action(ctx)


async def _run_engine(monkeypatch, h, selected, actions):
    h.ctx.config.validation.selected_checks = list(selected)
    h.ctx.selected_checks = None  # the engine sets it

    async def discover(engine, context, **kwargs):
        context.source_model, context.target_model = h.ctx.source_model, h.ctx.target_model

    monkeypatch.setattr(ValidationEngine, "_discover", discover)
    engine = ValidationEngine()
    for name, action in actions.items():
        engine._registry[name] = lambda name=name, action=action: _Stub(name, action)
    return await engine.run(h.ctx, ValidationProfile.CUSTOM)


async def test_engine_closes_profiling_right_after_the_last_profile_consumer(monkeypatch):
    h = Harness(monkeypatch, tables=2, workers=2, selected=("row_count",))
    seen = {}

    async def consume(ctx):
        for name in h.names:
            await job_outcome(ctx, "HR", name)
        return []

    async def later(ctx):
        seen["runner_after_consumer"] = ctx.profile_runner
        seen["extras_closed"] = [a.closed for a in h.extras]
        return []

    await _run_engine(monkeypatch, h, ["row_count", "custom_query"],
                      {"row_count": consume, "custom_query": later})
    assert seen["runner_after_consumer"] is None
    assert seen["extras_closed"] and all(seen["extras_closed"])


async def test_a_validator_that_raises_mid_stage_leaves_no_running_tasks(monkeypatch):
    h = Harness(monkeypatch, tables=4, workers=2, delay=5.0, selected=("row_count",))
    started = {}

    async def explode(ctx):
        await ensure_profiles(ctx)
        started["runner"] = ctx.profile_runner
        await asyncio.sleep(0.05)
        raise RuntimeError("boom")

    results = await _run_engine(monkeypatch, h, ["row_count"], {"row_count": explode})
    assert any(r.status == ValidationStatus.ERROR and r.error == "boom" for r in results)
    runner = started["runner"]
    assert runner.tasks and all(t.done() for t in runner.tasks.values())
    assert all(a.closed for a in h.extras) and h.ledger.active == 0
    assert h.ctx.profile_runner is None
    h.ledger.assert_clean()
