"""Reads what the partition planner needs from the databases and returns its plan.

The pure planner (``app.comparison.full_data.partition_plan``) decides; this module gathers its
inputs through the adapters, always in the cheapest order: the key's sort behaviour and the table
size first (a refusal needs no further read), then key bounds or a key sample, then at most one
``EXPLAIN`` per database for a representative range. A failed read never fails validation: the
table is compared by one worker and the reason says why.

Partition boundaries come from the **source** (Oracle) key values and the same raw values are
applied to both databases, so a range holds the same rows on both sides.
"""

from __future__ import annotations

import contextlib
from typing import Any

from app.adapters._key_stream import KeyInterval
from app.comparison.full_data import (
    PartitionPlan,
    PartitionRange,
    PlanInputs,
    PlanSettings,
    plan_partitions,
    preflight,
)
from app.comparison.full_data.partition_plan import single_range
from app.core.config import FullCompareConfig


def plan_settings(config: FullCompareConfig, capacity: int) -> PlanSettings:
    parallel = config.parallel
    return PlanSettings(
        enabled=parallel.enabled,
        max_parallel_partitions=parallel.max_parallel_partitions,
        min_rows_for_parallel=parallel.min_rows_for_parallel,
        partitions_per_worker=parallel.partitions_per_worker,
        boundary_method=parallel.boundary_method,
        require_index_range_scan=parallel.require_index_range_scan,
        capacity=max(capacity, 0))


async def key_sort_behaviour(ctx: Any, plan: Any) -> tuple[bool, str | None]:
    """Whether either database must sort to serve the key order, and why."""
    for adapter, schema, table, columns in (
        (ctx.source_adapter, plan.schema, plan.table.name, list(plan.key.source_columns)),
        (ctx.target_adapter, plan.target_schema, plan.target_name,
         list(plan.key.target_columns)),
    ):
        with contextlib.suppress(Exception):  # an advisory probe must never fail the table
            ordering = await adapter.get_key_ordering(schema, table, columns)
            if ordering.requires_sort:
                return True, ordering.reason
    return False, None


async def initial_inputs(ctx: Any, plan: Any, est_rows: int | None) -> PlanInputs:
    requires_sort, reason = await key_sort_behaviour(ctx, plan)
    return PlanInputs(
        est_rows, tuple(plan.key_kinds), requires_sort=requires_sort, sort_reason=reason,
        fixed_width_text_key=plan.key_fixed_text)


async def preflight_plan(ctx: Any, plan: Any, est_rows: int | None, capacity: int,
                         config: FullCompareConfig):
    """What the planner can decide without reading rows (used by the pre-run estimate)."""
    return preflight(await initial_inputs(ctx, plan, est_rows), plan_settings(config, capacity))


async def plan_table_partitions(
    ctx: Any, plan: Any, est_rows: int | None, capacity: int
) -> PartitionPlan:
    """Split the table into key ranges, or return one range with the reason it stays whole."""
    config = ctx.config.validation.full_compare
    settings = plan_settings(config, capacity)
    inputs = await initial_inputs(ctx, plan, est_rows)
    early = preflight(inputs, settings)
    if early.plan is not None:
        return early.plan
    key_columns = list(plan.key.source_columns)
    try:
        if early.needs_bounds:
            bounds = await ctx.source_adapter.get_key_bounds(
                plan.schema, plan.table.name, key_columns)
            if bounds is None:
                return single_range("the table is empty")
            inputs = _replace(inputs, min_key=bounds[0], max_key=bounds[1])
        if early.needs_sample:
            sampled = await ctx.source_adapter.sample_key_boundaries(
                plan.schema, plan.table.name, key_columns, early.partitions, est_rows=est_rows)
            inputs = _replace(inputs, sampled_boundaries=tuple(sampled))
        split = plan_partitions(inputs, settings)
        if split.partitionable and early.needs_explain:
            usable = await _index_range_scan(ctx, plan, split.ranges, key_columns)
            if usable is not None:
                split = plan_partitions(_replace(inputs, index_range_scan=usable), settings)
        return split
    except Exception as exc:  # planning is advisory: fall back to one worker
        return single_range(f"partition planning failed ({type(exc).__name__}); "
                            "compared by one worker")


async def _index_range_scan(ctx: Any, plan: Any, ranges: tuple[PartitionRange, ...],
                            key_columns: list[str]) -> bool | None:
    """Whether both databases serve a typical range with an index range scan.

    One representative range is explained (the second, which has both bounds when there are
    three or more). ``False`` from either database wins; ``None`` means neither could tell.
    """
    sample = ranges[1] if len(ranges) > 2 else ranges[0]
    interval = KeyInterval(sample.low, sample.high)
    verdicts: list[bool | None] = []
    for adapter, schema, table, columns, compared in (
        (ctx.source_adapter, plan.schema, plan.table.name, key_columns,
         [*key_columns, *plan.source_columns]),
        (ctx.target_adapter, plan.target_schema, plan.target_name,
         list(plan.key.target_columns),
         [*plan.key.target_columns, *plan.target_columns]),
    ):
        try:
            verdicts.append(await adapter.explain_uses_index_range(
                schema, table, columns, interval, compared))
        except Exception:
            verdicts.append(None)
    if False in verdicts:
        return False
    return True if True in verdicts else None


def _replace(inputs: PlanInputs, **changes: Any) -> PlanInputs:
    from dataclasses import replace

    return replace(inputs, **changes)
