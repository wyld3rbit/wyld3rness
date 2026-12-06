"""Code answers first (ADR 12-01, Part 10): the classifier, code's fix, the decider and the eval's order.

The rules tested: the classifier never answers a recorded case with a fit
that saw its storm; code's fix reads each target from the case (the busiest
key, the full shards within the loop's limit, the latest live deploy) and
names `none` when nothing is there; the decider answers the first try and the model every try
after, told what code tried; and the eval grades code's answer while keeping
the model's beside it.
"""

from __future__ import annotations

from typing import Any

import pytest

from findyfixy.evals.adapter import CodeFirst
from findyfixy.oncall.decide import ClassifierDecider, ModelDecider
from findyfixy.recorded import QUEUE_SUFFIX
from findyfixy.retrieval.classify import CauseClassifier
from findyfixy.triage.answer import case_targets, code_fix
from findyfixy.triage.diagnosis import fix_label
from findyfixy.triage.search import Searched
from findyfixy.wiring import cause_ranker
from wyld3rness.loop.env import Action
from wyld3rness.loop.run import Fallthrough, Try
from wyld3rness.loop.search import CauseRanker


def _disk(full: dict[str, float]) -> dict[str, Any]:
    """Signals with the given disk ratios per shard and two keys, one busy."""
    ledger = {f'ledger_disk_used_ratio{{shard="{s}"}}': v for s, v in full.items()}
    gateway = {'gateway_top_keys_rps{key="acct-1"}': 0.7, 'gateway_top_keys_rps{key="acct-2"}': 119.3}
    return {"metrics": {"ledger": ledger, "gateway": gateway}, "deploys": []}


def _rows() -> list[dict[str, Any]]:
    """Six incidents of two kinds, two storms each, with one series that tells the kinds apart."""
    rows = []
    for n, (cause, value) in enumerate([("disk_full", 900.0), ("retry_storm", 3.0)] * 3):
        signals = {"metrics": {"ledger": {"x_total": value + n}}, "deploys": []}
        rows.append({"id": f"SIM-s1-{n:02d}", "cause": cause, "signals": signals})
    return rows


def test_the_classifier_ranks_every_cause_best_first() -> None:
    ranked = CauseClassifier(_rows()).rank({"metrics": {"ledger": {"x_total": 905.0}}, "deploys": []})
    assert [c for c, _ in ranked] == ["disk_full", "retry_storm"]
    assert abs(sum(p for _, p in ranked) - 1.0) < 1e-9


def test_the_classifier_leaves_out_the_cases_own_storm_on_both_paths() -> None:
    rows = _rows()
    lone = {"metrics": {"ledger": {"x_total": 50.0}}, "deploys": []}
    rows.append({"id": "SIM-s9-00", "cause": "hot_shard", "signals": lone})
    rows.append({"id": "SIM-s9-00" + QUEUE_SUFFIX, "cause": "hot_shard", "signals": lone})  # its queue twin
    clf = CauseClassifier(rows)
    assert "hot_shard" in {c for c, _ in clf.rank(lone)}
    held_out = {c for c, _ in clf.rank(lone, exclude="SIM-s9-00" + QUEUE_SUFFIX)}
    assert held_out == {"disk_full", "retry_storm"}  # neither path's row was learned from


def test_a_classifier_with_nothing_to_learn_from_is_refused() -> None:
    with pytest.raises(ValueError, match="recorded incidents"):
        CauseClassifier([])


def test_code_reads_the_busiest_key_the_full_shards_and_the_latest_live_deploy() -> None:
    signals = _disk({"0": 1.0, "1": 0.4, "2": 0.95})
    signals["deploys"] = [
        {"id": "d-old", "at": 1.0, "rolled_back": False},
        {"id": "d-new", "at": 2.0, "rolled_back": False},
        {"id": "d-newest", "at": 3.0, "rolled_back": True},
    ]
    assert case_targets("key", signals) == ["acct-2"]
    assert case_targets("shard", signals) == ["0", "2"]
    assert case_targets("deploy", signals) == ["d-new"]


def test_codes_fix_raises_every_full_shard_and_names_none_when_nothing_is_there() -> None:
    assert fix_label(code_fix("disk_full", _disk({"0": 1.0, "1": 1.0, "2": 0.4}))) == "raise_quota:0,raise_quota:1"
    assert fix_label(code_fix("compound", _disk({"0": 0.4}))) == "backoff_on,rate_cap:acct-2"
    assert fix_label(code_fix("config_push", _disk({"0": 0.4}))) == "rollback:none"
    assert fix_label(code_fix("pool_exhaustion", _disk({}))) == "raise_pool"


class _Ranked:
    """A classifier stand-in that always ranks the same."""

    def __init__(self, ranked: list[tuple[str, float]]) -> None:
        self.ranked, self.calls = ranked, 0

    def rank(self, signals: Any, exclude: str | None = None) -> list[tuple[str, float]]:
        self.calls += 1
        return self.ranked


