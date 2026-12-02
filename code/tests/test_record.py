"""The event log: typed events, the fold, the SQLite store's one-writer rule, and resume through the journal."""

from pathlib import Path
from typing import Any

import pytest

from wyld3rness.record import (
    Charged,
    Closed,
    Finished,
    Journal,
    LogInvalid,
    Opened,
    SeqConflict,
    SQLiteStore,
    Started,
    UnfinishedStep,
    WriterBusy,
    fold,
    spend,
)
from wyld3rness.record.events import EVENT

AT = "2026-11-28T00:00:00+00:00"


def clock() -> str:
    return AT


@pytest.fixture
def store(tmp_path: Path) -> Any:
    with SQLiteStore(tmp_path / "log.sqlite") as s:
        yield s


def test_an_event_parses_as_exactly_one_kind_and_extra_fields_are_refused() -> None:
    event = Started(incident="I", seq=2, at=AT, step="look", input={"k": 1})
    assert EVENT.validate_json(event.model_dump_json()) == event
    with pytest.raises(ValueError):
        EVENT.validate_python({"kind": "started", "incident": "I", "seq": 2, "at": AT, "step": "s", "sneaky": 1})
    with pytest.raises(ValueError):
        EVENT.validate_python({"kind": "deleted", "incident": "I", "seq": 2, "at": AT})


def test_the_fold_gives_done_failed_unfinished_and_the_outcome() -> None:
    events = [
        Opened(incident="I", seq=1, at=AT, trigger={"alert": "x"}),
        Started(incident="I", seq=2, at=AT, step="a"),
        Finished(incident="I", seq=3, at=AT, step="a", output={"v": 1}),
        Started(incident="I", seq=4, at=AT, step="b"),
    ]
    state = fold("I", events)
    assert state.done == {"a": {"v": 1}} and state.unfinished == ("b",) and state.next_seq == 5
    assert state.opened and state.outcome is None


@pytest.mark.parametrize(
    ("events", "message"),
    [
        ([Opened(incident="I", seq=2, at=AT, trigger={})], "gap"),
        ([Started(incident="I", seq=1, at=AT, step="a")], "before the incident opened"),
        ([Opened(incident="I", seq=1, at=AT, trigger={}), Finished(incident="I", seq=2, at=AT, step="a")], "without"),
        (
            [
                Opened(incident="I", seq=1, at=AT, trigger={}),
                Closed(incident="I", seq=2, at=AT, outcome="resolved"),
                Started(incident="I", seq=3, at=AT, step="a"),
            ],
            "after the incident closed",
        ),
        ([Opened(incident="J", seq=1, at=AT, trigger={})], "belongs to J"),
        (
            [
                Opened(incident="I", seq=1, at=AT, trigger={}),
                Started(incident="I", seq=2, at=AT, step="a"),
                Closed(incident="I", seq=3, at=AT, outcome="resolved"),
            ],
            "closed with unfinished",
        ),
    ],
)
def test_a_log_out_of_order_is_refused_not_repaired(events: list[Any], message: str) -> None:
    with pytest.raises(LogInvalid, match=message):
        fold("I", events)


def test_the_store_keeps_events_in_order_across_connections(tmp_path: Path) -> None:
    path = tmp_path / "log.sqlite"
    with SQLiteStore(path) as s, Journal(s, "I", clock=clock) as j:
        j.open({"alert": "x"})
        j.run_step("a", {}, lambda: {"v": 1})
    with SQLiteStore(path) as s, Journal(s, "I") as j:
        assert j.state.done == {"a": {"v": 1}} and s.incidents() == ["I"]


def test_a_second_writer_is_refused_before_it_reads_or_acts_and_admitted_once_the_first_lets_go(
    tmp_path: Path,
) -> None:
    path = tmp_path / "log.sqlite"
    with SQLiteStore(path) as a, SQLiteStore(path) as b:
        first = Journal(a, "I", clock=clock)
        first.open({"alert": "x"})
        with pytest.raises(WriterBusy):
            Journal(b, "I", clock=clock)  # a restart while the first writer is only slow
        assert Journal(b, "J", clock=clock).state.next_seq == 1  # another incident is free
        first.release()
        with Journal(b, "I", clock=clock) as second:
            assert second.state.opened


def test_an_append_that_skips_the_claim_is_still_refused_off_sequence(store: Any) -> None:
    with Journal(store, "I", clock=clock) as j:
        j.open({"alert": "x"})
    with pytest.raises(SeqConflict, match="another writer"):
        store.append(Opened(incident="I", seq=1, at=AT, trigger={}))
    assert [e.seq for e in store.read("I")] == [1]


def test_a_finished_step_is_not_run_again_on_resume(store: Any) -> None:
    calls: list[str] = []

    def step() -> dict[str, Any]:
        calls.append("ran")
        return {"v": 1}

    for _run in range(2):  # the second is a restarted run
        with Journal(store, "I", clock=clock) as j:
            j.open({"alert": "x"})
            assert j.run_step("a", {}, step) == {"v": 1}
    assert calls == ["ran"]


