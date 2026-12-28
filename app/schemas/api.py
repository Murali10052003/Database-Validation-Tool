"""Request/response schemas for the web API.

These accept plain-text passwords from the UI and are converted into a validated
:class:`~app.core.config.MigrationConfig`. Responses never echo credentials back.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from app.core.config import (
    DatabaseConnectionConfig,
    FullCompareConfig,
    MappingConfig,
    MigrationConfig,
    MigrationMeta,
    SelectedChecks,
    ValidationConfig,
    check_full_data_mode,
    clean_schema_scope,
)
from app.core.enums import (
    AuthMethod,
    DatabaseType,
    DeploymentPlatform,
    ValidationProfile,
    ValidationStatus,
)

# Engines whose Entra tokens are issued for the OSS RDBMS resource and sent as the password.
_ENTRA_DATABASE_TYPES = {DatabaseType.AZURE_POSTGRESQL, DatabaseType.AZURE_MYSQL}


class ConnectionInput(BaseModel):
    """A single database connection as entered in the UI."""

    model_config = ConfigDict(extra="forbid")

    type: DatabaseType
    platform: DeploymentPlatform = DeploymentPlatform.UNKNOWN
    host: str
    port: int | None = None
    service: str | None = None
    database: str | None = None
    username: str
    password: str = ""
    entra_token: SecretStr | None = Field(default=None, exclude=True, repr=False)
    entra_token_expires_at: int | None = Field(default=None, exclude=True, repr=False)
    auth_method: AuthMethod = AuthMethod.PASSWORD
    entra_mode: Literal["browser", "local"] = "browser"
    entra_client_id: str = Field(default="", max_length=36, exclude=True)
    entra_tenant_id: str = Field(default="", max_length=36, exclude=True)
    ssl: bool = False

    @model_validator(mode="after")
    def validate_entra_mode(self):
        if self.entra_mode == "local":
            if self.auth_method != AuthMethod.ENTRA or self.type not in _ENTRA_DATABASE_TYPES:
                raise ValueError(
                    "Local credentials require Azure PostgreSQL or Azure MySQL "
                    "with Entra authentication."
                )
            if os.environ.get("MV_ALLOW_LOCAL_ENTRA", "").lower() != "true":
                raise ValueError(
                    "Local Entra credentials are disabled. "
                    "Set MV_ALLOW_LOCAL_ENTRA=true on the local backend."
                )
            if self.entra_token is not None:
                raise ValueError("Local credential mode cannot accept a browser token.")
        return self

    def to_config(self) -> DatabaseConnectionConfig:
        return DatabaseConnectionConfig(
            type=self.type,
            platform=self.platform,
            host=self.host,
            port=self.port,
            service=self.service,
            database=self.database,
            username=self.username,
            password=self.password,
            entra_token=self.entra_token,
            entra_token_expires_at=self.entra_token_expires_at,
            entra_browser_auth=(
                self.auth_method == AuthMethod.ENTRA and self.entra_mode == "browser"
            ),
            auth_method=self.auth_method,
            ssl=self.ssl,
        )


class MappingInput(BaseModel):
    """Source-to-target name mappings and exclusions."""

    model_config = ConfigDict(extra="forbid")

    schemas: dict[str, str] = Field(default_factory=dict)
    tables: dict[str, str] = Field(default_factory=dict)
    columns: dict[str, str] = Field(default_factory=dict)
    type_overrides: dict[str, str] = Field(default_factory=dict)
    validation_overrides: dict[str, str] = Field(default_factory=dict)
    included_objects: list[str] = Field(default_factory=list)
    excluded_objects: list[str] = Field(default_factory=list)

    def to_config(self) -> MappingConfig:
        return MappingConfig(
            schemas=self.schemas,
            tables=self.tables,
            columns=self.columns,
            type_overrides=self.type_overrides,
            validation_overrides=self.validation_overrides,
            included_objects=self.included_objects,
            excluded_objects=self.excluded_objects,
        )


class MigrationRequest(BaseModel):
    """A full migration definition posted from the UI."""

    model_config = ConfigDict(extra="forbid")

    name: str = "Ad-hoc migration"
    source: ConnectionInput
    target: ConnectionInput
    mapping: MappingInput = Field(default_factory=MappingInput)
    profile: ValidationProfile = ValidationProfile.STANDARD
    selected_checks: SelectedChecks | None = None
    # Separate run mode: the UI sends mode="full_data" with no profile and no selected checks.
    mode: Literal["standard", "full_data"] = "standard"
    # Add the row-by-row comparison as the last stage of a standard run.
    include_row_comparison: bool = False
    discovery_mode: Literal["full", "refresh", "reuse"] = "full"
    source_inventory_id: str | None = None
    target_inventory_id: str | None = None
    mapping_version_id: str | None = None
    source_schemas: list[str] | None = None
    target_schemas: list[str] | None = None
    # Full data validation settings (batch size, row cap, parallel workers...); omitted values
    # keep their defaults. Only valid with mode="full_data" or include_row_comparison.
    full_compare: FullCompareConfig | None = None

    @field_validator("source_schemas", "target_schemas")
    @classmethod
    def _clean_scope(cls, value: list[str] | None) -> list[str] | None:
        return clean_schema_scope(value)

    @model_validator(mode="after")
    def _full_data_is_exclusive(self) -> MigrationRequest:
        check_full_data_mode(self.mode, self.profile, self.selected_checks)
        if self.include_row_comparison and self.mode == "full_data":
            raise ValueError(
                "include_row_comparison applies to standard runs; "
                "a full data run already compares every row"
            )
        if (self.full_compare is not None and self.mode != "full_data"
                and not self.include_row_comparison):
            raise ValueError("full_compare settings apply to full data validation only")
        return self

    def to_migration_config(self) -> MigrationConfig:
        validation = ValidationConfig(
            mode=self.mode, profile=self.profile, selected_checks=self.selected_checks,
            include_row_comparison=self.include_row_comparison)
        if self.full_compare is not None:
            validation.full_compare = self.full_compare
        return MigrationConfig(
            migration=MigrationMeta(name=self.name),
            source=self.source.to_config(),
            target=self.target.to_config(),
            mapping=self.mapping.to_config(),
            validation=validation,
            discovery_mode=self.discovery_mode,
            source_inventory_id=self.source_inventory_id,
            target_inventory_id=self.target_inventory_id,
            mapping_version_id=self.mapping_version_id,
            source_schemas=self.source_schemas,
            target_schemas=self.target_schemas,
        )


class ConnectionCheck(BaseModel):
    """Connectivity outcome for one side (no credentials)."""

    model_config = ConfigDict(extra="forbid")

    success: bool
    database_type: DatabaseType
    version: str | None = None
    latency_ms: float | None = None
    message: str | None = None
    error: str | None = None


class TestConnectionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: ConnectionCheck
    target: ConnectionCheck


class SchemaSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    tables: int
    columns: int


class DiscoverResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    side: str
    database_type: DatabaseType
    version: str | None = None
    schemas: list[SchemaSummary] = Field(default_factory=list)
    table_count: int = 0


class DatabaseOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    can_connect: bool


class DatabaseListResponse(BaseModel):
    """Databases on the server one connection is signed in to."""

    model_config = ConfigDict(extra="forbid")

    databases: list[DatabaseOption] = Field(default_factory=list)


class SchemaListResponse(BaseModel):
    """Visible schema names for one connection (no tables or columns)."""

    model_config = ConfigDict(extra="forbid")

    database_type: DatabaseType
    version: str | None = None
    schemas: list[str] = Field(default_factory=list)


class ObjectCounts(BaseModel):
    """Discovered object counts for one side of a migration."""

    model_config = ConfigDict(extra="forbid")

    database_type: DatabaseType
    version: str | None = None
    schemas: int = 0
    tables: int = 0
    columns: int = 0
    indexes: int = 0
    constraints: int = 0
    sequences: int = 0
    views: int = 0


class TableMatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    target: str
    match_type: str  # exact | case_insensitive


class SchemaMatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    target: str
    match_type: str
    matched_tables: list[TableMatch] = Field(default_factory=list)
    unmatched_source_tables: list[str] = Field(default_factory=list)
    unmatched_target_tables: list[str] = Field(default_factory=list)


class AmbiguousMatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    candidates: list[str] = Field(default_factory=list)


class PlanResponse(BaseModel):
    """Auto-discovery + auto-matching plan the UI renders before validation."""

    model_config = ConfigDict(extra="forbid")

    source: ObjectCounts
    target: ObjectCounts
    schema_matches: list[SchemaMatch] = Field(default_factory=list)
    unmatched_source_schemas: list[str] = Field(default_factory=list)
    unmatched_target_schemas: list[str] = Field(default_factory=list)
    ambiguous_schemas: list[AmbiguousMatch] = Field(default_factory=list)
    # Suggested source-schema -> target-schema mapping (the default, editable in the UI).
    suggested_mapping: dict[str, str] = Field(default_factory=dict)
    source_inventory_id: str | None = None
    target_inventory_id: str | None = None
    mapping_version_id: str | None = None
    saved_mapping: MappingInput | None = None
    # False when the inventories hold schema/table names only (scoped Discover & match):
    # columns, constraints, indexes and other objects are collected at validation time.
    metadata_complete: bool = True
    source_scope: list[str] | None = None
    target_scope: list[str] | None = None


class SavedConnectionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str | None = None
    label: str = Field(min_length=1, max_length=100)
    type: DatabaseType
    platform: DeploymentPlatform = DeploymentPlatform.UNKNOWN
    host: str = Field(min_length=1)
    port: int | None = Field(default=None, ge=1, le=65535)
    service: str | None = None
    database: str | None = None
    username: str = Field(min_length=1)
    auth_method: AuthMethod = AuthMethod.PASSWORD
    ssl: bool = False


class ReportListItem(BaseModel):
    """Lightweight summary of a saved report for list views."""

    model_config = ConfigDict(extra="forbid")

    migration_id: str
    migration_name: str
    generated_at: datetime
    profile: ValidationProfile
    # How the run compared the data: "full_data" for a row-by-row run, else "standard".
    mode: Literal["standard", "full_data"] = "standard"
    overall_status: ValidationStatus
    total: int = 0
    passed: int = 0
    failed: int = 0
    warning: int = 0
    duration_ms: int | None = None
    # The user cancelled the run: the report covers only what was compared before it stopped.
    cancelled: bool = False


class ErrorResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    detail: str
    error_type: str | None = None


class RunTableProgress(BaseModel):
    """Live progress of one table of a full data validation (counts only, never values)."""

    model_config = ConfigDict(extra="forbid")

    table: str
    state: Literal["pending", "running", "completed", "failed", "skipped", "cancelled"] = "running"
    rows_done: int = 0
    est_rows: int | None = None
    rows_per_sec: float | None = None
    eta_seconds: float | None = None
    partitions_done: int = 0
    partitions_total: int = 1
    mismatches: int = 0


class RunProgressResponse(BaseModel):
    """``GET /api/runs/{id}/progress``: the latest per-table full data snapshot."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    state: str
    # "live" (this process's snapshot), "events" (last progress events in the run log), "none".
    source: Literal["live", "events", "none"]
    stage: str = "full_data_compare"
    tables: list[RunTableProgress] = Field(default_factory=list)


