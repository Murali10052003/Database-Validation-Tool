"""Pre-run estimate: scheduling, throughput fallback order, statistics widening."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.comparison.full_data.estimate import (
    SPREAD,
    STALE_AFTER_DAYS,
    WIDE_SPREAD,
    EstimateWarning,
    TableInput,
    Throughput,
    choose_throughput,
    estimate_run,
    rate_for,
    schedule,
    speedup,
    spread_for,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
FRESH = NOW - timedelta(days=1)
STALE = NOW - timedelta(days=STALE_AFTER_DAYS + 5)
ONE = Throughput(10_000, 1, "measured")


def table(name, rows, analyzed=FRESH, **kwargs):
    return TableInput(name, rows, analyzed, ("ID",), **kwargs)


# -- scheduling ------------------------------------------------------------------------


def test_one_slot_runs_tables_one_after_another():
    assert schedule([10, 20, 30], 1) == 60


def test_longest_table_first_balances_the_slots():
    # 2 slots: 50 | 30+20 -> wall clock 50, not the 60 of naive in-order assignment
    assert schedule([20, 30, 50], 2) == 50
    assert schedule([7, 7, 7, 7], 2) == 14


def test_more_slots_than_tables_is_the_longest_table_and_empty_input_is_zero():
    assert schedule([5, 9], 8) == 9
    assert schedule([], 3) == 0
    assert schedule([4], 0) == 4  # a non-positive slot count is treated as one


# -- throughput ------------------------------------------------------------------------


def test_throughput_prefers_a_measurement_then_calibration_then_the_default():
    measured = choose_throughput([(1, 30_000.0), (1, 20_000.0), (1, 10_000.0)], 99_999, 5_000)
    assert (measured.source, measured.rows_per_sec, measured.workers) == (
        "measured", 20_000.0, 1)  # the median of the recent single-worker runs
    calibrated = choose_throughput([], 42_000.0, 5_000)
    assert (calibrated.source, calibrated.rows_per_sec) == ("calibration", 42_000.0)
    default = choose_throughput([], None, 5_000)
    assert (default.source, default.rows_per_sec) == ("default", 5_000.0)
    assert choose_throughput([(1, 0.0)], 0.0, 7_000).source == "default"  # unusable values


def test_a_measurement_at_the_requested_worker_count_wins_over_scaling():
    exact = choose_throughput([(1, 10_000.0), (4, 25_000.0)], None, 1, workers=4)
    assert (exact.rows_per_sec, exact.workers) == (25_000.0, 4)
    scaled = choose_throughput([(1, 10_000.0), (2, 18_000.0)], None, 1, workers=6)
    assert scaled.workers == 1  # the cleanest figure is the fewest-worker one
    assert rate_for(6, scaled) == pytest.approx(10_000 * speedup(6))


def test_rate_scales_with_workers_but_sub_linearly():
    base = Throughput(10_000, 1, "default")
    assert rate_for(1, base) == 10_000
    assert 10_000 < rate_for(2, base) < 20_000
    assert rate_for(4, base) < 4 * 10_000
    four = Throughput(25_000, 4, "measured")
    assert rate_for(1, four) < 25_000 / 2  # scaling down from a multi-worker measurement


# -- per table and total ---------------------------------------------------------------


def test_time_is_rows_over_rate_with_a_thirty_percent_range():
    estimate = estimate_run([table("HR.A", 1_000_000)], ONE, max_parallel_tables=1, now=NOW)
    only = estimate.tables[0]
    assert only.eta_s == 100.0
    assert only.eta_low_s == pytest.approx(100 * (1 - SPREAD))
    assert only.eta_high_s == pytest.approx(100 * (1 + SPREAD))
    assert (estimate.eta_s, estimate.throughput_source) == (100.0, "measured")


def test_stale_statistics_widen_the_range_and_say_why():
    estimate = estimate_run([table("HR.A", 1_000_000, STALE)], ONE, max_parallel_tables=1,
                            now=NOW)
    only = estimate.tables[0]
    assert only.eta_low_s == pytest.approx(100 * (1 - WIDE_SPREAD))
    assert only.eta_high_s == pytest.approx(100 * (1 + WIDE_SPREAD))
    assert [(w.table, w.code) for w in estimate.warnings] == [("HR.A", "stale_statistics")]
    assert "days old" in estimate.warnings[0].message


def test_unknown_statistics_age_also_widens_without_hiding_the_estimate():
    estimate = estimate_run([table("HR.A", 1_000_000, None)], ONE, max_parallel_tables=1, now=NOW)
    assert estimate.tables[0].eta_high_s == pytest.approx(150)
    assert estimate.warnings[0].code == "unknown_statistics_age"


def test_a_table_without_a_row_estimate_adds_no_time_but_widens_the_total():
    estimate = estimate_run(
        [table("HR.A", 1_000_000), table("HR.NOSTATS", None, None)], ONE,
        max_parallel_tables=1, now=NOW)
    assert estimate.tables[1].eta_s is None and estimate.eta_s == 100.0
    assert estimate.eta_low_s == pytest.approx(50) and estimate.eta_high_s == pytest.approx(150)
    assert ("HR.NOSTATS", "no_statistics") in {(w.table, w.code) for w in estimate.warnings}


def test_a_table_that_cannot_be_compared_adds_no_time_and_keeps_its_warning():
    skipped = TableInput("HR.NOKEY", 5_000_000, FRESH, comparable=False, warnings=(
        EstimateWarning("HR.NOKEY", "no_key", "no primary key"),))
    estimate = estimate_run([skipped, table("HR.A", 1_000_000)], ONE, max_parallel_tables=1,
                            now=NOW)
    assert estimate.eta_s == 100.0 and estimate.tables[0].eta_s is None
    assert [w.code for w in estimate.warnings] == ["no_key"]


def test_the_wall_clock_simulates_parallel_tables_and_workers_speed_a_table_up():
    tables = [table("A", 3_000_000), table("B", 2_000_000), table("C", 1_000_000)]
    serial = estimate_run(tables, ONE, max_parallel_tables=1, now=NOW)
    parallel = estimate_run(tables, ONE, max_parallel_tables=2, now=NOW)
    assert serial.eta_s == 600.0 and parallel.eta_s == 300.0  # 300 | 200 + 100
    assert parallel.eta_low_s < parallel.eta_s < parallel.eta_high_s
    wide = estimate_run([table("A", 3_000_000, workers=4, partitions=16)], ONE,
                        max_parallel_tables=1, now=NOW)
    assert wide.tables[0].eta_s < 300 and wide.tables[0].workers == 4


def test_spread_for_reports_fresh_stale_and_missing_statistics():
    assert spread_for(10, FRESH, NOW) == (SPREAD, None)
    assert spread_for(10, STALE, NOW)[0] == WIDE_SPREAD
    assert spread_for(None, None, NOW)[0] == WIDE_SPREAD
    naive = (NOW - timedelta(days=2)).replace(tzinfo=None)
    assert spread_for(10, naive, NOW) == (SPREAD, None)  # a database DATE has no timezone
