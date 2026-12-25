"""Full data validation is a separate run mode: config, stages, discovery, report, CLI."""

from __future__ import annotations

import json
import typing

import pydantic
import pytest
from typer.testing import CliRunner

from app import cli
from app.core.catalog import Catalog
from app.core.config import FullCompareConfig, MigrationConfig, ValidationCheck, ValidationConfig
from app.core.enums import DatabaseType, ValidationCategory, ValidationProfile
from app.core.progress import ProgressTracker, run_progress, run_progress_key
from app.models.result import FullCompareDetail, ValidationResult
from app.reporting.report_builder import RunCoverage
from app.schemas.api import MigrationRequest
from app.services.run_log_service import RunLogService
from app.services.validation_service import ValidationService
from app.validators.engine import _PROFILE_VALIDATORS, ValidationEngine
from app.validators.full_data_compare import FullDataCompareValidator
from tests.validators.full_data_fakes import (
    AMT,
    ID,
    NAME,
    ORACLE,
    POSTGRES,
    StreamingAdapter,
    database_model,
    lowered,
    sample_rows,
    table_model,
)
from tests.validators.test_data_validators import DataMock, _ctx

FULL_DATA_STAGES = ["connectivity", "discovery", "full_data_compare"]
SOURCE = {"type": "oracle", "host": "h", "service": "s", "username": "u", "password": "p"}
TARGET = {"type": "azure_postgresql", "host": "h", "database": "d", "username": "u",
          "password": "p"}


# -- stages ----------------------------------------------------------------------------


def test_full_data_mode_has_exactly_three_stages_and_ignores_every_profile():
    for profile in ValidationProfile:
        assert ValidationEngine.selected_stages(profile, None, "full_data") == FULL_DATA_STAGES


def test_standard_mode_stages_are_unchanged_and_never_contain_the_full_data_validator():
    for profile in ValidationProfile:
        stages = ValidationEngine.selected_stages(profile)
        assert stages == ValidationEngine.selected_stages(profile, None, "standard")
        assert "full_data_compare" not in stages
    assert "full_data_compare" not in typing.get_args(ValidationCheck)
    assert all("full_data_compare" not in names for names in _PROFILE_VALIDATORS.values())
    with pytest.raises(ValueError):
        ValidationEngine.selected_stages(ValidationProfile.CUSTOM, ["full_data_compare"])


def test_full_data_mode_refuses_selected_checks_at_the_engine_too():
    with pytest.raises(ValueError, match="selected checks"):
        ValidationEngine.selected_stages(ValidationProfile.STANDARD, ["row_count"], "full_data")


def test_a_standard_run_can_add_the_row_comparison_as_its_last_stage():
    stages = ValidationEngine.selected_stages(
        ValidationProfile.CUSTOM, ["aggregate", "row_count"], "standard", True)
    assert stages == ["connectivity", "discovery", "row_count", "aggregate", "full_data_compare"]
    assert "full_data_compare" not in ValidationEngine.selected_stages(
        ValidationProfile.CUSTOM, ["row_count"], "standard", False)
    # the legacy mode already is the row comparison; the flag changes nothing there
    assert ValidationEngine.selected_stages(
        ValidationProfile.STANDARD, None, "full_data", True) == FULL_DATA_STAGES


def test_the_row_comparison_flag_belongs_to_standard_runs_and_enables_full_compare_settings():
    config = ValidationConfig(profile=ValidationProfile.CUSTOM, selected_checks=["row_count"],
                              include_row_comparison=True)
    assert config.uses_row_comparison and not ValidationConfig().uses_row_comparison
    assert ValidationConfig(mode="full_data").uses_row_comparison
    with pytest.raises(pydantic.ValidationError, match="include_row_comparison"):
        ValidationConfig(mode="full_data", include_row_comparison=True)
    request = MigrationRequest(source=SOURCE, target=TARGET, include_row_comparison=True,
                               full_compare={"batch_size": 500})
    assert request.to_migration_config().validation.full_compare.batch_size == 500
    with pytest.raises(pydantic.ValidationError, match="full_compare"):
        MigrationRequest(source=SOURCE, target=TARGET, full_compare={"batch_size": 500})


