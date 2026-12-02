"""Day 8: FindyFixy's side of the cause search: its service map, what exists in an incident, and the checked answer.

    signals (metrics, deploys) ──► health_of, roots ──► map_text: the map and health, added to the case
                               └─► inventory_of: deploys, shards, keys that exist now
    Ranking (findyfixy/triage/rank.py) ──► hypotheses_of ──► check, rerank (wyld3rness/loop/search.py)
                                                          ──► Searched: every cause's checks, the pick

What lives here and what does not
    The harness's search knows no service, metric or cause. This module gives
    it FindyFixy's data: the map (data/simprod/topology.json), the inventory
    read from the same signals the case renders, and the ranking turned into
    the harness's hypotheses. It never imports the runbook or the actuator's
    rules: both read signals that name a cause, and the search must not
    (tests/test_search_isolation.py).

Why the map and health go into the prompt too
    The checks demote a cause whose service is not where the failure starts.
    Telling the model the same facts first lets it rank within the right
    service instead of being corrected after it answered.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from functools import cache
import re
from typing import Any

from pydantic import BaseModel

from findyfixy.paths import TOPOLOGY
from findyfixy.triage.diagnosis import FixAction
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
    health_of,
    parse_topology,
    rerank,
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


def map_text(health: Mapping[str, Health], root_candidates: frozenset[str], topo: Topology) -> str:
    """The map and each service's health as prompt lines. Pure."""
    calls = "; ".join(f"{s.name} calls {', '.join(s.depends_on)}" for s in topo.services.values() if s.depends_on)
    lines = [f"Service map: customers call gateway; {calls}.", "Health now (share of requests failed, mean latency):"]
    for name, h in health.items():
        if h.degraded is None:
            lines.append(f"  {name}: not read")
            continue
        errors = f"{h.error_ratio:.0%} failed" if h.error_ratio is not None else "no requests"
        latency = f"{h.latency_ms:.0f} ms" if h.latency_ms is not None else "no latency"
        lines.append(f"  {name}: {errors}, {latency}, {'degraded' if h.degraded else 'healthy'}")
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


class Searched(BaseModel):
    """The checked answer: every cause with its checks, where the failure starts, what to read, and the pick."""

    ranking: list[dict[str, Any]]
    roots: list[str]
    read: list[str]
    cause: str
    fix: list[FixAction]
    alternatives: list[list[FixAction]]  # the other causes' fixes, best first, for a retry with no model call


def search(ranking: Ranking, signals: Mapping[str, Any], *, alert_at: float | None = None) -> Searched:
    """Check every cause of `ranking` against `signals` and pick the top one. Pure apart from reading the map once."""
    topo = topology()
    root_candidates = roots(topo, health_of(signals.get("metrics") or {}, topo))
    inventory = inventory_of(signals)
    hyps = hypotheses_of(ranking)
    results = [check(h.service, h.actions, topo, root_candidates, inventory, alert_at=alert_at) for h in hyps]
    ranked = rerank(hyps, results)
    fixes: dict[str, list[FixAction]] = {h.cause: h.fix for h in ranking.hypotheses}
    order = [fixes[r.hypothesis.cause] for r in ranked]
    return Searched(
        ranking=as_record(ranked),
        roots=sorted(root_candidates),
        read=list(choose_read(ranked)),
        cause=ranked[0].hypothesis.cause,
        fix=order[0],
        alternatives=order[1:],
    )


def case_with_map(case: str, signals: Mapping[str, Any]) -> str:
    """The rendered case with the map and health after it, as the ranking prompt reads it. Pure."""
    topo = topology()
    health = health_of(signals.get("metrics") or {}, topo)
    return case + "\n" + map_text(health, roots(topo, health), topo)


def probabilities(ranking: Sequence[Mapping[str, Any]], key: str) -> dict[str, float]:
    """One ranking record's probabilities by cause: the model's (`p_model`) or after the checks (`p`). Pure."""
    return {r["cause"]: float(r[key]) for r in ranking}
