"""Code's own answer (ADR 12-01, Part 10; Day 8, step 3, part 5): the classifier's top cause and its usual fix.

    the classifier's ranking ──► the top cause ──► that cause's usual fix (USUAL_FIX)
                                                     each target read from the case:
                                                     the busiest key, every fullest shard,
                                                     the latest live deploy

One function builds the answer for both the on-call decider
(findyfixy/oncall/decide.py `ClassifierDecider`) and the eval
(findyfixy/evals/adapter.py `CodeFirst`), so the gate grades exactly what a
live incident tries first.

Why this lives apart from the cause search
    The search's checks must never read a cause's signature
    (findyfixy/triage/search.py; a test forbids its imports). This answer reads
    each target's signature on purpose: it is code's own answer, not a check of
    someone else's. The key and shard readers are the policy's own
    (findyfixy/oncall/rules.py), so the answer and the rule that will check it
    read the case the same way.

Why every full shard, up to the loop's limit
    A full disk on two shards needs both raised. The offline run picked one
    shard and missed exactly those 6 cases (research log, 2026-12-05); the
    gate measures this rule. A full shard is one the policy would let a raise
    through on, so the answer and its check agree on what full means.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from findyfixy.oncall.rules import DISK_FULL, disk_used, top_keys
from findyfixy.paths import TOPOLOGY
from findyfixy.triage.diagnosis import USUAL_FIX, FixAction, fix_action
from wyld3rness.loop.run import MAX_ACTIONS
from wyld3rness.loop.search import parse_topology

RANKING_SHOWN = 3  # causes kept with their probabilities in the record, for reading, never for a decision


def case_targets(kind: str, signals: Mapping[str, Any]) -> list[str]:
    """What a fix of `kind` acts on in this case: the busiest key, the full shards, the latest live deploy. Pure.

    Shards: every one the policy counts as full (`DISK_FULL`), fullest first and
    at most the loop's `MAX_ACTIONS`; when none is that full, only the fullest.
    So a full-disk answer on an incident whose disks are not full proposes one
    raise, which the policy refuses, and the model takes the next try; raising
    every shard at an equal fill would exceed the loop's limit and stop the
    incident before the model is asked. Empty when nothing of `kind` is in the
    case. Ties go to the larger name, so the answer never depends on the order
    the metrics were read in.
    """
    metrics = signals.get("metrics") or {}
    if kind == "key":
        rps = top_keys(metrics.get("gateway") or {})
        return [max(rps, key=lambda key: (rps[key], key))] if rps else []
    if kind == "shard":
        used = disk_used(metrics.get("ledger") or {})
        by_fill = sorted(used, key=lambda shard: (used[shard], shard), reverse=True)
        full = [shard for shard in by_fill if used[shard] >= DISK_FULL][:MAX_ACTIONS]
        return sorted(full or by_fill[:1])
    if kind == "deploy":
        live = [d for d in signals.get("deploys") or [] if not d["rolled_back"]]
        return [max(live, key=lambda d: (d.get("at") or 0.0, d["id"]))["id"]] if live else []
    return []


def code_fix(cause: str, signals: Mapping[str, Any]) -> list[FixAction]:
    """`cause`'s usual fix with its targets read from the case; `none` where nothing is found. Pure.

    A target of `none` names nothing, so the policy refuses it and the next try
    is the model's, told why.
    """
    actions = parse_topology(TOPOLOGY.read_text()).actions
    fix: list[FixAction] = []
    for name in USUAL_FIX[cause]:
        kind = actions[name].target
        if not kind:
            fix.append(fix_action(name))
            continue
        fix.extend(fix_action(name, target) for target in case_targets(kind, signals) or ["none"])
    return fix


def code_answer(
    ranked: Sequence[tuple[str, float]], signals: Mapping[str, Any]
) -> tuple[str, list[FixAction], list[dict[str, Any]]]:
    """The top cause, its fix, and the first causes with their probabilities for the record. Pure apart from the map."""
    if not ranked:
        raise ValueError("code answers only with a ranking")
    cause = ranked[0][0]
    shown = [{"cause": c, "p": round(p, 4)} for c, p in ranked[:RANKING_SHOWN]]
    return cause, code_fix(cause, signals), shown
