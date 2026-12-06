"""Day 8: FindyFixy's side of the cause search: its service map, what exists in an incident, and the checked answer.

    signals (metrics, deploys) ──► health_of, roots, failed_by_status ──► map_text: added to the case
                               └─► inventory_of: deploys, shards, keys that exist now
                               └─► passing_causes: every cause's usual fix, checked ──► the grammar's causes
    Ranking (findyfixy/triage/rank.py) ──► hypotheses_of ──► check, order (wyld3rness/loop/search.py)
                                                          ──► Searched: every cause's checks, the pick

What lives here and what does not
    The harness's search knows no service, metric or cause. This module gives
    it FindyFixy's data: the map (data/simprod/topology.json), the inventory
    read from the same signals the case renders, and the ranking turned into
    the harness's hypotheses. It never imports the runbook or the actuator's
    rules: both read signals that name a cause, and the search must not
    (tests/test_cause_search.py, test_the_search_never_imports_a_rule_that_names_a_cause).

Why the map and health go into the prompt too
    The model judges where the failure starts; the map's rule is one input to
    that judgment, not a verdict over it (wyld3rness/loop/search.py, why a
    failed check flags). The facts go in first, so the model weighs them.

Why code narrows before the model ranks (ADR 12-01, Part 7)
    Asked to rank all eight causes, the 4B model scored below a no-model pick
    among the causes whose usual fix passes the checks (the research log,
    Day 8, step 3, part 0). So every cause's usual fix, on its usual
    service (the catalog in findyfixy/triage/diagnosis.py), is checked first,
    and the model ranks only the causes that pass; with none passing it ranks
    all eight. The checks still see a service and actions, never a cause.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from functools import cache
import re
from typing import Any

from pydantic import BaseModel

from findyfixy.paths import TOPOLOGY
from findyfixy.triage.diagnosis import CAUSE_SERVICE, CAUSES, USUAL_FIX, FixAction, fix_action, fix_label
from findyfixy.triage.rank import Ranking
from wyld3rness.loop.search import (
    ActionRef,
    Change,
    Health,
    Hypothesis,
    Inventory,
    Topology,
    as_record,
    check,
    choose_read,
    failed_by_status,
    health_of,
    order,
    parse_topology,
    roots,
)

_SHARD = re.compile(r'shard="([^"]+)"')
_KEY = re.compile(r'^gateway_top_keys_rps\{key="([^"]+)"\}$')


@cache
def topology() -> Topology:
    """FindyFixy's service map, read once per process."""
    return parse_topology(TOPOLOGY.read_text())


def inventory_of(signals: Mapping[str, Any]) -> Inventory:
    """What exists in this incident, by target kind: every deploy, every ledger shard, every top key. Pure.

    Existence only. Whether a shard is full or a key runs away is a cause's
    signature, which the checks must not read.
    """
    metrics = signals.get("metrics") or {}
    deploys = signals.get("deploys") or []
    shards = {m.group(1) for name in metrics.get("ledger", {}) for m in [_SHARD.search(name)] if m}
    keys = {m.group(1) for name in metrics.get("gateway", {}) for m in [_KEY.match(name)] if m}
    changes = {d["id"]: Change(d["id"], not d["rolled_back"], d.get("at")) for d in deploys}
    return Inventory(
        {"deploy": frozenset(changes), "shard": frozenset(shards), "key": frozenset(keys)},
        changes,
    )


def map_text(
    health: Mapping[str, Health],
    root_candidates: frozenset[str],
    topo: Topology,
    failed: Mapping[str, Mapping[int, float]] | None = None,
) -> str:
    """The map, each service's health and its failed answers by status code, as prompt lines. Pure."""
    calls = "; ".join(f"{s.name} calls {', '.join(s.depends_on)}" for s in topo.services.values() if s.depends_on)
    lines = [f"Service map: customers call gateway; {calls}.", "Health now (share of requests failed, mean latency):"]
    for name, h in health.items():
        if h.degraded is None:
            lines.append(f"  {name}: not read")
            continue
        errors = f"{h.error_ratio:.0%} failed" if h.error_ratio is not None else "no requests"
        latency = f"{h.latency_ms:.0f} ms" if h.latency_ms is not None else "no latency"
        codes = ", ".join(f"{code} x{count:g}" for code, count in (failed or {}).get(name, {}).items())
        lines.append(
            f"  {name}: {errors}, {latency}, {'degraded' if h.degraded else 'healthy'}"
            + (f"; failed answers by status: {codes}" if codes else "")
        )
    found = ", ".join(sorted(root_candidates)) or "none"
    lines.append(f"Where the failure starts (degraded, with no degraded dependency): {found}")
    return "\n".join(lines)


def hypotheses_of(ranking: Ranking) -> list[Hypothesis]:
    """The model's ranking as the harness's hypotheses. Pure."""
    return [
        Hypothesis(
            h.cause,
            h.probability,
            h.service,
            tuple(ActionRef(a.action, getattr(a, "target", None)) for a in h.fix),
        )
        for h in ranking.hypotheses
    ]


