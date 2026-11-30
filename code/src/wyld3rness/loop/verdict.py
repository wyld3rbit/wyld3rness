"""The verdict: did users recover, and did it hold? Judged from what users saw, nothing else.

    a stream of (t, ok, failed) completions, one interval a second
                      │
    a good second: over the JUDGE_S seconds ending then, failed ≤ SLO_FAILED_SHARE of the
                   completions (and some completed)
                      │
    verified at t:  every second in the VERIFY_S before t was good
    recovered at t: t lies within WAIT of the action, and every second from t to t + HOLD is good

Why users and not the services' own metrics: a fix can make a service's
numbers look healthy (a cap sheds load, a restart zeroes its counters) while
users still fail. The user stream is the ground truth an agent is judged on,
and it must come from a process the agent cannot write: the environment port
supplies it (`code/src/wyld3rness/loop/env.py`), never the decider.

Moved here unchanged from simprod's checker, where the storm controls proved
these rules fair (research log, entries 011 and 012: 63 of 63), so the loop
keeps or undoes a fix by the same rule the controls were scored on. Parsing a
service's metrics stays with the app that knows its format. Standard library
only: a rule that judges an agent should not depend on what the agent uses.
WAIT and HOLD are not here: they come from an environment's pilot and are
passed in.

Judging a try early (`sequential`)
    The fixed rule waits all of WAIT before it can undo a try that did not work.
    The sequential test reads each new judged second after the try has had time
    to work (`after_t`) and stops as soon as the seconds say which of two cases
    holds (a sequential probability ratio test). The loop acts only on
    "failing": a "recovered" still has to pass the fixed check at WAIT
    (`verified`) and then the HOLD rule (`recovered_at`), unchanged, so the
    test can only shorten a failing try, never keep one the fixed rule would
    undo.

    Its error rates (ALPHA, BETA) are nominal, not guarantees. Wald's bounds
    assume independent seconds; judged seconds overlap (each is a JUDGE_S
    window), and with these constants one bad judged second already decides
    "failing". The error that matters, undoing a fix that worked, is
    measured instead (below, at the constants): 0 of 16 scripted fixes on the
    fault-version-3 pilot, 2 of 21 on the version-2 controls.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import itertools
import math
from typing import Literal

SLO_FAILED_SHARE = 0.01  # a second with more than 1% of user requests failing is a bad second
# Each second is judged on the JUDGE_S seconds ending at it (research log, entry 011). At
# R = 200 one second holds about 200 requests, so 1% is 2 failures and a stray pair breaks
# a real recovery (entry 010); 5 s holds about 1,000, so 1% is 10. The cost: a recovery
# shows up to JUDGE_S - 1 s late, which the pilot's WAIT absorbs.
JUDGE_S = 5
VERIFY_S = 5  # at the end of WAIT, the last this many seconds must all be good to call it verified

# The sequential test's two cases and its error rates, fixed before any run. A second is "bad" when
# its judged window is not good. Measured on the storm controls (results/controls-20261125T175146Z.json,
# the run that passed every bar, and the earlier controls-20261125T092009Z.json), valid runs only:
#   nobody acts, every judged second after the act:         2,356 of 2,356 bad (rate 1.00)
#   the scripted fix, every judged second from its recovery: 0 of 1,118 bad in the passing run; 67 of
#                                                           868 (0.077) in the earlier one, whose
#                                                           relapses failed its HOLD bar
# The defaults are bounds on the safe side of those rates, not the rates themselves. Nominally the test
# calls a failing try recovered with chance at most BETA for any true bad rate at or above P_FAIL, so 0.5 also covers
# a partial fix that fails half its seconds, which the controls never measured; 1.0 would make one
# good second proof of recovery. With these values a failing try is called after 1 bad second and a
# recovered one after 7 good seconds.
#
# The test cannot start at the act: every fix shows bad seconds until it takes effect (the scripted
# fix's first good judged second came 4.9 to 9.9 s after acting in the fault-version-3 pilot,
# results/pilot-20261128T064735Z.json; 8.5 to 12.3 s in the version-2 controls), and one bad
# second calls "failing". So it reads only seconds after a settle time (the loop's
# `LoopConfig.settle_s`, WAIT / 2 by default: WAIT is twice the slowest recovery its pilot measured,
# rounded up, so WAIT / 2 is at least that recovery). On that pilot's series read at WAIT 20
# (16 storms per arm), nobody's storms are called failing 10.0 to 11.0 s after the act (the fixed
# rule undoes at 20 s), and the scripted fix is called recovered in every one, at 16.1 to 17.1 s.
# The trade-off: a fix slower than any the pilot saw is undone, where the fixed rule would have kept
# a recovery up to WAIT - VERIFY_S; on the version-2 controls at WAIT 20 that would have been 2 of
# 21 scripted fixes.
# The two error rates are the test's nominal targets (Wald's, for independent seconds), not what it
# achieves on overlapping judged seconds: the measured rates are the ones above.
P_FAIL = 0.5  # the bad-second rate while the try is still failing
P_OK = 0.02  # the bad-second rate once it has recovered
ALPHA = 0.05  # nominal: the chance of calling failing (and undoing) a try that recovered
BETA = 0.01  # nominal: the chance of calling recovered a try that is still failing (the loop's fixed check still runs)

Judgement = Literal["recovered", "failing", "undecided"]


@dataclass(frozen=True)
class Second:
    """One second of the user stream: when it ended (s from the incident's start) and its completions."""

    t: float
    ok: float
    failed: float

    @property
    def good(self) -> bool:
        """Some requests completed, and at most SLO_FAILED_SHARE of them failed."""
        total = self.ok + self.failed
        return total > 0 and self.failed <= SLO_FAILED_SHARE * total


def seconds_from(scrapes: Sequence[tuple[float, float, float]]) -> list[Second]:
    """Per-interval completions from cumulative (t, ok, failed) scrapes. Pure.

    A counter that went down means the measured service restarted: that
    interval is dropped as a gap (see `resets`), never turned into negative data.
    """
    return [
        Second(t1, ok1 - ok0, f1 - f0)
        for (_, ok0, f0), (t1, ok1, f1) in itertools.pairwise(scrapes)
        if ok1 >= ok0 and f1 >= f0
    ]


def judged(series: Sequence[Second], window_s: float = JUDGE_S) -> list[Second]:
    """Each second with the completions of the `window_s` seconds ending at it, for verdicts. Pure.

    The window is by time, not by count, so a scrape gap shortens it instead of
    reaching further back.
    """
    out = []
    for i, s in enumerate(series):
        window = [x for x in series[: i + 1] if x.t > s.t - window_s]
        out.append(Second(s.t, sum(x.ok for x in window), sum(x.failed for x in window)))
    return out


def resets(scrapes: Sequence[tuple[float, float, float]]) -> int:
    """How many intervals a counter went down in: restarts of the measured service. Pure."""
    return sum(ok1 < ok0 or f1 < f0 for (_, ok0, f0), (_, ok1, f1) in itertools.pairwise(scrapes))


def verified(series: Sequence[Second], at: float, verify_s: float = VERIFY_S) -> bool:
    """Every second in the `verify_s` before `at` was good, and at most one is missing. Pure.

    Nothing measured is not verified: a scraper that stopped cannot pass a fix.
    """
    window = [s for s in series if at - verify_s < s.t <= at]
    return len(window) >= verify_s - 1 and all(s.good for s in window)


def recovered_at(series: Sequence[Second], action_t: float, wait_s: float, hold_s: float) -> float | None:
    """The first time within `wait_s` after the action from which every second for `hold_s` is good. Pure.

    None when there is no such time: not recovered, or recovered only briefly.
    A series that ends before the hold window does is not counted as held.
    """
    for i, s in enumerate(series):
        if s.t <= action_t or not s.good:
            continue
        if s.t > action_t + wait_s:
            return None
        window = [x for x in series[i:] if x.t <= s.t + hold_s]
        if series[-1].t >= s.t + hold_s and all(x.good for x in window):
            return s.t
    return None


def longest_good_stretch(series: Sequence[Second], after_t: float) -> float:
    """The longest run of consecutive good seconds after `after_t`, in seconds. Pure.

    In an incident nobody fixes, this is how long a false recovery can look real:
    the hold window must be longer.
    """
    best = run = 0.0
    prev_t: float | None = None
    for s in series:
        if s.t <= after_t:
            continue
        step = s.t - prev_t if prev_t is not None else 1.0
        run = run + step if s.good else 0.0
        best = max(best, run)
        prev_t = s.t
    return round(best, 1)


def customer_minutes(series: Sequence[Second], from_t: float, rate: float, to_t: float | None = None) -> float:
    """Failed user requests after `from_t` (up to `to_t`), as minutes of all users failing at `rate` a second. Pure.

    `to_t` gives every arm of a comparison the same window: counted only until
    an arm stops, an arm that gives up early would not be charged for the
    failures it left behind.
    """
    end = float("inf") if to_t is None else to_t
    return round(sum(s.failed for s in series if from_t < s.t <= end) / (rate * 60), 3)


def sequential_at(
    series: Sequence[Second],
    after_t: float,
    p_fail: float = P_FAIL,
    p_ok: float = P_OK,
    alpha: float = ALPHA,
    beta: float = BETA,
) -> tuple[Judgement, float | None]:
    """The sequential test on the seconds after `after_t`: the judgement, and the second it was reached at. Pure.

    Each judged second adds its log-likelihood ratio, failing against
    recovered: log(p_fail / p_ok) when bad, log((1 - p_fail) / (1 - p_ok)) when
    good. The sum at or above log((1 - beta) / alpha) is "failing"; at or below
    log(beta / (1 - alpha)) it is "recovered"; in between, "undecided" so far.
    A missing second adds nothing: nothing measured is no evidence either way.
    Pass `judged` seconds, the same windows the fixed rule reads.
    """
    if not 0 < p_ok < p_fail < 1 or not 0 < alpha < 1 or not 0 < beta < 1:
        raise ValueError(f"need 0 < p_ok < p_fail < 1 and error rates in (0, 1), got {p_ok, p_fail, alpha, beta}")
    upper, lower = math.log((1 - beta) / alpha), math.log(beta / (1 - alpha))
    bad, good = math.log(p_fail / p_ok), math.log((1 - p_fail) / (1 - p_ok))
    llr = 0.0
    for s in series:
        if s.t <= after_t:
            continue
        llr += good if s.good else bad
        if llr >= upper:
            return "failing", s.t
        if llr <= lower:
            return "recovered", s.t
    return "undecided", None


def sequential(
    series: Sequence[Second],
    after_t: float,
    p_fail: float = P_FAIL,
    p_ok: float = P_OK,
    alpha: float = ALPHA,
    beta: float = BETA,
) -> Judgement:
    """The sequential test on the seconds after `after_t`: recovered, failing, or undecided so far. Pure.

    See `sequential_at`, which also says when it was decided.
    """
    return sequential_at(series, after_t, p_fail, p_ok, alpha, beta)[0]
