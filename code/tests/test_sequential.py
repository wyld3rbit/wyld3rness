"""Tests for the sequential test in wyld3rness/loop/verdict.py: quick on a failing stream, calm on a clean one,
and wrong about a failing stream at most about BETA of the time."""

import random

import pytest

from wyld3rness.loop.verdict import ALPHA, BETA, P_FAIL, P_OK, Second, sequential, sequential_at


def stream(flags: list[bool], start: float = 0.0) -> list[Second]:
    """One second per flag after `start`: True a good second, False a bad one."""
    return [Second(start + i + 1, 200.0 if good else 100.0, 0.0 if good else 100.0) for i, good in enumerate(flags)]


def test_a_failing_stream_is_called_failing_on_its_first_bad_second() -> None:
    assert sequential_at(stream([False] * 20), 0.0) == ("failing", 1.0)


def test_a_clean_stream_is_called_recovered_after_seven_good_seconds() -> None:
    assert sequential_at(stream([True] * 20), 0.0) == ("recovered", 7.0)
    assert sequential(stream([True] * 6), 0.0) == "undecided"


def test_seconds_up_to_after_t_are_not_read() -> None:
    flags = [False] * 10 + [True] * 10  # bad while the fix takes effect, then clean
    assert sequential(stream(flags), 0.0) == "failing"
    assert sequential_at(stream(flags), 10.0) == ("recovered", 17.0)


def test_good_seconds_earn_credit_that_a_later_bad_one_spends() -> None:
    assert sequential(stream([True] * 5 + [False]), 0.0) == "undecided"  # 5 x -0.673 + 3.219 = -0.15: in between
    assert sequential_at(stream([True] * 5 + [False] * 2), 0.0) == ("failing", 7.0)  # + 3.219 = 3.07, over 2.99


def test_on_streams_bad_at_p_fail_the_test_keeps_at_most_about_beta_of_them() -> None:
    rng = random.Random(7)
    n = 20_000
    kept = sum(sequential(stream([rng.random() >= P_FAIL for _ in range(60)]), 0.0) == "recovered" for _ in range(n))
    assert kept / n <= BETA  # the test's bound; the realised rate sits below it because each step overshoots


def test_on_streams_bad_at_p_ok_the_test_undoes_at_most_about_alpha_of_them() -> None:
    rng = random.Random(11)
    n = 20_000
    undone = sum(sequential(stream([rng.random() >= P_OK for _ in range(60)]), 0.0) == "failing" for _ in range(n))
    assert undone / n <= ALPHA


@pytest.mark.parametrize(("p_fail", "p_ok"), [(0.02, 0.5), (0.5, 0.0), (1.0, 0.02)])
def test_constants_that_cannot_make_a_test_are_refused(p_fail: float, p_ok: float) -> None:
    with pytest.raises(ValueError):
        sequential(stream([True]), 0.0, p_fail=p_fail, p_ok=p_ok)
