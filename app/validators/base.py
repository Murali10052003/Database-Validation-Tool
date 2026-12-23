"""Validator base class and shared execution context."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from app.adapters.base import DatabaseAdapter
from app.core.config import MigrationConfig
from app.core.enums import DatabaseType, ValidationCategory
from app.mapping.mapping_resolver import MappingResolver
from app.models.capabilities import DatabaseCapabilities
from app.models.database import DatabaseModel
from app.models.result import ValidationResult


class ResultPersistenceError(RuntimeError):
    pass


async def discovered_limits(
    source: DatabaseAdapter, target: DatabaseAdapter
) -> tuple[int | None, int | None]:
    """Connections each database still allows this login (``None`` = unknown or unreadable)."""

    async def limit(adapter: DatabaseAdapter) -> int | None:
        try:
            return await asyncio.wait_for(adapter.get_connection_limit(), 15)
        except Exception:  # a limit that cannot be read is simply unknown
            return None

    first, second = await asyncio.gather(limit(source), limit(target))
    return first, second


class ResultBuffer(list[ValidationResult]):
    def __init__(self, record: Callable[[ValidationResult], None]):
        super().__init__()
        self.record = record

    def append(self, result: ValidationResult) -> None:
        self.record(result)
        super().append(result)

    def extend(self, results: Iterable[ValidationResult]) -> None:
        if isinstance(results, ResultBuffer) and results.record == self.record:
            super().extend(results)
            return
        for result in results:
            self.append(result)


@dataclass
class ValidationContext:
    """Everything a validator needs to do its job.

    ``source_model`` / ``target_model`` are populated by the engine's discovery
    step before structural/data validators run.
    """

    source_adapter: DatabaseAdapter
    target_adapter: DatabaseAdapter
    mapping: MappingResolver
    config: MigrationConfig
    source_type: DatabaseType
    target_type: DatabaseType
    target_capabilities: DatabaseCapabilities
    source_model: DatabaseModel | None = None
    target_model: DatabaseModel | None = None
    result_sink: Callable[[str, ValidationResult], None] | None = None
    stage_sink: Callable[[str, str], None] | None = None
    current_stage: str = ""
    stage_results: dict[tuple, ValidationResult] = field(default_factory=dict)
    # Set by the engine to the validators it will run; ``None`` (validators used on their
    # own) keeps the direct per-query path instead of the shared single-scan profile.
    selected_checks: frozenset[str] | None = None
    profiles: dict | None = None
    profile_runner: Any = None
    # Id of the run being validated (artifacts such as mismatch files live under it).
    run_id: str | None = None
    # Receives ``(workers, rows_per_sec)`` after each full-data table, so later runs can
    # estimate their duration from measured throughput (wired to the catalog by the service).
    throughput_sink: Callable[[int, float], None] | None = None
    # Pool of extra source/target pairs for parallel key ranges; created lazily and only for
    # ``mode="full_data"`` runs, closed by the engine after profiling.
    connection_pool: Any = None
    # Resume of an interrupted full data run: ``checkpoint_sink(table, rows)`` stores the
    # checkpoint rows of a table (one transaction); ``resume_checkpoints`` holds those of the run
    # being resumed (``{table: {partition_no: row}}``). Wired to the catalog by the service.
    checkpoint_sink: Callable[[str, list[dict]], None] | None = None
    resume_checkpoints: dict[str, dict[int, dict]] | None = None
    resume_count: int = 0
    # Set by the engine when the user cancelled the run and it stopped with partial results.
    cancelled: bool = False
    # The stage that is running right now (``None`` between stages).
    active_stage: str | None = None

    async def close_profiling(self) -> None:
        """Cancel unfinished table profiles, await them, and close the dedicated connections."""
        runner, self.profile_runner = self.profile_runner, None
        self.profiles = None
        if runner is not None:
            await runner.close()

    async def get_connection_pool(self):
        """The run's connection-pair pool (full data runs only), created on first use."""
        if not self.config.validation.uses_row_comparison:
            raise RuntimeError("The connection pool is only available for full data validation")
        if self.connection_pool is None:
            from app.validators._connection_pool import ConnectionPairPool, compute_capacity

            settings = self.config.validation.connection_pool
            source_limit, target_limit = await discovered_limits(
                self.source_adapter, self.target_adapter)
            adapters = (self.source_adapter, self.target_adapter)
            usable = all(adapter.config is not None for adapter in adapters)
            capacity = compute_capacity(
                max_source=settings.max_source_connections,
                max_target=settings.max_target_connections,
                source_limit=source_limit, target_limit=target_limit,
                reserve=settings.reserve_connections,
                max_total_workers=self.config.validation.full_compare.parallel.max_total_workers,
            ) if usable else 0
            self.connection_pool = ConnectionPairPool(
                self.source_adapter.config, self.target_adapter.config, settings,
                capacity=capacity)
        return self.connection_pool

    async def close_connection_pool(self) -> None:
        """Close every pooled session (waits for leases up to ``close_timeout_seconds``)."""
        pool, self.connection_pool = self.connection_pool, None
        if pool is not None:
            await pool.close()

    def record_result(self, result: ValidationResult) -> None:
        if result.category == ValidationCategory.COLUMN and result.classification is None:
            result.classification = "column_attributes"
        if result.category == ValidationCategory.CONNECTIVITY:
            result.classification = "execution"
        if result.category in {ValidationCategory.VIEW, ValidationCategory.ROUTINE,
                               ValidationCategory.TRIGGER, ValidationCategory.PARTITION,
                               ValidationCategory.SEQUENCE}:
            result.validation_scope = (
                "Metadata presence/signature only; "
                "definition and behavior equivalence not validated"
            )
        if self.result_sink is not None:
            try:
                self.result_sink(self.current_stage, result)
            except Exception as exc:
                raise ResultPersistenceError("Could not persist validation result") from exc
        key = (result.check_id, result.category, result.source_object, result.target_object)
        self.stage_results[key] = result

    def record_stage(self, stage: str, status: str) -> None:
        if status == "running":
            self.current_stage = stage
            self.active_stage = stage
            self.stage_results = {}
        elif stage == self.active_stage:
            self.active_stage = None
        if self.stage_sink is not None:
            try:
                self.stage_sink(stage, status)
            except Exception as exc:
                raise ResultPersistenceError("Could not persist validation stage") from exc

    def result_buffer(self) -> ResultBuffer:
        return ResultBuffer(self.record_result)


class Validator(ABC):
    """A single unit of validation."""

    name: str = "validator"
    category: ValidationCategory

    @abstractmethod
    async def validate(self, ctx: ValidationContext) -> list[ValidationResult]:
        """Run the validation and return its results."""
