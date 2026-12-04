"""Fast tests for the diagnosis path: the contract, the recorded incidents, the golden set and the baselines.

No model, no database, no network. The golden-set tests run on the committed
data, because a label is only worth something if it matches what was recorded.
"""

import json
from typing import Any

from pydantic import ValidationError
import pytest

from findyfixy.evals.adapter import diagnosis_reading
from findyfixy.evals.baselines import Baseline, run_baseline
from findyfixy.evals.diagnosis import (
    GOLDEN_PATH,
    MAX_QUESTION_CHARS,
    PATHS,
    PER_CAUSE,
    build_golden,
    load_golden,
    nearest_neighbour,
    runbook,
    to_case,
)
from findyfixy.recorded import QUEUE_SUFFIX, from_simprod, labels, memory_row, read_recorded, render_case, storm_of
from findyfixy.triage.diagnosis import CAUSES, DIAGNOSIS, Diagnosis, fix_action, fix_label
from findyfixy.triage.graph import build_graph
from findyfixy.triage.record import ask_validated

# ---- The contract ---------------------------------------------------------------


def test_a_fix_names_its_target_exactly_when_its_action_takes_one() -> None:
    assert fix_action("rollback", " d-1 ").label() == "rollback:d-1"
    assert fix_action("backoff_on").label() == "backoff_on"
    with pytest.raises(ValidationError):
        fix_action("rate_cap")
    with pytest.raises(ValidationError, match="blank"):
        fix_action("rollback", "  ")
    with pytest.raises(ValueError, match="takes no target"):
        fix_action("raise_pool", "32")


def test_the_schema_the_grammar_is_built_from_gives_a_target_only_to_the_actions_that_take_one() -> None:
    """The model server compiles this schema into the grammar, so a reply cannot break it."""
    bad = {"cause": "pool_exhaustion", "fix": [{"action": "raise_pool", "target": "gateway"}], "confidence": 0.9}
    with pytest.raises(ValidationError, match="Extra inputs"):
        Diagnosis.model_validate(bad)
    shapes = Diagnosis.model_json_schema()["$defs"]
    plain = shapes["PlainAction"]
    assert "target" not in plain["properties"] and plain["additionalProperties"] is False
    assert shapes["TargetedAction"]["required"] == ["action", "target"]


def test_the_fix_label_ignores_order_and_counts_repeats() -> None:
    a, b = fix_action("backoff_on"), fix_action("rate_cap", "acct-1")
    assert fix_label([b, a]) == fix_label([a, b]) == "backoff_on,rate_cap:acct-1"
    assert fix_label([a, a]) != fix_label([a])


def test_a_diagnosis_is_a_known_cause_with_one_to_four_actions_and_a_bounded_confidence() -> None:
    ok = {"cause": "disk_full", "fix": [{"action": "raise_quota", "target": "3"}], "confidence": 0.9}
    assert Diagnosis.model_validate(ok).cause == "disk_full"
    for bad in ({**ok, "cause": "gremlins"}, {**ok, "fix": []}, {**ok, "confidence": 90}):
        with pytest.raises(ValidationError):
            Diagnosis.model_validate(bad)


def test_the_prompt_lists_every_cause_and_takes_the_incident() -> None:
    prompt = DIAGNOSIS.prompt.format(question="THE INCIDENT")
    assert prompt.endswith("Incident:\nTHE INCIDENT") and all(f"- {c}:" in prompt for c in CAUSES)


REPLY = json.dumps({"cause": "config_push", "fix": [{"action": "rollback", "target": "d-7"}], "confidence": 0.95})


def test_validation_and_the_graph_follow_the_contract() -> None:
    prompts: list[str] = []

    def ask(model: str, prompt: str) -> str:
        prompts.append(prompt)
        return REPLY

    got = ask_validated(ask, "m", "Q", contract=DIAGNOSIS)
    assert isinstance(got, Diagnosis) and "cause is exactly one of" in prompts[0]
    state = build_graph(ask, small_model="s", large_model="l", contract=DIAGNOSIS).invoke({"question": "Q"})
    assert state["triage"] == got and state["model_used"] == "s"  # 0.95 stays on the small model
    assert diagnosis_reading(got) == (
        "Cause config_push. Fix rollback:d-7.",
        "rollback:d-7",
        {"cause": "config_push", "fix": "rollback:d-7"},
    )


# ---- Recorded incidents -----------------------------------------------------------


