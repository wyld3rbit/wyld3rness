"""The cause search: ranked causes checked against the live system by checks that never see a cause's name.

    hypotheses (from the app's model)   each: cause, p, the service it blames, its actions
          │
          ▼
    check(service, actions, ...)        locality  the blamed service is a root candidate on the map
          │                             target    each named target exists (a deploy is live)
          │                             timing    a named change came before the alert, inside the window
          │                             fit       each action works on the blamed service or its edge
          ▼
    order(...)                          the model's own order and probabilities; each check kept with it
          │
          ▼
    choose_read(...)                    the top cause failed a check, or the top two are within MARGIN:
                                        the services to read once before acting

What it is for
    A model asked for one cause names one, with a confidence that does not
    track being right. Asked for a few causes with probabilities, it says what
    else could be wrong, and code can test each one against what the system
    shows before anything is changed.

Why the checks never see the cause
    A check that knows the cause's name can test that cause's signature, and a
    signature test per cause is a runbook rule: on a storm no rule covers, it
    would put the missing rule back and the search would measure the runbook.
    So `check` takes only the blamed service, the named targets and the
    actions, and asks the same four questions of every hypothesis. The service
    map (`Topology`) is the app's data; this module knows no service, metric
    value or cause of any app.

Why a failed check flags the answer instead of overruling it
    Locality reads where a failure looks like it starts: the deepest degraded
    service on the map. With synchronous calls that is where it starts; with
    queues, retries and timeouts a symptom can surface in another service and
    later, so the rule can be wrong exactly when judging is hard. Overruling
    the model with it cost right answers on recorded incidents (ADR 12-01,
    Part 9). So the model's order stands, every check is kept with its reason,
    and a cause that fails one is disputed: the agent reads the services in
    question once more before it acts. The actuator's live rules still check
    every action.

What changes at scale
    Health here is one snapshot's error share and mean latency against fixed
    lines from the map. A larger system would compare each service with its
    own recent baseline and read traces for the call graph instead of a map
    kept by hand; the checks' signatures stay the same.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import math
import re
from typing import Any, Protocol

MARGIN = 0.2  # top two closer than this: one read before acting
_LABEL = re.compile(r'(\w+)="([^"]*)"')


class TopologyError(ValueError):
    """The service map is malformed. Raised before any incident is read."""


@dataclass(frozen=True)
class ServiceSpec:
    """One service on the map: what it calls, and the lines past which it counts as degraded."""

    name: str
    depends_on: tuple[str, ...]
    error_ratio_max: float
    latency_ms_max: float


@dataclass(frozen=True)
class ActionSpec:
    """Where one action works: on `service`, or on its calls to `calls`; `target` names the kind it takes."""

    service: str
    calls: str | None = None
    target: str | None = None

    def touches(self) -> frozenset[str]:
        """The services this action can change: its own, and the one it calls when it works on that edge."""
        return frozenset({self.service, *([self.calls] if self.calls else [])})


@dataclass(frozen=True)
class Topology:
    """The app's service map: services, which metric families give health, and where each action works."""

    services: Mapping[str, ServiceSpec]
    actions: Mapping[str, ActionSpec]
    requests_metric: str
    duration_metric: str
    skip_routes: frozenset[str]
    error_status_min: int = 400


def parse_topology(text: str) -> Topology:
    """Parse and check a service map (JSON). Pure. Raises `TopologyError` naming the problem."""
    try:
        data = json.loads(text)
        metrics, services, actions = data["metrics"], data["services"], data["actions"]
        specs = {
            name: ServiceSpec(
                name,
                tuple(spec.get("depends_on", ())),
                float(spec["error_ratio_max"]),
                float(spec["latency_ms_max"]),
            )
            for name, spec in services.items()
        }
        acts = {name: ActionSpec(a["service"], a.get("calls"), a.get("target")) for name, a in actions.items()}
        topo = Topology(
            specs,
            acts,
            str(metrics["requests"]),
            str(metrics["duration"]),
            frozenset(metrics.get("skip_routes", ())),
            int(metrics.get("error_status_min", 400)),
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError, AttributeError) as err:
        raise TopologyError(f"the service map is malformed: {type(err).__name__}: {err}") from None
    for spec in specs.values():
        unknown = [d for d in spec.depends_on if d not in specs]
        if unknown or spec.name in spec.depends_on:
            raise TopologyError(f"{spec.name} depends on a service not on the map, or on itself: {unknown}")
        if spec.error_ratio_max < 0 or spec.latency_ms_max <= 0:
            raise TopologyError(f"{spec.name}: health lines must be positive")
    for name, act in acts.items():
        if act.service not in specs or (act.calls is not None and act.calls not in specs[act.service].depends_on):
            raise TopologyError(f"action {name} works on a service or an edge not on the map")
    return topo


