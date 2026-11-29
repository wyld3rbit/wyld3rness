"""The loop on a fake system: resolved, refused then retried, undone and retried, the safe state, and restarts."""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from wyld3rness.loop.budget import BudgetExceeded
from wyld3rness.loop.env import Action, Applied
from wyld3rness.loop.policy import Policy, Rule
from wyld3rness.loop.run import HANDED_OVER, LoopConfig, Proposal, Try, run_incident
from wyld3rness.loop.verdict import Second
from wyld3rness.record import Journal, SQLiteStore

AT = "2026-11-28T00:00:00+00:00"
CONFIG = LoopConfig(wait_s=10, hold_s=10)
ALERT = {"rule": "customers failing"}


def clock() -> str:
    return AT


@dataclass
class World:
    """A system that recovers while every action in `cure` is in force. A fake clock; one second per tick."""

    cure: set[str]
    t: float = 0.0
    settings: dict[str, Any] = field(default_factory=dict)
    seconds: list[Second] = field(default_factory=list)
    sent: list[str] = field(default_factory=list)
    no_undo: set[str] = field(default_factory=set)
    refuse: set[str] = field(default_factory=set)
    refuse_undos: bool = False
    nan_undo: bool = False

    def healthy(self) -> bool:
        return all(self.settings.get(c) for c in self.cure)

    def observe(self) -> str:
        return f"t={self.t} settings={sorted(k for k, v in self.settings.items() if v)}"

    def apply(self, action: Action, credential: str) -> Applied:
        assert credential == f"signed:{action.label()}"
        self.sent.append(action.label())
        if action.name in self.refuse or (self.refuse_undos and action.args.get("on") is False):
            return Applied(action, False, "403 refused", None)
        key = str(action.args.get("key", action.name))
        was = self.settings.get(key, False)
        self.settings[key] = bool(action.args.get("on", True))
        undo = None if action.name in self.no_undo else Action(action.name, {**action.args, "on": was})
        if self.nan_undo:
            undo = Action(action.name, {**action.args, "on": was, "level": float("nan")})  # JSON cannot hold it
        return Applied(action, True, "200", undo)

    def series(self) -> Sequence[Second]:
        return list(self.seconds)

    def now(self) -> float:
        return self.t

    def wait(self, seconds: float) -> None:
        for _ in range(int(seconds)):
            self.t += 1
            good = self.healthy()
            self.seconds.append(Second(self.t, 200.0 if good else 100.0, 0.0 if good else 100.0))


class Signer:
    def sign(self, action: Action) -> str:
        return f"signed:{action.label()}"


@dataclass
class Plan:
    """A decider that proposes the next set from a fixed list, and keeps the history it was given."""

    sets: list[list[Action]]
    seen: list[list[Try]] = field(default_factory=list)
    error: Exception | None = None

    def decide(self, observation: str, history: Sequence[Try]) -> Proposal:
        self.seen.append(list(history))
        if self.error is not None:
            raise self.error
        chosen = self.sets[min(len(history), len(self.sets) - 1)]  # past the list, it repeats its last set
        return Proposal(tuple(chosen), {"why": f"try {len(history) + 1}"})


def act(key: str) -> Action:
    return Action("set", {"key": key})


POLICY = Policy([Rule("set"), Rule("restart")])


@pytest.fixture
def store(tmp_path: Path) -> Iterator[SQLiteStore]:
    with SQLiteStore(tmp_path / "log.sqlite") as s:
        yield s


def run(
    store: SQLiteStore,
    world: World,
    decider: Any,
    policy: Policy = POLICY,
    incident: str = "I",
    config: LoopConfig = CONFIG,
) -> Any:
    with Journal(store, incident, clock=clock) as j:
        out = run_incident(world, decider, config, policy, Signer(), j, ALERT)
        return out, j.state, [(e.kind, getattr(e, "step", "")) for e in j.events]


def test_the_right_set_on_try_one_is_kept_and_the_incident_closes_resolved(store: SQLiteStore) -> None:
    world = World({"a"})
    out, state, events = run(store, world, Plan([[act("a")]]))
    assert out.resolved and out.reason == "resolved on try 1" and out.kept == [act("a")]
    assert state.outcome == "resolved" and world.sent == ["set(key=a)"]
    assert [s for k, s in events if k == "started"] == [
        "try1:observe",
        "try1:decide",
        "try1:check",
        "try1:act:1",
        "try1:verify",
    ]


