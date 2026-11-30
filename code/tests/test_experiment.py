"""Tests for wyld3rness/loop/experiment.py, each against an answer worked out by hand."""

import math

import pytest

from wyld3rness.eval.stats import BOOTSTRAP_SEED, bootstrap_ci
from wyld3rness.loop.experiment import (
    discordant,
    exact_paired_p,
    paired_interval,
    power,
    step_down,
    zero_events_upper,
)


def test_the_paired_interval_is_the_seeded_bootstrap_of_the_differences() -> None:
    a, b = [3.0, 2.0, 4.0, 1.0], [1.0, 1.0, 1.0, 1.0]
    mean, interval = paired_interval(a, b)
    assert mean == 1.5 and interval == bootstrap_ci([2.0, 1.0, 3.0, 0.0], seed=BOOTSTRAP_SEED, resamples=10_000)
    assert paired_interval([2.0, 3.0], [1.0, 2.0]) == (1.0, (1.0, 1.0))  # the same difference every storm


def test_paired_values_must_pair() -> None:
    with pytest.raises(ValueError):
        paired_interval([1.0], [1.0, 2.0])
    with pytest.raises(ValueError):
        paired_interval([], [])


def test_only_the_storms_where_the_arms_disagree_are_counted() -> None:
    assert discordant([True, True, False, False], [True, False, True, False]) == (1, 1)
    assert discordant([True, True, True], [False, False, True]) == (2, 0)


@pytest.mark.parametrize(
    ("wins", "losses", "p"),
    [
        (0, 5, 2 / 32),  # 2 x P(X <= 0), X ~ Binomial(5, 1/2)
        (9, 1, 2 * (1 + 10) / 1024),  # 2 x P(X <= 1), n = 10: 0.0215
        (5, 5, 1.0),  # twice a tail over a half, capped
        (0, 0, 1.0),  # no disagreement, no evidence
    ],
)
def test_the_exact_paired_p_is_twice_the_smaller_binomial_tail(wins: int, losses: int, p: float) -> None:
    assert exact_paired_p(wins, losses) == pytest.approx(p)


def test_the_step_down_correction_stops_at_the_first_p_over_its_share() -> None:
    # sorted: a 0.01 <= 0.05 / 3; c 0.03 > 0.05 / 2 stops it, so b is kept too
    assert step_down({"a": 0.01, "b": 0.04, "c": 0.03}) == {"a": True, "b": False, "c": False}
    assert step_down({"a": 0.01, "b": 0.02}) == {"a": True, "b": True}  # 0.01 <= 0.025, 0.02 <= 0.05


def test_zero_events_bound_is_exact_and_near_three_over_n() -> None:
    assert zero_events_upper(1) == pytest.approx(0.95)
    assert zero_events_upper(64) == pytest.approx(1 - 0.05 ** (1 / 64)) and abs(zero_events_upper(64) - 3 / 64) < 0.002
    assert math.isclose(zero_events_upper(1000) * 1000, -math.log(0.05), rel_tol=0.01)  # 2.996, the "3"
    with pytest.raises(ValueError):
        zero_events_upper(0)


def test_power_finds_a_clear_effect_and_not_a_null_one() -> None:
    assert power(lambda i, rng: -1.0 + rng.gauss(0, 0.1), 8, sims=200) == 1.0
    assert power(lambda i, rng: rng.gauss(0, 1.0), 8, sims=400) < 0.1


def test_the_sign_flip_test_is_exact_on_small_samples() -> None:
    from wyld3rness.loop.experiment import sign_flip_p

    assert sign_flip_p([-1.0] * 5) == 2 / 32  # only all-negative and all-positive are as extreme
    assert sign_flip_p([-1.0, 1.0]) == 1.0
    assert sign_flip_p([]) == 1.0
    assert 0.0 < sign_flip_p([-0.5] * 25) < 0.001  # sampled beyond 20 storms
