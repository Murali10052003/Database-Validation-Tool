import os
import subprocess
import sys
from pathlib import Path

import pytest
import uvicorn

from app.core.config import Settings
from app.web.server import main


def test_web_launcher_reads_host_and_port(monkeypatch):
    calls = []

    def fake_run(app, *, host, port, reload):
        calls.append({"app": app, "host": host, "port": port, "reload": reload})

    monkeypatch.setenv("MV_WEB_HOST", "127.0.0.2")
    monkeypatch.setenv("MV_WEB_PORT", "8123")
    monkeypatch.setattr(uvicorn, "run", fake_run)

    main()

    assert calls == [{
        "app": "app.main:app",
        "host": "127.0.0.2",
        "port": 8123,
        "reload": False,
    }]


@pytest.mark.skipif(os.name != "nt", reason="Windows native storage defaults")
def test_windows_storage_defaults_respect_explicit_settings(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    for name in ("MV_CATALOG_PATH", "MV_REPORT_DIR", "MV_RUN_LOG_DIR"):
        monkeypatch.delenv(name, raising=False)

    data = tmp_path / "MigrationValidator-Native"
    settings = Settings()
    assert settings.catalog_path == data / "catalog.sqlite3"
    assert settings.report_dir == data / "reports"
    assert settings.run_log_dir == data / "logs"

    (tmp_path / ".env").write_text(
        "MV_CATALOG_PATH=custom/catalog.sqlite3\n"
        "MV_REPORT_DIR=custom/reports\n"
        "MV_RUN_LOG_DIR=custom/logs\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("MV_REPORT_DIR", "env-reports")
    settings = Settings()
    assert settings.catalog_path == Path("custom/catalog.sqlite3")
    assert settings.report_dir == Path("env-reports")
    assert settings.run_log_dir == Path("custom/logs")


@pytest.mark.skipif(os.name != "nt", reason="Windows native storage defaults")
def test_missing_local_app_data_requires_explicit_storage_paths(tmp_path, monkeypatch):
    from app.core.exceptions import ConfigurationError

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    for name in ("MV_CATALOG_PATH", "MV_REPORT_DIR", "MV_RUN_LOG_DIR"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ConfigurationError, match="LOCALAPPDATA is not set"):
        Settings()
    settings = Settings(
        catalog_path=tmp_path / "catalog.sqlite3",
        report_dir=tmp_path / "reports",
        run_log_dir=tmp_path / "logs",
    )
    assert settings.report_dir == tmp_path / "reports"


@pytest.mark.skipif(os.name != "nt", reason="Windows native storage defaults")
def test_windows_restart_finds_existing_reports_and_history(tmp_path):
    local_app_data = tmp_path / "local"
    data = local_app_data / "MigrationValidator-Native"
    first_cwd = tmp_path / "first"
    restart_cwd = tmp_path / "restart"
    first_cwd.mkdir()
    restart_cwd.mkdir()
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("MV_")}
    env["LOCALAPPDATA"] = str(local_app_data)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    initial_env = env | {
        "MV_CATALOG_PATH": str(data / "catalog.sqlite3"),
        "MV_REPORT_DIR": str(data / "reports"),
        "MV_RUN_LOG_DIR": str(data / "logs"),
    }
    write = """
from fastapi.testclient import TestClient
from app.main import app
from app.core.catalog import Catalog
from app.services.report_service import ReportService
from app.services.run_log_service import RunLogService
from tests.reporting.sample_report import sample_report

with TestClient(app):
    Catalog().save_connection({"label": "previous connection"})
    ReportService().save_json(sample_report())
    logs = RunLogService()
    logs.start("0123456789ab", "previous run", "standard")
    logs.finish("0123456789ab", "completed")
"""
    read = """
from fastapi.testclient import TestClient
from app.main import app
from app.core.catalog import Catalog
from app.services.run_log_service import RunLogService
from tests.reporting.sample_report import sample_report

with TestClient(app) as client:
    response = client.get("/api/reports")
    assert response.status_code == 200
    assert sample_report().migration_id in [item["migration_id"] for item in response.json()]
    assert client.get(f"/api/reports/{sample_report().migration_id}").status_code == 200
    assert Catalog().connections()[0]["label"] == "previous connection"
    assert RunLogService().get("0123456789ab")["state"] == "completed"
"""
    subprocess.run([sys.executable, "-c", write], cwd=first_cwd, env=initial_env, check=True)
    subprocess.run([sys.executable, "-c", read], cwd=restart_cwd, env=env, check=True)
