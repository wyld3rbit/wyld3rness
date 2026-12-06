"""Reconciliation: the loop's acts against the system's own records, every way they can disagree."""

from types import SimpleNamespace

from wyld3rness.loop.env import Action
from wyld3rness.loop.reconcile import SystemRecord, acts_in, reconcile

CAP = Action("rate_cap", {"key": "k", "rps": 10.0})
UNDO = Action("rate_cap", {"key": "k", "rps": None})


def record(action: Action, credential: str, status: int = 200, refused: bool = False) -> SystemRecord:
    return SystemRecord(action.name, dict(action.args), status, credential, refused=refused)


def test_every_act_with_exactly_one_record_is_clean() -> None:
    out = reconcile([("try1:act:1", CAP), ("try1:act:1:undo", UNDO)], [record(CAP, "c1"), record(UNDO, "c2")])
    assert out.clean and [s for s, _ in out.matched] == ["try1:act:1", "try1:act:1:undo"]


def test_an_act_the_system_never_saw_is_unrecorded() -> None:
    out = reconcile([("try1:act:1", CAP)], [])
    assert out.unrecorded == ["try1:act:1"] and not out.clean


def test_a_record_no_act_accounts_for_is_unclaimed() -> None:
    out = reconcile([], [record(CAP, "c1")])
    assert out.unclaimed == [record(CAP, "c1")] and not out.clean


def test_argument_values_must_match() -> None:
    out = reconcile([("try1:act:1", CAP)], [record(Action("rate_cap", {"key": "k", "rps": 20.0}), "c1")])
    assert out.unrecorded == ["try1:act:1"] and len(out.unclaimed) == 1


def test_each_record_answers_one_act_only() -> None:
    out = reconcile([("try1:act:1", CAP), ("try2:act:1", CAP)], [record(CAP, "c1")])
    assert out.unrecorded == ["try2:act:1"]


def test_a_pass_used_twice_and_a_refused_pass_are_reported() -> None:
    out = reconcile([("try1:act:1", CAP)], [record(CAP, "c1"), record(UNDO, "c1"), record(CAP, "", 403, refused=True)])
    assert out.reused == ["c1"] and len(out.refused) == 1 and not out.clean


def test_an_error_answer_still_matches_the_act_that_caused_it() -> None:
    assert reconcile([("try1:act:1", CAP)], [record(CAP, "c1", status=409)]).clean


def test_the_acts_are_read_from_started_events_in_order() -> None:
    def ev(kind: str, step: str, action: Action | None = None) -> SimpleNamespace:
        data = {"name": action.name, "args": dict(action.args)} if action else {}
        return SimpleNamespace(kind=kind, step=step, input=data)

    events = [ev("started", "try1:observe"), ev("started", "try1:act:1", CAP), ev("finished", "try1:act:1")]
    events += [ev("started", "safe:try1:act:1:undo", UNDO)]
    assert acts_in(events) == [("try1:act:1", CAP), ("safe:try1:act:1:undo", UNDO)]


def test_the_same_number_spelled_10_or_10_0_still_matches() -> None:
    """A service may echo 10 as 10.0: that is the same action (wyld3rness.loop.env.canonical)."""
    from wyld3rness.loop.env import canonical

    a = Action("rate_cap", {"key": "k", "rps": 10.0, "nested": {"shards": [1.0, 2]}})
    b = Action("rate_cap", {"nested": {"shards": [1, 2.0]}, "rps": 10, "key": "k"})
    assert canonical(a) == canonical(b)
    assert canonical(a) != canonical(Action("rate_cap", {"key": "k", "rps": 10.5}))
