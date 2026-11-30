"""The tiny agent on the harness alone: it diagnoses, and a run killed after any event resumes to the same end.

The crash test kills the agent's own process with SIGKILL, so nothing in it
gets to clean up: no `finally`, no flush, no closing of the database. Then it
runs the agent again on the same log and compares the incident's state with a
run that was never interrupted.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from typing import Any

import pytest

from tinyagent.agent import Finding, handle
from wyld3rness.record import Journal, SQLiteStore, fold

ALERT = Path(__file__).resolve().parents[1] / "fixtures" / "alert.json"
REPLY = json.dumps({"cause": "workers_down", "confidence": 0.9})
EVENTS = 6  # opened, diagnose started and finished, post_note started and finished, closed


def run(tmp: Path, **env: str) -> subprocess.CompletedProcess[str]:
    """One run of the agent as its own process, on the log and outbox in `tmp`."""
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "tinyagent",
            "--alert",
            str(ALERT),
            "--log",
            str(tmp / "log.sqlite"),
            "--outbox",
            str(tmp / "outbox.jsonl"),
        ],
        env={**os.environ, "TINYAGENT_REPLY": REPLY, **env},
        capture_output=True,
        text=True,
        check=False,
    )


def end_state(tmp: Path) -> tuple[Any, ...]:
    """What the incident ended as, from its log alone, and the notes written."""
    with SQLiteStore(tmp / "log.sqlite") as store:
        events = store.read("THUMB-1")
    state = fold("THUMB-1", events)  # raises on a gap, a duplicate or a step out of order
    notes = (tmp / "outbox.jsonl").read_text(encoding="utf-8").splitlines()
    return state.trigger, state.done, state.outcome, state.unfinished, notes


def test_the_agent_diagnoses_through_the_contract_and_records_every_step(tmp_path: Path) -> None:
    replies = iter(['{"cause": "workers_down", "confidence": 90}', REPLY])  # the first is invalid: one retry
    with SQLiteStore(tmp_path / "log.sqlite") as store, Journal(store, "THUMB-1") as journal:
        alert = json.loads(ALERT.read_text(encoding="utf-8"))
        state = handle(journal, alert, lambda model, prompt: next(replies), "m", tmp_path / "outbox.jsonl")
    assert Finding(**state.done["diagnose"]).cause == "workers_down" and state.outcome == "diagnosed"
    assert [e.kind for e in journal.events] == ["opened", "started", "finished", "started", "finished", "closed"]


@pytest.fixture(scope="module")
def uninterrupted(tmp_path_factory: pytest.TempPathFactory) -> tuple[Any, ...]:
    tmp = tmp_path_factory.mktemp("clean")
    assert run(tmp).returncode == 0
    return end_state(tmp)


@pytest.mark.parametrize("kill", [*(f"after event {k}" for k in range(1, EVENTS + 1)), "inside the note"])
def test_a_run_killed_at_any_point_resumes_to_the_same_end(
    kill: str, tmp_path: Path, uninterrupted: tuple[Any, ...]
) -> None:
    env = {"TINYAGENT_KILL_IN_NOTE": "1"} if kill == "inside the note" else {"TINYAGENT_KILL_AFTER": kill.split()[-1]}
    killed = run(tmp_path, **env)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    resumed = run(tmp_path)
    assert resumed.returncode == 0, resumed.stderr
    assert end_state(tmp_path) == uninterrupted  # same trigger, outputs, outcome, and exactly one note


def test_a_second_agent_on_the_same_incident_is_refused_while_the_first_lives(tmp_path: Path) -> None:
    with SQLiteStore(tmp_path / "log.sqlite") as store, Journal(store, "THUMB-1"):  # a live, slow first writer
        second = run(tmp_path)
    assert second.returncode != 0 and "WriterBusy" in second.stderr
    assert not (tmp_path / "outbox.jsonl").exists()  # it acted on nothing
