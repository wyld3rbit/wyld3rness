"""FindyFixy on call: diagnosis to requests, undo from the answer, each policy rule, the deciders and the budget."""

import json
from typing import Any

import pytest

from findyfixy.oncall.decide import ModelDecider, RunbookDecider, budgeted, history_text
from findyfixy.oncall.env import SimprodEnv, customer_counts, to_actions, undo_of
from findyfixy.oncall.rules import cap_refusal, pool_refusal, quota_refusal, rollback_refusal, rotation_refusal, rules
from wyld3rness.loop.budget import Budget, BudgetExceeded
from wyld3rness.loop.env import Action
from wyld3rness.loop.policy import Policy
from wyld3rness.loop.run import Try
from wyld3rness.model import Reply
from wyld3rness.trace.prices import ModelPrice


def test_every_typed_fix_becomes_the_request_simprod_runs_with_the_environments_amounts() -> None:
    fix = [
        {"action": "backoff_on"},
        {"action": "rate_cap", "target": "acct-0098"},
        {"action": "rollback", "target": "d-1"},
        {"action": "notify_async"},
        {"action": "rotate_credential"},
        {"action": "raise_pool"},
        {"action": "raise_quota", "target": "2"},
    ]
    assert [a.label() for a in to_actions(fix, 200.0)] == [
        "backoff(enabled=True)",
        "rate_cap(key=acct-0098, rps=10.0)",
        "rollback(deploy_id=d-1)",
        "notify_async(enabled=True)",
        "rotate_credential(credential=None)",
        "pool_size(size=32)",
        "disk_quota(shard=2, quota_gb=200.0)",
    ]


@pytest.mark.parametrize(
    ("action", "answer", "undo"),
    [
        (Action("backoff", {"enabled": True}), {"was": False}, "backoff(enabled=False)"),
        (Action("rate_cap", {"key": "k", "rps": 10.0}), {"was": None}, "rate_cap(key=k, rps=None)"),
        (Action("rollback", {"deploy_id": "d-1"}), {"deploy_id": "d-1"}, "rollforward(deploy_id=d-1)"),
        (Action("pool_size", {"size": 32}), {"was": 8}, "pool_size(size=8)"),
        (Action("disk_quota", {"shard": 2, "quota_gb": 200.0}), {"was": 100.0}, "disk_quota(shard=2, quota_gb=100.0)"),
        (Action("rotate_credential", {"credential": None}), {"was": "c-1"}, None),  # never the old secret back
        (Action("pool_size", {"size": 32}), {"size": 32}, None),  # no "was": no undo, so no retry after it
    ],
)
def test_the_undo_comes_from_the_services_own_answer(action: Action, answer: Any, undo: str | None) -> None:
    got = undo_of(action, answer)
    assert (got.label() if got else None) == undo


def test_a_request_not_carried_out_has_no_undo_and_an_unknown_action_is_never_sent() -> None:
    sent: list[str] = []

    def send(url: str, body: Any, credential: str) -> tuple[int, Any]:
        sent.append(url)
        return 403, "refused"

    env = SimprodEnv("http://edge", {}, scraper=None, send=send)  # type: ignore[arg-type]
    refused = env.apply(Action("backoff", {"enabled": True}), "tok")
    assert not refused.ok and refused.undo is None and sent == ["http://edge/gateway/actions/backoff"]
    assert not env.apply(Action("restart", {}), "tok").ok and len(sent) == 1


def test_customer_counts_split_ok_from_every_failure() -> None:
    text = 'customers_requests_total{outcome="ok"} 10\ncustomers_requests_total{outcome="timeout"} 3\n'
    text += 'customers_requests_total{outcome="shed"} 2\n'
    assert customer_counts(text) == (10.0, 5.0)


def test_each_precondition_refuses_its_bad_case_and_says_what_would_pass() -> None:
    top = {"acct-1": 40.0, "acct-2": 3.0}
    assert cap_refusal("acct-1", top, 200.0) is None
    assert "keys that qualify now: acct-1 (40.0/s)" in str(cap_refusal("acct-2", top, 200.0))
    deploys = [
        {"id": "d-1", "at": 970.0, "rolled_back": False},
        {"id": "d-0", "at": 960.0, "rolled_back": True},
        {"id": "d-old", "at": 100.0, "rolled_back": False},
    ]
    assert rollback_refusal("d-1", deploys, alert_unix=1000.0) is None
    assert "already rolled back" in str(rollback_refusal("d-0", deploys, 1000.0))
    assert "before the alert: d-1" in str(rollback_refusal("d-9", deploys, 1000.0))
    assert "made 900 s before the alert, over 600 s" in str(rollback_refusal("d-old", deploys, 1000.0))
    assert "alert's time is not known" in str(rollback_refusal("d-1", deploys, None))
    assert rotation_refusal(3.0, 10.0) is None
    assert "the credential is valid" in str(rotation_refusal(3.0, 3.0))
    assert "could not be read" in str(rotation_refusal(None, 3.0))
    assert pool_refusal(32, {"gateway_pool_size": 8.0, "gateway_pool_in_use": 8.0}) is None
    idle = {"gateway_pool_size": 8.0, "gateway_pool_in_use": 2.0}
    assert "not what is short" in str(pool_refusal(32, idle)) and "above it" in str(pool_refusal(4, idle))
    ledger = {'ledger_disk_used_ratio{shard="0"}': 1.0, 'ledger_disk_used_ratio{shard="1"}': 0.4}
    assert quota_refusal(0, ledger) is None
    assert "full now: 0" in str(quota_refusal(1, ledger)) and "does not exist" in str(quota_refusal("x", ledger))