def test_the_decider_proposes_codes_fix_and_keeps_its_ranking_for_the_record() -> None:
    signals = _disk({"0": 0.4, "3": 1.0})
    decider = ClassifierDecider(lambda: signals, lambda: 200.0, _Ranked([("disk_full", 1.0), ("hot_shard", 0.0)]))
    proposal = decider.decide("the case", [])
    assert proposal.actions == (Action("disk_quota", {"shard": 3, "quota_gb": 200.0}),)
    assert proposal.detail["classifier"]["fix"] == "raise_quota:3"
    assert proposal.detail["classifier"]["ranking"][0] == {"cause": "disk_full", "p": 1.0}


def test_code_answers_the_first_try_and_the_model_every_try_after_told_what_code_tried() -> None:
    asked: list[str] = []
    graph = {"diagnosis": {"cause": "slow_dependency", "fix": [{"action": "notify_async"}]}}
    model = ModelDecider(lambda question: asked.append(question) or graph, lambda: 200.0)
    ranked = _Ranked([("disk_full", 1.0)])
    code = ClassifierDecider(lambda: _disk({"3": 1.0}), lambda: 200.0, ranked)
    order = Fallthrough(code, model, "classifier", "model")

    first = order.decide("the case", [])
    assert first.detail["decided_by"] == "classifier" and not asked

    tried = Try(1, first.actions, (), 0.0, "not verified")
    second = order.decide("the case", [tried])
    assert second.detail["decided_by"] == "model" and ranked.calls == 1
    assert second.actions == (Action("notify_async", {"enabled": True}),)
    assert "disk_quota" in asked[0] and "customers were still failing" in asked[0]


class _Graph:
    """The model's search stand-in: always the same checked answer."""

    def invoke(self, state: Any, /) -> dict[str, Any]:
        searched = Searched(ranking=[], roots=[], read=[], cause="pool_exhaustion", fix=code_fix("pool_exhaustion", {}))
        return {**state, "triage": searched}


def test_a_full_disk_answer_never_exceeds_the_loops_action_limit() -> None:
    # equal fill under the policy's line (every recorded incident that is not a full disk): one shard, refused next
    assert case_targets("shard", _disk({"0": 0.4, "1": 0.4, "2": 0.4, "3": 0.4})) == ["3"]
    # three full shards: the two fullest, so the loop still gets a decision it accepts
    assert case_targets("shard", _disk({"0": 0.97, "1": 1.0, "2": 0.4, "3": 0.99})) == ["1", "3"]


class _Failing:
    """A model's search that fails, as a run error does."""

    def invoke(self, state: Any, /) -> dict[str, Any]:
        raise RuntimeError("the model did not answer")


def test_the_eval_keeps_codes_answer_when_the_models_run_fails() -> None:
    out = CodeFirst(_Failing(), _disk({"1": 1.0}), [("disk_full", 1.0)]).invoke({"question": "q"})
    assert out["triage"].cause == "disk_full" and fix_label(out["triage"].fix) == "raise_quota:1"
    assert out["triage"].second == {"error": "RuntimeError: the model did not answer"}


def test_the_eval_grades_codes_answer_and_keeps_the_models_as_the_second() -> None:
    out = CodeFirst(_Graph(), _disk({"1": 1.0}), [("disk_full", 0.99), ("hot_shard", 0.01)]).invoke({"question": "q"})
    searched = out["triage"]
    assert searched.cause == "disk_full" and fix_label(searched.fix) == "raise_quota:1"
    assert searched.first_by == "classifier"
    assert searched.second == {"cause": "pool_exhaustion", "fix": "raise_pool"}
    assert searched.classifier[0] == {"cause": "disk_full", "p": 0.99}


def test_code_cannot_answer_first_without_a_ranking() -> None:
    with pytest.raises(ValueError, match="ranking"):
        CodeFirst(_Graph(), {}, []).invoke({"question": "q"})


def test_any_ranker_with_the_harness_s_method_plugs_into_code_s_first_answer() -> None:
    ranker: CauseRanker = _Ranked([("config_push", 0.6), ("disk_full", 0.4)])  # an adopter's model, say
    signals = _disk({"0": 0.4})
    signals["deploys"] = [{"id": "d-7", "at": 1.0, "rolled_back": False}]
    proposal = ClassifierDecider(lambda: signals, lambda: 200.0, ranker).decide("the case", [])
    assert proposal.actions == (Action("rollback", {"deploy_id": "d-7"}),)


def test_the_default_ranker_leaves_its_blind_kinds_out_of_training() -> None:
    known = {c for c, _ in cause_ranker().rank(_disk({"0": 1.0}))}
    unseen = {c for c, _ in cause_ranker(("disk_full", "hot_shard")).rank(_disk({"0": 1.0}))}
    assert {"disk_full", "hot_shard"} <= known and unseen == known - {"disk_full", "hot_shard"}
