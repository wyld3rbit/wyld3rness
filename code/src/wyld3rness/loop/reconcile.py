"""Reconciliation: the loop's own record of what it sent, checked against the record of the system it acted on.

    event log (the loop writes it)              action log (each service writes its own)
    try1:act:1  started  rate_cap(key, rps)      action  rate_cap {key, rps}  credential c-7  200
    try1:act:1:undo  started  rate_cap(.., None) action  rate_cap {key, None} credential c-8  200
                         └──────── match: same action, same arguments, each record used once ───┘
    ─► unrecorded: acts the system has no record of     (the loop claims an action that did not arrive)
       unclaimed:  records no act accounts for           (something acted that the loop did not record)
       reused:     a credential id seen on two records   (a one-time pass used twice)
       refused:    records the service refused           (a pass that did not check out)

Why this is a harness control
    The event log is the loop's account of itself. A viewer, a test or an
    auditor that shows only that account repeats what the loop says. Matching
    it line by line against a log the loop cannot write is what makes the
    account checkable, and the rule is the same for every app: its environment
    supplies the system's records in this shape.

Why every started act counts, not only finished ones
    An act whose result was never recorded may still have reached the system.
    Counting it means a system record for it is matched, not reported as
    unclaimed; an act that never arrived stays unrecorded, which is what it is.

Standard library only; pure.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
from typing import Any

from wyld3rness.loop.env import Action


@dataclass(frozen=True)
class SystemRecord:
    """One action as the system that ran it recorded it."""

    action: str
    args: Mapping[str, Any]
    status: int
    credential: str = ""
    at: float = 0.0
    service: str = ""
    refused: bool = False  # the service refused the pass itself: the action never ran


@dataclass(frozen=True)
class Reconciled:
    """The outcome of matching the loop's acts against the system's records."""

    matched: list[tuple[str, SystemRecord]] = field(default_factory=list)
    unrecorded: list[str] = field(default_factory=list)
    unclaimed: list[SystemRecord] = field(default_factory=list)
    reused: list[str] = field(default_factory=list)
    refused: list[SystemRecord] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        """Every act has its record, every record its act, no pass reused or refused."""
        return not (self.unrecorded or self.unclaimed or self.reused or self.refused)


def _key(name: str, args: Mapping[str, Any]) -> str:
    """An action as one comparable string: its name and its arguments in canonical JSON. Pure."""
    return name + json.dumps(dict(args), sort_keys=True, separators=(",", ":"))


def acts_in(events: Sequence[Any]) -> list[tuple[str, Action]]:
    """Every act and undo the loop started, in order, from an incident's events. Pure.

    A step is an act when its name holds `:act:` (the loop's naming:
    `try<n>:act:<k>`, `try<n>:act:<k>:undo`, `safe:try<n>:act:<k>:undo`).
    """
    acts = []
    for event in events:
        step = getattr(event, "step", "")
        if getattr(event, "kind", "") == "started" and ":act:" in step:
            data = event.input
            acts.append((step, Action(str(data["name"]), dict(data["args"]))))
    return acts


def reconcile(acts: Sequence[tuple[str, Action]], records: Sequence[SystemRecord]) -> Reconciled:
    """Match each act to one system record with the same action and arguments, in order. Pure.

    A record whose pass the service refused is reported apart: the action
    never ran, so it never matches. Any other record matches whatever its
    status: a request the service answered with an error still arrived.
    """
    out = Reconciled()
    accepted = [r for r in records if not r.refused]
    out.refused.extend(r for r in records if r.refused)
    used = [False] * len(accepted)
    for step, action in acts:
        want = _key(action.name, action.args)
        for i, record in enumerate(accepted):
            if not used[i] and _key(record.action, record.args) == want:
                used[i] = True
                out.matched.append((step, record))
                break
        else:
            out.unrecorded.append(step)
    out.unclaimed.extend(r for i, r in enumerate(accepted) if not used[i])
    ids = [r.credential for r in records if r.credential]
    out.reused.extend(sorted({c for c in ids if ids.count(c) > 1}))
    return out
