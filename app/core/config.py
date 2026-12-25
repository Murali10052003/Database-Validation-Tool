"""Configuration models and loading.

Configuration is expressed as YAML and parsed into Pydantic v2 models. String
values of the form ``${VAR}`` (or ``${VAR:-default}``) are interpolated from the
process environment before validation, so secrets are never committed to disk.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.enums import (
    AuthMethod,
    ComparisonOperator,
    DatabaseType,
    DeploymentPlatform,
    ValidationProfile,
)
from app.core.exceptions import ConfigurationError

_ENV_PATTERN = re.compile(r"\$\{(?P<name>[A-Za-z_][A-Za-z0-9_]*)(?::-(?P<default>[^}]*))?\}")


def _interpolate_env(value: Any) -> Any:
    """Recursively replace ``${VAR}`` / ``${VAR:-default}`` in strings."""
    if isinstance(value, dict):
        return {k: _interpolate_env(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_interpolate_env(v) for v in value]
    if isinstance(value, str):

        def _sub(match: re.Match[str]) -> str:
            name = match.group("name")
            default = match.group("default")
            env_val = os.environ.get(name)
            if env_val is not None:
                return env_val
            if default is not None:
                return default
            raise ConfigurationError(
                f"Environment variable '{name}' referenced in config is not set "
                f"and has no default."
            )

        return _ENV_PATTERN.sub(_sub, value)
    return value


class DatabaseConnectionConfig(BaseModel):
    """Connection parameters for a source or target database."""

    model_config = ConfigDict(extra="forbid")

    type: DatabaseType
    platform: DeploymentPlatform = DeploymentPlatform.UNKNOWN
    host: str
    port: int | None = None
    # Oracle uses ``service``; most others use ``database``. Both are optional so
    # each adapter can validate what it actually needs.
    service: str | None = None
    database: str | None = None
    username: str
    password: SecretStr = SecretStr("")
    entra_token: SecretStr | None = Field(default=None, exclude=True, repr=False)
    entra_token_expires_at: int | None = Field(default=None, exclude=True, repr=False)
    entra_browser_auth: bool = Field(default=False, exclude=True)
    # Password auth by default; ENTRA uses a Microsoft Entra ID token (Azure targets).
    auth_method: AuthMethod = AuthMethod.PASSWORD
    # Extra driver-specific options (e.g. TLS settings), passed through to the adapter.
    options: dict[str, Any] = Field(default_factory=dict)
    connect_timeout_seconds: int = 30
    ssl: bool = False

    @field_validator("type", "platform", mode="before")
    @classmethod
    def _lower(cls, v: Any) -> Any:
        return v.lower() if isinstance(v, str) else v


class DataValidationConfig(BaseModel):
    """Tuning for data-level validation (used from Phase 3 onward)."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _drop_removed_settings(cls, value: Any) -> Any:
        """Configurations from when checksum validation existed still load."""
        if isinstance(value, dict):
            return {k: v for k, v in value.items() if k not in {"checksum", "chunk_size"}}
        return value

    batch_size: int = 10_000
    parallel_workers: int = 4
    # Time limit for each exact row-count query (0 disables the limit).
    timeout_seconds: int = Field(default=300, ge=0)
    # "exact_then_estimate": when an exact COUNT(*) times out, compare the database's
    # statistics estimate instead and report the table as WARNING (never PASS).
    # "exact": a timeout is reported as an ERROR.
    row_count_strategy: Literal["exact", "exact_then_estimate"] = "exact_then_estimate"
    # Tables whose statistics estimate exceeds this many rows get no aggregate
    # scan (reported SKIPPED). 0 = no limit.
    max_table_rows_for_column_checks: int = Field(default=0, ge=0)
    # A timed-out profile scan is retried over this many primary-key ranges (exact, each
    # range with its own time limit). 0 disables the retry.
    fallback_chunks: int = Field(default=32, ge=0, le=1000)


AUTO_HASH_PROCESSES_MAX = 4