# -- configuration and request validation -----------------------------------------------


def test_mode_defaults_to_standard_and_old_configurations_read_back_as_standard():
    assert ValidationConfig().mode == "standard"
    stored = ValidationConfig(profile=ValidationProfile.FULL).model_dump(mode="json",
                                                                        by_alias=True)
    stored.pop("mode")
    stored.pop("full_compare")  # a configuration saved before this feature existed
    restored = ValidationConfig.model_validate(stored)
    assert restored.mode == "standard" and restored.profile == ValidationProfile.FULL
    assert restored.full_compare == FullCompareConfig()


@pytest.mark.parametrize("kwargs", [
    {"selected_checks": ["row_count"]},
    {"profile": ValidationProfile.QUICK},
    {"profile": ValidationProfile.FULL},
    {"profile": ValidationProfile.CUSTOM, "selected_checks": ["schema"]},
])
def test_full_data_cannot_be_combined_with_profiles_or_checks(kwargs):
    with pytest.raises(pydantic.ValidationError, match="Full data validation cannot be combined"):
        ValidationConfig(mode="full_data", **kwargs)
    with pytest.raises(pydantic.ValidationError, match="Full data validation cannot be combined"):
        MigrationRequest(source=SOURCE, target=TARGET, mode="full_data", **{
            key: (value.value if hasattr(value, "value") else value)
            for key, value in kwargs.items()})
    assert ValidationConfig(mode="standard", **kwargs).mode == "standard"  # still fine


def test_the_request_carries_the_mode_into_the_run_configuration():
    request = MigrationRequest(source=SOURCE, target=TARGET, mode="full_data")
    config = request.to_migration_config()
    assert config.validation.mode == "full_data" and config.validation.selected_checks is None
    assert MigrationRequest(source=SOURCE, target=TARGET).to_migration_config(
    ).validation.mode == "standard"
    with pytest.raises(pydantic.ValidationError):
        MigrationRequest(source=SOURCE, target=TARGET, mode="turbo")


def test_the_mode_is_persisted_with_the_run_configuration():
    config = MigrationRequest(source=SOURCE, target=TARGET, mode="full_data").to_migration_config()
    catalog = Catalog()
    catalog.start_run("run-1", config)
    assert catalog.runs()[0]["configuration"]["validation"]["mode"] == "full_data"
    catalog.start_run("run-2", MigrationRequest(source=SOURCE, target=TARGET)
                      .to_migration_config())
    modes = {run["id"]: run["configuration"]["validation"]["mode"] for run in catalog.runs()}
    assert modes == {"run-1": "full_data", "run-2": "standard"}


def test_full_compare_defaults_and_bounds():
    defaults = FullCompareConfig()
    assert (defaults.batch_size, defaults.queue_batches, defaults.max_rows_per_table) == (
        10_000, 4, 0)
    assert defaults.exclude_lob_columns and defaults.empty_string_is_null
    assert (defaults.timestamp_precision, defaults.fixed_string_rtrim) == (6, True)
    assert (defaults.sample_keys_per_kind, defaults.max_mismatch_keys_per_table) == (
        20, 10_000_000)
    assert (defaults.min_free_disk_mb, defaults.drill_down_limit, defaults.show_values) == (
        1024, 1000, False)
    assert (defaults.calibration_seconds, defaults.default_rows_per_sec) == (10, 20_000)
    assert (defaults.checkpoint_rows, defaults.checkpoint_seconds) == (1_000_000, 60)
    assert (defaults.stall_timeout_seconds, defaults.first_batch_timeout_seconds) == (300, 1800)
    for field, bad in (("batch_size", 0), ("queue_batches", 0), ("max_rows_per_table", -1),
                       ("min_free_disk_mb", -1), ("timestamp_precision", 7),
                       ("stall_timeout_seconds", -1), ("drill_down_limit", -5)):
        with pytest.raises(pydantic.ValidationError):
            FullCompareConfig(**{field: bad})
    with pytest.raises(pydantic.ValidationError):
        FullCompareConfig(enabled=True)  # there is no enable flag: the mode decides


