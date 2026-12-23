"""Reading the databases for the partition plan: cheapest order, boundaries, index check."""

from __future__ import annotations

from app.adapters._key_stream import KeyInterval, KeyOrdering
from app.core.exceptions import QueryError
from app.validators._partition_planning import plan_table_partitions, preflight_plan
from app.validators.full_data_compare import FullDataCompareValidator
from tests.validators import test_full_data_compare as base
from tests.validators.full_data_fakes import ID, NAME, Col, T

make = base.make
BIG = 10_000_000


async def plan_for(case, est_rows=BIG, capacity=6, **config):
    for name, value in config.items():
        setattr(case.ctx.config.validation.full_compare.parallel, name, value)
    table = case.ctx.source_model.schemas[0].tables[0]
    plan = await FullDataCompareValidator().plan_table(case.ctx, "HR", table)
    assert not isinstance(plan, str), plan
    return await plan_table_partitions(case.ctx, plan, est_rows, capacity)


def numeric_case(make, **source_kw):
    return make([{"ID": 1, "NAME": "a", "AMT": 1}], source_kw=source_kw)


async def test_a_numeric_key_is_split_by_equal_width_from_the_source_bounds(make):
    case = numeric_case(make, bounds=((1,), (240_000,)))
    plan = await plan_for(case)
    assert plan.workers == 6 and len(plan.ranges) == 24 and plan.method == "equal_width"
    assert plan.ranges[0].low is None and plan.ranges[-1].high is None
    assert case.source.planning_calls[0] == "bounds"
    assert case.target.planning_calls == [("explain", KeyInterval(*_second(plan)))]  # same bounds


def _second(plan):
    return plan.ranges[1].low, plan.ranges[1].high


async def test_the_index_check_runs_on_both_databases_with_the_same_range(make):
    case = numeric_case(make, bounds=((1,), (240_000,)))
    await plan_for(case)
    source_calls = [c for c in case.source.planning_calls if isinstance(c, tuple)]
    target_calls = [c for c in case.target.planning_calls if isinstance(c, tuple)]
    assert source_calls == target_calls and source_calls[0][0] == "explain"


async def test_a_database_that_would_scan_the_table_keeps_it_whole(make):
    case = numeric_case(make, bounds=((1,), (240_000,)), explain=False)
    plan = await plan_for(case)
    assert not plan.partitionable and "no index range scan" in plan.reason
    allowed = await plan_for(numeric_case(make, bounds=((1,), (240_000,)), explain=False),
                             require_index_range_scan=False)
    assert allowed.partitionable


async def test_an_unknown_index_verdict_does_not_block_the_split(make):
    case = numeric_case(make, bounds=((1,), (240_000,)), explain=None)
    assert (await plan_for(case)).partitionable


async def test_a_small_or_unsized_table_reads_nothing_from_the_database(make):
    case = numeric_case(make, bounds=((1,), (5,)))
    assert not (await plan_for(case, est_rows=500)).partitionable
    assert not (await plan_for(case, est_rows=None)).partitionable
    assert not (await plan_for(case, capacity=1)).partitionable
    assert case.source.planning_calls == [] and case.target.planning_calls == []


async def test_a_sort_bound_key_is_not_split_and_reads_nothing(make):
    case = numeric_case(make, bounds=((1,), (9,)),
                        ordering=KeyOrdering(requires_sort=True, reason="national_charset"))
    plan = await plan_for(case)
    assert not plan.partitionable and "needs a full sort (national_charset)" in plan.reason
    assert case.source.planning_calls == []
    target_bound = numeric_case(make, bounds=((1,), (9,)))
    target_bound.target.ordering = KeyOrdering(requires_sort=True, reason="collation")
    assert "collation" in (await plan_for(target_bound)).reason


async def test_an_empty_table_is_not_split(make):
    plan = await plan_for(numeric_case(make, bounds=None))
    assert not plan.partitionable and plan.reason == "the table is empty"


async def test_a_text_key_uses_the_source_sample_for_quantile_boundaries(make):
    text = Col("CODE", T.STRING, "VARCHAR2(40)", {"is_text": True})
    sample = [(chr(ord("a") + i) * 2,) for i in range(24)]
    case = make([{"CODE": "aa", "NAME": "n"}], columns=(text, NAME), key=("CODE",),
                source_kw={"sample": sample})
    plan = await plan_for(case)
    assert plan.method == "quantile" and plan.partitionable
    assert ("sample", 24) in case.source.planning_calls and "bounds" not in case.source.planning_calls
    assert plan.ranges[0].low is None and plan.ranges[-1].high is None


async def test_a_fixed_width_text_key_is_never_split(make):
    char = Col("CODE", T.STRING, "CHAR(10)", {"is_text": True, "is_fixed_width": True})
    case = make([{"CODE": "a", "NAME": "n"}], columns=(char, NAME), key=("CODE",),
                source_kw={"sample": [("b",), ("c",)]})
    plan = await plan_for(case)
    assert not plan.partitionable and "fixed-width" in plan.reason


async def test_a_key_type_that_cannot_be_split_stays_whole(make):
    uuid_key = Col("ID", T.UUID, "RAW(16)")
    case = make([{"ID": b"\x00" * 16, "NAME": "n"}], columns=(uuid_key, NAME), key=("ID",))
    assert "cannot be split" in (await plan_for(case)).reason


async def test_a_failed_planning_read_never_fails_the_table(make):
    case = numeric_case(make, planning_error=QueryError("ORA-00942: table or view does not exist"))
    plan = await plan_for(case)
    assert not plan.partitionable and "partition planning failed (QueryError)" in plan.reason
    unsupported = numeric_case(make, bounds=None)

    async def no_bounds(*args):
        raise NotImplementedError

    unsupported.source.get_key_bounds = no_bounds
    assert "planning failed (NotImplementedError)" in (await plan_for(unsupported)).reason


async def test_a_composite_key_is_split_only_through_sampled_boundaries(make):
    second = Col("K2", T.INTEGER, "NUMBER(10)", nullable=False)
    sample = [(i // 10, i % 10) for i in range(30)]
    case = make([{"ID": 1, "K2": 1, "NAME": "n"}], columns=(ID, second, NAME),
                key=("ID", "K2"), source_kw={"sample": sample})
    plan = await plan_for(case)
    assert plan.method == "quantile" and plan.partitionable
    assert "bounds" not in case.source.planning_calls
    none = make([{"ID": 1, "K2": 1, "NAME": "n"}], columns=(ID, second, NAME),
                key=("ID", "K2"))
    assert "no usable key boundaries" in (await plan_for(none)).reason


async def test_the_preflight_for_the_estimate_reads_no_rows(make):
    case = numeric_case(make, bounds=((1,), (9,)))
    table = case.ctx.source_model.schemas[0].tables[0]
    plan = await FullDataCompareValidator().plan_table(case.ctx, "HR", table)
    early = await preflight_plan(case.ctx, plan, BIG, 6, case.ctx.config.validation.full_compare)
    assert early.plan is None and (early.workers, early.partitions) == (6, 24)
    assert case.source.planning_calls == []


