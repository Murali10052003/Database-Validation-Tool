"""Pre-run estimate of a validation run.

Discovers the tables like a run does (without saving anything). For the row-by-row comparison it
applies the same key and column rules as the validator, reads optimizer statistics, picks the
best available throughput figure and hands everything to the pure estimator; the other selected
checks are estimated roughly from table sizes. Row values are never read except during the
optional calibration, which streams and hashes rows and discards them.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime

from app.adapters.factory import adapter_factory
from app.comparison.check_estimate import TableSize, estimate_checks
from app.comparison.full_data import EstimateWarning as PureWarning
from app.comparison.full_data import (
    TableInput,
    choose_throughput,
    estimate_run,
)
from app.core.catalog import Catalog, identity
from app.core.config import MigrationConfig
from app.core.exceptions import MigrationValidatorError
from app.mapping.mapping_resolver import MappingResolver
from app.models.constraint import ConstraintType
from app.schemas.api import (
    EstimateCheck,
    EstimateResponse,
    EstimateTable,
    EstimateTotals,
    EstimateWarning,
)
from app.validators._columns import aggregate_columns
from app.validators._connection_pool import compute_capacity
from app.validators._key_health import (
    UNINDEXED_FALLBACK,
    estimate_message,
    is_allowed,
    key_health,
)
from app.validators._partition_planning import preflight_plan
from app.validators._target_lookup import TargetLookup
from app.validators.base import ValidationContext, discovered_limits
from app.validators.engine import ValidationEngine
from app.validators.full_data_compare import (
    NATIONAL_CHARSET_NOTE,
    FullDataCompareValidator,
    measure_rows_per_sec,
)


@contextlib.asynccontextmanager
async def discovered_context(
    config: MigrationConfig, engine: ValidationEngine,
) -> AsyncIterator[ValidationContext]:
    """Two connected adapters and a context with both databases' tables discovered.

    Shared by the estimate and the key check: both read metadata only, save nothing, and close
    their connections when done.
    """
    source_adapter = adapter_factory.create(config.source)
    target_adapter = adapter_factory.create(config.target)
    ctx = ValidationContext(
        source_adapter=source_adapter, target_adapter=target_adapter,
        mapping=MappingResolver(config.mapping), config=config,
        source_type=config.source.type, target_type=config.target.type,
        target_capabilities=target_adapter.capabilities())
    try:
        failure = await engine.discover_for_estimate(ctx)
        if failure is not None:
            raise MigrationValidatorError(failure.message or "metadata discovery failed")
        yield ctx
    finally:
        for adapter in (source_adapter, target_adapter):
            with contextlib.suppress(Exception):
                await adapter.close()


class EstimateService:
    """Estimates how long a run will take: the row comparison (if any) and the other checks."""

    def __init__(self) -> None:
        self._engine = ValidationEngine()
        self._validator = FullDataCompareValidator()

    async def estimate(
        self, config: MigrationConfig, *, calibrate: bool = True, now: datetime | None = None,
    ) -> EstimateResponse:
        validation = config.validation
        try:
            stages = self._engine.selected_stages(
                validation.profile, validation.selected_checks, validation.mode,
                validation.include_row_comparison)[2:]
        except ValueError as exc:
            raise MigrationValidatorError(str(exc)) from exc
        compare_rows = "full_data_compare" in stages
        others = [stage for stage in stages if stage != "full_data_compare"]
        now = now or datetime.now(UTC)
        sizes: list[TableSize] = []
        warnings: list[EstimateWarning] = []
        inputs: list[TableInput] = []
        throughput = None
        async with discovered_context(config, self._engine) as ctx:
            if others:
                sizes, warnings = await self._table_sizes(ctx)
            if compare_rows:
                inputs, largest = await self._table_inputs(ctx)
                throughput = await self._throughput(ctx, config, largest, calibrate)
        checks = [EstimateCheck(
            check=item.check, label=item.label, covers=item.covers, eta_s=item.eta_s,
            eta_low_s=item.eta_low_s, eta_high_s=item.eta_high_s)
            for item in estimate_checks(
                others, sizes, parallel_workers=validation.data.parallel_workers)]
        response = EstimateResponse(warnings=warnings, checks=checks)
        if compare_rows:
            run = estimate_run(
                inputs, throughput, max_parallel_tables=validation.full_compare.parallel
                .max_parallel_tables, now=now)
            response.tables = [EstimateTable(
                table=t.table, est_rows=t.est_rows, stats_last_analyzed=t.stats_last_analyzed,
                key_columns=list(t.key_columns), partitionable=t.partitionable,
                workers=t.workers, partitions=t.partitions, fallback_reason=t.fallback_reason,
                comparable=t.comparable, eta_s=t.eta_s, eta_low_s=t.eta_low_s,
                eta_high_s=t.eta_high_s) for t in run.tables]
            response.totals = EstimateTotals(
                eta_s=run.eta_s, eta_low_s=run.eta_low_s, eta_high_s=run.eta_high_s,
                throughput_source=run.throughput_source, rows_per_sec=run.rows_per_sec)
            response.warnings += [EstimateWarning(table=w.table, code=w.code, message=w.message)
                                  for w in run.warnings]
            rows = sum(t.est_rows or 0 for t in run.tables if t.comparable)
            response.checks.append(EstimateCheck(
                check="full_data_compare", label="Full data comparison",
                covers=f"{rows:,} rows · {sum(1 for t in run.tables if t.comparable)} tables",
                eta_s=run.eta_s, eta_low_s=run.eta_low_s, eta_high_s=run.eta_high_s))
        response.total_eta_s = round(sum(c.eta_s for c in response.checks), 1)
        response.total_eta_low_s = round(sum(c.eta_low_s for c in response.checks), 1)
        response.total_eta_high_s = round(sum(c.eta_high_s for c in response.checks), 1)
        return response

    async def _table_sizes(
        self, ctx: ValidationContext
    ) -> tuple[list[TableSize], list[EstimateWarning]]:
        """Row estimate, numeric columns and foreign keys of every mapped table in scope."""
        sizes: list[TableSize] = []
        warnings: list[EstimateWarning] = []
        assert ctx.source_model is not None and ctx.target_model is not None
        lookup = TargetLookup(ctx.mapping, ctx.target_model)
        for schema in ctx.source_model.schemas:
            if ctx.mapping.is_excluded_schema(schema.name):
                continue
            for table in schema.tables:
                if ctx.mapping.is_excluded_table(schema.name, table.name):
                    continue
                target = lookup.table(schema.name, table.name)
                if target is None:
                    continue
                fqn = f"{schema.name}.{table.name}"
                rows = None
                with contextlib.suppress(Exception):
                    stats = await ctx.source_adapter.get_table_stats(schema.name, table.name)
                    if stats.est_rows is not None and stats.est_rows >= 0:
                        rows = stats.est_rows
                if rows is None:
                    warnings.append(EstimateWarning(
                        table=fqn, code="no_statistics",
                        message="no database statistics: its size is not part of the estimate"))
                numeric = len(aggregate_columns(ctx, schema.name, table, lookup, target[2]))
                foreign_keys = sum(1 for constraint in table.constraints
                                   if constraint.constraint_type is ConstraintType.FOREIGN_KEY)
                sizes.append(TableSize(fqn, rows, numeric, foreign_keys))
        return sizes, warnings

    async def _table_inputs(self, ctx: ValidationContext):
        inputs: list[TableInput] = []
        largest: tuple[int, object] | None = None
        assert ctx.source_model is not None
        parallel = ctx.config.validation.full_compare.parallel
        single_pair = parallel.strategy == "single_pair"
        if single_pair:  # ranges of a table run one after another: no pool capacity is needed
            capacity = parallel.max_parallel_partitions if parallel.enabled else 0
            per_table = capacity
        else:
            capacity = await _pool_capacity(ctx) if parallel.enabled else 0
            # Tables compared at the same time share the pool: each gets an equal share.
            per_table = capacity // max(parallel.max_parallel_tables, 1)
        for schema in ctx.source_model.schemas:
            if ctx.mapping.is_excluded_schema(schema.name):
                continue
            for table in schema.tables:
                if ctx.mapping.is_excluded_table(schema.name, table.name):
                    continue
                item, plan = await self._table_input(ctx, schema.name, table, per_table)
                inputs.append(item)
                if plan is not None and item.est_rows and (
                        largest is None or item.est_rows > largest[0]):
                    largest = (item.est_rows, plan)
        return inputs, (largest[1] if largest else None)

    async def _table_input(self, ctx: ValidationContext, schema: str, table, capacity: int):
        fqn = f"{schema}.{table.name}"
        plan = await self._validator.plan_table(ctx, schema, table)
        if isinstance(plan, str):
            code = "no_key" if "add a primary key" in plan else "not_comparable"
            return TableInput(
                fqn, None, None, comparable=False,
                warnings=(PureWarning(fqn, code, plan),)), None
        est_rows, analyzed = await table_statistics(ctx, plan)
        warnings: list[PureWarning] = []
        if plan.omitted:
            listed = ", ".join(f"{column.name} ({column.reason})" for column in plan.omitted)
            warnings.append(PureWarning(
                fqn, "columns_omitted",
                f"{len(plan.omitted)} column(s) will not be compared: {listed}"))
        if NATIONAL_CHARSET_NOTE in plan.notes:
            warnings.append(PureWarning(fqn, "key_order_requires_sort", NATIONAL_CHARSET_NOTE))
        workers, partitions, partitionable, reason = await _parallelism(
            ctx, plan, est_rows, capacity)
        full = ctx.config.validation.full_compare
        if full.parallel.strategy == "single_pair":
            workers = 1  # one pair: the ranges of a table are compared one after another
        comparable = True
        health = await key_health(ctx, plan, est_rows, full.unindexed_block_rows)
        if health.unindexed:
            # One scan and one sort, never one per range; a blocked table adds no time.
            workers, partitions, partitionable, reason = 1, 1, False, UNINDEXED_FALLBACK
            allowed = is_allowed(full.allow_unindexed_tables, fqn)
            blocked = health.level == "blocked" and not allowed
            comparable = not blocked
            if health.level == "blocked":  # a small table only runs longer: nothing to warn about
                warnings.append(PureWarning(
                    fqn, "unindexed_key_blocked" if blocked else "unindexed_key",
                    estimate_message(health, allowed)))
        elif reason and est_rows and est_rows >= full.parallel.min_rows_for_parallel:
            warnings.append(PureWarning(fqn, "not_partitioned", reason))
        return TableInput(
            fqn, est_rows, analyzed, tuple(plan.key.source_columns), partitionable, workers,
            partitions, reason, comparable, tuple(warnings)), plan

    async def _throughput(self, ctx, config, largest_plan, calibrate: bool):
        catalog = Catalog()
        full = config.validation.full_compare
        measured = catalog.recent_throughput(identity(config.source), identity(config.target))
        calibrated = None
        if (not measured and calibrate and largest_plan is not None
                and full.calibration_seconds > 0):
            with contextlib.suppress(Exception):  # a failed calibration falls back to the default
                calibrated = await measure_rows_per_sec(
                    ctx, largest_plan, float(full.calibration_seconds))
        return choose_throughput(measured, calibrated, full.default_rows_per_sec)


async def table_statistics(
    ctx: ValidationContext, plan
) -> tuple[int | None, datetime | None]:
    """Row estimate (the larger of both sides) and the oldest statistics time among them."""
    estimates: list[int] = []
    dates: list[datetime | None] = []
    for adapter, schema, table in (
        (ctx.source_adapter, plan.schema, plan.table.name),
        (ctx.target_adapter, plan.target_schema, plan.target_name),
    ):
        with contextlib.suppress(Exception):
            stats = await adapter.get_table_stats(schema, table)
            if stats.est_rows is not None and stats.est_rows >= 0:
                estimates.append(stats.est_rows)
                dates.append(stats.last_analyzed)
    if not estimates:
        return None, None
    known = [value for value in dates if value is not None]
    oldest = None if len(known) < len(dates) else min(
        value if value.tzinfo else value.replace(tzinfo=UTC) for value in known)
    return max(estimates), oldest


async def _parallelism(
    ctx: ValidationContext, plan, est_rows: int | None, capacity: int
) -> tuple[int, int, bool, str | None]:
    """Workers, ranges, partitionable and the reason it stays whole, from statistics only.

    The run confirms the split with the key bounds (or a key sample) and an ``EXPLAIN``; this
    optimistic plan reads no rows.
    """
    early = await preflight_plan(
        ctx, plan, est_rows, capacity, ctx.config.validation.full_compare)
    if early.plan is not None:
        return 1, 1, False, early.plan.reason
    return early.workers, early.partitions, True, None


async def _pool_capacity(ctx: ValidationContext) -> int:
    """Connection pairs a run could lease besides the main pair (0 = no parallelism)."""
    settings = ctx.config.validation.connection_pool
    source_limit, target_limit = await discovered_limits(ctx.source_adapter, ctx.target_adapter)
    return compute_capacity(
        max_source=settings.max_source_connections, max_target=settings.max_target_connections,
        source_limit=source_limit, target_limit=target_limit,
        reserve=settings.reserve_connections,
        max_total_workers=ctx.config.validation.full_compare.parallel.max_total_workers)