# -- running a full_data run ----------------------------------------------------------------


@pytest.fixture
def rig(monkeypatch, tmp_path):
    monkeypatch.setenv("MV_REPORT_DIR", str(tmp_path / "reports"))
    created = []
    discovery = {}

    def build(source, target, source_model, target_model, mode, **validation):
        ctx = _ctx(source, target, source_model, target_model)
        config = ctx.config
        config.validation.mode = mode
        for name, value in validation.items():
            setattr(config.validation, name, value)

        async def discover(engine, context, **kwargs):
            discovery.update(kwargs)
            context.source_model, context.target_model = source_model, target_model

        monkeypatch.setattr(ValidationEngine, "_discover", discover)

        def create(connection):
            created.append(connection.type)
            return source if connection.type == DatabaseType.ORACLE else target

        monkeypatch.setattr("app.services.validation_service.adapter_factory.create", create)
        return config

    return build, created, discovery


def streaming_pair(rows=10):
    columns = (ID, NAME, AMT)
    source = StreamingAdapter(ORACLE, columns, sample_rows(rows))
    target = StreamingAdapter(POSTGRES, [c.renamed(True) for c in columns],
                              [lowered(r) for r in sample_rows(rows)])
    return (source, target,
            database_model(ORACLE, "HR", [table_model("HR", "T", columns, ("ID",), False)]),
            database_model(POSTGRES, "hr", [table_model("hr", "t", columns, ("ID",), True)]))


async def test_a_standard_run_with_the_row_comparison_runs_both_in_one_report(rig):
    build, _created, discovery = rig
    source, target, source_model, target_model = streaming_pair()
    config = build(source, target, source_model, target_model, "standard",
                   profile=ValidationProfile.CUSTOM, selected_checks=["row_count"],
                   include_row_comparison=True)
    report = await ValidationService().validate(config, "combined-run-1")

    coverage = report.coverage
    assert coverage.mode == "standard" and coverage.include_row_comparison
    assert coverage.selected_stages == ["connectivity", "discovery", "row_count",
                                        "full_data_compare"]
    assert coverage.reached_stages == coverage.selected_stages
    categories = [result.category for result in report.results]
    assert ValidationCategory.ROW_COUNT in categories
    assert categories[-1] == ValidationCategory.FULL_DATA  # the row comparison runs last
    assert report.results[-1].full_compare.matched == 10
    assert discovery["include_keys"] is True  # the comparison needs the primary/unique keys
    assert run_progress.get(run_progress_key("combined-run-1"))["tables"]["HR.T"]["rows_done"] == 10
    from app.reporting.report_builder import report_mode

    assert report_mode(report) == "standard"


async def test_a_full_data_run_executes_connectivity_discovery_and_the_comparison_only(rig):
    build, created, discovery = rig
    source, target, source_model, target_model = streaming_pair()
    config = build(source, target, source_model, target_model, "full_data")
    report = await ValidationService().validate(config, "fd-run-1")

    coverage = report.coverage
    assert coverage.mode == "full_data"
    assert coverage.selected_stages == FULL_DATA_STAGES == coverage.reached_stages
    assert coverage.not_selected_stages == [] and coverage.not_reached_stages == []
    categories = [result.category for result in report.results]
    assert categories == [ValidationCategory.CONNECTIVITY] * 2 + [ValidationCategory.FULL_DATA]
    result = report.results[-1]
    assert result.full_compare.matched == 10 and result.status.value == "PASS"
    assert report.overall_status.value == "PASS"
    # discovery reads columns and primary/unique keys, not the rest of the structure
    assert discovery["include_columns"] is True and discovery["include_keys"] is True
    assert discovery["include_structural"] is False
    # no profiling connections were ever opened: only the main source/target pair exists
    assert created == [DatabaseType.ORACLE, DatabaseType.AZURE_POSTGRESQL]
    assert source.stream_calls and target.stream_calls
    # the live snapshot of the run is published under run:<id>
    assert run_progress.get(run_progress_key("fd-run-1"))["tables"]["HR.T"]["rows_done"] == 10