class EstimateTable(BaseModel):
    """Pre-run estimate of one table of a full data validation."""

    model_config = ConfigDict(extra="forbid")

    table: str
    est_rows: int | None = None
    stats_last_analyzed: datetime | None = None
    key_columns: list[str] = Field(default_factory=list)
    partitionable: bool = False
    workers: int = 1
    partitions: int = 1
    fallback_reason: str | None = None
    comparable: bool = True
    eta_s: float | None = None
    eta_low_s: float | None = None
    eta_high_s: float | None = None


class EstimateTotals(BaseModel):
    model_config = ConfigDict(extra="forbid")

    eta_s: float
    eta_low_s: float
    eta_high_s: float
    # Where the rate came from: "measured" (an earlier run), "calibration" or "default".
    throughput_source: Literal["measured", "calibration", "default"]
    rows_per_sec: float


class EstimateWarning(BaseModel):
    model_config = ConfigDict(extra="forbid")

    table: str | None = None
    # stale_statistics | unknown_statistics_age | no_statistics | no_key | not_comparable |
    # columns_omitted | key_order_requires_sort | not_partitioned | unindexed_key |
    # unindexed_key_blocked
    code: str
    message: str


class EstimateCheck(BaseModel):
    """Estimated time of one selected check (or of the structure checks together)."""

    model_config = ConfigDict(extra="forbid")

    # structure | row_count | aggregate | checksum | referential_integrity | full_data_compare
    check: str
    label: str
    covers: str
    eta_s: float
    eta_low_s: float
    eta_high_s: float


