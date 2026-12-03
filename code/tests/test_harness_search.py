"""The cause search's harness rules (wyld3rness/loop/search.py) and its scores (wyld3rness/eval/stats.py).

Each test names one rule the search depends on: the map is checked before
any incident is read, health is read the same way for every service, the
checks never need a cause's name, and a failed check flags the model's
cause without moving it. All fakes: a three-service map and hand-written snapshots.
"""

from __future__ import annotations

import json

import pytest

from wyld3rness.eval.stats import brier, context_recall, reliability, spread
from wyld3rness.loop.search import (
    ActionRef,
    Change,
    Hypothesis,
    Inventory,
    TopologyError,
    check,
    choose_read,
    failed_by_status,
    health_of,
    normalized,
    order,
    parse_topology,
    roots,
)

MAP = {
    "metrics": {"requests": "req_total", "duration": "dur_ms", "skip_routes": ["/healthz"]},
    "services": {
        "front": {"depends_on": ["store"], "error_ratio_max": 0.02, "latency_ms_max": 50},
        "store": {"depends_on": [], "error_ratio_max": 0.02, "latency_ms_max": 50},
    },
    "actions": {
        "throttle": {"service": "front", "calls": "store"},
        "undo": {"service": "front", "target": "deploy"},
        "grow": {"service": "store", "target": "shard"},
    },
}
TOPO = parse_topology(json.dumps(MAP))


def _samples(ok: float, failed: dict[int, float], route: str = "/pay") -> dict[str, float]:
    """One service's counters: ok answers, failed answers by status, and a health route that must be skipped."""
    out = {f'req_total{{route="{route}",status="200"}}': ok, 'req_total{route="/healthz",status="500"}': 99.0}
    out.update({f'req_total{{route="{route}",status="{code}"}}': n for code, n in failed.items()})
    return out


def test_a_map_naming_an_unknown_service_is_refused_before_any_incident() -> None:
    bad = {**MAP, "services": {**MAP["services"], "front": {**MAP["services"]["front"], "depends_on": ["ghost"]}}}
    with pytest.raises(TopologyError):
        parse_topology(json.dumps(bad))


def test_an_action_on_an_edge_not_on_the_map_is_refused() -> None:
    bad = {**MAP, "actions": {"throttle": {"service": "store", "calls": "front"}}}
    with pytest.raises(TopologyError):
        parse_topology(json.dumps(bad))


def test_the_root_is_the_degraded_service_with_no_degraded_dependency() -> None:
    health = health_of({"front": _samples(90, {503: 10}), "store": _samples(80, {507: 20})}, TOPO)
    assert health["store"].degraded and health["front"].degraded
    assert roots(TOPO, health) == {"store"}


def test_health_skips_health_routes_and_an_unread_service_is_unknown() -> None:
    health = health_of({"front": _samples(100, {})}, TOPO)
    assert health["front"].error_ratio == 0.0  # the /healthz 500s are not counted
    assert health["store"].degraded is None
    assert roots(TOPO, health) == frozenset()


def test_failed_answers_are_counted_by_status_the_same_way_for_every_service() -> None:
    got = failed_by_status({"front": _samples(90, {503: 4, 401: 6}), "store": _samples(50, {})}, TOPO)
    assert got == {"front": {401: 6.0, 503: 4.0}, "store": {}}


def test_checks_take_no_cause_and_pass_what_they_cannot_judge() -> None:
    inv = Inventory({"deploy": frozenset({"d1"}), "shard": frozenset({"0"})}, {"d1": Change("d1", True, 100.0)})
    results = check("store", [ActionRef("grow", "0")], TOPO, frozenset({"store"}), inv)
    assert all(c.passed for c in results)
    unlocalized = check("front", [ActionRef("throttle")], TOPO, frozenset(), inv)
    assert unlocalized[0].passed and "no degraded service" in unlocalized[0].reason


def test_each_check_fails_on_its_own_evidence() -> None:
    inv = Inventory({"deploy": frozenset({"d1"}), "shard": frozenset({"0"})}, {"d1": Change("d1", False, 100.0)})
    loc, target, _timing, fit = check(
        "front", [ActionRef("undo", "d1"), ActionRef("grow", "9")], TOPO, frozenset({"store"}), inv
    )
    assert not loc.passed  # front is not a root candidate
    assert not target.passed and "not in force" in target.reason and "shard 9" in target.reason
    assert not fit.passed  # grow works on store, not front


def test_a_change_outside_the_window_fails_timing() -> None:
    inv = Inventory({"deploy": frozenset({"d1"})}, {"d1": Change("d1", True, 0.0)})
    results = check("front", [ActionRef("undo", "d1")], TOPO, frozenset(), inv, alert_at=1000.0, window_s=600.0)
    assert not results[2].passed


def test_a_failed_check_flags_the_top_cause_and_never_moves_it() -> None:
    hyps = [Hypothesis("a", 0.6, "front", ()), Hypothesis("b", 0.3, "store", ())]
    failing = check("front", [], TOPO, frozenset({"store"}), Inventory({}, {}))
    passing = check("store", [], TOPO, frozenset({"store"}), Inventory({}, {}))
    ranked = order(hyps, [failing, passing])
    assert [r.hypothesis.cause for r in ranked] == ["a", "b"]  # the model's order stands
    assert not ranked[0].passed()
    assert choose_read(ranked, frozenset({"store"})) == ("front", "store")  # read both places it could start


def test_probabilities_above_one_are_rescaled_and_bad_values_zeroed() -> None:
    assert normalized([0.8, 0.8]) == [0.5, 0.5]
    assert normalized([0.3, float("nan"), -1.0]) == [0.3, 0.0, 0.0]


def test_a_close_top_two_asks_for_one_read_of_both_services() -> None:
    hyps = [Hypothesis("a", 0.45, "front", ()), Hypothesis("b", 0.4, "store", ())]
    none_failed = check("front", [], TOPO, frozenset(), Inventory({}, {}))
    assert choose_read(order(hyps, [none_failed, none_failed]), frozenset()) == ("front", "store")
    clear = [Hypothesis("a", 0.8, "front", ()), Hypothesis("b", 0.1, "store", ())]
    assert choose_read(order(clear, [none_failed, none_failed]), frozenset()) == ()


def test_unnamed_mass_is_spread_and_brier_bounds_hold() -> None:
    labels = ["a", "b", "c", "d"]
    assert spread({"a": 0.5}, labels) == {
        "a": 0.5,
        "b": pytest.approx(1 / 6),
        "c": pytest.approx(1 / 6),
        "d": pytest.approx(1 / 6),
    }
    assert brier({"a": 1.0}, "a", labels) == 0.0
    assert brier({"b": 1.0}, "a", labels) == 2.0
    assert brier({}, "a", labels) == pytest.approx(0.75)  # a uniform guess: 1 - 1/n


def test_reliability_bins_put_each_point_once() -> None:
    bins = reliability([(0.65, True), (0.65, False), (1.0, True)])
    assert sum(b["n"] for b in bins) == 3


def test_context_recall_is_exact_and_none_without_rows() -> None:
    assert context_recall([(["a", "b"], "a"), (["c"], "a")]) == 0.5
    assert context_recall([]) is None