async def test_profile_validators_and_the_profile_runner_never_run_in_full_data_mode(
    rig, monkeypatch
):
    from app.validators import profiling

    started = []

    async def forbidden(self):
        started.append(1)
        return {}

    monkeypatch.setattr(profiling.ProfileRunner, "start", forbidden)
    for key, validator in ValidationEngine()._registry.items():
        if key != "full_data_compare":
            async def never(self, ctx, key=key):
                raise AssertionError(f"{key} must not run in full_data mode")

            monkeypatch.setattr(validator, "validate", never)
    build, _created, _discovery = rig
    source, target, source_model, target_model = streaming_pair(5)
    config = build(source, target, source_model, target_model, "full_data")
    report = await ValidationService().validate(config, "fd-run-2")
    assert started == [] and report.overall_status.value == "PASS"


class SpyingMock(DataMock):
    """A standard-mode adapter that records any attempt to stream rows in key order."""

    streamed = 0

    def stream_rows_by_key(self, *args, **kwargs):
        type(self).streamed += 1
        raise AssertionError("a standard run must never stream rows by key")


@pytest.mark.parametrize(("profile", "checks"), [
    (ValidationProfile.QUICK, None), (ValidationProfile.CUSTOM, ["row_count", "schema"]),
    (ValidationProfile.FULL, None),
])
async def test_a_standard_run_never_reaches_full_data_comparison(rig, monkeypatch, profile,
                                                                 checks):
    build, created, discovery = rig
    columns = (ID, NAME)
    source_model = database_model(ORACLE, "HR", [table_model("HR", "T", columns, ("ID",), False)])
    target_model = database_model(
        POSTGRES, "hr", [table_model("hr", "t", columns, ("ID",), True)])
    source = SpyingMock(ORACLE, source_model.schemas)
    target = SpyingMock(POSTGRES, target_model.schemas)
    SpyingMock.streamed = 0

    async def forbidden(self, ctx):
        raise AssertionError("the full-data validator must never be instantiated or run")

    monkeypatch.setattr(FullDataCompareValidator, "validate", forbidden)
    config = build(source, target, source_model, target_model, "standard", profile=profile,
                   selected_checks=checks)
    report = await ValidationService().validate(config, "std-run-1")

    assert SpyingMock.streamed == 0
    assert all(r.category != ValidationCategory.FULL_DATA for r in report.results)
    assert "full_data_compare" not in report.coverage.selected_stages
    assert report.coverage.mode == "standard"
    assert discovery["include_keys"] is False  # and DatabaseDiscovery is called as before
    # the JSON of a standard run carries neither the mode nor a full_compare field
    document = json.loads(report.model_dump_json())
    assert "mode" not in document["coverage"]
    assert all("full_compare" not in result for result in document["results"])
    # standard runs list what the FULL profile would add as "not selected", as always
    if profile == ValidationProfile.QUICK:
        assert "aggregate" in report.coverage.not_selected_stages


# -- output shape ----------------------------------------------------------------------------


def test_results_and_coverage_serialise_exactly_as_before_unless_full_data_data_is_present():
    plain = ValidationResult(check_id="x", category=ValidationCategory.ROW_COUNT,
                             status="PASS")
    assert "full_compare" not in plain.model_dump()
    assert "full_compare" not in json.loads(plain.model_dump_json())
    detail = FullCompareDetail(encoding_version="FDV-ENC v2")
    rich = ValidationResult(check_id="x", category=ValidationCategory.FULL_DATA, status="PASS",
                            full_compare=detail)
    assert json.loads(rich.model_dump_json())["full_compare"]["encoding_version"] == "FDV-ENC v2"
    assert ValidationResult.model_validate_json(rich.model_dump_json()).full_compare == detail
    assert "mode" not in RunCoverage(checksum_limit=1).model_dump()
    assert RunCoverage(checksum_limit=1, mode="full_data").model_dump()["mode"] == "full_data"
    assert RunCoverage.model_validate({"checksum_limit": 1}).mode == "standard"
    with pytest.raises(pydantic.ValidationError):
        FullCompareDetail(encoding_version="v", unexpected=1)


