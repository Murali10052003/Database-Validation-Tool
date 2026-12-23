"""Resuming a full data run through the service checks, the API and the CLI."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from typer.testing import CliRunner

from app import cli
from app.api import routes
from app.core.catalog import Catalog
from app.core.config import MigrationConfig
from app.services.background_validation import ValidationBusyError
from app.services.resume_service import ResumeRefused, check_resume

ORIGINAL = "a" * 12
SOURCE = {"type": "oracle", "host": "src", "username": "reader", "password": "secret-source"}
TARGET = {"type": "azure_postgresql", "host": "tgt", "username": "reader",
          "password": "secret-target"}


def config(mode="full_data", **full_compare):
    return MigrationConfig.model_validate({
        "migration": {"name": "Resume"}, "source": SOURCE, "target": TARGET,
        "validation": {"mode": mode, "full_compare": full_compare}})


def started(catalog, state, cfg=None, run_id=ORIGINAL):
    catalog.start_run(run_id, cfg or config())
    if state == "interrupted":
        catalog.interrupt_run(run_id)
    elif state == "failed":
        catalog.finish_run(run_id, error="boom")


def refused(catalog, cfg=None, run_id=ORIGINAL):
    with pytest.raises(ResumeRefused) as caught:
        check_resume(catalog, run_id, cfg or config())
    return caught.value


def test_an_interrupted_or_failed_full_data_run_can_be_resumed():
    catalog = Catalog()
    started(catalog, "interrupted")
    assert check_resume(catalog, ORIGINAL, config()) == 1
    started(catalog, "failed", run_id="b" * 12)
    assert check_resume(catalog, "b" * 12, config()) == 1


def test_the_resume_count_grows_along_the_chain():
    catalog = Catalog()
    started(catalog, "failed")
    catalog.start_run("c" * 12, config(), resumed_from=ORIGINAL, resume_count=1)
    catalog.finish_run("c" * 12, error="boom")
    assert check_resume(catalog, "c" * 12, config()) == 2


@pytest.mark.parametrize("state", ["running", "queued"])
def test_a_run_that_is_still_going_is_not_resumable(state):
    catalog = Catalog()
    catalog.start_run(ORIGINAL, config(), status=state)
    error = refused(catalog)
    assert error.status_code == 409 and state in error.message


def test_a_completed_run_is_not_resumable():
    catalog = Catalog()
    started(catalog, "failed")
    with catalog.connect() as connection:
        connection.execute("UPDATE runs SET status='completed' WHERE id=?", (ORIGINAL,))
    assert refused(catalog).status_code == 409


def test_a_standard_run_is_not_resumable():
    catalog = Catalog()
    started(catalog, "failed", config("standard"))
    assert refused(catalog).status_code == 409


def combined_config(**full_compare):
    return MigrationConfig.model_validate({
        "migration": {"name": "Resume"}, "source": SOURCE, "target": TARGET,
        "validation": {"mode": "standard", "include_row_comparison": True,
                       "full_compare": full_compare}})


def test_a_standard_run_that_also_compared_every_row_can_be_resumed():
    catalog = Catalog()
    started(catalog, "failed", combined_config())
    assert check_resume(catalog, ORIGINAL, combined_config()) == 1
    changed = refused(catalog, combined_config(timestamp_precision=3))
    assert changed.status_code == 409 and "timestamp_precision" in changed.message
    # a run without the row comparison has nothing to continue
    assert refused(catalog, config("standard")).status_code == 422


def test_an_unknown_run_is_a_404_and_a_standard_request_is_a_422():
    catalog = Catalog()
    assert refused(catalog, run_id="f" * 12).status_code == 404
    started(catalog, "failed")
    assert refused(catalog, config("standard")).status_code == 422


def test_other_databases_or_settings_that_change_the_result_are_refused():
    catalog = Catalog()
    started(catalog, "failed")
    other = config()
    other.source.host = "elsewhere"
    assert "source or target" in refused(catalog, other).message
    changed = refused(catalog, config(timestamp_precision=3))
    assert changed.status_code == 409 and "timestamp_precision" in changed.message
    assert check_resume(catalog, ORIGINAL, config(batch_size=5, drill_down_limit=1)) == 1


def test_the_allow_list_is_part_of_the_resume_check():
    catalog = Catalog()
    started(catalog, "failed", config(allow_unindexed_tables=["HR.BIG", "HR.OTHER"]))
    # the same tables in another order or case continue the run
    assert check_resume(
        catalog, ORIGINAL, config(allow_unindexed_tables=["hr.other", "hr.big"])) == 1
    for changed in (["HR.BIG"], ["HR.BIG", "HR.OTHER", "HR.MORE"], []):
        error = refused(catalog, config(allow_unindexed_tables=changed))
        assert error.status_code == 409 and "allow_unindexed_tables" in error.message
    other = Catalog()
    started(other, "failed", config(), run_id="e" * 12)  # a run saved without any list
    assert check_resume(other, "e" * 12, config()) == 1
    assert "allow_unindexed_tables" in refused(
        other, config(allow_unindexed_tables=["HR.BIG"]), run_id="e" * 12).message


def test_an_empty_allow_list_leaves_the_resume_subset_as_it_always_was():
    from app.comparison.full_data.resume import config_subset
    from app.core.config import FullCompareConfig

    assert "allow_unindexed_tables" not in config_subset(FullCompareConfig())
    assert config_subset({"allow_unindexed_tables": ["B.T", "a.t"]})[
        "allow_unindexed_tables"] == ["a.t", "b.t"]


class FakeWorker:
    def __init__(self, busy=False):
        self.busy, self.submitted = busy, []

    def submit(self, cfg, run_id=None, *, resumed_from=None, resume_count=0):
        if self.busy:
            raise ValidationBusyError("A validation is already active or the worker is stopping")
        self.submitted.append((cfg, run_id, resumed_from, resume_count))
        return run_id or "d" * 12


def client(worker):
    app = FastAPI()
    app.state.validation_worker = worker
    app.include_router(routes.router)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def body(mode="full_data"):
    return {"source": SOURCE, "target": TARGET, "mode": mode}


async def test_the_api_resumes_and_links_the_new_run():
    started(Catalog(), "interrupted")
    worker = FakeWorker()
    async with client(worker) as api:
        response = await api.post(f"/api/runs/{ORIGINAL}/resume?new_run_id={'e' * 12}", json=body())
    assert response.status_code == 202
    assert response.json() == {"run_id": "e" * 12, "status_url": f"/api/runs/{'e' * 12}",
                               "resumed_from": ORIGINAL}
    assert worker.submitted[0][1:] == ("e" * 12, ORIGINAL, 1)


@pytest.mark.parametrize(("state", "expected"), [("running", 409), ("completed", 409)])
async def test_the_api_answers_409_for_a_run_that_cannot_be_resumed(state, expected):
    catalog = Catalog()
    started(catalog, "failed")
    with catalog.connect() as connection:
        connection.execute("UPDATE runs SET status=? WHERE id=?", (state, ORIGINAL))
    async with client(FakeWorker()) as api:
        response = await api.post(f"/api/runs/{ORIGINAL}/resume", json=body())
    assert response.status_code == expected and state in response.json()["detail"]


async def test_the_api_answers_409_while_another_run_is_active_and_404_for_an_unknown_run():
    started(Catalog(), "interrupted")
    async with client(FakeWorker(busy=True)) as api:
        assert (await api.post(f"/api/runs/{ORIGINAL}/resume", json=body())).status_code == 409
        assert (await api.post(f"/api/runs/{'f' * 12}/resume", json=body())).status_code == 404


async def test_the_api_rejects_a_standard_mode_body():
    started(Catalog(), "interrupted")
    async with client(FakeWorker()) as api:
        response = await api.post(f"/api/runs/{ORIGINAL}/resume", json=body("standard"))
    assert response.status_code == 422


def write_config(tmp_path, mode_block=""):
    path = tmp_path / "config.yaml"
    path.write_text(
        "migration:\n  name: Resume\n"
        "source:\n  type: oracle\n  host: src\n  username: reader\n  password: x\n"
        "target:\n  type: azure_postgresql\n  host: tgt\n  username: reader\n  password: y\n"
        f"{mode_block}", encoding="utf-8")
    return path


def test_the_cli_refuses_to_resume_a_run_that_is_not_resumable(tmp_path):
    started(Catalog(), "failed", config("standard"))
    result = CliRunner().invoke(cli.app, [
        "validate", str(write_config(tmp_path)), "--resume", ORIGINAL])
    assert result.exit_code == 2 and "Cannot resume" in result.output


def test_the_cli_rejects_resume_together_with_standard_mode_or_a_profile(tmp_path):
    runner = CliRunner()
    path = str(write_config(tmp_path))
    assert runner.invoke(cli.app, ["validate", path, "--resume", ORIGINAL,
                                   "--mode", "standard"]).exit_code != 0
    assert runner.invoke(cli.app, ["validate", path, "--resume", ORIGINAL,
                                   "--profile", "quick"]).exit_code != 0
