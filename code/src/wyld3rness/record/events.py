"""The incident's events, and its state as a pure fold over them.

    opened ─► started(step) ─► finished(step) ─► ... ─► closed
                     │
                     └─► failed(step)          a step that raised; the caller decides what follows

    charged                                    a settled model call, at any point between opened and closed

What an event is
    One thing that happened in one incident, numbered in order from 1
    (`seq`). Every kind has its own pydantic model, and the union is
    discriminated on `kind`, so a stored event either parses as exactly one
    kind or is refused. `version` is the event schema's version: a reader
    meets an older event by its number, never by guessing at its fields.

Why intent and result are two events
    A crash can fall between doing a step and recording it. With `started`
    written before the step acts and `finished` after, a resumed run knows
    which steps ended, and that a step with only `started` may or may not
    have acted. `fold` reports it as unfinished; whether it may run again is
    the agent's decision, never the log's (journal.py, `redo_unfinished`).

Why a charge is an event of its own
    A model call costs money when it settles, whichever step made it and
    whether or not that step ends. Recorded inside a step's output, the cost
    of a call made by a step that then failed or crashed would be lost. So
    each settled call is written as it settles, and `spend` sums them, so the
    log alone says what the incident spent against its limit.

Why the state is a fold
    The log is the only record. `fold(events)` computes the state from it and
    nothing else, so a run that resumed and a run that never crashed are
    compared by folding both logs (tests/test_record.py, and the second
    agent's kill test). A log that breaks the order (a step finished that
    never started, a gap in `seq`) is refused here, not repaired.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

# The event schema's version. Raise it when a kind's fields change, and teach
# `fold` to read the old number. A new kind (`charged`) changes no kind's
# fields, so the number stays: a reader older than the kind refuses the log
# loudly, as an unknown kind, rather than misreading it.
EVENT_VERSION = 1


class _Event(BaseModel):
    """Fields every event carries."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    incident: str = Field(min_length=1)
    seq: int = Field(ge=1)
    at: str  # UTC, ISO 8601: when the event was written
    version: int = EVENT_VERSION


class Opened(_Event):
    """The incident began: what started it (an alert, a ticket), as the agent received it."""

    kind: Literal["opened"] = "opened"
    trigger: dict[str, Any]


class Started(_Event):
    """The intent: `step` is about to act on `input`. Written before the step does anything."""

    kind: Literal["started"] = "started"
    step: str = Field(min_length=1)
    input: dict[str, Any] = Field(default_factory=dict)
    attempt: int = Field(default=1, ge=1)


class Finished(_Event):
    """The result: `step` ended and returned `output`."""

    kind: Literal["finished"] = "finished"
    step: str = Field(min_length=1)
    output: dict[str, Any] = Field(default_factory=dict)


class Failed(_Event):
    """`step` raised; `error` is the exception's type and message."""

    kind: Literal["failed"] = "failed"
    step: str = Field(min_length=1)
    error: str


class Charged(_Event):
    """One settled model call: what was reserved, what it cost, against the incident's limit (US dollars)."""

    kind: Literal["charged"] = "charged"
    model: str = Field(min_length=1)
    reserved_usd: float = Field(ge=0)
    cost_usd: float = Field(ge=0)
    limit_usd: float = Field(ge=0)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    # Of input_tokens, the ones read from the prompt cache, priced apart. None when not reported,
    # and in every log written before it was recorded.
    cached_input_tokens: int | None = Field(default=None, ge=0)


class Closed(_Event):
    """The incident ended with `outcome` (for example resolved, safe state, handed over)."""

    kind: Literal["closed"] = "closed"
    outcome: str = Field(min_length=1)


AnyEvent = Opened | Started | Finished | Failed | Charged | Closed
Event = Annotated[AnyEvent, Field(discriminator="kind")]
EVENT: TypeAdapter[AnyEvent] = TypeAdapter(Event)


class LogInvalid(ValueError):
    """The events break the log's order: a gap, a second opening, a step finished that never started."""


@dataclass(frozen=True)
class State:
    """An incident as its events leave it. Built only by `fold`.

    `done` holds each finished step's output, `failed` each failed step's
    last error, and `unfinished` the steps started and not yet ended, in the
    order they started. `attempts` counts each step's `started` events.
    """

    incident: str
    next_seq: int = 1
    trigger: dict[str, Any] | None = None
    done: dict[str, dict[str, Any]] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)
    unfinished: tuple[str, ...] = ()
    attempts: dict[str, int] = field(default_factory=dict)
    outcome: str | None = None

    @property
    def opened(self) -> bool:
        """True once the incident has its `opened` event."""
        return self.trigger is not None


def fold(incident: str, events: Sequence[AnyEvent]) -> State:
    """The state these events leave `incident` in. Pure. Raises `LogInvalid` on a log out of order."""
    trigger: dict[str, Any] | None = None
    done: dict[str, dict[str, Any]] = {}
    failed: dict[str, str] = {}
    open_steps: list[str] = []
    attempts: dict[str, int] = {}
    outcome: str | None = None
    for expected, event in enumerate(events, start=1):
        where = f"{incident} event {event.seq}"
        if event.incident != incident:
            raise LogInvalid(f"{where} belongs to {event.incident}")
        if event.seq != expected:
            raise LogInvalid(f"{where}: expected seq {expected}, a gap or a duplicate")
        if outcome is not None:
            raise LogInvalid(f"{where}: written after the incident closed")
        if event.kind != "opened" and trigger is None:
            raise LogInvalid(f"{where}: {event.kind} before the incident opened")
        match event:
            case Opened():
                if trigger is not None:
                    raise LogInvalid(f"{where}: opened twice")
                trigger = dict(event.trigger)
            case Started():
                if event.step in done:
                    raise LogInvalid(f"{where}: {event.step} started again after it finished")
                if event.step in open_steps:
                    open_steps.remove(event.step)  # a redo of an unfinished step: still one open
                open_steps.append(event.step)
                attempts[event.step] = attempts.get(event.step, 0) + 1
                failed.pop(event.step, None)
            case Finished() | Failed():
                if event.step not in open_steps:
                    raise LogInvalid(f"{where}: {event.step} {event.kind} without being started")
                open_steps.remove(event.step)
                if isinstance(event, Finished):
                    done[event.step] = dict(event.output)
                else:
                    failed[event.step] = event.error
            case Charged():
                pass  # money, not order: `spend` reads these
            case Closed():
                if open_steps:
                    raise LogInvalid(f"{where}: closed with unfinished steps {open_steps}")
                outcome = event.outcome
    return State(
        incident=incident,
        next_seq=len(events) + 1,
        trigger=trigger,
        done=done,
        failed=failed,
        unfinished=tuple(open_steps),
        attempts=attempts,
        outcome=outcome,
    )


def spend(events: Iterable[AnyEvent]) -> dict[str, Any] | None:
    """What an incident's model calls cost against its limit, from its events. Pure. None when none was charged.

    The limit is the one the latest call was charged against. The one place an
    incident's spend is worked out from its log: the agent's summary and the
    incident room both call it.
    """
    charges = [e for e in events if isinstance(e, Charged)]
    if not charges:
        return None
    spent, limit = round(sum(c.cost_usd for c in charges), 8), charges[-1].limit_usd
    return {"spent_usd": spent, "limit_usd": limit, "model_calls": len(charges), "within_limit": spent <= limit}
