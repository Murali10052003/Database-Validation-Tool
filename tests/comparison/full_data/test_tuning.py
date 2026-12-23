"""Choosing the default number of workers from benchmark rates."""

from __future__ import annotations

import pytest

from app.comparison.full_data.tuning import MIN_GAIN_OVER_TWO, choose_default_workers


def test_wide_runs_that_earn_their_connections_keep_the_default():
    choice = choose_default_workers({1: 18_000, 2: 33_000, 4: 52_000, 6: 60_000})
    assert choice.keeps_default and choice.recommended == 6
    assert choice.gain_over_two == pytest.approx(60_000 / 33_000)
    assert "keep 6" in choice.reason


def test_a_cpu_bound_run_that_stops_scaling_gets_the_smallest_good_count():
    choice = choose_default_workers({1: 20_000, 2: 33_000, 4: 34_000, 6: 33_500})
    assert not choice.keeps_default and choice.recommended == 2
    assert choice.gain_over_two < MIN_GAIN_OVER_TWO
    assert "set the default to 2" in choice.reason


def test_counts_within_three_percent_of_the_best_are_equally_good():
    choice = choose_default_workers({1: 10_000, 2: 20_000, 4: 20_500, 6: 20_600})
    assert choice.recommended == 2  # 20,000 is within 3% of 20,600
    slower = choose_default_workers({1: 10_000, 2: 15_000, 4: 19_000, 6: 19_200})
    assert slower.recommended == 4 and not slower.keeps_default


def test_a_custom_default_is_kept_when_scaling_is_good():
    assert choose_default_workers({2: 10, 4: 14, 6: 15}, default=8).recommended == 8


def test_missing_counts_are_reported_rather_than_guessed():
    choice = choose_default_workers({1: 10_000, 2: 18_000})
    assert not choice.keeps_default and choice.gain_over_two is None
    assert "2, 4 and 6 are needed" in choice.reason
    assert choose_default_workers({4: 5, 6: 9}).gain_over_two is None


def test_no_usable_rate_is_an_error():
    with pytest.raises(ValueError):
        choose_default_workers({})
    with pytest.raises(ValueError):
        choose_default_workers({2: 0.0, 4: -1})
