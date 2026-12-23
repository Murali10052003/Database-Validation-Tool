"""A fixed sample report for the export tests: every status, with and without problems.

Built from fixed values (no clocks, no randomness) so the golden files stay stable.
"""

from __future__ import annotations

from datetime import UTC, datetime

from app.core.enums import (
    DatabaseType,
    DeploymentPlatform,
    Severity,
    ValidationCategory,
    ValidationProfile,
    ValidationStatus,
)
from app.models.database import DatabaseInfo
from app.models.result import (
    CheckCoverage,
    FullCompareDetail,
    OmittedColumn,
    PartitionDetail,
    ValidationResult,
)
from app.reporting.report_builder import ReportBuilder, RunCoverage, ValidationReport

SECRET = "ssn-123-45-6789"
RUN = "0123456789ab"
NASTY_KEY = '<b>&"x"'
WHEN = datetime(2026, 12, 8, 10, 30, tzinfo=UTC)


def detail(**kw) -> FullCompareDetail:
    values = dict(
        encoding_version="FDV-ENC v3", key_columns=["ID"], key_kind="primary_key",
        compared_columns=["NAME"], normalisation={"empty_string_is_null": True,
                                                  "unicode_nfc": False},
        source_rows=1000, target_rows=1000, matched=1000, complete=True, rows_verified=1000,
        workers=1, partitions=[PartitionDetail(no=0, status="completed", rows=1000, matched=1000)],
        duration_ms=1200, rows_per_sec=833.3)
    values.update(kw)
    return FullCompareDetail(**values)


def table_result(name, status, full, *, message=None, error=None, **kw) -> ValidationResult:
    return ValidationResult(
        check_id=f"full_data_compare:{name}", category=ValidationCategory.FULL_DATA,
        object_type="TABLE", source_object=name, target_object=name.lower(), status=status,
        severity=Severity.HIGH if status == ValidationStatus.FAIL else Severity.MEDIUM,
        message=message, error=error, full_compare=full, duration_ms=1200,
        validation_scope="Every row compared by key with SHA-256", duration_scope="validator", **kw)


def sample_report() -> ValidationReport:
    omitted = [OmittedColumn(name="DOC", reason="LOB column excluded (CLOB)"),
               OmittedColumn(name="TSTZ", reason="unsupported datatype (INTERVAL)")]
    results = [
        # PASS
        table_result("HR.CUSTOMERS", ValidationStatus.PASS, detail()),
        # FAIL with problems (all kinds, a composite-looking text key, Japanese and markup keys)
        table_result("HR.ORDERS", ValidationStatus.FAIL, detail(
            key_columns=["ORDER_ID"], source_rows=48_200_000, target_rows=48_200_001,
            matched=48_198_793, changed=1204, missing_in_target=3, extra_in_target=1,
            changed_column_counts={"STATUS": 1000, "AMOUNT": 204}, drill_down_rows=1000,
            problem_rows=[
                {"key": [11], "problem": "changed", "columns": ["STATUS"]},
                {"key": [12], "problem": "changed", "columns": ["AMOUNT", "STATUS"]},
                {"key": [21], "problem": "missing_in_target", "columns": []},
                {"key": [NASTY_KEY], "problem": "extra_in_target", "columns": []},
                {"key": ["テスト-1"], "problem": "duplicate_key", "columns": []}],
            problem_rows_total=1208, keys_written=1208,
            notes=["column drill-down covers fewer changed rows than usual"])),
        # WARNING with omitted columns
        table_result("HR.DOCS", ValidationStatus.WARNING, detail(
            key_columns=["DOC_ID"], key_kind="unique", omitted_columns=omitted,
            notes=["text key sorted via national charset; no index-ordered scan"])),
        # NOT_SUPPORTED: no usable key (no detail, like the real validator)
        table_result("HR.NO_KEY", ValidationStatus.NOT_SUPPORTED, None,
                     message="no primary key or unique constraint on NOT NULL columns; add a "
                             "primary key or a unique key, or use the checksum check"),
        # incomplete: a key range failed, with the problems found so far
        table_result("HR.BIG", ValidationStatus.FAIL, detail(
            source_rows=10_000_000, target_rows=6_000_000, matched=5_999_990, changed=10,
            complete=False, rows_verified=6_000_000, failure="partition_failed",
            partitions=[PartitionDetail(no=0, status="completed", rows=6_000_000),
                        PartitionDetail(no=1, status="failed", error="timeout")],
            problem_rows=[{"key": [5], "problem": "changed", "columns": ["NAME"]}],
            problem_rows_total=10, keys_written=10)),
        # a cancelled table without any problem found
        table_result("HR.CANCELLED", ValidationStatus.FAIL, detail(
            complete=False, cancelled=True, failure="cancelled", rows_verified=300,
            source_rows=1000, matched=300)),
        # standard checks
        ValidationResult(check_id="connectivity:source", category=ValidationCategory.CONNECTIVITY,
                         object_type="SOURCE", source_object="SOURCE", status=ValidationStatus.PASS,
                         severity=Severity.INFO, source_value="23.26", message="Connection successful."),
        ValidationResult(check_id="row_count:HR.EMP", category=ValidationCategory.ROW_COUNT,
                         source_object="HR.EMP", target_object="hr.emp",
                         status=ValidationStatus.FAIL, severity=Severity.HIGH, source_value=100,
                         target_value=90, differences=["row count mismatch: 100 vs 90"]),
        ValidationResult(check_id="schema:HR", category=ValidationCategory.SCHEMA,
                         source_object="HR", status=ValidationStatus.PASS, severity=Severity.INFO),
        ValidationResult(check_id="checksum:HR.T", category=ValidationCategory.CHECKSUM,
                         source_object="HR.T", status=ValidationStatus.SKIPPED,
                         source_value=SECRET, message="Cap exceeded",
                         coverage=CheckCoverage(mode="checksum", limit=2, capped=True)),
        ValidationResult(check_id="custom_query:q1", category=ValidationCategory.CUSTOM_QUERY,
                         source_object="q1", status=ValidationStatus.FAIL, source_value=SECRET,
                         target_value="other-secret", differences=[f"expected {SECRET}"]),
        ValidationResult(check_id="null_count:HR.EMP.BONUS", category=ValidationCategory.NULL_COUNT,
                         source_object="HR.EMP.BONUS", status=ValidationStatus.ERROR,
                         error="QueryError: SQLSTATE 42P01"),
    ]
    report = ReportBuilder().build(
        "m" * 12, "Quarterly migration", ValidationProfile.STANDARD, results,
        source=DatabaseInfo(database_type=DatabaseType.ORACLE, version="23.26.3.0.0",
                            platform=DeploymentPlatform.SELF_MANAGED),
        target=DatabaseInfo(database_type=DatabaseType.AZURE_POSTGRESQL,
                            version="PostgreSQL 18.6 on x86_64-pc-linux-gnu",
                            platform=DeploymentPlatform.AZURE),
        duration_ms=633_000)
    report.generated_at = WHEN
    report.run_id = RUN
    report.started_at = WHEN
    report.finished_at = datetime(2026, 12, 8, 10, 40, 33, tzinfo=UTC)
    report.coverage = RunCoverage(
        mode="full_data", checksum_limit=100, selected_stages=["connectivity", "full_data_compare"],
        reached_stages=["connectivity"], not_reached_stages=["full_data_compare"],
        not_selected_stages=["row_count"], included_objects=["HR.A", "HR.B"])
    return report