def report(**incident: Any) -> dict[str, Any]:
    """A simprod incidents results file with one incident, holding only what the import reads."""
    base = {
        "id": "inc-s1-00",
        "storm": {"id": "s1-00"},
        "recorded": True,
        "cause": "hot_shard",
        "severity": "SEV2",
        "impact": {"failed_share": 0.2},
        "alert": {"t": 21.0, "after_fault_s": 1.5, "rule": "more than 5x the SLO's failures"},
        "fix": [{"path": "/gateway/actions/rate-cap", "body": {"key": "acct-9", "rps": 10}, "status": 200}],
        "signals": {
            "deploys": [],
            "metrics": {
                "gateway": {
                    'gateway_payments_total{outcome="ok"}': 900.0,
                    'gateway_payments_total{outcome="shed"}': 100.0,
                    'gateway_payments_total{outcome="timeout"}': 0.0,
                    'http_requests_total{route="/healthz",status="200"}': 5.0,
                    "gateway_notify_ms_sum": 600.0,
                    "gateway_notify_ms_count": 100.0,
                    'gateway_top_keys_rps{key="acct-9"}': 120.0,
                    'gateway_top_keys_rps{key="acct-1"}': 0.8,
                    "gateway_backoff_enabled": 1.0,
                },
                "ledger": {'ledger_disk_used_ratio{shard="0"}': 0.4},
            },
        },
        "faults_version": 4,
        "impact_version": 1,
    }
    return {"started_utc": "2026-11-28T08:08:01+00:00", "partial": False, "incidents": [{**base, **incident}]}


def test_an_incident_is_imported_with_its_typed_fix_and_unrecorded_ones_are_left_out() -> None:
    rows = from_simprod(report())
    assert rows[0]["id"] == "SIM-s1-00" and rows[0]["severity"] == "sev2" and rows[0]["date"] == "2026-11-28"
    assert labels(rows[0]) == {"cause": "hot_shard", "fix": "rate_cap:acct-9"}
    assert from_simprod(report(recorded=False)) == []
    with pytest.raises(ValueError, match="refused"):
        from_simprod(report(fix=[{"path": "/gateway/actions/rate-cap", "body": {"key": "a"}, "status": 403}]))


def test_a_queue_path_incident_has_its_own_id_and_shares_its_storm_with_its_direct_twin() -> None:
    direct, queue = from_simprod(report())[0], from_simprod({**report(), "path": "queue"})[0]
    assert (direct["path"], queue["path"]) == ("direct", "queue")
    assert queue["id"] == direct["id"] + QUEUE_SUFFIX
    assert storm_of(queue["id"]) == storm_of(direct["id"]) == direct["id"]


def test_the_case_holds_every_signal_but_noise_and_never_the_fault_time() -> None:
    text = render_case(from_simprod(report())[0])
    assert 'gateway_payments_total{outcome="shed"} 100' in text and "gateway_notify_ms_mean 6.0" in text
    assert "healthz" not in text and 'outcome="timeout"' not in text  # health routes and empty counters
    assert "1.5" not in text and "Recent deploys: none" in text  # when the fault began is the injected truth


def test_a_memory_row_is_the_case_with_its_postmortem() -> None:
    row = from_simprod(report())[0]
    mem = memory_row(row)
    assert mem["timeline"] == render_case(row) and mem["remediation"] == "rate_cap:acct-9"
    assert mem["root_cause"].startswith("hot_shard:") and "shed 100" in mem["summary"] and mem["service"] == "ledger"


# ---- The golden set -----------------------------------------------------------


@pytest.fixture(scope="module")
def recorded() -> list[dict[str, Any]]:
    return read_recorded()


def test_the_committed_golden_set_is_the_build_from_the_committed_incidents(recorded) -> None:
    assert load_golden(GOLDEN_PATH) == build_golden(recorded)


def test_every_cause_has_its_cases_on_each_path_small_incidents_among_them(recorded) -> None:
    cases = build_golden(recorded)
    for path in PATHS:
        mine = [g for g in cases if g.path == path]
        assert {c: sum(g.cause == c for g in mine) for c in CAUSES} == {c: PER_CAUSE for c in CAUSES}
    assert any(g.severity == "sev3" for g in cases)
    by_id = {r["id"]: r for r in recorded}
    for g in cases:
        assert len(g.question) <= MAX_QUESTION_CHARS and g.cause not in g.question
        assert (g.cause, g.fix) == (by_id[g.source_id]["cause"], by_id[g.source_id]["fix_label"])
        assert to_case(g).expected == {"cause": g.cause, "fix": g.fix}
        assert to_case(g).group == (g.cause if g.path == "direct" else f"{g.cause} ({g.path})")
        assert g.path == by_id[g.source_id]["path"]


