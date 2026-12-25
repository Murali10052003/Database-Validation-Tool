"""Aggregation of validation results into a report."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer

from app.core.enums import ValidationProfile, ValidationStatus
from app.models.database import DatabaseInfo
from app.models.result import ValidationResult


class ValidationSummary(BaseModel):
    """Counts of results by status."""

    model_config = ConfigDict(extra="forbid")

    total: int = 0
    passed: int = 0
    failed: int = 0
    warning: int = 0
    skipped: int = 0
    not_supported: int = 0
    error: int = 0

    @classmethod
    def from_results(cls, results: list[ValidationResult]) -> ValidationSummary:
        counts = Counter(r.status for r in results)
        return cls(
            total=len(results),
            passed=counts.get(ValidationStatus.PASS, 0),
            failed=counts.get(ValidationStatus.FAIL, 0),
            warning=counts.get(ValidationStatus.WARNING, 0),
            skipped=counts.get(ValidationStatus.SKIPPED, 0),
            not_supported=counts.get(ValidationStatus.NOT_SUPPORTED, 0),
            error=counts.get(ValidationStatus.ERROR, 0),
        )


class RunCoverage(BaseModel):
    # Omitted from the JSON of standard runs, so their reports stay exactly as they were.
    mode: Literal["standard", "full_data"] = "standard"
    discovery_mode: str = "full"
    source_inventory_id: str | None = None
    target_inventory_id: str | None = None
    mapping_version_id: str | None = None
    metadata_warning: str | None = None
    selected_stages: list[str] = Field(default_factory=list)
    not_selected_stages: list[str] = Field(default_factory=list)
    reached_stages: list[str] = Field(default_factory=list)
    not_reached_stages: list[str] = Field(default_factory=list)
    included_objects: list[str] = Field(default_factory=list)
    excluded_objects: list[str] = Field(default_factory=list)
    schema_options: dict[str, bool] = Field(default_factory=dict)
    sample_limit: int | None = None
    # Only reports saved while checksum validation existed have a limit.
    checksum_limit: int | None = None
    snapshot_consistent: bool = False
    # The user cancelled the run: the report holds only what was compared before it stopped.
    # Omitted from the JSON of runs that finished, so their reports stay exactly as they were.
    cancelled: bool = False
    # A standard run that also compared every row. Omitted unless set, like ``cancelled``.
    include_row_comparison: bool = False

    @model_serializer(mode="wrap")
    def _omit_standard_mode(self, handler):  # noqa: ANN001, ANN202 - keeps the JSON schema
        data = handler(self)
        if data.get("mode") == "standard":
            data.pop("mode", None)
        if not data.get("cancelled"):
            data.pop("cancelled", None)
        if not data.get("include_row_comparison"):
            data.pop("include_row_comparison", None)
        if data.get("checksum_limit") is None:
            data.pop("checksum_limit", None)
        return data


class ValidationReport(BaseModel):
    """A complete, serializable validation report."""

    model_config = ConfigDict(extra="forbid")

    migration_id: str
    migration_name: str
    generated_at: datetime
    profile: ValidationProfile
    source: DatabaseInfo | None = None
    target: DatabaseInfo | None = None
    summary: ValidationSummary
    overall_status: ValidationStatus
    duration_ms: int | None = None
    results: list[ValidationResult] = Field(default_factory=list)
    run_id: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    coverage: RunCoverage | None = None


def report_mode(report: ValidationReport) -> Literal["standard", "full_data"]:
    """How the report's run compared the data; reports saved before modes existed have no
    coverage, so a full data result is what identifies them. A standard run that also compared
    every row stays "standard"."""
    if report.coverage is not None and report.coverage.mode == "full_data":
        return "full_data"
    if report.coverage is not None and report.coverage.include_row_comparison:
        return "standard"
    if any(result.full_compare is not None for result in report.results):
        return "full_data"
    return "standard"


class ReportBuilder:
    """Builds a :class:`ValidationReport` from results."""

    def build(
        self,
        migration_id: str,
        migration_name: str,
        profile: ValidationProfile,
        results: list[ValidationResult],
        source: DatabaseInfo | None = None,
        target: DatabaseInfo | None = None,
        duration_ms: int | None = None,
    ) -> ValidationReport:
        summary = ValidationSummary.from_results(results)
        return ValidationReport(
            migration_id=migration_id,
            migration_name=migration_name,
            generated_at=datetime.now(UTC),
            profile=profile,
            source=source,
            target=target,
            summary=summary,
            overall_status=self._overall_status(summary),
            duration_ms=duration_ms,
            results=results,
        )

    @staticmethod
    def _overall_status(summary: ValidationSummary) -> ValidationStatus:
        """Only complete, nonempty, all-passing reports receive PASS."""
        if summary.failed > 0 or summary.error > 0:
            return ValidationStatus.FAIL
        if summary.warning or summary.not_supported or summary.skipped or not summary.total:
            return ValidationStatus.WARNING
        return ValidationStatus.PASS
