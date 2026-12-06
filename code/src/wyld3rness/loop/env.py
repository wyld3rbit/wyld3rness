"""The environment port: what the loop may see and do in one system, and how it is judged.

    loop ──observe()──────────────────► text the decider reads (metrics, settings)
         ──apply(action, credential)──► Applied: carried out or not, and its undo (or None: no undo)
         ──series()───────────────────────► the user stream, per second, the verdict reads
         ──now(), wait(s)─────────────────► the incident's clock

An app implements this for the system it operates. FindyFixy implements it
over simprod in Day 7 step 5 (ADR 11-29); the first build of Day 7, archived at
the tag `archive/part-07`, had one. The harness never imports it.

Why the undo comes back from `apply` and is not looked up later: the right
undo depends on the state before the action (backoff on is undone by backoff
off only if it was off), and only the moment of applying sees that state. An
action whose undo cannot be known is reported with `undo=None`, the same as an
action that has none, so the loop never retries after it.

Why `series` is on the port and not computed by the decider: the measurement
must come from a process the agent cannot write (`verdict.py`). In simprod it
is a scraper in the host process that drives the storm.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
from typing import Any, Protocol

from wyld3rness.loop.verdict import Second


@dataclass(frozen=True)
class Action:
    """One typed action: its name and arguments, as the environment defines them."""

    name: str
    args: Mapping[str, object] = field(default_factory=dict)

    def label(self) -> str:
        """`name(k=v, ...)`, for logs and prompts."""
        return f"{self.name}({', '.join(f'{k}={v}' for k, v in self.args.items())})"


def canonical(action: Action) -> str:
    """One spelling for equal actions: sorted keys, and every whole float as an int, through dicts and lists. Pure.

    A service may echo 10 as 10.0, and the same action must compare equal
    wherever the harness matches actions (the actuator's kept undos, the
    reconciliation of acts with the services' records). simprod keeps its own
    copy of this rule, because its image cannot import the harness.
    """

    def normal(value: Any) -> Any:
        """`value` with every whole float as an int, recursively."""
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, dict):
            return {k: normal(v) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [normal(v) for v in value]
        return value

    return json.dumps({"name": action.name, "args": normal(dict(action.args))}, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class Applied:
    """What became of one action: carried out (`ok`), the environment's answer, and its undo.

    `ok` False means the action may or may not have happened (refused, timed
    out): the loop treats it as a failure that ends in the safe state.
    """

    action: Action
    ok: bool
    detail: str
    undo: Action | None


class Environment(Protocol):
    """One system the loop operates. Every method may raise; the loop turns that into the safe state."""

    def observe(self) -> str:
        """What the decider may read now, as text."""
        ...

    def apply(self, action: Action, credential: str) -> Applied:
        """Carry out one action, sending its credential to the service that runs it; report it, with its undo."""
        ...

    def series(self) -> Sequence[Second]:
        """Every second of the user stream measured so far, oldest first, on the `now()` clock."""
        ...

    def now(self) -> float:
        """Seconds since the incident's clock started."""
        ...

    def wait(self, seconds: float) -> None:
        """Let `seconds` pass. Real time in production, a step of the clock in a fake."""
        ...