def usual_actions(cause: str, signals: Mapping[str, Any]) -> list[ActionRef]:
    """A cause's usual fix, each target the first thing of its kind that exists (a deploy only when live). Pure."""
    inventory = inventory_of(signals)
    found = {kind: sorted(names) for kind, names in inventory.targets.items()}
    found["deploy"] = sorted(c.id for c in inventory.changes.values() if c.live)
    acts = []
    for name in USUAL_FIX[cause]:
        kind = topology().actions[name].target
        names = found.get(kind, []) if kind else []
        acts.append(ActionRef(name, names[0] if names else None))
    return acts


def passing_causes(signals: Mapping[str, Any]) -> list[str]:
    """The causes whose usual fix, on their usual service, passes every check, in the catalog's order. Pure.

    The checks are the harness's own (wyld3rness/loop/search.py): they see
    each cause's service, actions and targets, never its name.
    """
    topo = topology()
    root_candidates = roots(topo, health_of(signals.get("metrics") or {}, topo))
    inventory = inventory_of(signals)
    return [
        cause
        for cause in CAUSES
        if all(
            c.passed
            for c in check(CAUSE_SERVICE[cause], usual_actions(cause, signals), topo, root_candidates, inventory)
        )
    ]


def usual_labels(cause: str, signals: Mapping[str, Any]) -> dict[str, str]:
    """A cause and its usual fix as graded labels; a target nothing names is graded as a miss. Pure.

    Targets by existence only (`usual_actions`), as the checks must read them:
    the frozen no-model baselines are graded on this. Code's own answer, which
    reads each target's signature, is findyfixy/triage/answer.py `code_fix`."""
    fix = [
        fix_action(a.name, a.target or "none") if topology().actions[a.name].target else fix_action(a.name)
        for a in usual_actions(cause, signals)
    ]
    return {"cause": cause, "fix": fix_label(fix)}


class Searched(BaseModel):
    """The checked answer: every cause with its checks, where the failure starts, what to read, and the pick."""

    ranking: list[dict[str, Any]]
    roots: list[str]
    read: list[str]
    disputed: bool = False  # the top cause failed a check: read `read` once more before acting
    cause: str
    fix: list[FixAction]
    passing: list[str] = []  # the causes the checks let through, which the model chose among (all when empty)
    near: list[dict[str, str]] = []  # the incidents nearest by numbers ({id, cause, fix_label}), as the model saw them
    first_by: str = (
        "model"  # who gave `cause` and `fix`: "model", or "classifier" when code answered first (ADR 12-01, Part 10)
    )
    classifier: list[dict[str, Any]] = []  # code's ranking ({cause, p}, best first) when it answered first
    second: dict[str, str] = {}  # the model's own answer ({cause, fix}) when code answered first: the next try's


def search(ranking: Ranking, signals: Mapping[str, Any], *, alert_at: float | None = None) -> Searched:
    """Check every cause of `ranking` against `signals`; the model's top cause is the pick, disputed when a check fails.

    Pure apart from reading the map once.
    """
    topo = topology()
    root_candidates = roots(topo, health_of(signals.get("metrics") or {}, topo))
    inventory = inventory_of(signals)
    hyps = hypotheses_of(ranking)
    results = [check(h.service, h.actions, topo, root_candidates, inventory, alert_at=alert_at) for h in hyps]
    ranked = order(hyps, results)
    fixes: dict[str, list[FixAction]] = {h.cause: h.fix for h in ranking.hypotheses}
    in_order = [fixes[r.hypothesis.cause] for r in ranked]
    return Searched(
        ranking=as_record(ranked),
        roots=sorted(root_candidates),
        read=list(choose_read(ranked, root_candidates)),
        disputed=not ranked[0].passed(),
        cause=ranked[0].hypothesis.cause,
        fix=in_order[0],
    )


def near_text(near: Sequence[Mapping[str, Any]]) -> str:
    """The past incidents nearest by their numbers, one line each with what it was and what ended it. Pure."""
    if not near:
        return ""
    lines = ["Past incidents whose metrics are closest to these (nearest first):"]
    lines.extend(f"  {row['id']}: cause {row['cause']}; fixed by {row['fix_label']}" for row in near)
    return "\n".join(lines)


def case_with_map(case: str, signals: Mapping[str, Any], near: Sequence[Mapping[str, Any]] = ()) -> str:
    """The rendered case, then the map, health and failed answers, then the incidents nearest by numbers. Pure."""
    topo = topology()
    metrics = signals.get("metrics") or {}
    health = health_of(metrics, topo)
    text = case + "\n" + map_text(health, roots(topo, health), topo, failed_by_status(metrics, topo))
    return "\n".join(part for part in (text, near_text(near)) if part)


def probabilities(ranking: Sequence[Mapping[str, Any]], key: str) -> dict[str, float]:
    """One ranking record's probabilities by cause: as the model gave them (`p_model`) or rescaled (`p`). Pure."""
    return {r["cause"]: float(r[key]) for r in ranking}
