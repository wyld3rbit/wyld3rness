"""How an agent records an incident: open it, run each step through the log, close it.

    journal = Journal(store, "INC-7")         reads the incident's events and folds them
    journal.open(alert)                       once; a resumed run finds it already open
    out = journal.run_step("diagnose", {...}, fn)
        finished before? ──► its recorded output, fn not called
        started, never ended? ──► UnfinishedStep, unless the caller says the step may run again
        otherwise ──► started ─► fn() ─► finished (or failed, and the error is raised)
    journal.charge(model, ...)                a settled model call, written as it settles (the budget's on_charge)
    journal.close("resolved")

Why resume is the default path, not a special one
    A run always starts by reading the log. A fresh incident has no events,
    so every step runs; a crashed one has some, so the finished steps return
    their recorded output and the run carries on from the first step that did
    not finish. The agent's code is the same either way.

Why an unfinished step is refused unless the caller says otherwise
    `started` with no `finished` means the step may or may not have acted.
    Only the agent knows whether acting twice is harmless: a read or a model
    call is, and so is an action made idempotent by a key the target checks
    (the step's name in the incident). `redo_unfinished=True` is that
    declaration, made per step in the agent's code where a reviewer sees it.

One writer
    A journal claims its incident before it reads the log (store.py): a
    second journal on the same incident is refused (`WriterBusy`) while the
    first one's process lives, so a restart can never run a step beside a
    writer that is only slow. Release it with `release()` or a `with` block;
    a process that dies releases it by dying.

What is recorded is what comes back
    Inputs, outputs and the trigger are passed through JSON before they are
    written, and the journal returns that copy, so a live run and a resumed
    one see the same values (a tuple is a list in both). An output JSON cannot
    hold is the step's failure, recorded as `failed`, never a step left
    unfinished after it acted.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import UTC, datetime
import json
from typing import Any

from wyld3rness.record.events import (
    AnyEvent,
    Charged,
    Closed,
    Failed,
    Finished,
    LogInvalid,
    Opened,
    Started,
    State,
    fold,
)
from wyld3rness.record.store import EventStore


class UnfinishedStep(RuntimeError):
    """A step started and never ended, and the caller did not declare it safe to run again."""


def recorded_form(value: Mapping[str, Any], what: str) -> dict[str, Any]:
    """`value` as JSON gives it back: what the log stores and a resumed run reads. Raises TypeError."""
    try:
        plain: dict[str, Any] = json.loads(json.dumps(dict(value), allow_nan=False))
    except (TypeError, ValueError) as err:
        raise TypeError(f"{what} cannot be recorded as JSON: {err}") from err
    return plain


def utc_now() -> str:
    """The time now, UTC, ISO 8601 to the microsecond."""
    return datetime.now(UTC).isoformat(timespec="microseconds")


class Journal:
    """One incident's log, for one writer. `state` is always the fold of every event stored."""

    def __init__(
        self,
        store: EventStore,
        incident: str,
        *,
        clock: Callable[[], str] = utc_now,
        on_event: Callable[[AnyEvent], None] = lambda event: None,
    ) -> None:
        """Claim the incident (`WriterBusy` if another live writer holds it), then read its events.

        `on_event` sees each event after it is stored.
        """
        self._store, self.incident, self._clock, self._on_event = store, incident, clock, on_event
        self._claim = store.claim(incident)  # before the read: what is read cannot change under this writer
        try:
            self._events: list[AnyEvent] = list(store.read(incident))
            self._state = fold(incident, self._events)
        except BaseException:
            self._claim.release()
            raise

    def release(self) -> None:
        """Give up the claim on the incident. The journal must not write after this."""
        self._claim.release()

    def __enter__(self) -> Journal:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()

    @property
    def state(self) -> State:
        """The incident as its events leave it."""
        return self._state

    @property
    def events(self) -> tuple[AnyEvent, ...]:
        """Every event, in order."""
        return tuple(self._events)

    def _append(self, kind: type[AnyEvent], **fields: Any) -> None:
        event = kind(incident=self.incident, seq=self._state.next_seq, at=self._clock(), **fields)
        state = fold(self.incident, [*self._events, event])  # checked before it is stored: never a log that cannot fold
        self._store.append(event)  # SeqConflict if another writer appended first
        self._events.append(event)
        self._state = state
        self._on_event(event)

    def open(self, trigger: Mapping[str, Any]) -> State:
        """Open the incident with what started it. A resumed run that finds it open with the same trigger is a no-op."""
        trigger = recorded_form(trigger, "the trigger")
        if self._state.opened:
            if self._state.trigger != trigger:
                raise LogInvalid(f"{self.incident} is already open, with another trigger")
            return self._state
        self._append(Opened, trigger=trigger)
        return self._state

    def run_step(
        self,
        step: str,
        input: Mapping[str, Any],
        fn: Callable[[], Mapping[str, Any]],
        *,
        redo_unfinished: bool = False,
    ) -> dict[str, Any]:
        """Run `fn` as `step`, recorded as started then finished, and return its output.

        A step that already finished returns its recorded output without
        calling `fn`. A step that started and never ended raises
        `UnfinishedStep` unless `redo_unfinished` declares that running it
        again is harmless. If `fn` raises, a `failed` event records it and the
        exception propagates; a failed step runs again when called again. An
        output JSON cannot hold fails the step the same way (TypeError).
        """
        state = self._state
        if step in state.done:
            return dict(state.done[step])
        if step in state.unfinished and not redo_unfinished:
            raise UnfinishedStep(
                f"{self.incident}: {step} started (attempt {state.attempts[step]}) and never ended; "
                "it may have acted, so it is not run again unless the agent declares that harmless"
            )
        self._append(
            Started, step=step, input=recorded_form(input, f"{step}'s input"), attempt=state.attempts.get(step, 0) + 1
        )
        try:
            output = recorded_form(fn(), f"{step}'s output")
        except Exception as err:
            self._append(Failed, step=step, error=f"{type(err).__name__}: {err}")
            raise
        self._append(Finished, step=step, output=output)
        return output

    def started_input(self, step: str) -> dict[str, Any]:
        """The input of `step`'s latest `started` event: what it was about to act on. KeyError if none."""
        for event in reversed(self._events):
            if isinstance(event, Started) and event.step == step:
                return dict(event.input)
        raise KeyError(step)

    def abandon(self, step: str, reason: str) -> State:
        """Record an unfinished step as failed with `reason`, without running it again.

        For a step that may have acted and is not safe to redo: the caller has
        decided what to do instead (an agent's safe state), and the log must
        say the step ended, so the incident can close. Raises LogInvalid if
        the step is not unfinished.
        """
        if step not in self._state.unfinished:
            raise LogInvalid(f"{self.incident}: {step} is not unfinished, so it cannot be abandoned")
        self._append(Failed, step=step, error=f"abandoned: {reason}")
        return self._state

    def charge(
        self,
        model: str,
        reserved_usd: float,
        cost_usd: float,
        limit_usd: float,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cached_input_tokens: int | None = None,
    ) -> None:
        """Record one settled model call. Allowed at any point between open and close, inside a step or not."""
        self._append(
            Charged,
            model=model,
            reserved_usd=reserved_usd,
            cost_usd=cost_usd,
            limit_usd=limit_usd,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_input_tokens=cached_input_tokens,
        )

    def close(self, outcome: str) -> State:
        """Close the incident. A resumed run that finds it closed with the same outcome is a no-op."""
        if self._state.outcome is not None:
            if self._state.outcome != outcome:
                raise LogInvalid(f"{self.incident} already closed as {self._state.outcome}")
            return self._state
        if self._state.unfinished:
            raise LogInvalid(f"{self.incident} cannot close with unfinished steps: {list(self._state.unfinished)}")
        self._append(Closed, outcome=outcome)
        return self._state