def test_no_storm_is_in_the_set_twice_on_its_two_paths(recorded) -> None:
    cases = build_golden(recorded)
    assert len({storm_of(g.source_id) for g in cases}) == len(cases)


def test_an_incident_from_an_unknown_path_is_refused(recorded) -> None:
    with pytest.raises(ValueError, match="path"):
        build_golden([*recorded, {**recorded[0], "id": "SIM-x", "path": "other"}])
    with pytest.raises(ValueError, match="unknown simprod path"):
        from_simprod({**report(), "path": "other"})


def test_adding_the_queue_path_leaves_the_direct_paths_cases_as_they_were(recorded) -> None:
    direct = [r for r in recorded if r["path"] == "direct"]
    assert build_golden(recorded)[: len(CAUSES) * PER_CAUSE] == build_golden(direct)


# ---- Baselines ----------------------------------------------------------------


def test_the_runbook_reads_each_kind_from_its_signal() -> None:
    row = from_simprod(report())[0]
    assert runbook(row) == {"cause": "hot_shard", "fix": "rate_cap:acct-9"}
    row["signals"]["metrics"]["gateway"]["gateway_backoff_enabled"] = 0.0
    assert runbook(row)["cause"] == "compound"
    row["signals"]["deploys"] = [{"id": "d-1", "setting": "x", "previous": 1, "value": 2, "rolled_back": False}]
    assert runbook(row) == {"cause": "config_push", "fix": "rollback:d-1"}


def test_the_runbook_has_no_catch_all_a_storm_no_rule_reads_gets_none() -> None:
    row = from_simprod(report())[0]
    gateway = row["signals"]["metrics"]["gateway"]
    for name in [n for n in gateway if n.startswith("gateway_top_keys")]:
        gateway[name] = 1.0  # no runaway key: no rule reads a hot shard, and backoff is on
    assert runbook(row) is None
    gateway["gateway_backoff_enabled"] = 0.0
    assert runbook(row) == {"cause": "retry_storm", "fix": "backoff_on"}  # its own signal, not a default


def test_a_blinded_kind_loses_its_rule_and_falls_only_to_a_rule_that_reads_its_signals() -> None:
    row = from_simprod(report())[0]  # a hot shard: a runaway key, backoff on
    assert runbook(row, blind={"hot_shard"}) is None  # no other rule reads a runaway key with backoff on
    row["signals"]["metrics"]["gateway"]["gateway_backoff_enabled"] = 0.0  # now a compound storm
    assert runbook(row, blind={"compound"}) == {"cause": "retry_storm", "fix": "backoff_on"}  # backoff off is true
    assert runbook(row, blind={"compound", "retry_storm"}) is None


def test_the_runbook_baseline_grades_no_rule_as_a_miss_not_a_run_error() -> None:
    from datetime import UTC, datetime

    from findyfixy.evals.baselines import NO_RULE, rules

    case = to_case(load_golden(GOLDEN_PATH)[0])
    blank = {case.meta["source_id"]: {"signals": {"metrics": {}, "deploys": []}}}  # signals no rule reads
    assert rules(blank).answer(case).labels == NO_RULE
    out = run_baseline(rules(blank), [case], datetime(2026, 11, 28, tzinfo=UTC))
    overall = out["aggregates"]["overall"]
    assert overall["n_run_errors"] == 0 and overall["scores"]["cause_match"]["mean"] == 0.0


def test_the_nearest_neighbour_copies_the_closest_past_incident() -> None:
    row = from_simprod(report())[0]
    assert nearest_neighbour([row]) == labels(row) and nearest_neighbour([]) is None


def test_a_baseline_runs_through_the_harness_on_its_labels_alone() -> None:
    from datetime import UTC, datetime

    cases = [to_case(g) for g in load_golden(GOLDEN_PATH)[:5]]
    always = Baseline("always", lambda case: {"cause": "retry_storm", "fix": "backoff_on"})
    out = run_baseline(always, cases, datetime(2026, 11, 28, tzinfo=UTC))
    assert out["provenance"]["metrics"] == [] and out["aggregates"]["overall"]["scores"]["cause_match"]["mean"] == 1.0
    assert run_baseline(Baseline("none", lambda case: None), cases, datetime.now(UTC))["aggregates"]["overall"][
        "n_run_errors"
    ] == len(cases)