class ParallelConfig(BaseModel):
    """Parallel key-range comparison of one table (Phases 7-8); every value must be >= 0."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    max_parallel_tables: int = Field(default=1, ge=1)
    max_parallel_partitions: int = Field(default=6, ge=1)  # per table
    max_total_workers: int = Field(default=6, ge=1)  # across the whole run
    min_rows_for_parallel: int = Field(default=1_000_000, ge=0)
    partitions_per_worker: int = Field(default=4, ge=1)
    boundary_method: Literal["equal_width", "quantile"] = "equal_width"
    memory_budget_mb: int = Field(default=1024, ge=0)
    retry_failed_partition: int = Field(default=1, ge=0)
    require_index_range_scan: bool = True
    # How one table uses connections. "single_pair": one connection pair per table; the table may
    # still be cut into key ranges but they run one after another, and CPU work (key
    # normalisation + hashing) is spread over ``hash_processes``. "key_ranges": ranges run in
    # parallel, each on its own pair from the connection pool.
    strategy: Literal["single_pair", "key_ranges"] = "single_pair"
    # Processes that normalise keys and hash rows (0 = on the event loop). "auto" = CPU cores - 1
    # (the main process needs one core), at most 4: in the benchmark more than 2-4 processes gave
    # no further gain because the merge in the main process becomes the limit. Only tables of at
    # least ``min_rows_for_hash_pool`` rows use the pool.
    hash_processes: Annotated[int, Field(ge=0)] | Literal["auto"] = "auto"
    # Batches per side that may be in the process pool at once (None = hash_processes, at least 2).
    hash_in_flight_batches: int | None = Field(default=None, ge=1)
    # Smaller tables are encoded on the event loop: pickling costs more than it saves.
    min_rows_for_hash_pool: int = Field(default=200_000, ge=0)

    @model_validator(mode="after")
    def _partitions_fit_the_total(self) -> ParallelConfig:
        if self.max_parallel_partitions > self.max_total_workers:
            raise ValueError("max_parallel_partitions cannot exceed max_total_workers")
        if self.strategy == "single_pair" and self.max_parallel_tables > self.max_total_workers:
            raise ValueError(
                "max_parallel_tables cannot exceed max_total_workers with the single_pair "
                "strategy (each table in progress holds one connection pair)")
        return self

    def resolved_hash_processes(self) -> int:
        """The number of hashing processes (0 = none)."""
        if self.hash_processes == "auto":
            return max(1, min(AUTO_HASH_PROCESSES_MAX, (os.cpu_count() or 2) - 1))
        return self.hash_processes

    def resolved_in_flight(self) -> int:
        """Batches per side allowed in the process pool at once."""
        if self.hash_in_flight_batches is not None:
            return self.hash_in_flight_batches
        return max(2, self.resolved_hash_processes())


class ConnectionPoolConfig(BaseModel):
    """Connection pairs a full data run may hold besides the main pair (all values >= 0)."""

    model_config = ConfigDict(extra="forbid")

    max_source_connections: int = Field(default=8, ge=0)
    max_target_connections: int = Field(default=8, ge=0)
    # Connections left for everyone else on each database.
    reserve_connections: int = Field(default=2, ge=0)
    acquire_timeout_seconds: float = Field(default=60, ge=0)
    close_timeout_seconds: float = Field(default=30, ge=0)
    idle_ping_seconds: float = Field(default=30, ge=0)


class FullCompareConfig(BaseModel):
    """Tuning of a ``mode="full_data"`` run (every value must be >= 0)."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _ignore_removed_fields(cls, data: Any) -> Any:
        # Saved configurations from when "text_checks" existed still load; it is ignored.
        if isinstance(data, dict) and "text_checks" in data:
            data = {k: v for k, v in data.items() if k != "text_checks"}
        return data

    @field_validator("allow_unindexed_tables")
    @classmethod
    def _tables_are_schema_dot_table(cls, value: list[str]) -> list[str]:
        """Trimmed ``SCHEMA.TABLE`` entries, without repeats (case-insensitively)."""
        seen: set[str] = set()
        cleaned: list[str] = []
        for entry in value:
            name = entry.strip()
            schema, _, table = name.partition(".")
            if not schema.strip() or not table.strip():
                raise ValueError(f"allow_unindexed_tables entries must be SCHEMA.TABLE: {entry!r}")
            if name.casefold() not in seen:
                seen.add(name.casefold())
                cleaned.append(name)
        return cleaned

    batch_size: int = Field(default=10_000, ge=1)
    # Batches each side may run ahead of the merge (bounds memory).
    queue_batches: int = Field(default=4, ge=1)
    # Rows compared per table, in key order; 0 = unlimited. Reaching it is a WARNING.
    max_rows_per_table: int = Field(default=0, ge=0)
    exclude_lob_columns: bool = True
    empty_string_is_null: bool = True  # Oracle '' == NULL semantics
    timestamp_precision: int = Field(default=6, ge=0, le=6)  # hashed values only, never keys
    fixed_string_rtrim: bool = True
    # Hash text after Unicode NFC normalisation (off: exactly as stored; keys are never normalised).
    unicode_nfc: bool = False
    sample_keys_per_kind: int = Field(default=20, ge=0)
    # Mismatch keys persisted per table; 0 = unlimited. Counters are never capped.
    max_mismatch_keys_per_table: int = Field(default=10_000_000, ge=0)
    min_free_disk_mb: int = Field(default=1024, ge=0)
    drill_down_limit: int = Field(default=1000, ge=0)
    show_values: bool = False  # only affects the Diagnose-key action
    calibration_seconds: int = Field(default=10, ge=0)
    # Pre-start guess only (measured 17-24k rows/s per worker); the ETA must prefer the rate
    # measured during the run / calibration once enough samples exist.
    default_rows_per_sec: int = Field(default=20_000, ge=0)
    checkpoint_rows: int = Field(default=1_000_000, ge=0)
    checkpoint_seconds: int = Field(default=60, ge=0)
    # Streams bypass statement timeouts: give up when a batch does not arrive in time. The
    # first batch gets longer because the database may have to sort before it can answer.
    stall_timeout_seconds: float = Field(default=300, ge=0)
    first_batch_timeout_seconds: float = Field(default=1800, ge=0)
    # A table whose key has no usable index in either database makes the database read the whole
    # table and sort it. Above this many rows (or when the row count is unknown) such a table is
    # blocked and not compared unless it is listed in ``allow_unindexed_tables`` (SCHEMA.TABLE,
    # case-insensitive); at or below it the table runs with a warning.
    unindexed_block_rows: int = Field(default=10_000_000, ge=0)
    allow_unindexed_tables: list[str] = Field(default_factory=list)
    parallel: ParallelConfig = Field(default_factory=ParallelConfig)


