"""Cancelling a running validation: it stops, keeps what was compared and the report says so."""

from __future__ import annotations

import asyncio
import threading

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.adapters.factory import adapter_factory
from app.api import routes
from app.core.config import MigrationConfig, Settings
from app.core.enums import DatabaseType, ValidationCategory, ValidationStatus
from app.models.result import ValidationResult
from app.models.schema import SchemaModel
from app.models.table import TableModel
from app.reporting.report_view import build_report_view
from app.services.background_validation import BackgroundValidation
from app.services.migration_service import MigrationService
from app.validators.base import Validator
from tests.conftest import MockAdapter


async def test_cancel_stops_the_run_and_the_report_says_it_was_cancelled(
        tmp_path, monkeypatch, oracle_conn_config, pg_conn_config):
    from app.core.catalog import Catalog

    service = MigrationService(Settings(run_log_dir=tmp_path / "logs", report_dir=tmp_path / "reports"))
    entered = threading.Event()

    class Blocking(Validator):
        name = "row_count"
        category = ValidationCategory.ROW_COUNT

        async def validate(self, ctx):
            ctx.record_result(ValidationResult(
                check_id="row_count:HR.T", category=ValidationCategory.ROW_COUNT,
                status=ValidationStatus.PASS))
            entered.set()
            await asyncio.Future()

    schema = SchemaModel(name="HR", tables=[TableModel(schema_name="HR", name="T")])
    monkeypatch.setattr(adapter_factory, "create",
                        lambda connection: MockAdapter(DatabaseType.ORACLE, [schema]))
    service._validation._engine._registry["row_count"] = Blocking
    monkeypatch.setattr(routes, "_run_logs", service._logs)
    monkeypatch.setattr(routes, "_report_service", service._reports)
    worker = BackgroundValidation(service)
    app = FastAPI()
    app.state.validation_worker = worker
    app.include_router(routes.router)
    config = MigrationConfig(migration={"name": "Cancelled"}, source=oracle_conn_config,
                             target=pg_conn_config, validation={"profile": "quick"})
    try:
        run_id = worker.submit(config)
        assert await asyncio.to_thread(entered.wait, 5)
        thread = worker._thread
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.post("/api/runs/" + "9" * 12 + "/cancel")).status_code == 404
            response = await client.post(f"/api/runs/{run_id}/cancel")
            assert response.status_code == 202 and response.json()["state"] == "cancelling"
            assert (await client.post(f"/api/runs/{run_id}/cancel")).status_code == 202  # idempotent
            await asyncio.to_thread(thread.join, 10)
            assert not thread.is_alive()
            run = (await client.get(f"/api/runs/{run_id}")).json()
            assert run["state"] == "cancelled" and run["report_id"] == run_id
            report = (await client.get(f"/api/reports/{run_id}")).json()
            assert report["coverage"]["cancelled"] is True
            assert report["overall_status"] == "WARNING"  # never PASS
            assert [r["check_id"] for r in report["results"]
                    if r["check_id"].startswith("row_count")] == ["row_count:HR.T"]
            listed = (await client.get("/api/reports")).json()
            assert [item["cancelled"] for item in listed] == [True]
            assert (await client.post(f"/api/runs/{run_id}/cancel")).status_code == 409  # over
        assert Catalog().run_state(run_id)["status"] == "cancelled"
        view = build_report_view(service._reports.load(run_id))
        assert view.headline.startswith("CANCELLED run.")
        assert "stopped by the user" in view.run.warning
    finally:
        await asyncio.to_thread(worker.shutdown)


async def test_a_finished_report_does_not_mention_cancellation(tmp_path, monkeypatch,
                                                              oracle_conn_config, pg_conn_config):
    service = MigrationService(Settings(run_log_dir=tmp_path / "logs", report_dir=tmp_path / "reports"))
    schema = SchemaModel(name="HR", tables=[TableModel(schema_name="HR", name="T")])
    monkeypatch.setattr(adapter_factory, "create",
                        lambda connection: MockAdapter(DatabaseType.ORACLE, [schema]))
    config = MigrationConfig(migration={"name": "Done"}, source=oracle_conn_config,
                             target=pg_conn_config, validation={"profile": "quick"})
    run = await service.run_validation(config)
    assert not run.report.coverage.cancelled
    assert '"cancelled"' not in run.report.coverage.model_dump_json()