class EstimateResponse(BaseModel):
    """Result of ``POST /api/validations/estimate``: every selected check, and the total.

    ``tables`` and ``totals`` describe the row-by-row comparison and are empty / absent when the
    run does not compare every row.
    """

    model_config = ConfigDict(extra="forbid")

    tables: list[EstimateTable] = Field(default_factory=list)
    totals: EstimateTotals | None = None
    warnings: list[EstimateWarning] = Field(default_factory=list)
    checks: list[EstimateCheck] = Field(default_factory=list)
    total_eta_s: float = 0.0
    total_eta_low_s: float = 0.0
    total_eta_high_s: float = 0.0


class KeyCheckTable(BaseModel):
    """Whether the comparison key of one table is served by an index, on each side."""

    model_config = ConfigDict(extra="forbid")

    table: str
    key_columns: list[str]
    indexed_source: bool
    indexed_target: bool
    est_rows: int | None = None
    # ok: indexed on both sides. warning: a side has no usable index, the table is small enough
    # to run. blocked: no index on a side and the table is big or its size unknown: not compared
    # unless allowed.
    level: Literal["ok", "warning", "blocked"]
    reason: str | None = None
    # Engine names (for example "Oracle") of the sides without a usable index.
    unindexed_in: list[str] = Field(default_factory=list)


class KeyCheckResponse(BaseModel):
    """Result of ``POST /api/validations/key-check``: metadata only, no data is read."""

    model_config = ConfigDict(extra="forbid")

    tables: list[KeyCheckTable]


def query_dict(pairs: list[dict[str, Any]] | None) -> dict[str, str]:
    """Convert a list of ``{key, value}`` UI rows into a dict, ignoring blanks."""
    result: dict[str, str] = {}
    for pair in pairs or []:
        key = str(pair.get("key", "")).strip()
        value = str(pair.get("value", "")).strip()
        if key:
            result[key] = value
    return result