def test_a_refused_set_changes_nothing_and_the_next_try_is_told_why(store: SQLiteStore) -> None:
    world = World({"a"})
    policy = Policy([Rule("set", precondition=lambda a: "not that key" if a.args["key"] == "b" else None)])
    plan = Plan([[act("b")], [act("a")]])
    out, _, _ = run(store, world, plan, policy)
    assert out.reason == "resolved on try 2" and world.sent == ["set(key=a)"]
    assert plan.seen[1][0].verdict == "denied" and plan.seen[1][0].reasons == ("set(key=b): not that key",)


def test_a_set_that_does_not_recover_is_undone_before_the_next_try(store: SQLiteStore) -> None:
    world = World({"a"})
    plan = Plan([[act("b")], [act("a")]])
    out, _, events = run(store, world, plan)
    assert out.reason == "resolved on try 2" and out.kept == [act("a")]
    assert world.sent == ["set(key=b)", "set(key=b, on=False)", "set(key=a)"] and world.settings["b"] is False
    assert plan.seen[1][0].verdict == "not verified" and ("started", "try1:act:1:undo") in events


def test_out_of_time_ends_in_the_safe_state_with_nothing_left_in_force(store: SQLiteStore) -> None:
    world = World({"z"})
    config = LoopConfig(wait_s=10, hold_s=10, deadline_s=25)
    out, state, _ = run(store, world, Plan([[act("a")], [act("b"), act("c")], [act("d")]]), config=config)
    assert not out.resolved and out.reason == "out of time: 25 s and 3 tries, none resolved" and out.kept == []
    assert not any(world.settings.values()) and state.outcome.startswith(HANDED_OVER)


def test_a_try_starts_only_inside_the_deadline_whatever_the_count(store: SQLiteStore) -> None:
    world = World({"a"})
    config = LoopConfig(wait_s=10, hold_s=10, deadline_s=300)
    plan = Plan([[act("b")], [act("c")], [act("d")], [act("e")], [act("a")]])  # the fix comes on try 5
    out, _, _ = run(store, world, plan, config=config)
    assert out.reason == "resolved on try 5"  # the old 3-try count would have handed this over


def test_a_decider_that_is_always_refused_stops_at_the_backstop(store: SQLiteStore) -> None:
    policy = Policy([Rule("set", precondition=lambda a: "never")])  # refused at once: the clock never moves
    out, _, _ = run(
        store, World({"a"}), Plan([[act("b")]]), policy, config=LoopConfig(wait_s=10, hold_s=10, max_tries=4)
    )
    assert out.reason == "out of tries: the 4-try backstop, none resolved" and len(out.tries) == 4


def test_an_action_with_no_undo_ends_the_incident_after_its_try(store: SQLiteStore) -> None:
    world = World({"z"}, no_undo={"restart"})
    out, _, _ = run(store, world, Plan([[Action("restart")], [act("a")]]))
    assert "no undo" in out.reason and out.kept == [Action("restart")] and len(out.tries) == 1


def test_a_failed_action_stops_and_what_was_sent_is_undone(store: SQLiteStore) -> None:
    world = World({"z"}, refuse={"restart"})
    out, _, _ = run(store, world, Plan([[act("a"), Action("restart")]]))
    assert out.reason.startswith("action failed: restart()") and world.settings["a"] is False


@pytest.mark.parametrize(
    ("error", "reason"),
    [(BudgetExceeded("over"), "budget: over"), (TimeoutError("model"), "decider failed: TimeoutError: model")],
)
def test_a_budget_refusal_or_a_decider_failure_is_the_safe_state(
    store: SQLiteStore, error: Exception, reason: str
) -> None:
    out, state, _ = run(store, World({"a"}), Plan([[act("a")]], error=error))
    assert out.reason == reason and state.outcome == f"{HANDED_OVER}: {reason}"


def test_a_decision_of_the_wrong_size_is_refused_by_the_loop_itself(store: SQLiteStore) -> None:
    world = World({"a"})
    out, _, _ = run(store, world, Plan([[act("a"), act("b"), act("c")]]))
    assert "allowed 1 to 2" in out.reason and world.sent == []


def _cut(store: SQLiteStore, n: int) -> None:
    """Copy the first `n` events of incident FULL into incident I: the log a crash after event `n` leaves."""
    rows = store._db.execute("SELECT seq, kind, at, body FROM events WHERE incident = 'FULL' ORDER BY seq").fetchall()
    for seq, kind, at, body in rows[:n]:
        store._db.execute(
            "INSERT INTO events (incident, seq, kind, at, body) VALUES (?, ?, ?, ?, ?)",
            ("I", seq, kind, at, body.replace('"incident":"FULL"', '"incident":"I"')),
        )