@dataclass(frozen=True)
class Health:
    """One service's health in a snapshot. `degraded` is None when its metrics were not read."""

    error_ratio: float | None
    latency_ms: float | None
    degraded: bool | None


def health_of(metrics: Mapping[str, Mapping[str, float]], topo: Topology) -> dict[str, Health]:
    """Each mapped service's error share and mean latency over its own routes, against its lines. Pure.

    Every service is read the same way, from the two metric families the map
    names (requests by route and status, duration by route), with health and
    scrape routes left out. A service whose metrics are missing is unknown,
    never healthy.
    """
    out = {}
    for name, spec in topo.services.items():
        samples = metrics.get(name)
        if not samples:
            out[name] = Health(None, None, None)
            continue
        total = errors = count = summed = 0.0
        for key, value in samples.items():
            family, labels = key.split("{", 1)[0], dict(_LABEL.findall(key))
            if labels.get("route") in topo.skip_routes:
                continue
            if family == topo.requests_metric and labels.get("status", "").isdigit():
                total += value
                errors += value if int(labels["status"]) >= topo.error_status_min else 0.0
            elif family == topo.duration_metric + "_count":
                count += value
            elif family == topo.duration_metric + "_sum":
                summed += value
        ratio = errors / total if total else None
        latency = summed / count if count else None
        degraded = (ratio is not None and ratio > spec.error_ratio_max) or (
            latency is not None and latency > spec.latency_ms_max
        )
        out[name] = Health(ratio, latency, degraded)
    return out


def failed_by_status(metrics: Mapping[str, Mapping[str, float]], topo: Topology) -> dict[str, dict[int, float]]:
    """Each mapped service's failed answers counted by status code, over its own routes. Pure.

    The same count for every service, from the requests family the map names:
    which codes a service fails with (an auth refusal, a full disk, a timeout)
    is evidence a reader can compare across services without knowing any
    cause. A service with no failed answer, or not read, gets an empty dict.
    """
    out: dict[str, dict[int, float]] = {}
    for name in topo.services:
        counts: dict[int, float] = {}
        for key, value in (metrics.get(name) or {}).items():
            family, labels = key.split("{", 1)[0], dict(_LABEL.findall(key))
            status = labels.get("status", "")
            if family != topo.requests_metric or labels.get("route") in topo.skip_routes or not status.isdigit():
                continue
            if int(status) >= topo.error_status_min and value > 0:
                counts[int(status)] = counts.get(int(status), 0.0) + value
        out[name] = dict(sorted(counts.items()))
    return out


def roots(topo: Topology, health: Mapping[str, Health]) -> frozenset[str]:
    """The root candidates: degraded services none of whose dependencies is degraded. Pure.

    A failure travels to the callers of the service that failed, so the
    deepest degraded service on a call path is where to look first. A
    dependency whose health is unknown does not rule a service out.
    """
    return frozenset(
        name
        for name, spec in topo.services.items()
        if health.get(name, Health(None, None, None)).degraded
        and not any(health.get(d, Health(None, None, None)).degraded for d in spec.depends_on)
    )


@dataclass(frozen=True)
class Change:
    """One change to the system the app can read (a deploy): its id, whether it is in force, and when it landed."""

    id: str
    live: bool
    at: float | None = None


@dataclass(frozen=True)
class Inventory:
    """What exists now, by target kind (for example "shard": {"0", "1"}), and the changes by id."""

    targets: Mapping[str, frozenset[str]]
    changes: Mapping[str, Change]


@dataclass(frozen=True)
class ActionRef:
    """One proposed action as the checks see it: its name and its target, if any."""

    name: str
    target: str | None = None


@dataclass(frozen=True)
class Hypothesis:
    """One cause the model ranks: its name (opaque here), probability, blamed service and proposed actions."""

    cause: str
    p: float
    service: str
    actions: tuple[ActionRef, ...]


@dataclass(frozen=True)
class CheckResult:
    """One check of one hypothesis: its name, whether it passed, and why, in a few words."""

    name: str
    passed: bool
    reason: str


