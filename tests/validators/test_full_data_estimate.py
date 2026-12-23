"""Pre-run estimate of a full data validation: service, endpoint, CLI, throughput recording."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from typer.testing import CliRunner

from app import cli
from app.adapters._key_stream import TableStats
from app.api import routes
from app.core.catalog import Catalog, identity
from app.core.exceptions import MigrationValidatorError
from app.schemas.api import MigrationRequest
from app.services import estimate_service
from app.services.estimate_service import EstimateService
from app.services.key_check_service import KeyCheckService
from tests.validators import test_full_data_compare as base
from tests.validators.full_data_fakes import (
    AMT,
    DOC,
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

make = base.make
SOURCE = {"type": "oracle", "host": "h", "service": "s", "username": "u", "password": "p"}
TARGET = {"type": "azure_postgresql", "host": "h", "database": "d", "username": "u",
          "password": "p"}
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def request(**kwargs):
    return MigrationRequest(source=SOURCE, target=TARGET, mode="full_data", **kwargs)


class Setup:
    """Fake databases behind the service: tables are (name, columns, key, rows, stats)."""

    def __init__(self, monkeypatch, tables):
        self.source_models, self.target_models = [], []
        self.adapters: list[StreamingAdapter] = []
        stats = {}
        for name, columns, key, rows, table_stats in tables:
            self.source_models.append(table_model("HR", name, columns, key, False))
            self.target_models.append(table_model("hr", name.lower(), [
                c.renamed(True) for c in columns], key, True))
            stats[name] = (rows, table_stats)
        self.source = StreamingAdapter(ORACLE, tables[0][1], tables[0][3])
        self.target = StreamingAdapter(POSTGRES, [c.renamed(True) for c in tables[0][1]],
                                       [lowered(r) for r in tables[0][3]])
        self.stats = stats
        for adapter, lower in ((self.source, False), (self.target, True)):
            adapter.get_table_stats = self._stats(lower)
            self.adapters.append(adapter)
        created = iter([self.source, self.target])
        monkeypatch.setattr(estimate_service.adapter_factory, "create",
                            lambda config: next(created))

        async def discover(engine_self, ctx):
            ctx.source_model = database_model(ORACLE, "HR", self.source_models)
            ctx.target_model = database_model(POSTGRES, "hr", self.target_models)
            return None

        monkeypatch.setattr(estimate_service.ValidationEngine, "discover_for_estimate", discover)

    def _stats(self, lower):
        async def get(schema, table):
            for name, (_rows, stats) in self.stats.items():
                if name.lower() == table.lower():
                    return stats
            return TableStats()
        return get


def table(name, rows, stats, columns=(ID, NAME, AMT), key=("ID",)):
    return (name, columns, key, rows, stats)


async def run(setup, **kwargs):
    return await EstimateService().estimate(request().to_migration_config(), now=NOW, **kwargs)


# -- the service -----------------------------------------------------------------------


async def test_the_estimate_uses_the_default_rate_when_nothing_was_measured(monkeypatch):
    stats = TableStats(2_000_000, NOW - timedelta(days=2))
    Setup(monkeypatch, [table("BIG", sample_rows(5), stats)])
    config = request(full_compare={"parallel": {"strategy": "key_ranges"}}).to_migration_config()
    response = await EstimateService().estimate(config, calibrate=False, now=NOW)
    only = response.tables[0]
    assert only.table == "HR.BIG" and only.est_rows == 2_000_000 and only.key_columns == ["ID"]
    assert response.totals.throughput_source == "default"
    assert response.totals.rows_per_sec == 20_000
    # ceil(2M / 1M) = 2 workers, each with 4 ranges; two workers run at 1.7x one worker
    assert (only.workers, only.partitions, only.partitionable) == (2, 8, True)
    assert only.eta_s == 58.8 and only.eta_low_s == 41.2 and only.eta_high_s == 76.5
    assert response.totals.eta_low_s == 41.2 and response.warnings == []


async def test_with_a_single_pair_the_ranges_of_a_table_are_not_run_in_parallel(monkeypatch):
    stats = TableStats(2_000_000, NOW - timedelta(days=2))
    Setup(monkeypatch, [table("BIG", sample_rows(5), stats)])
    response = await run(None, calibrate=False)  # the default strategy
    only = response.tables[0]
    assert (only.workers, only.partitions, only.partitionable) == (1, 8, True)
    assert only.eta_s == 100.0  # 2M rows at 20,000 rows/s on one pair


async def test_the_estimate_uses_one_worker_and_says_why_when_parallelism_is_off(monkeypatch):
    stats = TableStats(2_000_000, NOW - timedelta(days=2))
    setup = Setup(monkeypatch, [table("BIG", sample_rows(5), stats)])
    config = request(full_compare={"parallel": {"enabled": False}}).to_migration_config()
    response = await EstimateService().estimate(config, calibrate=False, now=NOW)
    only = response.tables[0]
    assert (only.workers, only.partitions, only.partitionable) == (1, 1, False)
    assert only.fallback_reason == "parallel comparison is disabled"
    assert only.eta_s == 100.0
    assert [(w.code, w.table) for w in response.warnings] == [("not_partitioned", "HR.BIG")]
    assert setup.source.stream_calls == []


async def test_a_small_table_is_one_worker_without_a_warning(monkeypatch):
    stats = TableStats(10_000, NOW - timedelta(days=2))
    setup = Setup(monkeypatch, [table("SMALL", sample_rows(5), stats)])
    response = await run(setup, calibrate=False)
    only = response.tables[0]
    assert (only.workers, only.partitionable) == (1, False)
    assert "below the 1,000,000" in only.fallback_reason and response.warnings == []


def unindexed_codes(response):
    return {(w.table, w.code) for w in response.warnings if w.code.startswith("unindexed_key")}


async def estimate_of(monkeypatch, stats, *, indexed_source=True, indexed_target=True, **full):
    setup = Setup(monkeypatch, [table("BIG", sample_rows(5), stats)])
    setup.source.indexed, setup.target.indexed = indexed_source, indexed_target
    config = request(full_compare=full).to_migration_config() if full else request(
    ).to_migration_config()
    return setup, await EstimateService().estimate(config, calibrate=False, now=NOW)


async def test_the_estimate_blocks_a_large_unindexed_table_and_counts_no_time_for_it(monkeypatch):
    _setup, response = await estimate_of(
        monkeypatch, TableStats(20_000_000, NOW - timedelta(days=2)), indexed_source=False)
    only = response.tables[0]
    assert unindexed_codes(response) == {("HR.BIG", "unindexed_key_blocked")}
    assert next(w.message for w in response.warnings if w.code == "unindexed_key_blocked") == (
        "Blocked: over 10,000,000 rows and the key has no index in Oracle. It is not compared "
        "unless you allow a full-table sort.")
    assert only.comparable is False and only.eta_s is None and response.totals.eta_s == 0
    assert (only.workers, only.partitions, only.partitionable) == (1, 1, False)


async def test_an_allowed_table_is_estimated_as_one_scan_with_a_warning(monkeypatch):
    _setup, response = await estimate_of(
        monkeypatch, TableStats(20_000_000, NOW - timedelta(days=2)), indexed_target=False,
        allow_unindexed_tables=["hr.big"], parallel={"strategy": "key_ranges"})
    only = response.tables[0]
    assert unindexed_codes(response) == {("HR.BIG", "unindexed_key")}
    message = next(w.message for w in response.warnings if w.code == "unindexed_key")
    assert message == "No index on the key in PostgreSQL, so it takes longer than usual."
    assert only.comparable and (only.workers, only.partitions) == (1, 1)
    assert only.fallback_reason and only.eta_s == 1000.0  # 20M rows at 20,000 rows/s, one range
    assert ("HR.BIG", "not_partitioned") not in {(w.table, w.code) for w in response.warnings}


async def test_a_small_unindexed_table_runs_without_any_warning(monkeypatch):
    _setup, response = await estimate_of(
        monkeypatch, TableStats(10_000_000, NOW - timedelta(days=2)), indexed_source=False)
    assert unindexed_codes(response) == set()
    assert response.tables[0].comparable and response.tables[0].eta_s is not None


async def test_an_unknown_size_is_blocked_and_an_indexed_table_shows_nothing(monkeypatch):
    _setup, unknown = await estimate_of(monkeypatch, TableStats(None, None), indexed_source=False)
    assert unindexed_codes(unknown) == {("HR.BIG", "unindexed_key_blocked")}
    _setup, indexed = await estimate_of(
        monkeypatch, TableStats(500_000_000, NOW - timedelta(days=2)))
    assert unindexed_codes(indexed) == set()


# -- the key check ---------------------------------------------------------------------


async def test_the_key_check_reports_each_table_from_metadata_only(monkeypatch):
    big, small = TableStats(20_000_000, NOW), TableStats(5_000, NOW)
    setup = Setup(monkeypatch, [table("BIG", sample_rows(5), big),
                                table("MID", sample_rows(5), small),
                                table("OK", sample_rows(5), big),
                                table("NOKEY", sample_rows(5), small, key=())])
    setup.source.indexed = {"big": False, "mid": False}
    setup.target.indexed = {"big": False}
    response = await KeyCheckService().check(request().to_migration_config())
    by_table = {t.table: t for t in response.tables}
    assert set(by_table) == {"HR.BIG", "HR.MID", "HR.OK"}  # a table without a key has no check
    big_row, mid_row, ok_row = by_table["HR.BIG"], by_table["HR.MID"], by_table["HR.OK"]
    assert (big_row.level, big_row.indexed_source, big_row.indexed_target) == (
        "blocked", False, False)
    assert big_row.unindexed_in == ["Oracle", "PostgreSQL"] and big_row.est_rows == 20_000_000
    assert big_row.key_columns == ["ID"]
    assert big_row.reason == "over 10,000,000 rows and the key has no index in Oracle and PostgreSQL"
    assert (mid_row.level, mid_row.unindexed_in, mid_row.est_rows) == ("warning", ["Oracle"], 5_000)
    assert (ok_row.level, ok_row.reason, ok_row.unindexed_in) == ("ok", None, [])
    assert setup.source.stream_calls == [] and setup.source.opened == setup.target.opened == 0


async def test_the_key_check_is_for_runs_that_compare_every_row_only():
    standard = MigrationRequest(source=SOURCE, target=TARGET).to_migration_config()
    with pytest.raises(MigrationValidatorError, match="every row is compared"):
        await KeyCheckService().check(standard)


async def test_a_measurement_of_an_earlier_run_beats_calibration_and_the_default(monkeypatch):
    stats = TableStats(1_000_000, NOW - timedelta(days=1))
    setup = Setup(monkeypatch, [table("T", sample_rows(5), stats)])
    config = request().to_migration_config()
    Catalog().record_throughput(identity(config.source), identity(config.target), 1, 50_000.0)
    response = await run(setup, calibrate=True)
    assert response.totals.throughput_source == "measured"
    assert response.tables[0].eta_s == 20.0
    assert setup.source.stream_calls == []  # no calibration stream was opened


async def test_calibration_streams_the_largest_table_when_nothing_was_measured(
    monkeypatch,
):
    rows = [{"ID": i, "NAME": f"n{i}", "AMT": i} for i in range(1, 20_001)]
    stats = TableStats(len(rows), NOW - timedelta(days=1))
    setup = Setup(monkeypatch, [table("T", rows, stats)])
    config = request().to_migration_config()
    config.validation.full_compare.batch_size = 2_000
    config.validation.full_compare.calibration_seconds = 1
    response = await EstimateService().estimate(config, calibrate=True, now=NOW)
    assert response.totals.throughput_source == "calibration"
    assert response.totals.rows_per_sec > 0
    assert len(setup.source.stream_calls) == 1 and len(setup.target.stream_calls) == 1
    assert setup.source.opened == setup.source.closed == 1  # the cursor was released


async def test_a_failing_calibration_falls_back_to_the_default_rate(monkeypatch):
    stats = TableStats(1_000_000, NOW - timedelta(days=1))
    setup = Setup(monkeypatch, [table("T", sample_rows(5), stats)])
    setup.target.fail_after_batches = 0
    response = await run(setup, calibrate=True)
    assert response.totals.throughput_source == "default"


async def test_stale_or_missing_statistics_widen_and_warn_without_row_values(monkeypatch):
    stale = TableStats(1_000_000, NOW - timedelta(days=90))
    setup = Setup(monkeypatch, [
        table("STALE", sample_rows(5), stale),
        table("NOSTATS", sample_rows(5), TableStats()),
        table("NOKEY", sample_rows(5), stale, key=()),
        table("LOBBY", sample_rows(5), TableStats(500_000, NOW - timedelta(days=1)),
              columns=(ID, NAME, DOC)),
    ])
    response = await run(setup, calibrate=False)
    by_table = {t.table: t for t in response.tables}
    assert by_table["HR.STALE"].eta_high_s == pytest.approx(75.0)  # 50 s +50%
    assert by_table["HR.NOSTATS"].eta_s is None and by_table["HR.NOKEY"].comparable is False
    codes = {(w.table, w.code) for w in response.warnings}
    assert ("HR.STALE", "stale_statistics") in codes
    assert ("HR.NOSTATS", "no_statistics") in codes
    assert ("HR.NOKEY", "no_key") in codes
    assert ("HR.LOBBY", "columns_omitted") in codes
    text = response.model_dump_json()
    assert "SECRET" not in text and "DOC" in text  # column names only


async def test_the_estimate_reads_and_saves_nothing_it_does_not_need(monkeypatch):
    setup = Setup(monkeypatch, [table("T", sample_rows(5), TableStats(10, NOW))])
    await run(setup, calibrate=False)
    assert Catalog().runs() == [] and Catalog().connections() == []
    assert not setup.source.stream_calls  # no calibration, no row was read


async def test_a_standard_run_is_estimated_check_by_check_without_a_row_comparison(monkeypatch):
    stats = TableStats(10_000_000, NOW - timedelta(days=2))
    Setup(monkeypatch, [table("T", sample_rows(5), stats)])
    config = MigrationRequest(
        source=SOURCE, target=TARGET, profile="custom",
        selected_checks=["schema", "row_count", "aggregate", "checksum"],
    ).to_migration_config()
    response = await EstimateService().estimate(config, calibrate=False, now=NOW)
    assert [c.check for c in response.checks] == ["structure", "row_count", "aggregate",
                                                  "checksum"]
    assert response.tables == [] and response.totals is None
    by_check = {c.check: c for c in response.checks}
    assert by_check["row_count"].eta_s == 2.0  # 10M rows at 5M rows/s
    assert by_check["checksum"].eta_s == 0.1  # 0.5 s per table, 4 tables at a time
    assert response.total_eta_s == round(sum(c.eta_s for c in response.checks), 1)
    assert response.total_eta_low_s < response.total_eta_s < response.total_eta_high_s


async def test_the_estimate_adds_the_row_comparison_to_the_other_selected_checks(monkeypatch):
    stats = TableStats(2_000_000, NOW - timedelta(days=2))
    Setup(monkeypatch, [table("BIG", sample_rows(5), stats)])
    config = MigrationRequest(
        source=SOURCE, target=TARGET, profile="custom", selected_checks=["row_count"],
        include_row_comparison=True,
    ).to_migration_config()
    response = await EstimateService().estimate(config, calibrate=False, now=NOW)
    assert [c.check for c in response.checks] == ["row_count", "full_data_compare"]
    row_part = response.checks[-1]
    assert response.totals is not None and row_part.eta_s == response.totals.eta_s == 100.0
    assert response.total_eta_s == round(sum(c.eta_s for c in response.checks), 1)
    assert [t.table for t in response.tables] == ["HR.BIG"]


async def test_a_table_without_statistics_is_named_and_left_out_of_the_estimate(monkeypatch):
    Setup(monkeypatch, [table("T", sample_rows(5), TableStats())])
    config = MigrationRequest(
        source=SOURCE, target=TARGET, profile="custom", selected_checks=["row_count"],
    ).to_migration_config()
    response = await EstimateService().estimate(config, calibrate=False, now=NOW)
    assert [(w.code, w.table) for w in response.warnings] == [("no_statistics", "HR.T")]
    assert response.checks[0].eta_s == 0.0


# -- the endpoint ----------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(routes.router)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_the_endpoint_returns_the_documented_shape(client, monkeypatch):
    stats = TableStats(1_000_000, datetime.now(UTC) - timedelta(days=1))
    Setup(monkeypatch, [table("T", sample_rows(5), stats)])
    async with client:
        response = await client.post("/api/validations/estimate?calibrate=false", json={
            "source": SOURCE, "target": TARGET, "mode": "full_data"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"tables", "totals", "warnings", "checks", "total_eta_s",
                         "total_eta_low_s", "total_eta_high_s"}
    assert set(body["tables"][0]) == {
        "table", "est_rows", "stats_last_analyzed", "key_columns", "partitionable", "workers",
        "partitions", "fallback_reason", "comparable", "eta_s", "eta_low_s", "eta_high_s"}
    assert set(body["totals"]) == {
        "eta_s", "eta_low_s", "eta_high_s", "throughput_source", "rows_per_sec"}
    assert set(body["checks"][0]) == {
        "check", "label", "covers", "eta_s", "eta_low_s", "eta_high_s"}
    assert body["totals"]["throughput_source"] == "default"


async def test_the_endpoint_rejects_invalid_requests_and_reports_service_errors(
        client, monkeypatch):
    async with client:
        both = await client.post("/api/validations/estimate", json={
            "source": SOURCE, "target": TARGET, "mode": "full_data", "profile": "full"})
        assert both.status_code == 422
        twice = await client.post("/api/validations/estimate", json={
            "source": SOURCE, "target": TARGET, "mode": "full_data",
            "include_row_comparison": True})
        assert twice.status_code == 422

        async def broken(*args, **kwargs):
            raise MigrationValidatorError("metadata discovery failed")

        monkeypatch.setattr(routes._estimate_service, "estimate", broken)
        failed = await client.post("/api/validations/estimate", json={
            "source": SOURCE, "target": TARGET, "mode": "full_data"})
        assert failed.status_code == 400 and "discovery failed" in failed.json()["detail"]


async def test_the_existing_validation_endpoint_is_untouched(client):
    async with client:  # still validated by the unchanged request model
        assert (await client.post("/api/validations", json={})).status_code in {422, 503}


async def test_the_key_check_endpoint_returns_the_documented_shape(client, monkeypatch):
    setup = Setup(monkeypatch, [table("BIG", sample_rows(5), TableStats(20_000_000, NOW))])
    setup.target.indexed = False
    async with client:
        response = await client.post("/api/validations/key-check", json={
            "source": SOURCE, "target": TARGET, "mode": "full_data"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"tables"}
    assert body["tables"] == [{
        "table": "HR.BIG", "key_columns": ["ID"], "indexed_source": True,
        "indexed_target": False, "est_rows": 20_000_000, "level": "blocked",
        "reason": "over 10,000,000 rows and the key has no index in PostgreSQL",
        "unindexed_in": ["PostgreSQL"]}]


async def test_the_key_check_endpoint_rejects_standard_runs_and_reports_service_errors(
    client, monkeypatch
):
    async with client:
        standard = await client.post("/api/validations/key-check",
                                     json={"source": SOURCE, "target": TARGET})
        assert standard.status_code == 422

        async def broken(*args, **kwargs):
            raise MigrationValidatorError("metadata discovery failed")

        monkeypatch.setattr(routes._key_check_service, "check", broken)
        failed = await client.post("/api/validations/key-check", json={
            "source": SOURCE, "target": TARGET, "mode": "full_data"})
        assert failed.status_code == 400 and "discovery failed" in failed.json()["detail"]


# -- the CLI ---------------------------------------------------------------------------

CONFIG_YAML = """
migration: {name: demo}
source: {type: oracle, host: h, service: s, username: u, password: p}
target: {type: azure_postgresql, host: h, database: d, username: u, password: p}
"""


def test_cli_estimate_only_prints_the_estimate_and_never_runs(tmp_path, monkeypatch):
    path = tmp_path / "c.yaml"
    path.write_text(CONFIG_YAML, encoding="utf-8")
    ran = []

    async def fake_run(self, config, **kwargs):
        ran.append(1)

    async def fake_estimate(self, config, **kwargs):
        from app.schemas.api import EstimateResponse, EstimateTable, EstimateTotals

        return EstimateResponse(
            tables=[EstimateTable(table="HR.BIG", est_rows=2_000_000, key_columns=["ID"],
                                  eta_s=100, eta_low_s=70, eta_high_s=3900)],
            totals=EstimateTotals(eta_s=100, eta_low_s=70, eta_high_s=3900,
                                  throughput_source="measured", rows_per_sec=20000))

    monkeypatch.setattr(cli.MigrationService, "run_validation", fake_run)
    monkeypatch.setattr(EstimateService, "estimate", fake_estimate)
    result = CliRunner().invoke(
        cli.app, ["validate", str(path), "--mode", "full-data", "--estimate-only"])
    assert result.exit_code == 0, result.output
    assert "HR.BIG" in result.output and "2,000,000" in result.output
    assert "1m 10s" in result.output and "1h 05m" in result.output
    assert "throughput source: measured" in result.output and ran == []


def test_cli_estimate_only_estimates_a_standard_run_check_by_check(tmp_path, monkeypatch):
    from app.schemas.api import EstimateCheck, EstimateResponse

    path = tmp_path / "c.yaml"
    path.write_text(CONFIG_YAML, encoding="utf-8")

    async def fake_estimate(self, config, **kwargs):
        return EstimateResponse(
            checks=[EstimateCheck(check="row_count", label="Row counts", covers="3 tables",
                                  eta_s=60, eta_low_s=30, eta_high_s=120)],
            total_eta_s=60, total_eta_low_s=30, total_eta_high_s=120)

    monkeypatch.setattr(EstimateService, "estimate", fake_estimate)
    result = CliRunner().invoke(cli.app, ["validate", str(path), "--estimate-only"])
    assert result.exit_code == 0, result.output
    assert "Row counts" in result.output and "Total" in result.output


def test_cli_row_comparison_is_for_standard_runs_only(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text(CONFIG_YAML, encoding="utf-8")
    result = CliRunner().invoke(
        cli.app, ["validate", str(path), "--estimate-only", "--mode", "full-data",
                  "--row-comparison"])
    assert result.exit_code == 2 and "already compares every row" in result.output


def test_cli_allow_unindexed_adds_to_the_allow_list_and_estimate_prints_the_block(
    tmp_path, monkeypatch
):
    from app.schemas.api import EstimateResponse, EstimateTotals, EstimateWarning

    path = tmp_path / "c.yaml"
    path.write_text(CONFIG_YAML + "validation:\n  full_compare:\n"
                    "    allow_unindexed_tables: [HR.ALREADY]\n", encoding="utf-8")
    seen = {}

    async def fake_estimate(self, config, **kwargs):
        seen["allowed"] = config.validation.full_compare.allow_unindexed_tables
        return EstimateResponse(
            tables=[], totals=EstimateTotals(eta_s=0, eta_low_s=0, eta_high_s=0,
                                             throughput_source="default", rows_per_sec=20000),
            warnings=[EstimateWarning(table="HR.BIG", code="unindexed_key_blocked",
                                      message="Blocked: no index")])

    monkeypatch.setattr(EstimateService, "estimate", fake_estimate)
    result = CliRunner().invoke(cli.app, [
        "validate", str(path), "--mode", "full-data", "--estimate-only",
        "--allow-unindexed", "hr.big", "--allow-unindexed", "HR.BIG", "--allow-unindexed",
        "HR.other"])
    assert result.exit_code == 0, result.output
    assert seen["allowed"] == ["HR.ALREADY", "hr.big", "HR.other"]  # repeats dropped
    assert "HR.BIG" in result.output and "Blocked: no index" in result.output


def test_cli_allow_unindexed_needs_full_data_and_schema_dot_table(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text(CONFIG_YAML, encoding="utf-8")
    standard = CliRunner().invoke(cli.app, ["validate", str(path), "--allow-unindexed", "HR.BIG"])
    assert standard.exit_code == 2 and "needs --mode full-data" in standard.output
    bare = CliRunner().invoke(cli.app, [
        "validate", str(path), "--mode", "full-data", "--allow-unindexed", "BIG"])
    assert bare.exit_code == 2 and "SCHEMA.TABLE" in bare.output


def test_durations_are_formatted_for_people():
    assert cli.format_duration(None) == "-"
    assert [cli.format_duration(s) for s in (0, 12, 70, 3900, 7384)] == [
        "0s", "12s", "1m 10s", "1h 05m", "2h 03m"]


# -- measured throughput is recorded by the validator -----------------------------------


async def test_a_big_table_reports_its_throughput_and_small_or_failed_ones_do_not(make):
    reported = []
    big = make(sample_rows(12_000, secret=False), batch_size=3_000)
    big.ctx.throughput_sink = lambda workers, rate: reported.append((workers, rate))
    await big.one()
    assert len(reported) == 1 and reported[0][0] == 1 and reported[0][1] > 0
    small = make(sample_rows(50), batch_size=10)
    small.ctx.throughput_sink = lambda workers, rate: reported.append((workers, rate))
    await small.one()
    failed = make(sample_rows(12_000, secret=False), batch_size=3_000,
                  target_kw={"fail_after_batches": 1})
    failed.ctx.throughput_sink = lambda workers, rate: reported.append((workers, rate))
    await failed.one()
    assert len(reported) == 1


async def test_a_failing_sink_never_fails_the_table(make):
    case = make(sample_rows(12_000, secret=False), batch_size=3_000)

    def broken(workers, rate):
        raise RuntimeError("catalog is read-only")

    case.ctx.throughput_sink = broken
    assert (await case.one()).status.value == "PASS"
