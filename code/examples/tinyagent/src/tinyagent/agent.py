"""The tiny second agent: one alert in, one typed finding and one note out, every step in the harness's log.

    alert ──journal.open──► diagnose (one model call, validated) ──► post_note (one write) ──► close
              │                    │                                      │
              └──────────── each step: started, then finished, in the SQLite event log

What it is for
    It shows that the harness is not shaped around FindyFixy. It installs the
    harness wheel and nothing else, and uses two of its controls: the
    validated contract (wyld3rness.contract) and the event log
    (wyld3rness.record). Its incident is not a payment system: a thumbnail
    queue that stopped draining.

Why each step may run again, and why that is declared here
    The journal refuses to redo a step that started and never finished,
    unless the agent declares it harmless. `diagnose` is a model call, which
    changes nothing outside. `post_note` writes a note keyed by the incident
    and the step, and the outbox keeps one note per key, so a second write
    is a no-op. Both declarations sit beside the step, where a reviewer reads
    them.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from wyld3rness.contract import Ask, ask_validated
from wyld3rness.record import Journal, State

Cause = Literal["workers_down", "traffic_spike", "storage_slow"]


class Finding(BaseModel):
    """What the model must return: one of the three causes, and how sure it is."""

    cause: Cause
    confidence: float = Field(ge=0, le=1)


PROMPT = (
    "A queue of thumbnail jobs has stopped keeping up. From its metrics, name the cause.\n"
    "workers_down: no worker is taking jobs. traffic_spike: jobs arrive much faster than usual "
    "while workers keep up their normal rate. storage_slow: workers are alive but each write to storage is slow.\n"
    'Reply with JSON only: {{"cause": ..., "confidence": a number from 0 to 1}}.\n'
    "Metrics:\n{question}"
)


def post_note(outbox: Path, key: str, finding: dict[str, Any]) -> dict[str, Any]:
    """Append one note to the outbox, unless a note with `key` is there already. Returns the key.

    Idempotent by key, so a step that crashed after writing and before its
    `finished` event can run again without a second note. The read and the
    write are not one atomic act: that holds because the journal's claim lets
    one writer run this incident at a time.
    """
    lines = outbox.read_text(encoding="utf-8").splitlines() if outbox.exists() else []
    if not any(json.loads(line)["key"] == key for line in lines):
        with outbox.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"key": key, **finding}) + "\n")
            handle.flush()
            os.fsync(handle.fileno())  # on the disk before `finished` is: never a finished step with no note
    return {"note": key}


def handle(journal: Journal, alert: dict[str, Any], ask: Ask, model: str, outbox: Path) -> State:
    """Run the incident to its end, resuming from whatever the journal already holds."""
    journal.open(alert)
    question = "\n".join(f"{k}: {v}" for k, v in alert["metrics"].items())
    finding = journal.run_step(
        "diagnose",
        {"model": model},
        lambda: ask_validated(ask, model, PROMPT.format(question=question), Finding).model_dump(),
        redo_unfinished=True,  # a model call changes nothing outside: running it again is harmless
    )
    journal.run_step(
        "post_note",
        {"cause": finding["cause"]},
        lambda: post_note(outbox, f"{journal.incident}/post_note", finding),
        redo_unfinished=True,  # the outbox keeps one note per key: a second write is a no-op
    )
    return journal.close("diagnosed")
