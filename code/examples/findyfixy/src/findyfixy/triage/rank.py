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

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from findyfixy.triage.diagnosis import ACTIONS, CAUSES, TARGETS, Cause, FixAction, catalogue
from findyfixy.triage.record import Contract

Service = Literal["gateway", "ledger", "notifications"]  # the services on the map (data/simprod/topology.json)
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


RANK_PROMPT = (
    "You are an on-call engineer. A payment system is failing its customers. Read the incident below: the alert, "
    "the recent deploys, every service's metrics, the service map with each service's health now, and similar "
    "past incidents. Reply with one JSON object holding hypotheses: the two or three most likely causes, most "
    "likely first, each a different cause. For each give the cause, the service where the fault is, the fix that "
    "ends the incident if that cause is right, and its probability: how likely that cause is the right one, as a "
    "number from 0 to 1 (not a percentage). The probabilities you give add up to at most 1."
    "\n\ncause is exactly one of:\n"
    + catalogue(CAUSES)
    + "\n\nservice is one of: gateway, ledger, notifications."
    + f"\n\nfix is a list of one or {MAX_FIX_ACTIONS} actions, "
    'each {{"action": ...}} or {{"action": ..., "target": ...}}. '
    "action is one of:\n"
    + catalogue(ACTIONS)
    + "\nA target is given for "
    + ", ".join(f"{a} ({t})" for a, t in TARGETS.items())
    + ", and only for those. Read targets from the metrics and the deploys."
    + "\n\nIncident:\n{question}"
)

RANK: Contract[Ranking] = Contract(Ranking, RANK_PROMPT)
