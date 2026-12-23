"""Full-data results in the exports and the mismatch-key download endpoint."""

from __future__ import annotations

import csv
import io

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api import routes
from app.core.catalog import Catalog
from app.core.config import MigrationConfig, Settings
from app.core.enums import ValidationCategory, ValidationStatus
from app.models.result import FullCompareDetail, OmittedColumn, PartitionDetail, ValidationResult
from app.reporting.csv_report import render_summary_csv
from app.reporting.full_compare_summary import compact, incomplete_reason, summary_line
from app.reporting.html_report import render_html
from app.reporting.report_builder import ReportBuilder, report_mode
from app.services.report_service import ReportService
from app.services.run_log_service import RunLogService

SECRET = "ssn-123-45-6789"
RUN = "a" * 12


def detail(**kw) -> FullCompareDetail:
    values = dict(
        encoding_version="FDV-ENC v2", key_columns=["ID"], compared_columns=["NAME"],
        source_rows=48_200_000, target_rows=48_200_000, matched=48_198_793, changed=1204,
        missing_in_target=3, complete=True, rows_verified=48_200_000,
        sample_keys={"changed": [[1], [2]], "missing": [[9]]}, keys_written=1207,
        changed_column_counts={"NAME": 1204}, drill_down_rows=1000,
        problem_rows=[{"key": [1], "problem": "changed", "columns": ["NAME"]},
                      {"key": [9], "problem": "missing_in_target", "columns": []}],
        problem_rows_total=1207,
        omitted_columns=[OmittedColumn(name="NOTES", reason="CLOB")])
    values.update(kw)
    return FullCompareDetail(**values)


def result(status=ValidationStatus.FAIL, **kw) -> ValidationResult:
    return ValidationResult(
        check_id="full_data_compare", category=ValidationCategory.FULL_DATA,
        source_object="HR.EMP", target_object="hr.emp", status=status,
        message="compared", full_compare=detail(**kw))


def test_the_summary_line_for_a_complete_and_an_incomplete_result():
    assert summary_line(detail()) == "1,204 changed · 3 missing · 0 extra of 48.2M rows"
    partitions = [PartitionDetail(no=i, status="completed") for i in range(24)]
    partitions[6] = PartitionDetail(no=6, status="failed")
    broken = detail(changed=0, missing_in_target=0, complete=False, failure="partition_failed",
                    partitions=partitions)
    assert summary_line(broken) == "Incomplete: partition 7/24 failed"
    with_counts = detail(complete=False, cancelled=True)
    assert incomplete_reason(with_counts) == "cancelled"
    assert summary_line(with_counts).endswith("(incomplete: cancelled)")


def test_compact_rounds_like_the_ui():
    assert [compact(n) for n in (999, 1_204, 999_999, 1_000_000, 48_200_000, 999_960_000,
                                 1_500_000_000)] == [
        "999", "1,204", "999,999", "1.0M", "48.2M", "1.0B", "1.5B"]


def test_html_and_csv_show_the_summary_and_never_a_row_value():
    report = ReportBuilder().build("id", "m", "full", [result()])
    html = render_html(report)
    assert "1,204 different · 3 missing in target of 48.2M rows" in html
    assert "NAME: 1,204" in html and "NOTES" in html and "CLOB" in html
    assert SECRET not in html
    rows = list(csv.DictReader(io.StringIO(render_summary_csv(report).decode("utf-8-sig"))))
    assert rows[0]["Result"].startswith("1,204 different")
    assert (rows[0]["Different values"], rows[0]["Rows in source"]) == ("1204", "48200000")
    assert SECRET not in render_summary_csv(report).decode("utf-8-sig")