def test_the_policy_reads_simprod_at_the_moment_it_checks() -> None:
    pages = {
        "http://e/gateway/metrics": 'gateway_top_keys_rps{key="acct-1"} 40\n'
        + "gateway_pool_size 8\ngateway_pool_in_use 8\n",
        "http://e/customers/metrics": "customers_rate 200\n",
        "http://e/ledger/metrics": 'ledger_disk_used_ratio{shard="0"} 1.0\n',
        "http://e/gateway/deploys": json.dumps({"deploys": [{"id": "d-1", "at": 100.0, "rolled_back": False}]}),
    }
    policy = Policy(rules("http://e", fetch=pages.__getitem__, alert_unix=1000.0))
    allowed = [Action("rate_cap", {"key": "acct-1", "rps": 10.0}), Action("pool_size", {"size": 32})]
    assert policy.check(allowed) == []
    refused = policy.check([Action("backoff", {"enabled": False}), Action("rollback", {"deploy_id": "d-1"})])
    assert len(refused) == 2 and "may only be turned on" in refused[0] and "made 900 s before the alert" in refused[1]
    assert policy.check([Action("restart", {})]) == ["restart: not an allowed kind of action"]


def test_try_one_asks_the_gates_question_and_a_retry_is_told_what_the_system_did() -> None:
    asked: list[str] = []

    def graph(question: str) -> dict[str, Any]:
        asked.append(question)
        return {"diagnosis": {"cause": "disk_full", "fix": [{"action": "raise_quota", "target": "0"}]}}

    decider = ModelDecider(graph, lambda: 200.0)
    first = decider.decide("THE CASE", [])
    assert asked == ["THE CASE"] and first.actions == (Action("disk_quota", {"shard": 0, "quota_gb": 200.0}),)
    tried = Try(1, first.actions, (), 0.0, "denied", reasons=("disk_quota(shard=0): shard 0 is 40% full",))
    decider.decide("THE CASE", [tried])
    assert asked[1].startswith("THE CASE\n\nEarlier tries") and "refused by the policy" in asked[1]
    assert "shard 0 is 40% full" in asked[1] and "confidence" not in history_text([tried])


def test_a_retry_is_told_which_actions_were_left_out_of_a_partly_applied_try_and_why() -> None:
    cap = Action("rate_cap", {"key": "acct-1", "rps": 10.0})
    back = Action("rollback", {"deploy_id": "d-9"})
    tried = Try(
        1, (cap,), (), 0.0, "not verified", reasons=("rollback(deploy_id=d-9): d-9 is not live",), dropped=(back,)
    )
    text = history_text([tried])
    assert "try 1: rate_cap(key=acct-1, rps=10.0): applied, but customers were still failing" in text
    assert "not applied, refused by the policy: rollback(deploy_id=d-9)" in text and "d-9 is not live" in text


def test_the_summary_names_the_settings_it_ran_under_and_what_each_try_dropped() -> None:
    from findyfixy.oncall.__main__ import summary
    from wyld3rness.loop.run import LoopConfig, Outcome

    back = Action("rollback", {"deploy_id": "d-9"})
    out = Outcome(
        "safe state", "out of time", [Try(1, (Action("backoff", {}),), (), 1.0, "not verified", dropped=(back,))]
    )
    got = summary(out, 100.0, LoopConfig(wait_s=20, hold_s=30, partial="allowed", early=False))
    assert got["partial"] == "allowed" and got["early"] is False
    assert got["tries"][0]["dropped"] == ["rollback(deploy_id=d-9)"] and got["tries"][0]["acted_at_unix"] == 101.0


