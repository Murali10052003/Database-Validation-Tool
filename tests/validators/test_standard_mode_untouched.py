"""A standard run never creates the connection pool and never streams rows by key."""

from __future__ import annotations

import pytest

from app.validators import _connection_pool
from app.validators.profiling import job_outcome
from tests.validators.concurrency_fakes import ConcurrencyRecordingAdapter
from tests.validators.test_profiling_connections import Harness, _run_engine


async def test_a_standard_run_never_creates_the_pool_or_streams_by_key(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("a standard run must not touch full data machinery")

    monkeypatch.setattr(_connection_pool.ConnectionPairPool, "__init__", forbidden)
    monkeypatch.setattr(ConcurrencyRecordingAdapter, "stream_rows_by_key", forbidden,
                        raising=False)
    h = Harness(monkeypatch, tables=2, workers=2, selected=("row_count",))
    assert h.ctx.config.validation.mode == "standard"

    async def consume(ctx):
        for name in h.names:
            await job_outcome(ctx, "HR", name)
        return []

    await _run_engine(monkeypatch, h, ["row_count"], {"row_count": consume})
    assert h.ctx.connection_pool is None
    with pytest.raises(RuntimeError, match="only available for full data"):
        await h.ctx.get_connection_pool()
