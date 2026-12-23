"""Partition planner: worker count, refusals, boundaries and the coverage property."""

from __future__ import annotations

import random
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from app.comparison.full_data.partition_plan import (
    PartitionRange,
    PlanInputs,
    PlanSettings,
    plan_partitions,
    preflight,
    ranges_from_boundaries,
    wanted_workers,
)

BIG = 10_000_000
SETTINGS = PlanSettings(capacity=8)


def inputs(kinds=("integer",), est_rows=BIG, low=(1,), high=(BIG,), **kwargs):
    return PlanInputs(est_rows, tuple(kinds), low, high, **kwargs)


def locate(ranges, key):
    """Indexes of the ranges containing ``key`` (tuple comparison, like the databases)."""
    return [i for i, r in enumerate(ranges)
            if (r.low is None or key >= r.low) and (r.high is None or key < r.high)]


def assert_covers_the_key_space(plan, probes):
    ranges = plan.ranges
    assert ranges[0].low is None and ranges[-1].high is None
    for left, right in zip(ranges, ranges[1:], strict=False):
        assert left.high is not None and left.high == right.low  # contiguous, no gap or overlap
    for key in probes:
        assert len(locate(ranges, key)) == 1, key


# -- workers ----------------------------------------------------------------------------


@pytest.mark.parametrize("rows,max_partitions,capacity,expected", [
    (10_000_000, 6, 8, 6),    # capped by max_parallel_partitions
    (10_000_000, 12, 4, 4),   # capped by the pool
    (2_500_000, 6, 8, 3),     # ceil(2.5M / 1M)
    (1_000_000, 6, 8, 1),     # exactly the threshold is one worker's worth
    (999_999, 6, 8, 1),
    (None, 6, 8, 1),
    (5_000_000, 6, 0, 1),     # never below one
])
def test_workers_are_the_smallest_of_the_cap_the_size_and_the_pool(
    rows, max_partitions, capacity, expected
):
    settings = PlanSettings(max_parallel_partitions=max_partitions, capacity=capacity)
    assert wanted_workers(rows, settings) == expected


# -- refusals: one unbounded range with a reason, never an error --------------------------


@pytest.mark.parametrize("change,settings,fragment", [
    ({}, PlanSettings(enabled=False, capacity=8), "disabled"),
    ({"est_rows": None}, SETTINGS, "no statistics"),
    ({"est_rows": 500_000}, SETTINGS, "below the 1,000,000"),
    ({}, PlanSettings(capacity=1), "no spare connections"),
    ({}, PlanSettings(capacity=8, max_parallel_partitions=1), "at most one worker"),
    ({"requires_sort": True, "sort_reason": "national_charset", "kinds": ("text",)}, SETTINGS,
     "needs a full sort (national_charset)"),
    ({"kinds": ("other",)}, SETTINGS, "cannot be split"),
    ({"kinds": ()}, SETTINGS, "cannot be split"),
    ({"kinds": ("text",), "fixed_width_text_key": True}, SETTINGS, "fixed-width"),
])
def test_a_table_that_should_not_be_split_gets_one_unbounded_range_and_a_reason(
    change, settings, fragment
):
    args = {"kinds": ("integer",), **change}
    plan = plan_partitions(inputs(**args), settings)
    assert plan.ranges == (PartitionRange(None, None),) and plan.workers == 1
    assert not plan.partitionable and fragment in plan.reason


def test_a_sort_bound_key_is_not_split_even_when_boundaries_are_available():
    plan = plan_partitions(inputs(("text",), sampled_boundaries=(("m",),), requires_sort=True,
                                  sort_reason="collation"), SETTINGS)
    assert not plan.partitionable and "full sort" in plan.reason


def test_the_index_requirement_is_only_enforced_when_asked_for():
    no_index = inputs(index_range_scan=False)
    refused = plan_partitions(no_index, PlanSettings(capacity=8, require_index_range_scan=True))
    assert not refused.partitionable and "no index range scan" in refused.reason
    allowed = plan_partitions(no_index, PlanSettings(capacity=8, require_index_range_scan=False))
    assert allowed.partitionable
    unknown = plan_partitions(inputs(index_range_scan=None), SETTINGS)
    assert unknown.partitionable  # not checked: not a refusal


# -- preflight: what to read before planning ---------------------------------------------------


