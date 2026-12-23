"""GET /api/runs/{id}/progress: live snapshot first, last progress events as the fallback."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api import routes
from app.core.config import Settings
from app.core.progress import ProgressTracker, run_progress_key
from app.services.run_log_service import RunLogService

RUN = "a" * 12


@pytest.fixture
def logs(tmp_path, monkeypatch):
    service = RunLogService(Settings(run_log_dir=tmp_path / "logs", report_dir=tmp_path / "r"))
    monkeypatch.setattr(routes, "_run_logs", service)
    monkeypatch.setattr(routes, "run_progress", ProgressTracker())
    service.start(RUN, "demo", "standard")
    return service


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(routes.router)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def tick(logs, table, rows_done, **extra):
    logs.append(RUN, "info", "full_data_compare", "full_compare_progress", table=table,
                rows_done=rows_done, est_rows=1000, rows_per_sec=500.0, eta_seconds=2.0,
                partitions_done=0, partitions_total=1, mismatches=extra.get("mismatches", 0))


async def test_an_unknown_run_is_a_404_and_a_run_without_progress_is_empty(client, logs):
    async with client:
        assert (await client.get("/api/runs/" + "b" * 12 + "/progress")).status_code == 404
        body = (await client.get(f"/api/runs/{RUN}/progress")).json()
    assert body == {"run_id": RUN, "state": "running", "source": "none",
                    "stage": "full_data_compare", "tables": []}


async def test_the_live_snapshot_is_served_first(client, logs):
    routes.run_progress.publish(run_progress_key(RUN), {"state": "running", "tables": {
        "HR.B": {"state": "running", "rows_done": 5, "est_rows": 10, "rows_per_sec": 1.0,
                 "eta_seconds": 5.0, "partitions_done": 0, "partitions_total": 4,
                 "mismatches": 2},
        "HR.A": {"state": "completed", "rows_done": 10, "est_rows": 10, "rows_per_sec": 2.0,
                 "eta_seconds": None, "partitions_done": 1, "partitions_total": 1,
                 "mismatches": 0, "stage": "ignored"}}})
    tick(logs, "HR.OLD", 1)  # events are not consulted while a live snapshot exists
    async with client:
        body = (await client.get(f"/api/runs/{RUN}/progress")).json()
    assert body["source"] == "live"
    assert [t["table"] for t in body["tables"]] == ["HR.A", "HR.B"]
    assert body["tables"][1] == {
        "table": "HR.B", "state": "running", "rows_done": 5, "est_rows": 10, "rows_per_sec": 1.0,
        "eta_seconds": 5.0, "partitions_done": 0, "partitions_total": 4, "mismatches": 2}


async def test_without_a_snapshot_the_last_progress_event_of_each_table_is_used(client, logs):
    tick(logs, "HR.A", 100)
    tick(logs, "HR.A", 600, mismatches=3)
    tick(logs, "HR.B", 50)
    logs.append(RUN, "info", "full_data_compare", "full_compare_table_finished", table="HR.B",
                status="PASS", mismatches=0)
    async with client:
        body = (await client.get(f"/api/runs/{RUN}/progress")).json()
    assert body["source"] == "events"
    a, b = body["tables"]
    assert (a["table"], a["state"], a["rows_done"], a["mismatches"]) == ("HR.A", "running", 600, 3)
    assert (b["table"], b["state"], b["rows_done"]) == ("HR.B", "completed", 50)


async def test_an_errored_table_is_reported_failed_and_no_value_fields_exist(client, logs):
    tick(logs, "HR.A", 10)
    logs.append(RUN, "warning", "full_data_compare", "full_compare_table_finished", table="HR.A",
                status="ERROR", mismatches=0, rows="SECRET")  # not a whitelisted field
    async with client:
        response = await client.get(f"/api/runs/{RUN}/progress")
    assert response.json()["tables"][0]["state"] == "failed"
    assert "SECRET" not in response.text


async def test_queued_and_skipped_tables_are_listed_before_and_without_any_progress(client, logs):
    for table in ("HR.A", "HR.B", "HR.C"):
        logs.append(RUN, "info", "full_data_compare", "full_compare_table_queued", table=table)
    tick(logs, "HR.A", 10)
    logs.append(RUN, "info", "full_data_compare", "full_compare_table_skipped", table="HR.C")
    async with client:
        body = (await client.get(f"/api/runs/{RUN}/progress")).json()
    assert [(t["table"], t["state"]) for t in body["tables"]] == [
        ("HR.A", "running"), ("HR.B", "pending"), ("HR.C", "skipped")]


async def test_a_table_cancelled_by_the_user_is_reported_cancelled(client, logs):
    logs.append(RUN, "info", "full_data_compare", "full_compare_table_queued", table="HR.A")
    tick(logs, "HR.B", 10)
    logs.append(RUN, "warning", "full_data_compare", "full_compare_table_finished", table="HR.A",
                status="CANCELLED", mismatches=0)
    logs.append(RUN, "warning", "full_data_compare", "full_compare_table_finished", table="HR.B",
                status="CANCELLED", mismatches=0)
    async with client:
        body = (await client.get(f"/api/runs/{RUN}/progress")).json()
    assert [(t["table"], t["state"]) for t in body["tables"]] == [
        ("HR.A", "cancelled"), ("HR.B", "cancelled")]