def test_a_restart_after_any_event_sends_no_act_again_and_names_whatever_it_leaves_in_force(tmp_path: Path) -> None:
    with SQLiteStore(tmp_path / "full.sqlite") as store:
        run(store, World({"a"}), Plan([[act("b")], [act("a")]]), incident="FULL")
        total = len(store.read("FULL"))
    assert total > 10
    for n in range(1, total):
        with SQLiteStore(tmp_path / "full.sqlite") as store:
            store._db.execute("DELETE FROM events WHERE incident = 'I'")
            _cut(store, n)
            restarted = World({"a"}, settings=_settings_after([e.model_dump() for e in store.read("I")]))
            out, state, _ = run(store, restarted, Plan([[act("x")]]))
        assert state.outcome is not None and state.unfinished == (), n
        assert all("on=False" in label for label in restarted.sent), (n, restarted.sent)  # only undos are sent
        in_force = {k for k, v in restarted.settings.items() if v}
        assert in_force <= {_key(a) for a in out.kept}, (n, in_force, out.kept)


def _settings_after(log: list[dict[str, Any]]) -> dict[str, Any]:
    """What the system holds after the logged acts and undos that finished (an unfinished one is assumed sent)."""
    settings: dict[str, Any] = {}
    for d in log:
        if d["kind"] in ("finished", "started") and ":act:" in d["step"]:
            action = d["output"]["action"] if d["kind"] == "finished" else d["input"]
            settings[str(action["args"].get("key", action["name"]))] = bool(action["args"].get("on", True))
    return settings


def _key(action: Action) -> str:
    return str(action.args.get("key", action.name))


def test_a_closed_incident_is_not_run_again(store: SQLiteStore) -> None:
    run(store, World({"a"}), Plan([[act("a")]]))
    again = World({"a"})
    out, _, _ = run(store, again, Plan([[act("a")]]))
    assert out.resolved and again.sent == []


def _restart_from(tmp_path: Path, world: World, plan: Plan, cut_before_end: int = 1, then: Any = None) -> Any:
    """Run an incident into FULL, keep all but its last `cut_before_end` events as incident I, restart I."""
    with SQLiteStore(tmp_path / "log.sqlite") as store:
        run(store, world, plan, incident="FULL")
        _cut(store, len(store.read("FULL")) - cut_before_end)
        if then is not None:
            then(store)
        restarted = World(world.cure, settings=dict(world.settings), refuse_undos=world.refuse_undos)
        out, state, _ = run(store, restarted, Plan([[act("x")]]))
    return out, state, restarted


def test_a_restart_after_a_failed_safe_undo_closes_and_names_what_stays_in_force(tmp_path: Path) -> None:
    out, state, restarted = _restart_from(tmp_path, World({"z"}, refuse_undos=True), Plan([[act("b")]] * 3))
    assert state.outcome is not None and state.outcome.startswith(HANDED_OVER)
    assert restarted.sent == [] and out.kept == [act("b")]  # the failed undo is not sent again, and b is named


def test_a_second_restart_still_names_an_act_whose_result_was_never_recorded(tmp_path: Path) -> None:
    def first_restart_dies_before_closing(store: SQLiteStore) -> None:
        with Journal(store, "I", clock=clock) as j:
            for step in j.state.unfinished:
                j.abandon(step, "the run stopped before its result was recorded")

    with SQLiteStore(tmp_path / "log.sqlite") as store:
        run(store, World({"a"}), Plan([[act("a")]]), incident="FULL")
        events = store.read("FULL")
        sent_at = next(e.seq for e in events if getattr(e, "step", "") == "try1:act:1")
        _cut(store, sent_at)  # the act started; its result never written
        first_restart_dies_before_closing(store)
        restarted = World({"a"}, settings={"a": True})
        out, state, _ = run(store, restarted, Plan([[act("x")]]))
    assert restarted.sent == [] and act("a") in out.kept and state.outcome.startswith(HANDED_OVER)


def test_a_restart_after_a_resolved_verify_keeps_the_fix_and_closes_resolved(tmp_path: Path) -> None:
    out, state, restarted = _restart_from(tmp_path, World({"a"}), Plan([[act("a")]]))
    assert state.outcome == "resolved" and out.resolved and restarted.sent == [] and out.kept == [act("a")]


def test_an_act_whose_result_cannot_be_recorded_is_named_as_possibly_in_force(store: SQLiteStore) -> None:
    world = World({"z"}, nan_undo=True)
    out, state, _ = run(store, world, Plan([[act("b")]]))
    assert "no result the log could keep" in out.reason and act("b") in out.kept and world.sent == ["set(key=b)"]
    assert state.outcome.startswith(HANDED_OVER)
