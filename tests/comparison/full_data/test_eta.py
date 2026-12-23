"""EWMA throughput and ETA."""

from __future__ import annotations

import pytest

from app.comparison.full_data.eta import EtaEstimator


def test_no_estimate_until_enough_samples_have_been_measured():
    eta = EtaEstimator(1_000_000)
    assert eta.eta_seconds() is None and eta.rows_per_sec is None
    eta.update(0, 0.0)
    eta.update(1000, 1.0)  # first interval
    eta.update(2000, 2.0)  # second
    assert eta.eta_seconds() is None
    eta.update(3000, 3.0)  # third
    assert eta.rows_per_sec == pytest.approx(1000)
    assert eta.eta_seconds() == pytest.approx((1_000_000 - 3000) / 1000)


def test_the_rate_is_smoothed_towards_new_throughput():
    eta = EtaEstimator(10_000, alpha=0.5, min_samples=1)
    eta.update(0, 0.0)
    eta.update(100, 1.0)  # 100 rows/s
    eta.update(300, 2.0)  # 200 rows/s -> 0.5*200 + 0.5*100
    assert eta.rows_per_sec == pytest.approx(150)
    eta.update(300, 3.0)  # a stall: 0 rows/s -> 75
    assert eta.rows_per_sec == pytest.approx(75)


def test_eta_is_remaining_rows_over_the_smoothed_rate():
    eta = EtaEstimator(1000, min_samples=1)
    eta.update(0, 10.0)
    eta.update(250, 11.0)
    assert eta.eta_seconds() == pytest.approx(750 / 250)


def test_unknown_or_overrun_estimates():
    unknown = EtaEstimator(None, min_samples=1)
    unknown.update(0, 0.0)
    unknown.update(10, 1.0)
    assert unknown.eta_seconds() is None
    assert EtaEstimator(0, min_samples=1).eta_seconds() is None
    overrun = EtaEstimator(100, min_samples=1)
    overrun.update(0, 0.0)
    overrun.update(500, 1.0)  # more rows than estimated
    assert overrun.eta_seconds() == 0.0


def test_a_zero_rate_has_no_eta():
    eta = EtaEstimator(100, min_samples=1)
    eta.update(5, 0.0)
    eta.update(5, 1.0)
    assert eta.rows_per_sec == 0 and eta.eta_seconds() is None


def test_samples_that_do_not_advance_time_or_rows_are_ignored():
    eta = EtaEstimator(1000, min_samples=1)
    eta.update(100, 1.0)
    eta.update(150, 1.0)  # same timestamp
    eta.update(50, 2.0)  # counter went backwards (a restarted partition)
    assert eta.rows_per_sec is None
    eta.update(150, 3.0)  # measured from the reset baseline (50 rows at t=2)
    assert eta.rows_per_sec == pytest.approx(100)


def test_alpha_is_validated():
    for alpha in (0, 1.5, -1):
        with pytest.raises(ValueError):
            EtaEstimator(10, alpha=alpha)
