"""Day 8: the ranked diagnosis, two or three causes with probabilities, the reply the cause search checks.

    rendered incident + service map and health + recalled past incidents
                      │
    model ──► {"hypotheses": [{"cause", "service", "fix": 1-2 actions, "probability"}, ... 2 or 3]}
                      │
    checked by code (findyfixy/triage/search.py, wyld3rness/loop/search.py) ──► the top cause and its fix

Why several causes, each with its own fix
    One cause with a confidence gives code nothing to test: the confidence did
    not track being right (Day 7). Two or three causes, each with the service
    it blames and the fix it implies, can each be checked against the live
    system, and the next one is ready when the first fix does not hold, with
    no second model call.

Why at most two actions
    The loop applies at most two actions together. The single diagnosis
    allowed four, and a proposal of four ended two Day 7 runs before any try,
    so the cap is the loop's.

Why probabilities that sum above 1 are rescaled, not refused
    The grammar cannot enforce a sum. A refusal would cost a model call for a
    reply whose ranking is still clear, so code rescales it
    (`wyld3rness.loop.search.normalized`) and the rescaled numbers are the
    ones scored.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import cache
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, create_model, model_validator

from findyfixy.triage.diagnosis import ACTIONS, CAUSES, TARGETS, Cause, FixAction, catalogue
from findyfixy.triage.record import Contract

# The services on the map (data/simprod/topology.json).
Service = Literal["gateway", "broker", "ledger", "notifications"]
MAX_FIX_ACTIONS = 2  # the loop's MAX_ACTIONS


class Hypothesis(BaseModel):
    """One cause: where the fault is, the fix if this cause is right, and how likely it is the right one."""

    model_config = ConfigDict(extra="forbid")
    cause: Cause
    service: Service = Field(description="the service where the fault is")
    fix: list[FixAction] = Field(min_length=1, max_length=MAX_FIX_ACTIONS, description="the actions that end it")
    probability: float = Field(ge=0, le=1, description="how likely this cause is the right one, from 0 to 1")


class Ranking(BaseModel):
    """Two or three different causes, most likely first."""

    model_config = ConfigDict(extra="forbid")
    hypotheses: list[Hypothesis] = Field(min_length=2, max_length=3)

    @model_validator(mode="after")
    def _distinct(self) -> Ranking:
        """A cause listed twice splits its own probability: refused, so the retry lists different causes."""
        causes = [h.cause for h in self.hypotheses]
        if len(set(causes)) != len(causes):
            raise ValueError("each cause may be listed once")
        return self

    @property
    def confidence(self) -> float:
        """The leading cause's probability, which the triage graph's router reads."""
        return max(h.probability for h in self.hypotheses)


_COUNT = {1: "the one cause listed", 2: "both causes listed, most likely first"}


def rank_prompt(causes: Mapping[str, str]) -> str:
    """The ranking prompt over `causes` (name to description), in the catalog's words. Pure.

    With every cause it is the full ranking prompt; with the few the checks
    let through it lists only those, so the model chooses among causes the
    live system has not ruled out.
    """
    if not causes:
        raise ValueError("a ranking needs at least one cause to choose from")
    many = len(causes) > 2
    asked = (
        "the two or three most likely causes, most likely first, each a different cause"
        if many
        else _COUNT[len(causes)]
    )
    return (
        "You are an on-call engineer. A payment system is failing its customers. Read the incident below: the alert, "
        "the recent deploys, every service's metrics, the service map with each service's health now, and similar "
        f"past incidents. Reply with one JSON object holding hypotheses: {asked}. For each give the cause, the "
        "service where the fault is, the fix that ends the incident if that cause is right, and its probability: "
        "how likely that cause is the right one, as a number from 0 to 1 (not a percentage). The probabilities you "
        "give add up to at most 1."
        + (
            "\n\ncause is exactly one of:\n"
            if len(causes) == len(CAUSES)
            else "\n\ncause is exactly one of these, the causes whose usual fix fits what the system shows now:\n"
        )
        + catalogue(dict(causes))
        + f"\n\nservice is one of: {', '.join(get_args(Service))}."
        + f"\n\nfix is a list of one or {MAX_FIX_ACTIONS} actions, "
        'each {{"action": ...}} or {{"action": ..., "target": ...}}. '
        "action is one of:\n"
        + catalogue(ACTIONS)
        + "\nA target is given for "
        + ", ".join(f"{a} ({t})" for a, t in TARGETS.items())
        + ", and only for those. Read targets from the metrics and the deploys."
        + "\n\nIncident:\n{question}"
    )


RANK_PROMPT = rank_prompt(CAUSES)
RANK: Contract[Ranking] = Contract(Ranking, RANK_PROMPT)


@cache
def rank_contract(causes: frozenset[str]) -> Contract[Ranking]:
    """The ranking contract over the causes in `causes` only: a grammar that cannot name another. Cached.

    The record is a `Ranking` whose cause field allows only these causes, and
    whose length allows no more hypotheses than there are causes (one cause:
    one hypothesis). Every cause, or none, gives `RANK`: with nothing ruled
    in, nothing is ruled out.
    """
    chosen = tuple(c for c in CAUSES if c in causes)
    if not chosen or len(chosen) == len(CAUSES):
        return RANK
    allowed: Any = Literal.__getitem__(chosen)  # a Literal built at run time from the passing causes
    hypothesis: Any = create_model("Hypothesis", __base__=Hypothesis, cause=(allowed, ...))
    length = Field(min_length=min(2, len(chosen)), max_length=min(3, len(chosen)))
    record = create_model("Ranking", __base__=Ranking, hypotheses=(list[hypothesis], length))
    return Contract(record, rank_prompt({c: CAUSES[c] for c in chosen}))