def test_preflight_asks_for_bounds_for_numeric_keys_and_a_sample_for_the_rest():
    numeric = preflight(inputs(), SETTINGS)
    assert numeric.plan is None and (numeric.needs_bounds, numeric.needs_sample) == (True, False)
    assert (numeric.workers, numeric.partitions, numeric.method) == (6, 24, "equal_width")
    assert numeric.needs_explain
    quantile = preflight(inputs(), PlanSettings(capacity=8, boundary_method="quantile"))
    assert (quantile.needs_bounds, quantile.needs_sample) == (False, True)
    text = preflight(inputs(("text",)), SETTINGS)
    assert text.method == "quantile" and text.needs_sample
    composite = preflight(inputs(("integer", "text"), low=None, high=None), SETTINGS)
    assert composite.method == "quantile" and composite.needs_sample


def test_preflight_decides_a_refusal_without_reading_anything():
    decided = preflight(inputs(est_rows=10), SETTINGS)
    assert decided.plan is not None and not decided.needs_bounds and not decided.needs_sample


def test_the_index_check_is_skipped_when_it_is_not_required():
    assert not preflight(inputs(), PlanSettings(capacity=8, require_index_range_scan=False)
                         ).needs_explain


# -- equal-width boundaries ---------------------------------------------------------------------


def test_integer_keys_split_into_workers_times_partitions_equal_ranges():
    plan = plan_partitions(inputs(low=(1,), high=(240_000,)), SETTINGS)
    assert plan.workers == 6 and len(plan.ranges) == 24 and plan.method == "equal_width"
    sizes = {(r.high[0] - r.low[0]) for r in plan.ranges[1:-1]}
    assert sizes == {10_000}
    assert_covers_the_key_space(plan, [(-5,), (1,), (9_999,), (10_001,), (240_000,), (10**9,)])


def test_boundaries_never_exceed_the_distinct_values_available():
    plan = plan_partitions(inputs(low=(1,), high=(5,)), SETTINGS)
    assert len(plan.ranges) == 5 and [r.low for r in plan.ranges[1:]] == [(2,), (3,), (4,), (5,)]
    single = plan_partitions(inputs(low=(7,), high=(7,)), SETTINGS)
    assert not single.partitionable and "too few distinct" in single.reason


def test_integer_keys_may_arrive_as_decimals_and_negative():
    plan = plan_partitions(inputs(low=(Decimal("-1000"),), high=(Decimal("1000"),)), PlanSettings(
        capacity=2, max_parallel_partitions=2, partitions_per_worker=1, min_rows_for_parallel=1))
    assert [r.low for r in plan.ranges[1:]] == [(0,)]
    assert_covers_the_key_space(plan, [(-10**12,), (-1,), (0,), (1,), (10**12,)])


def test_decimal_keys_use_exact_decimal_boundaries():
    plan = plan_partitions(
        inputs(("decimal",), low=(Decimal("0.5"),), high=(Decimal("1000.5"),)), PlanSettings(
            capacity=2, max_parallel_partitions=2, partitions_per_worker=2,
            min_rows_for_parallel=1))
    assert [r.low for r in plan.ranges[1:]] == [(Decimal("250.5"),), (Decimal("500.5"),),
                                                 (Decimal("750.5"),)]
    assert_covers_the_key_space(plan, [(Decimal("-0.001"),), (Decimal("500.5"),), (Decimal("1E9"),)])
    assert not plan_partitions(inputs(("decimal",), low=(Decimal("1"),), high=(Decimal("1"),)),
                               SETTINGS).partitionable


def test_date_keys_get_whole_day_boundaries_at_midnight():
    plan = plan_partitions(
        inputs(("date",), low=(date(2020, 1, 1),), high=(datetime(2020, 12, 31, 17, 30),)),
        PlanSettings(capacity=4, max_parallel_partitions=4, partitions_per_worker=1,
                     min_rows_for_parallel=1))
    boundaries = [r.low[0] for r in plan.ranges[1:]]
    assert len(boundaries) == 3
    assert all(isinstance(b, datetime) and b == b.replace(hour=0, minute=0, second=0)
               for b in boundaries)
    assert_covers_the_key_space(plan, [(datetime(1999, 1, 1),), (datetime(2020, 6, 1, 13),),
                                       (datetime(2099, 1, 1),)])


