"""Day 7: the diagnosis, FindyFixy's answer as the eval gate grades it: the cause and the fix.

    rendered incident (alert, metrics, deploys) + recalled past incidents
                      │
    model ──► {"cause": one of CAUSES,
               "fix": [{"action": one of ACTIONS, "target": ...}, ...],
               "confidence": 0..1}
                      │
    labels:   cause = "config_push"      fix = "rollback:d-s23-03"   (exact match)

Why a closed set and typed actions, not prose
    The model makes two decisions in an incident: what is wrong and what to do
    (the incident flow, docs/design.md). Both are graded against what simprod
    measured: the injected kind is the cause, and the actions that ended the
    storm are the fix. A closed set is graded by exact match, so the grade is
    deterministic and no model judge is needed. A free-text "next action"
    could only be graded by a judge, which is close to repeatable, not
    guaranteed.

Why the fix carries its target
    The kind of fix follows from the cause (a full disk is fixed by raising a
    quota), so a lookup of a similar past incident gets it right. The target
    does not: which key is running away, which deploy was bad, which shards are
    full differs in every incident and must be read from the signals. The
    target is where reading the incident shows, so the label includes it.

Why severity is not here
    The harness computes it from what customers lost (wyld3rness/loop/impact.py).
    A label the data determines is computed, never asked of a model.

What changes at scale
    A real system has more causes than eight, and some incidents have none on
    the list. A later step adds an "other" cause that hands off to a person;
    until then a cause outside the set is graded wrong, as it should be.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from findyfixy.triage.record import CONFIDENCE_RULE, Contract

Cause = Literal[
    "retry_storm",
    "hot_shard",
    "compound",
    "config_push",
    "slow_dependency",
    "expired_credential",
    "pool_exhaustion",
    "disk_full",
]
TargetedName = Literal["rate_cap", "rollback", "raise_quota"]
PlainName = Literal["backoff_on", "notify_async", "rotate_credential", "raise_pool"]
# What each action's target is, for the actions that have one. The others take none.
TARGETS: dict[str, str] = {
    "rate_cap": "the account key to cap",
    "rollback": "the deploy id to roll back",
    "raise_quota": "the ledger shard number",
}
# The causes, in the words the prompt uses. What each fault is, never how to spot it.
CAUSES: dict[str, str] = {
    "retry_storm": "the ledger slowed for a while and immediate retries keep it overloaded after it recovered",
    "hot_shard": "one client sends far more than its share to one key, overloading that key's ledger shard",
    "compound": "a hot shard on a gateway that retries at once, so the shard's own customers' retries add to it",
    "config_push": "a deploy changed a gateway setting to a value that breaks payments",
    "slow_dependency": "a dependency the payment waits on answers slowly",
    "expired_credential": "the credential the gateway presents to the ledger has expired",
    "pool_exhaustion": "the gateway's connections to the ledger are used up",
    "disk_full": "a ledger shard's disk is full",
}
ACTIONS: dict[str, str] = {
    "backoff_on": "turn on the gateway's retry backoff",
    "rate_cap": "cap one account key's request rate",
    "rollback": "roll back one deploy",
    "notify_async": "queue notifications instead of waiting on them",
    "rotate_credential": "issue the gateway a new ledger credential",
    "raise_pool": "raise the gateway's ledger connection pool",
    "raise_quota": "raise one ledger shard's disk quota",
}
# The cause catalog's other two columns, one copy for every reader (the memory, the cause
# search, the no-model baselines). Where each cause's fault sits, as a responder files it:
CAUSE_SERVICE: dict[str, str] = {
    "retry_storm": "ledger",
    "hot_shard": "ledger",
    "compound": "ledger",
    "config_push": "gateway",
    "slow_dependency": "notifications",
    "expired_credential": "ledger",
    "pool_exhaustion": "gateway",
    "disk_full": "ledger",
}
# and each cause's usual fix, as its actions: what a responder tries first for it. Neither
# column says how to spot a cause; the search's checks test only where a fix would work.
USUAL_FIX: dict[str, tuple[str, ...]] = {
    "retry_storm": ("backoff_on",),
    "hot_shard": ("rate_cap",),
    "compound": ("rate_cap", "backoff_on"),
    "config_push": ("rollback",),
    "slow_dependency": ("notify_async",),
    "expired_credential": ("rotate_credential",),
    "pool_exhaustion": ("raise_pool",),
    "disk_full": ("raise_quota",),
}


class TargetedAction(BaseModel):
    """An action that acts on one thing: the key to cap, the deploy to roll back, the shard to raise."""

    model_config = ConfigDict(extra="forbid")
    action: TargetedName
    target: str = Field(min_length=1, description="the key, deploy id or shard number the action acts on")

    @field_validator("target")
    @classmethod
    def _not_blank(cls, target: str) -> str:
        """A blank target names nothing: the action could not be carried out."""
        if not target.strip():
            raise ValueError("the target is blank")
        return target.strip()

    def label(self) -> str:
        """`action:target`, the form the label is built from."""
        return f"{self.action}:{self.target}"


class PlainAction(BaseModel):
    """An action on the gateway as a whole. It has no target field, so the grammar cannot put one in."""

    model_config = ConfigDict(extra="forbid")
    action: PlainName

    def label(self) -> str:
        """`action`, the form the label is built from."""
        return self.action


# One fix action, told apart by its name. Two shapes rather than one with an
# optional target: the JSON Schema then says which actions take a target, the
# model server compiles that into the grammar, and a reply cannot give
# `raise_pool` a target or `rollback` none. The first contract had one shape,
# and the answering model filled the target of every action ("gateway"), so
# right diagnoses failed validation (research log, Day 7 step 2).
FixAction = Annotated[TargetedAction | PlainAction, Field(discriminator="action")]


def fix_action(action: str, target: str | None = None) -> TargetedAction | PlainAction:
    """Build one fix action from its name and, for a targeted one, its target. Raises on a mismatch."""
    if action in TARGETS:
        return TargetedAction.model_validate({"action": action, "target": target})
    if target is not None:
        raise ValueError(f"{action} takes no target")
    return PlainAction.model_validate({"action": action})


class Diagnosis(BaseModel):
    """The cause and the fix. Every field is checked here, after the grammar (see record.py)."""

    cause: Cause
    fix: list[FixAction] = Field(min_length=1, max_length=4, description="the actions that end the incident")
    confidence: float = Field(ge=0, le=1, description="How sure you are the diagnosis is correct, from 0 to 1.")


def fix_label(actions: Sequence[TargetedAction | PlainAction]) -> str:
    """The fix as one comparable string: each action's label, sorted, joined by commas. Pure.

    Sorted, so the order the model lists actions in does not matter; a
    duplicate counts, so a repeated action is not the same fix.
    """
    return ",".join(sorted(a.label() for a in actions))


def catalogue(entries: dict[str, str]) -> str:
    """A prompt list: one `- name: text` line per entry, in order. Pure."""
    return "\n".join(f"- {name}: {text}" for name, text in entries.items())


PROMPT = (
    "You are an on-call engineer. A payment system is failing its customers. Read the incident below: the alert, "
    "every service's metrics and the recent deploys. Reply with one JSON object: cause, fix, and "
    + CONFIDENCE_RULE
    + ".\n\ncause is exactly one of:\n"
    + catalogue(CAUSES)
    + "\n\nfix is a list of the actions that end the incident, "
    'each {{"action": ...}} or {{"action": ..., "target": ...}}. '
    "action is one of:\n"
    + catalogue(ACTIONS)
    + "\nA target is given for "
    + ", ".join(f"{a} ({t})" for a, t in TARGETS.items())
    + ", and only for those. Read targets from the metrics and the deploys."
    + "\n\nIncident:\n{question}"
)

DIAGNOSIS: Contract[Diagnosis] = Contract(Diagnosis, PROMPT)