@pytest.fixture
def api(tmp_path, monkeypatch):
    settings = Settings(run_log_dir=tmp_path / "logs", report_dir=tmp_path / "reports",
                        catalog_path=tmp_path / "catalog.sqlite3")
    logs = RunLogService(settings)
    logs.start(RUN, "demo", "full_data")
    monkeypatch.setattr(routes, "_run_logs", logs)
    monkeypatch.setattr("app.api.routes.Catalog", lambda: Catalog(settings.catalog_path))
    monkeypatch.setattr("app.validators._mismatch_files.get_settings", lambda: settings)
    catalog = Catalog(settings.catalog_path)
    config = MigrationConfig(migration={"name": "demo"},
                             source={"type": "oracle", "host": "h", "username": "u"},
                             target={"type": "azure_postgresql", "host": "t", "username": "u"})
    catalog.start_run(RUN, config)
    app = FastAPI()
    app.include_router(routes.router)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    return client, catalog, settings


def store(catalog, settings, files, write=True):
    for name in files:
        path = settings.report_dir / "mismatches" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if write:
            path.write_text('{"kind":"changed","key":[1],"partition":0}\n', encoding="utf-8")
    catalog.record_result(RUN, "full_data_compare", result(mismatch_files=files))


async def test_the_mismatch_download_streams_the_recorded_files(api):
    client, catalog, settings = api
    store(catalog, settings, [f"{RUN}/hr.emp-1/partition-0000.jsonl",
                              f"{RUN}/hr.emp-1/partition-0001.jsonl"])
    async with client:
        response = await client.get(f"/api/runs/{RUN}/mismatches/HR.EMP")
    assert response.status_code == 200
    assert response.text.count('"kind":"changed"') == 2
    assert "mismatches-HR.EMP.jsonl" in response.headers["content-disposition"]


async def test_the_download_is_a_404_for_an_unknown_table_or_missing_files(api):
    client, catalog, settings = api
    store(catalog, settings, [f"{RUN}/hr.emp-1/partition-0000.jsonl"], write=False)
    async with client:
        assert (await client.get(f"/api/runs/{RUN}/mismatches/HR.OTHER")).status_code == 404
        assert (await client.get(f"/api/runs/{RUN}/mismatches/HR.EMP")).status_code == 404


async def test_a_path_outside_the_mismatch_directory_is_never_served(api):
    client, catalog, settings = api
    outside = settings.report_dir / "secret.txt"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("secret", encoding="utf-8")
    store(catalog, settings, ["../secret.txt"], write=False)
    async with client:
        response = await client.get(f"/api/runs/{RUN}/mismatches/HR.EMP")
    assert response.status_code == 404 and "secret" not in response.text

def test_a_report_is_full_data_when_its_coverage_or_a_result_says_so():
    plain = ValidationResult(check_id="x", category=ValidationCategory.TABLE,
                             status=ValidationStatus.PASS)
    standard = ReportBuilder().build("id", "m", "quick", [plain])
    assert report_mode(standard) == "standard"
    # reports saved before modes existed have no coverage: the full data result identifies them
    assert report_mode(ReportBuilder().build("id", "m", "full", [plain, result()])) == "full_data"

async def test_the_reports_list_gives_each_report_its_mode_and_its_check_counts(api, monkeypatch):
    client, _catalog, settings = api
    service = ReportService(settings)
    monkeypatch.setattr(routes, "_report_service", service)
    plain = ValidationResult(check_id="x", category=ValidationCategory.TABLE,
                             status=ValidationStatus.PASS)
    service.save_json(ReportBuilder().build("std1", "Standard run", "standard", [plain, plain]))
    service.save_json(ReportBuilder().build("fd1", "Row by row", "standard", [plain, result()]))
    async with client:
        listed = {r["migration_id"]: r for r in (await client.get("/api/reports")).json()}
    assert (listed["std1"]["mode"], listed["std1"]["total"], listed["std1"]["passed"]) == (
        "standard", 2, 2)
    assert (listed["fd1"]["mode"], listed["fd1"]["total"], listed["fd1"]["failed"]) == (
        "full_data", 2, 1)
