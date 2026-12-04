"""FindyFixy's cause search: the narrowing before the model, the per-case grammar, and numeric recall.

The rules tested: the search never imports the runbook or the actuator's rules
(both read signals that name a cause); the grammar allows only the causes the
checks let through; numeric recall holds the case's own incident out and is
not decided by the largest counter; and context recall is scored exactly.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from pydantic import ValidationError
import pytest

from findyfixy.evals.adapter import SearchGraph, recall_scores
from findyfixy.retrieval.numeric import NumericMemory, features
from findyfixy.triage.diagnosis import CAUSES, PlainAction
from findyfixy.triage.rank import RANK, RANK_PROMPT, Hypothesis, Ranking, rank_contract, rank_prompt
from findyfixy.triage.search import case_with_map, passing_causes

SRC = Path(__file__).resolve().parents[1] / "src" / "findyfixy"
HARNESS = Path(__file__).resolve().parents[3] / "src" / "wyld3rness"
FORBIDDEN = {"findyfixy.evals.diagnosis", "findyfixy.oncall.rules", "findyfixy.oncall.actuator"}


def _imports(path: Path) -> set[str]:
    """Every module a file imports, by full name."""
    tree = ast.parse(path.read_text())
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.add(node.module)
    return out


@pytest.mark.parametrize(
    "path",
    [
        SRC / "triage" / "search.py",
        SRC / "triage" / "rank.py",
        SRC / "retrieval" / "numeric.py",
        HARNESS / "loop" / "search.py",
    ],
)
def test_the_search_never_imports_a_rule_that_names_a_cause(path: Path) -> None:
    assert not _imports(path) & FORBIDDEN


def _ledger_down(deploys: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """A snapshot where the ledger fails with 507 and the gateway passes it on; nothing else is wrong."""
    return {
        "deploys": deploys or [],
        "metrics": {
            "gateway": {
                'http_requests_total{route="/pay",status="200"}': 900.0,
                'http_requests_total{route="/pay",status="502"}': 100.0,
            },
            "ledger": {
                'http_requests_total{route="/write",status="200"}': 900.0,
                'http_requests_total{route="/write",status="507"}': 100.0,
                'ledger_shard_used_ratio{shard="0"}': 0.5,
            },
            "notifications": {'http_requests_total{route="/send",status="200"}': 900.0},
        },
    }


def test_only_causes_whose_usual_fix_fits_pass() -> None:
    passing = passing_causes(_ledger_down())
    assert "slow_dependency" not in passing  # notifications is healthy: not where it starts
    assert "config_push" not in passing  # no live deploy to roll back
    assert "disk_full" in passing  # a ledger fix on a shard that exists
    assert passing == [c for c in CAUSES if c in passing]  # the catalog's order


def test_the_case_carries_failed_answers_by_status_and_the_nearest_incidents() -> None:
    near = [{"id": "inc-1", "cause": "disk_full", "fix_label": "raise_quota:0"}]
    text = case_with_map("ALERT", _ledger_down(), near)
    assert "ledger:" in text and "507 x100" in text
    assert "inc-1: cause disk_full; fixed by raise_quota:0" in text


def _one(cause: str) -> dict[str, Any]:
    return {"cause": cause, "service": "ledger", "fix": [{"action": "backoff_on"}], "probability": 0.5}


def test_the_grammar_allows_only_the_passing_causes() -> None:
    record = rank_contract(frozenset({"disk_full", "hot_shard"})).record
    assert record.model_validate({"hypotheses": [_one("disk_full"), _one("hot_shard")]}).confidence == 0.5
    with pytest.raises(ValidationError):
        record.model_validate({"hypotheses": [_one("disk_full"), _one("config_push")]})
    assert set(record.model_json_schema()["$defs"]["Hypothesis"]["properties"]["cause"]["enum"]) == {
        "disk_full",
        "hot_shard",
    }


def test_one_passing_cause_asks_for_one_hypothesis() -> None:
    contract = rank_contract(frozenset({"disk_full"}))
    assert contract.record.model_validate({"hypotheses": [_one("disk_full")]})
    assert "the one cause listed" in contract.prompt and "hot_shard" not in contract.prompt.split("action is one of")[0]


def test_a_prompt_with_no_cause_is_refused() -> None:
    with pytest.raises(ValueError):
        rank_prompt({})


def test_every_cause_or_none_is_the_full_ranking() -> None:
    assert rank_contract(frozenset()) is RANK
    assert rank_contract(frozenset(CAUSES)) is RANK
    assert rank_prompt(CAUSES) == RANK_PROMPT


def _row(i: str, cause: str, big: float, small: float) -> dict[str, Any]:
    return {"id": i, "cause": cause, "signals": {"metrics": {"s": {"big": big, "small": small, "same": 1.0}}}}


def test_numeric_recall_holds_out_the_case_and_weighs_every_metric_alike() -> None:
    rows = [_row("a", "x", 1_000, 1), _row("b", "y", 1_100, 50), _row("c", "x", 5_000, 1), _row("d", "y", 9_000, 50)]
    memory = NumericMemory(rows)
    got = memory.nearest(rows[0]["signals"], 2, exclude="a")
    assert next(r["id"] for r in got) == "c"  # same small metric; the big one's raw gap would pick b
    assert all(r["id"] != "a" for r in got)


def test_a_search_holds_out_the_incidents_twin_on_the_other_path() -> None:
    sig = {"metrics": {"g": {"x": 1.0}}}
    rows = [{"id": i, "signals": sig} for i in ("SIM-s1-00", "SIM-s1-00-queue", "SIM-s1-01")]
    got = NumericMemory(rows).nearest(sig, 3, exclude="SIM-s1-00")
    assert [r["id"] for r in got] == ["SIM-s1-01"]


def test_a_series_over_keys_or_shards_is_compared_by_its_maximum() -> None:
    a = {"metrics": {"g": {'top{key="k1"}': 5.0, 'top{key="k2"}': 900.0}, "l": {'used{shard="3",x="y"}': 1.0}}}
    b = {"metrics": {"g": {'top{key="k9"}': 900.0}}, "deploys": [{"id": "d1"}]}
    fa, fb = features(a), features(b)
    assert fa["g|top"] == fb["g|top"]  # the busiest key, whatever its name
    assert 'l|used{x="y"}' in fa
    assert fb["deploys"] > fa["deploys"] == 0.0


def test_the_held_out_row_does_not_shape_the_scale() -> None:
    rows = [_row("a", "x", 1, 1), _row("b", "y", 1, 1), _row("c", "x", 1, 1), _row("q", "x", 1, 999)]
    memory = NumericMemory(rows)
    # Without q, "small" never varies, so it carries no weight: the order is the memory's.
    assert [r["id"] for r in memory.nearest(rows[3]["signals"], 3, exclude="q")] == ["a", "b", "c"]


def test_context_recall_scores_each_retrieval_against_the_true_cause() -> None:
    records = [
        {
            "run_error": None,
            "expected_cause": "disk_full",
            "recalled_ids": ["i1"],
            "search": {"near": [{"cause": "hot_shard"}], "passing": ["disk_full"]},
        },
        {
            "run_error": None,
            "expected_cause": "disk_full",
            "recalled_ids": ["i2"],
            "search": {"near": [{"cause": "disk_full"}], "passing": []},
        },
    ]
    got = recall_scores(records, {"i1": "disk_full", "i2": "hot_shard"})
    assert got == {"n": 2, "text": 0.5, "numbers": 0.5, "choices": 1.0}  # none passing: the model chose among all


class _Graph:
    def __init__(self) -> None:
        self.question = ""

    def invoke(self, state: Any, /) -> dict[str, Any]:
        self.question = state["question"]
        fix = [PlainAction(action="backoff_on")]
        hyps = [Hypothesis(cause="disk_full", service="ledger", fix=fix, probability=0.6)]
        hyps.append(Hypothesis(cause="retry_storm", service="ledger", fix=fix, probability=0.3))
        return {"triage": Ranking(hypotheses=hyps)}


def test_the_search_graph_records_what_passed_and_what_was_near() -> None:
    graph = _Graph()
    near = [{"id": "inc-1", "cause": "disk_full", "fix_label": "raise_quota:0"}]
    out = SearchGraph(graph, _ledger_down(), near=near, passing=["disk_full", "retry_storm"]).invoke({"question": "Q"})
    assert out["triage"].passing == ["disk_full", "retry_storm"]
    assert out["triage"].near == near  # as the model saw it, fix included
    assert "inc-1" in graph.question


def test_the_services_the_model_may_name_are_the_maps() -> None:
    from typing import get_args

    from findyfixy.gather import SERVICES
    from findyfixy.triage.rank import Service
    from findyfixy.triage.search import topology

    assert set(get_args(Service)) == set(topology().services)
    assert set(topology().services) <= set(SERVICES)  # every mapped service is gathered
