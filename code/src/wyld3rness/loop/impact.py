"""Impact: when an incident starts, and how severe it was. Computed from what users saw, never by a model.

    a stream of (t, ok, failed) seconds (verdict.Second)
                      │
    alert at t:     over the JUDGE_S seconds ending at t, more than ALERT_FAILED_SHARE of the
                    completions failed: users are burning the error budget ALERT_BURN times
                    faster than the SLO allows
                      │
    impact:         from the alert to the end of the incident, the share of user requests
                    that failed, and how many failed
                      │
    severity:       SEV1 when more than SEV1_SHARE failed, SEV2 when more than SEV2_SHARE,
                    else SEV3

Why a rule and not a label: the synthetic corpus drew severity at random for
12 of its 20 incident kinds, and 6 of the 7 golden misses fell in those kinds,
whatever the model's size. A label the data does not determine cannot be
learned, and a model asked for it is graded on a guess. Here severity is a
function of the measured stream, so the same incident always gets the same
level, and the level means the same thing in every incident.

Why the alert reads users and not the services: the same reason as the
verdict (verdict.py). A service can look healthy while users fail.

The thresholds are written here before any incident is recorded, and every
record carries the rule's version (IMPACT_VERSION), so a later change cannot
silently relabel old incidents. Published severity ladders have no universal
thresholds; they key on the share of users affected, as this does.

What changes at scale: a production alert uses two windows (a short one to fire
fast and a long one to stop a blip from paging), over a 30-day error budget.
One window over JUDGE_S seconds is enough for incidents that last minutes.
Standard library only.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from wyld3rness.loop.verdict import JUDGE_S, SLO_FAILED_SHARE, Second, judged

IMPACT_VERSION = 1
ALERT_BURN = 5  # the alert fires when users fail this many times faster than the SLO allows
ALERT_FAILED_SHARE = ALERT_BURN * SLO_FAILED_SHARE  # 5% of requests failing over JUDGE_S seconds
SEV1_SHARE = 0.5  # more than half of user requests failed during the incident
SEV2_SHARE = 0.1  # more than a tenth
Severity = Literal["SEV1", "SEV2", "SEV3"]


@dataclass(frozen=True)
class Impact:
    """What users lost between `start` and `end` (seconds on the stream's clock)."""

    start: float
    end: float
    requests: float
    failed: float

    @property
    def failed_share(self) -> float:
        """Failed requests over all completed requests; 0 when none completed."""
        return self.failed / self.requests if self.requests else 0.0

    @property
    def severity(self) -> Severity:
        """The level this impact earns."""
        return severity(self.failed_share)


def alert_at(series: Sequence[Second], after_t: float = float("-inf"), window_s: float = JUDGE_S) -> float | None:
    """The first second after `after_t` at which users burn the budget ALERT_BURN times too fast. Pure.

    None when the alert never fires: then there is no incident to record.
    """
    for s in judged(series, window_s):
        total = s.ok + s.failed
        if s.t > after_t and total > 0 and s.failed > ALERT_FAILED_SHARE * total:
            return s.t
    return None


def impact(series: Sequence[Second], start: float, end: float) -> Impact:
    """Requests and failures in the seconds after `start` up to and including `end`. Pure.

    The incident starts at the alert. It ends at the recovery the verdict
    found, or at the end of the stream when users never recovered.
    """
    window = [s for s in series if start < s.t <= end]
    return Impact(start, end, sum(s.ok + s.failed for s in window), sum(s.failed for s in window))


def severity(failed_share: float) -> Severity:
    """SEV1 above SEV1_SHARE, SEV2 above SEV2_SHARE, else SEV3. Pure."""
    if failed_share > SEV1_SHARE:
        return "SEV1"
    if failed_share > SEV2_SHARE:
        return "SEV2"
    return "SEV3"