def test_timestamp_keys_split_by_microseconds_and_a_zero_span_is_not_split():
    low, high = datetime(2020, 1, 1), datetime(2020, 1, 1, 0, 0, 10)
    plan = plan_partitions(inputs(("timestamp",), low=(low,), high=(high,)), PlanSettings(
        capacity=2, max_parallel_partitions=2, partitions_per_worker=1, min_rows_for_parallel=1))
    assert plan.ranges[1].low == (low + timedelta(seconds=5),)
    assert not plan_partitions(inputs(("timestamp",), low=(low,), high=(low,)), SETTINGS
                               ).partitionable


def test_missing_min_and_max_cannot_be_split():
    plan = plan_partitions(inputs(low=None, high=None), SETTINGS)
    assert not plan.partitionable and "too few distinct" in plan.reason


# -- quantile boundaries --------------------------------------------------------------------------


def test_sampled_boundaries_split_text_and_composite_keys():
    text = plan_partitions(
        inputs(("text",), low=None, high=None,
               sampled_boundaries=tuple((chr(ord("a") + i),) for i in range(0, 20))),
        PlanSettings(capacity=2, max_parallel_partitions=2, partitions_per_worker=2,
                     min_rows_for_parallel=1))
    assert text.method == "quantile" and len(text.ranges) == 4
    assert_covers_the_key_space(text, [("",), ("a",), ("zz",), ("é",)])
    composite = plan_partitions(
        inputs(("integer", "text"), low=None, high=None,
               sampled_boundaries=((1, "b"), (1, "m"), (2, "a"), (5, "z"))),
        PlanSettings(capacity=2, max_parallel_partitions=2, partitions_per_worker=2,
                     min_rows_for_parallel=1))
    assert composite.partitionable
    assert_covers_the_key_space(composite, [(0, "a"), (1, "c"), (2, "a"), (9, "z"), (99, "")])


def test_text_keys_without_sampled_boundaries_are_not_split():
    plan = plan_partitions(inputs(("text",), low=None, high=None), SETTINGS)
    assert not plan.partitionable and "no usable key boundaries" in plan.reason


def test_duplicate_sampled_boundaries_collapse_and_a_skewed_sample_still_covers():
    plan = plan_partitions(
        inputs(("text",), low=None, high=None, sampled_boundaries=(("a",), ("a",), ("a",))),
        PlanSettings(capacity=2, max_parallel_partitions=2, min_rows_for_parallel=1))
    assert plan.partitionable and len(plan.ranges) == 2
    only_one = plan_partitions(
        inputs(("text",), low=None, high=None, sampled_boundaries=(("a",),)),
        PlanSettings(capacity=2, max_parallel_partitions=2, min_rows_for_parallel=1))
    assert [r.low for r in only_one.ranges] == [None, ("a",)]


def test_an_explicit_quantile_method_works_for_numeric_keys_too():
    plan = plan_partitions(
        inputs(low=(1,), high=(100,), sampled_boundaries=((10,), (50,), (90,))),
        PlanSettings(capacity=2, max_parallel_partitions=2, partitions_per_worker=2,
                     min_rows_for_parallel=1, boundary_method="quantile"))
    assert plan.method == "quantile" and [r.low for r in plan.ranges[1:]] == [(10,), (50,), (90,)]


# -- the coverage property -------------------------------------------------------------------------


def test_random_plans_always_cover_the_whole_key_space_exactly_once():
    rng = random.Random(20260101)
    for _ in range(300):
        low = rng.randint(-10**9, 10**9)
        high = low + rng.randint(0, 10**7)
        workers = rng.randint(1, 8)
        settings = PlanSettings(
            capacity=workers, max_parallel_partitions=workers,
            partitions_per_worker=rng.randint(1, 5), min_rows_for_parallel=1,
            require_index_range_scan=False)
        plan = plan_partitions(inputs(low=(low,), high=(high,), est_rows=rng.randint(1, 10**8)),
                               settings)
        probes = [(low - 1,), (low,), (high,), (high + 1,), (rng.randint(-10**10, 10**10),),
                  (rng.randint(low, high),)]
        assert_covers_the_key_space(plan, probes)
        assert plan.workers <= workers


def test_ranges_from_boundaries_makes_one_more_range_than_boundaries():
    assert ranges_from_boundaries([]) == (PartitionRange(None, None),)
    ranges = ranges_from_boundaries([(5,), (9,)])
    assert ranges == (PartitionRange(None, (5,)), PartitionRange((5,), (9,)),
                      PartitionRange((9,), None))