def test_an_unfinished_step_runs_again_only_when_the_agent_says_it_is_harmless(store: Any) -> None:
    with Journal(store, "I", clock=clock) as j:
        j.open({"alert": "x"})
    store.append(Started(incident="I", seq=2, at=AT, step="act"))  # the crash fell after the intent
    resumed = Journal(store, "I", clock=clock)
    with pytest.raises(UnfinishedStep, match="may have acted"):
        resumed.run_step("act", {}, lambda: {"done": True})
    assert resumed.run_step("act", {}, lambda: {"done": True}, redo_unfinished=True) == {"done": True}
    assert resumed.state.attempts == {"act": 2} and resumed.state.unfinished == ()


def test_a_failed_step_is_recorded_and_raised_and_may_run_again(store: Any) -> None:
    j = Journal(store, "I", clock=clock)
    j.open({"alert": "x"})

    def boom() -> dict[str, Any]:
        raise TimeoutError("model server")

    with pytest.raises(TimeoutError):
        j.run_step("a", {}, boom)
    assert j.state.failed == {"a": "TimeoutError: model server"}
    assert j.run_step("a", {}, lambda: {"v": 2}) == {"v": 2} and j.state.failed == {}


def test_open_and_close_are_idempotent_on_resume_and_refuse_a_contradiction(store: Any) -> None:
    j = Journal(store, "I", clock=clock)
    j.open({"alert": "x"})
    j.open({"alert": "x"})
    with pytest.raises(LogInvalid, match="another trigger"):
        j.open({"alert": "y"})
    j.close("resolved")
    j.close("resolved")
    with pytest.raises(LogInvalid, match="already closed"):
        j.close("safe state")
    assert [e.kind for e in j.events] == ["opened", "closed"]


def test_close_is_refused_while_a_step_is_unfinished(store: Any) -> None:
    with Journal(store, "I", clock=clock) as j:
        j.open({"alert": "x"})
    store.append(Started(incident="I", seq=2, at=AT, step="act"))
    with Journal(store, "I", clock=clock) as j, pytest.raises(LogInvalid, match="unfinished"):
        j.close("resolved")


def test_every_stored_event_is_seen_by_the_listener(store: Any) -> None:
    seen: list[str] = []
    j = Journal(store, "I", clock=clock, on_event=lambda e: seen.append(e.kind))
    j.open({"alert": "x"})
    j.run_step("a", {}, lambda: {})
    j.close("resolved")
    assert seen == ["opened", "started", "finished", "closed"]


def test_a_live_run_and_a_resumed_one_see_the_same_values(store: Any) -> None:
    with Journal(store, "I", clock=clock) as j:
        j.open({"alert": ("a", "b")})
        live = j.run_step("a", {}, lambda: {"v": (1, 2)})
    with Journal(store, "I", clock=clock) as resumed:
        resumed.open({"alert": ("a", "b")})  # the same trigger, though JSON made the tuple a list
        assert resumed.run_step("a", {}, lambda: {"v": (9,)}) == live == {"v": [1, 2]}


def test_an_output_json_cannot_hold_fails_the_step_instead_of_leaving_it_unfinished(store: Any) -> None:
    with Journal(store, "I", clock=clock) as j:
        j.open({"alert": "x"})
        with pytest.raises(TypeError, match="cannot be recorded"):
            j.run_step("a", {}, lambda: {"v": object()})
        assert j.state.unfinished == () and "cannot be recorded" in j.state.failed["a"]


def test_a_charge_is_recorded_inside_a_step_or_between_steps_and_spend_sums_it(tmp_path: Path) -> None:
    with SQLiteStore(tmp_path / "log.sqlite") as store, Journal(store, "C") as j:
        j.open({"rule": "x"})
        j.run_step("decide", {}, lambda: (j.charge("m", 0.002, 0.0005, 0.005, 600, 90, 400), {"ok": True})[1])
        j.charge("m", 0.002, 0.0007, 0.005)  # unknown tokens, between steps
        j.close("resolved")
        assert spend(j.events) == {"spent_usd": 0.0012, "limit_usd": 0.005, "model_calls": 2, "within_limit": True}
    with SQLiteStore(tmp_path / "log.sqlite") as store, Journal(store, "C") as j:  # read back from the store
        assert [type(e) for e in j.events].count(Charged) == 2 and spend(j.events)["spent_usd"] == 0.0012
        assert [e.cached_input_tokens for e in j.events if isinstance(e, Charged)] == [400, None]
        assert spend(j.events[:1]) is None  # opened only: nothing charged


def test_a_charge_before_the_incident_opened_is_refused() -> None:
    event = Charged(incident="C", seq=1, at="t", model="m", reserved_usd=0.0, cost_usd=0.0, limit_usd=0.0)
    with pytest.raises(LogInvalid, match="before the incident opened"):
        fold("C", [event])
