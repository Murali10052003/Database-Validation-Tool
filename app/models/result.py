"""Canonical validation result model (spec Section 21)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from app.core.enums import Severity, ValidationCategory, ValidationStatus


class OmittedColumn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    reason: str


class PartitionDetail(BaseModel):
    """One key range of a full-data comparison (one unbounded range when the table is not split)."""

    model_config = ConfigDict(extra="forbid")

    no: int
    # JSON-safe key bounds (low inclusive, high exclusive); None = unbounded.
    low: list[Any] | None = None
    high: list[Any] | None = None
    status: Literal["pending", "running", "completed", "failed", "cancelled"] = "pending"
    rows: int = 0
    matched: int = 0
    mismatches: int = 0
    attempts: int = 1
    error: str | None = None
    # Taken over from the run this one resumed (not compared again).
    reused: bool = False


class ProblemRow(BaseModel):
    """One row that does not match: its key, what is wrong, and the columns that differ."""

    model_config = ConfigDict(extra="forbid")

    key: list[Any]
    problem: Literal["changed", "missing_in_target", "extra_in_target", "duplicate_key"]
    # Names of the differing columns; empty unless the problem is "changed" and was looked into.
    columns: list[str] = Field(default_factory=list)
    # Of those columns, the ones that became NULL on one side only: column -> "null_in_target"
    # (the source has a value, the target is NULL) or "null_in_source" (the reverse).
    null_changes: dict[str, str] = Field(default_factory=dict)

    @model_serializer(mode="wrap")
    def _omit_empty_null_changes(self, handler):  # noqa: ANN001, ANN202 - keeps the JSON schema
        data = handler(self)
        if not data.get("null_changes"):
            data.pop("null_changes", None)
        return data

    @model_validator(mode="before")
    @classmethod
    def _ignore_removed_fields(cls, data: Any) -> Any:
        # Reports saved while text-damage labels existed carry "text_damage"; it is ignored.
        if isinstance(data, dict) and "text_damage" in data:
            data = {k: v for k, v in data.items() if k != "text_damage"}
        return data


class FullCompareDetail(BaseModel):
    """What a full-data comparison of one table found, as counts, key lists and column names.

    Row values never appear here: only keys, kinds, counts and column names.
    """

    model_config = ConfigDict(extra="forbid")

    key_columns: list[str] = Field(default_factory=list)
    key_kind: str | None = None
    compared_columns: list[str] = Field(default_factory=list)
    omitted_columns: list[OmittedColumn] = Field(default_factory=list)
    # Encoding version and the normalisation rules applied (shown in the report).
    encoding_version: str
    normalisation: dict[str, Any] = Field(default_factory=dict)

    source_rows: int = 0
    target_rows: int = 0
    matched: int = 0
    missing_in_target: int = 0
    extra_in_target: int = 0
    changed: int = 0
    duplicate_source_keys: int = 0
    duplicate_target_keys: int = 0
    # Differing column name -> rows, from the first drill_down_limit changed rows.
    changed_column_counts: dict[str, int] = Field(default_factory=dict)
    # Column -> {"null_in_target": rows, "null_in_source": rows} among the drilled changed rows:
    # values that became NULL on the target, and NULLs that received a value there. Left out of
    # the serialised form when there are none.
    null_differences: dict[str, dict[str, int]] = Field(default_factory=dict)
    # How many changed rows were drilled into (the basis of changed_column_counts); rows that were
    # equal when re-read are not counted.
    drill_down_rows: int = 0

    sample_keys: dict[str, list[list[Any]]] = Field(default_factory=dict)
    # The rows with problems, changed rows first (with their differing columns), then missing,
    # extra and duplicate keys; capped, with problem_rows_total the real number of problems.
    # Both are left out of the serialised form when there are none.
    problem_rows: list[ProblemRow] = Field(default_factory=list)
    problem_rows_total: int = 0
    keys_written: int = 0
    keys_truncated: bool = False
    keys_truncation_reason: str | None = None
    mismatch_files: list[str] = Field(default_factory=list)

    complete: bool = False
    rows_verified: int = 0
    est_rows: int | None = None
    row_cap_hit: bool = False
    order_violation: bool = False
    cancelled: bool = False
    # Short machine-readable reason when the comparison did not complete.
    failure: str | None = None
    # Plain-language caveats that downgrade a PASS to a WARNING (never contain key values).
    notes: list[str] = Field(default_factory=list)

    workers: int = 1
    partitions: list[PartitionDetail] = Field(default_factory=list)
    # Why the table was compared by one worker although parallel comparison was enabled (never an
    # error): small table, no statistics, a key that needs a full sort, no spare connections ...
    fallback_reason: str | None = None
    # Always False unless a snapshot is proven: the source can change during a long run.
    snapshot_consistent: bool = False
    resumed: bool = False
    resume_count: int = 0
    duration_ms: int | None = None
    rows_per_sec: float | None = None

    @model_validator(mode="before")
    @classmethod
    def _ignore_removed_fields(cls, data: Any) -> Any:
        # Reports saved while text-damage labels existed carry "changed_column_labels".
        if isinstance(data, dict) and "changed_column_labels" in data:
            data = {k: v for k, v in data.items() if k != "changed_column_labels"}
        return data

    @model_serializer(mode="wrap")
    def _omit_empty_problem_rows(self, handler):  # noqa: ANN001, ANN202 - keeps the JSON schema
        data = handler(self)
        if not data.get("problem_rows"):
            data.pop("problem_rows", None)
        if not data.get("problem_rows_total"):
            data.pop("problem_rows_total", None)
        if not data.get("null_differences"):
            data.pop("null_differences", None)
        return data


class CheckCoverage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: str
    source_rows_fetched: int | None = None
    target_rows_fetched: int | None = None
    source_rows_reported: int | None = None
    target_rows_reported: int | None = None
    rows_compared: int | None = None
    source_rows_hashed: int | None = None
    target_rows_hashed: int | None = None
    limit: int | None = None
    capped: bool = False
    source_complete: bool | None = None
    target_complete: bool | None = None
    source_columns: list[str] = Field(default_factory=list)
    target_columns: list[str] = Field(default_factory=list)
    omitted_source_columns: list[str] = Field(default_factory=list)
    source_order: list[str] = Field(default_factory=list)
    target_order: list[str] = Field(default_factory=list)
    snapshot_consistent: bool = False
    checksum_format: str | None = None
    # Row counts: True when that side's value is a statistics estimate, not an exact count.
    source_estimated: bool | None = None
    target_estimated: bool | None = None


class ValidationResult(BaseModel):
    """The outcome of a single validation check."""

    model_config = ConfigDict(extra="forbid")

    check_id: str
    category: ValidationCategory
    object_type: str | None = None
    source_object: str | None = None
    target_object: str | None = None
    # The containing schema/table, shown as the primary Object/Check heading. None for checks
    # that do not have a separate "object that owns this" (most non-existence checks).
    object_parent: str | None = None
    # The specific database object's own name (constraint/index/sequence/view/routine/trigger),
    # distinct from source_object which may be the owning table. None when the object has no
    # separate name of its own (e.g. table partitioning).
    object_name: str | None = None
    # Human-readable kind label for the Object/Check column, e.g. "Unique constraint", "Index".
    object_kind: str | None = None
    # Human-readable defining detail, e.g. "Columns: EMAIL" or "Rule: quantity > 0".
    object_detail: str | None = None
    status: ValidationStatus
    severity: Severity = Severity.MEDIUM
    source_value: Any | None = None
    target_value: Any | None = None
    # Short, fixed Finding-column tag (e.g. "Not created in target"); the full explanation still
    # lives in differences/message for the Inspect panel, CSV and Excel exports.
    finding_summary: str | None = None
    differences: list[str] = Field(default_factory=list)
    duration_ms: int | None = None
    error: str | None = None
    message: str | None = None
    coverage: CheckCoverage | None = None
    classification: Literal["column_attributes", "datatype", "execution"] | None = None
    validation_scope: str | None = None
    duration_scope: str | None = None
    # Present only on results of a full_data run.
    full_compare: FullCompareDetail | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_full_compare(self, handler):  # noqa: ANN001, ANN202 - keeps the JSON schema
        """Keep results of every other check byte-identical to what they always were."""
        data = handler(self)
        if data.get("full_compare") is None:
            data.pop("full_compare", None)
        return data

    @classmethod
    def passed(cls, check_id: str, category: ValidationCategory, **kwargs: Any) -> ValidationResult:
        """Convenience constructor for a PASS result."""
        return cls(check_id=check_id, category=category, status=ValidationStatus.PASS, **kwargs)

    @classmethod
    def failed(
        cls,
        check_id: str,
        category: ValidationCategory,
        differences: list[str] | None = None,
        severity: Severity = Severity.HIGH,
        **kwargs: Any,
    ) -> ValidationResult:
        """Convenience constructor for a FAIL result."""
        return cls(
            check_id=check_id,
            category=category,
            status=ValidationStatus.FAIL,
            severity=severity,
            differences=differences or [],
            **kwargs,
        )