class SchemaValidationConfig(BaseModel):
    """Toggles for schema-level comparison."""

    model_config = ConfigDict(extra="forbid")

    compare_columns: bool = True
    compare_indexes: bool = True
    compare_constraints: bool = True
    compare_sequences: bool = True
    compare_views: bool = True
    compare_routines: bool = True
    compare_triggers: bool = True
    compare_partitions: bool = True


class CustomValidationConfig(BaseModel):
    """A user-defined business validation comparing two queries."""

    model_config = ConfigDict(extra="forbid")

    name: str
    source_query: str
    target_query: str
    comparison: ComparisonOperator = ComparisonOperator.EQUAL
    tolerance: float = 0.0
    severity: str | None = None


ValidationCheck = Literal[
    "schema", "constraints", "indexes", "sequences", "views", "routines",
    "triggers", "partitions", "rules", "row_count", "aggregate",
    "referential_integrity", "custom_query",
]


def _drop_removed_checks(value: Any) -> Any:
    """Saved configurations that list a removed check still load; it is ignored."""
    if isinstance(value, list):
        return [check for check in value if check not in {"null_count", "checksum"}]
    return value


SelectedChecks = Annotated[
    list[ValidationCheck], BeforeValidator(_drop_removed_checks), Field(min_length=1)
]