def check(
    service: str,
    actions: Sequence[ActionRef],
    topo: Topology,
    root_candidates: frozenset[str],
    inventory: Inventory,
    *,
    alert_at: float | None = None,
    window_s: float = 600.0,
) -> tuple[CheckResult, ...]:
    """The four checks of one hypothesis: locality, target, timing, fit. Pure. It is never given the cause.

    A check that cannot judge (no degraded service to localize, no time on a
    change, no alert time) passes and says so: an unknown is not evidence
    against a cause.
    """
    if not root_candidates:
        locality = CheckResult("locality", True, "no degraded service to localize")
    elif service in root_candidates:
        locality = CheckResult("locality", True, f"{service} is a root candidate")
    else:
        locality = CheckResult("locality", False, f"root candidates are {', '.join(sorted(root_candidates))}")

    missing, early = [], []
    for act in actions:
        spec = topo.actions.get(act.name)
        if spec is None or spec.target is None:
            continue
        if act.target is None or act.target not in inventory.targets.get(spec.target, frozenset()):
            missing.append(f"{spec.target} {act.target}")
            continue
        change = inventory.changes.get(act.target)
        if change is not None and not change.live:
            missing.append(f"{spec.target} {act.target} is not in force")
        elif (
            change is not None
            and change.at is not None
            and alert_at is not None
            and not (0 <= alert_at - change.at <= window_s)
        ):
            early.append(f"{act.target} landed {alert_at - change.at:.0f} s before the alert")
    target = CheckResult(
        "target", not missing, "missing: " + "; ".join(missing) if missing else "every named target exists"
    )
    timing = CheckResult("timing", not early, "; ".join(early) if early else "no change outside the window")

    misfit = [
        act.name for act in actions if act.name not in topo.actions or service not in topo.actions[act.name].touches()
    ]
    fit = CheckResult(
        "fit",
        not misfit,
        f"{', '.join(misfit)} do not work on {service}" if misfit else f"every action works on {service}",
    )
    return (locality, target, timing, fit)


@dataclass(frozen=True)
class Ranked:
    """A hypothesis with its rescaled probability and its checks, each with its reason."""

    hypothesis: Hypothesis
    p: float
    checks: tuple[CheckResult, ...]

    def passed(self) -> bool:
        """Every check passed."""
        return all(c.passed for c in self.checks)


def normalized(ps: Sequence[float]) -> list[float]:
    """Probabilities that sum to at most 1: as given when they do, rescaled to 1 when they sum to more. Pure."""
    clean = [p if math.isfinite(p) and p > 0 else 0.0 for p in ps]
    total = sum(clean)
    return [p / total for p in clean] if total > 1 else clean


def order(hypotheses: Sequence[Hypothesis], results: Sequence[Sequence[CheckResult]]) -> list[Ranked]:
    """The hypotheses in the model's order of probability, rescaled to at most 1, each with its checks. Pure.

    The checks never move a cause: ties keep the model's order.
    """
    ps = normalized([h.p for h in hypotheses])
    ranked = [Ranked(h, p, tuple(rs)) for h, p, rs in zip(hypotheses, ps, results, strict=True)]
    return sorted(ranked, key=lambda r: -r.p)


def choose_read(ranked: Sequence[Ranked], root_candidates: frozenset[str], margin: float = MARGIN) -> tuple[str, ...]:
    """The services to read once before acting, each once, or none. Pure.

    When the top cause failed a check, its own service and the root
    candidates the map points at: the places the failure could start.
    Otherwise, when the top two are closer than `margin`, both causes'
    services. Otherwise none.
    """
    if not ranked:
        return ()
    if not ranked[0].passed():
        return tuple(dict.fromkeys([ranked[0].hypothesis.service, *sorted(root_candidates)]))
    if len(ranked) < 2 or ranked[0].p - ranked[1].p >= margin:
        return ()
    return tuple(dict.fromkeys(r.hypothesis.service for r in ranked[:2]))


def as_record(ranked: Sequence[Ranked]) -> list[dict[str, Any]]:
    """The ranking as plain data for the event log and the incident room: small, and JSON as it is."""
    return [
        {
            "cause": r.hypothesis.cause,
            "p_model": round(r.hypothesis.p, 4),
            "p": round(r.p, 4),
            "service": r.hypothesis.service,
            "actions": [a.name + (f":{a.target}" if a.target else "") for a in r.hypothesis.actions],
            "checks": [{"name": c.name, "passed": c.passed, "reason": c.reason} for c in r.checks],
        }
        for r in ranked
    ]


class CauseRanker(Protocol):
    """An app's causes ranked from an incident's signals with no model call: the port code answers first through.

    The app's code takes the top cause's usual fix as the first try, and the
    loop's customer check, not the ranker's confidence, decides whether it
    stays (ADR 12-01, Parts 10 and 11). Any trained model or ensemble with this
    method plugs in; FindyFixy's default is a logistic regression over its
    recorded incidents (findyfixy/retrieval/classify.py), wired in one place
    (findyfixy/wiring.py `cause_ranker`).
    """

    def rank(self, signals: Mapping[str, Any], exclude: str | None = None) -> list[tuple[str, float]]:
        """Every cause the ranker knows with its probability, best first.

        `exclude` is an incident the ranking must not have learned from: the
        eval passes each case's own id. A ranker trained on data that never
        held that incident may ignore it.
        """
        ...