def test_category_full_data_exists():
    assert ValidationCategory.FULL_DATA.value == "FULL_DATA"


# -- events and progress ---------------------------------------------------------------------


def test_run_events_keep_only_whitelisted_fields_including_the_progress_counts(tmp_path):
    from app.core.config import Settings

    service = RunLogService(Settings(run_log_dir=tmp_path / "logs"))
    run_id = "a1b2c3d4e5f6"
    service.start(run_id, "demo", "STANDARD")
    service.append(
        run_id, "info", "full_data_compare", "full_compare_progress", table="HR.T",
        rows_done=5, est_rows=10, rows_per_sec=2.5, eta_seconds=2.0, partitions_done=0,
        partitions_total=1, mismatches=3, row_value="SECRET", key=[1, 2], error="ORA-1: SECRET")
    event = [json.loads(line) for line in
             (tmp_path / "logs" / f"run-{run_id}.jsonl").read_text().splitlines()][-1]
    assert event["details"] == {
        "table": "HR.T", "rows_done": 5, "est_rows": 10, "rows_per_sec": 2.5, "eta_seconds": 2.0,
        "partitions_done": 0, "partitions_total": 1, "mismatches": 3}


def test_every_progress_update_refreshes_the_run_snapshot_so_it_is_not_evicted():
    tracker = ProgressTracker(keep=2)
    tracker.publish("run:a", {"state": "running", "n": 1})
    tracker.publish("other", {"n": 1})
    tracker.publish("run:a", {"state": "running", "n": 2})  # refreshed: now the newest
    tracker.publish("third", {"n": 1})  # over capacity: the oldest entry goes
    assert tracker.get("run:a") == {"state": "running", "n": 2}
    assert tracker.get("other") is None


# -- CLI --------------------------------------------------------------------------------------

CONFIG_YAML = """
migration: {name: demo}
source: {type: oracle, host: h, service: s, username: u, password: p}
target: {type: azure_postgresql, host: h, database: d, username: u, password: p}
validation: {selected_checks: [row_count]}
"""


@pytest.fixture
def config_file(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(CONFIG_YAML, encoding="utf-8")
    return path


@pytest.fixture
def no_run(monkeypatch):
    called = []

    async def fake(self, config, **kwargs):
        called.append(config.validation.mode)
        raise RuntimeError("stop before connecting")

    monkeypatch.setattr(cli.MigrationService, "run_validation", fake)
    return called


def test_cli_rejects_full_data_with_a_profile(config_file, no_run):
    result = CliRunner().invoke(
        cli.app, ["validate", str(config_file), "--mode", "full-data", "--profile", "full"])
    assert result.exit_code == 2 and "--profile cannot be combined" in result.output
    assert no_run == []


def test_cli_rejects_full_data_with_selected_checks_from_the_configuration(config_file, no_run):
    result = CliRunner().invoke(cli.app, ["validate", str(config_file), "--mode", "full-data"])
    assert result.exit_code == 2 and "selected checks" in result.output
    assert no_run == []


def test_cli_rejects_an_unknown_mode(config_file, no_run):
    result = CliRunner().invoke(cli.app, ["validate", str(config_file), "--mode", "turbo"])
    assert result.exit_code == 2 and no_run == []


def test_cli_full_data_mode_is_applied_to_a_clean_configuration(tmp_path, no_run):
    path = tmp_path / "plain.yaml"
    path.write_text(CONFIG_YAML.replace("validation: {selected_checks: [row_count]}\n", ""),
                    encoding="utf-8")
    CliRunner().invoke(cli.app, ["validate", str(path), "--mode", "full-data"])
    assert no_run == ["full_data"]


def test_cli_standard_mode_can_override_a_full_data_configuration(tmp_path, no_run):
    path = tmp_path / "fd.yaml"
    path.write_text(CONFIG_YAML.replace("{selected_checks: [row_count]}", "{mode: full_data}"),
                    encoding="utf-8")
    CliRunner().invoke(cli.app, ["validate", str(path), "--mode", "standard"])
    assert no_run == ["standard"]
    assert MigrationConfig.from_yaml(path).validation.mode == "full_data"