class ValidationConfig(BaseModel):
    """What to validate and how."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    # "full_data" is a run of the row-by-row comparison alone (connectivity, discovery, then the
    # comparison); it never mixes with profiles or selected checks. Older runs have no mode.
    mode: Literal["standard", "full_data"] = "standard"
    profile: ValidationProfile = ValidationProfile.STANDARD
    selected_checks: SelectedChecks | None = None
    # A standard run that also compares every row, as its last stage and in the same report.
    include_row_comparison: bool = False
    data: DataValidationConfig = Field(default_factory=DataValidationConfig)
    full_compare: FullCompareConfig = Field(default_factory=FullCompareConfig)
    connection_pool: ConnectionPoolConfig = Field(default_factory=ConnectionPoolConfig)
    schema_options: SchemaValidationConfig = Field(
        default_factory=SchemaValidationConfig, alias="schema"
    )
    custom_validations: list[CustomValidationConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _full_data_is_exclusive(self) -> ValidationConfig:
        check_full_data_mode(self.mode, self.profile, self.selected_checks)
        if self.include_row_comparison and self.mode == "full_data":
            raise ValueError(
                "include_row_comparison applies to standard runs; "
                "a full data run already compares every row"
            )
        return self

    @property
    def uses_row_comparison(self) -> bool:
        """Whether this run compares every row (a full data run, or a standard run that asks)."""
        return self.mode == "full_data" or self.include_row_comparison


def check_full_data_mode(mode: str, profile: ValidationProfile, selected_checks: object) -> None:
    """Full data validation takes no profile and no selected checks."""
    if mode != "full_data":
        return
    if selected_checks is not None:
        raise ValueError("Full data validation cannot be combined with selected checks")
    if profile != ValidationProfile.STANDARD:
        raise ValueError(
            "Full data validation cannot be combined with a validation profile; "
            "leave the profile at its default"
        )


class MappingConfig(BaseModel):
    """Raw source-to-target name mappings and exclusions.

    Resolution logic lives in :mod:`app.mapping`; this model only holds the data.
    Keys are source object names; values are target object names.
    """

    model_config = ConfigDict(extra="forbid")

    schemas: dict[str, str] = Field(default_factory=dict)
    tables: dict[str, str] = Field(default_factory=dict)
    columns: dict[str, str] = Field(default_factory=dict)
    included_objects: list[str] = Field(default_factory=list)
    excluded_objects: list[str] = Field(default_factory=list)
    type_overrides: dict[str, str] = Field(default_factory=dict)
    validation_overrides: dict[str, str] = Field(default_factory=dict)


class MigrationMeta(BaseModel):
    """Descriptive metadata for a migration."""

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str | None = None


def clean_schema_scope(value: list[str] | None) -> list[str] | None:
    """Trim and de-duplicate a per-side schema scope; reject an empty selection."""
    if value is None:
        return None
    cleaned = list(dict.fromkeys(name.strip() for name in value if name.strip()))
    if not cleaned:
        raise ValueError("Select at least one schema, or omit the schema scope")
    return cleaned


class MigrationConfig(BaseModel):
    """Top-level configuration for a migration validation run."""

    model_config = ConfigDict(extra="forbid")

    migration: MigrationMeta
    source: DatabaseConnectionConfig
    target: DatabaseConnectionConfig
    mapping: MappingConfig = Field(default_factory=MappingConfig)
    validation: ValidationConfig = Field(default_factory=ValidationConfig)
    discovery_mode: Literal["full", "refresh", "reuse"] = "full"
    source_inventory_id: str | None = None
    target_inventory_id: str | None = None
    mapping_version_id: str | None = None
    # Independent per-side discovery scope. None = unscoped (legacy); an empty list
    # is rejected rather than treated as "all schemas".
    source_schemas: list[str] | None = None
    target_schemas: list[str] | None = None

    @field_validator("source_schemas", "target_schemas")
    @classmethod
    def _clean_scope(cls, value: list[str] | None) -> list[str] | None:
        return clean_schema_scope(value)

    @classmethod
    def from_yaml(cls, path: str | Path) -> MigrationConfig:
        """Load, interpolate environment variables, and validate a YAML config."""
        p = Path(path)
        if not p.is_file():
            raise ConfigurationError(f"Config file not found: {p}")
        try:
            raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            raise ConfigurationError(f"Invalid YAML in {p}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigurationError(f"Config root must be a mapping: {p}")
        interpolated = _interpolate_env(raw)
        try:
            return cls.model_validate(interpolated)
        except Exception as exc:  # pydantic ValidationError -> friendly message
            raise ConfigurationError(f"Invalid configuration in {p}: {exc}") from exc


def _native_windows_path(name: str, fallback: Path) -> Path:
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if not local_app_data:
            raise ConfigurationError(
                "LOCALAPPDATA is not set; set it or configure MV_CATALOG_PATH, "
                "MV_REPORT_DIR and MV_RUN_LOG_DIR explicitly."
            )
        return Path(local_app_data) / "MigrationValidator-Native" / name
    return fallback


class Settings(BaseSettings):
    """Process-level settings sourced from the environment (``MV_`` prefix)."""

    model_config = SettingsConfigDict(env_prefix="MV_", env_file=".env", extra="ignore")

    report_dir: Path = Field(
        default_factory=lambda: _native_windows_path("reports", Path("reports"))
    )
    catalog_path: Path = Field(default_factory=lambda: _native_windows_path(
        "catalog.sqlite3",
        Path(os.environ.get("LOCALAPPDATA", str(Path.home() / ".local" / "share")))
        / "MigrationValidator" / "catalog.sqlite3",
    ))
    log_level: str = "INFO"
    run_log_dir: Path = Field(
        default_factory=lambda: _native_windows_path("logs", Path("reports/logs"))
    )
    run_log_retention_days: int = Field(default=0, ge=0)
    type_mappings_dir: Path = Path("config/type_mappings")


def get_settings() -> Settings:
    """Return process-level settings."""
    return Settings()