def test_the_summary_carries_what_the_model_calls_cost_from_the_event_log() -> None:
    from findyfixy.oncall.__main__ import summary
    from wyld3rness.loop.run import Outcome
    from wyld3rness.record import Charged, Opened, spend

    def charged(seq: int, cost: float) -> Charged:
        return Charged(incident="I", seq=seq, at="t", model="m", reserved_usd=0.002, cost_usd=cost, limit_usd=0.005)

    # A restart's log holds the crashed run's charges too: they count, whatever this process's budget saw.
    events = [Opened(incident="I", seq=1, at="t", trigger={}), charged(2, 0.0004), charged(3, 0.0008)]
    got = summary(Outcome("resolved", "", []), 100.0, spend=spend(events))
    assert got["model_calls"] == 2 and got["limit_usd"] == 0.005 and got["spent_usd"] == 0.0012
    assert "spent_usd" not in summary(Outcome("resolved", "", []), 100.0)  # a runbook alone makes no calls


def test_the_runbook_decides_from_the_signals_with_no_model() -> None:
    signals = {"metrics": {"ledger": {'ledger_disk_used_ratio{shard="3"}': 1.0}}, "deploys": None, "errors": []}
    proposal = RunbookDecider(lambda: signals, lambda: 200.0).decide("ignored", [])
    assert proposal.actions == (Action("disk_quota", {"shard": 3, "quota_gb": 200.0}),)


def test_a_blind_runbook_proposes_nothing_and_says_no_rule_matched() -> None:
    signals = {"metrics": {"ledger": {'ledger_disk_used_ratio{shard="3"}': 1.0}}, "deploys": None, "errors": []}
    proposal = RunbookDecider(lambda: signals, lambda: 200.0, blind={"disk_full"}).decide("ignored", [])
    assert proposal.actions == () and proposal.detail == {"runbook": None, "no_proposal": "no rule matched"}


def test_the_chain_gives_the_model_the_try_the_runbook_has_no_rule_for() -> None:
    from wyld3rness.loop.run import Fallthrough

    signals = {"metrics": {"ledger": {'ledger_disk_used_ratio{shard="3"}': 1.0}}, "deploys": None, "errors": []}
    graph = {"diagnosis": {"cause": "disk_full", "fix": [{"action": "raise_quota", "target": "3"}]}}
    model = ModelDecider(lambda question: graph, lambda: 200.0)
    chain = Fallthrough(RunbookDecider(lambda: signals, lambda: 200.0, blind={"disk_full"}), model, "runbook", "model")
    proposal = chain.decide("the case", [])
    assert proposal.actions == (Action("disk_quota", {"shard": 3, "quota_gb": 200.0}),)
    assert proposal.detail["decided_by"] == "model" and proposal.detail["passed"]["decided_by"] == "runbook"


def test_runbook_blind_takes_only_known_causes() -> None:
    import argparse

    from findyfixy.oncall.__main__ import blind_kinds

    assert blind_kinds("hot_shard, retry_storm") == ("retry_storm", "hot_shard")  # the catalogue's order
    with pytest.raises(argparse.ArgumentTypeError):
        blind_kinds("hot_shard,typo")


def test_the_summary_names_the_decider_the_blind_kinds_and_who_answered_each_try() -> None:
    from findyfixy.oncall.__main__ import summary
    from wyld3rness.loop.run import Outcome

    tries = [
        Try(1, (Action("backoff", {}),), (), 1.0, "not verified", detail={"decided_by": "runbook", "runbook": None}),
        Try(2, (Action("backoff", {}),), (), 2.0, "not verified", detail={"diagnosis": {"cause": "retry_storm"}}),
    ]
    got = summary(Outcome("safe state", "out of time", tries), 0.0, None, "chain", ("hot_shard",))
    assert got["decider"] == "chain" and got["runbook_blind"] == ["hot_shard"]
    assert [t["decided_by"] for t in got["tries"]] == ["runbook", "chain"] and got["tries"][1]["cause"] == "retry_storm"


PRICE = ModelPrice("m", 0.00000005, 0.0000004, "ref", byte_level=True, cache_read_per_token=0.000000005)


def test_each_model_call_reserves_its_worst_case_first_and_settles_from_the_reply() -> None:
    budget = Budget(1.0, [PRICE])
    call = budgeted(
        lambda model, prompt, **kw: Reply("{}", input_tokens=100, output_tokens=20, cached_input_tokens=60), budget
    )
    call("m", "x" * 1000)
    assert budget.held_usd == pytest.approx(0) and budget.spent_usd == pytest.approx(40 * 5e-8 + 60 * 5e-9 + 20 * 4e-7)
    assert budget.charges[0].cached_input_tokens == 60
    with pytest.raises(BudgetExceeded):
        budgeted(lambda *a, **k: "never called", Budget(1e-9, [PRICE]))("m", "x")
