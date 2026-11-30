"""The alert and the severity rule: when an incident starts and how severe it was, from what users saw."""

import pytest

from wyld3rness.loop.impact import ALERT_FAILED_SHARE, SEV1_SHARE, SEV2_SHARE, alert_at, impact, severity
from wyld3rness.loop.verdict import Second


def stream(failed_by_second: list[float], per_second: float = 200) -> list[Second]:
    """One Second per entry, `per_second` completions each, the given number failed."""
    return [Second(float(t + 1), per_second - f, f) for t, f in enumerate(failed_by_second)]


def test_no_alert_while_failures_stay_under_the_burn_threshold() -> None:
    # 2% failing: twice the SLO, under five times it
    assert alert_at(stream([4] * 30)) is None


def test_the_alert_fires_once_the_window_crosses_the_threshold() -> None:
    # 10 healthy seconds, then everything fails: the 5 s window passes 5% within its first failing second
    t = alert_at(stream([0] * 10 + [200] * 10))
    assert t == 11.0


def test_a_short_blip_inside_the_window_does_not_fire_it() -> None:
    # one second with 40 failures in a 5 s window of 1000 requests is 4%
    assert alert_at(stream([0] * 10 + [40] + [0] * 10)) is None


def test_the_alert_ignores_seconds_before_after_t() -> None:
    assert alert_at(stream([200] * 5 + [0] * 10 + [200] * 5), after_t=10) == 16.0


def test_the_threshold_is_five_times_the_slo() -> None:
    assert pytest.approx(0.05) == ALERT_FAILED_SHARE


def test_impact_counts_only_the_incident_window() -> None:
    found = impact(stream([0] * 5 + [100] * 10 + [0] * 5), start=5, end=15)
    assert found.requests == 2000 and found.failed == 1000 and found.failed_share == 0.5


def test_impact_of_an_empty_window_is_zero_not_an_error() -> None:
    assert impact([], 0, 10).failed_share == 0.0


@pytest.mark.parametrize(
    ("share", "level"),
    [
        (1.0, "SEV1"),
        (SEV1_SHARE + 0.01, "SEV1"),
        (SEV1_SHARE, "SEV2"),
        (SEV2_SHARE + 0.01, "SEV2"),
        (SEV2_SHARE, "SEV3"),
        (0.0, "SEV3"),
    ],
)
def test_severity_ladder(share: float, level: str) -> None:
    assert severity(share) == level


def test_the_same_stream_always_gets_the_same_severity() -> None:
    s = stream([0] * 5 + [150] * 20)
    t = alert_at(s)
    assert t is not None
    assert impact(s, t, s[-1].t).severity == impact(s, t, s[-1].t).severity == "SEV1"
