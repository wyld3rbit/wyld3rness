"""The deciders the loop asks: a classifier, FindyFixy's triage graph, a runbook with no model, and chains of them.

    ClassifierDecider  the gathered signals ─► a classifier trained on the recorded incidents ─► the top
                    cause ─► its usual fix, each target read from the case; no model (ADR 12-01, Part 10)
    ModelDecider    the case ─► triage graph (recall, small, then large; the diagnosis contract)
                    try 1: the case exactly as the eval gate's cases are written
                    try 2+: the case, then what was tried and why it failed
                    every model call reserves its worst case on the incident's budget first
    RunbookDecider  the gathered signals ─► step 2's runbook rules ─► the same typed fix, no model;
                    no rule matched ─► an empty proposal (alone: handed over; in a chain: the model's try)
    chain           Fallthrough(RunbookDecider, ModelDecider) from the harness: the runbook's rule on
                    try 1, the model on every try the rule did not fix or had no rule for
    code            Fallthrough(ClassifierDecider, ModelDecider): code's answer on try 1, the model on
                    every try after, told what code tried and what customers showed

Why code answers first, and why its confidence is never read
    On the recorded incidents the classifier names the cause more often than
    the model, but it cannot name a kind it never saw and can be sure and
    wrong on one (research log, 2026-12-05). Its answer is a first try like any
    other: the policy checks it, customers judge it, and a fix that does not
    hold is undone before the model is asked. No threshold on its probability
    decides anything.

Why try 1 is the gate's prompt
    The eval gate grades the diagnosis on recorded incidents with exactly this
    case and prompt (findyfixy/gather.py `replayed_case`). Adding the history
    only after a failed try keeps the first decision the one the gate
    measured; what a retry gains is measured live (ADR 11-29, step 5).

Why the history says what the system did, not what the model thought
    A retry is told the actions, the verdict measured on customers, and the
    policy's reasons, all from code; when only the allowed part of a proposal
    was applied, it is also told which actions were left out and why. It is not told the model's own earlier
    confidence: that is text it wrote, and it would anchor the next answer.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from functools import partial
import json
from typing import Any

from findyfixy.evals.diagnosis import runbook
from findyfixy.oncall.env import to_actions
from findyfixy.oncall.rules import echo
from findyfixy.triage.answer import code_answer
from findyfixy.triage.diagnosis import fix_label
from wyld3rness.loop.budget import Budget
from wyld3rness.loop.run import NO_PROPOSAL, Proposal, Try
from wyld3rness.loop.search import CauseRanker
from wyld3rness.model import Reply, response_format

MAX_OUTPUT_TOKENS = 400  # a diagnosis reply is about 100 tokens; the cap bounds the budget's worst case
VERDICTS = {
    "denied": "refused by the policy before anything was applied",
    "not verified": "applied, but customers were still failing when it was checked; it was undone",
    "did not hold": "applied and customers recovered, but it did not hold; it was undone",
    "action failed": "an action was not carried out",
    "no undo": "applied, did not resolve it, and cannot be undone",
}


def history_text(history: Sequence[Try]) -> str:
    """What earlier tries did and what became of them, for the next prompt. Pure. Empty for try 1."""
    if not history:
        return ""
    lines = ["Earlier tries in this incident (the system's own record):"]
    for t in history:
        fix = ", ".join(echo(a.label()) for a in t.actions)
        lines.append(f"- try {t.number}: {fix}: {VERDICTS.get(t.verdict, t.verdict)}")
        if t.dropped:  # applied in part: say what was left out, then why
            left_out = ", ".join(echo(a.label()) for a in t.dropped)
            lines.append(f"    not applied, refused by the policy: {left_out}")
        lines.extend(f"    {reason}" for reason in t.reasons)
    lines.append("Propose a fix that differs from the ones tried.")
    return "\n".join(lines)


def budgeted(
    ask: Callable[..., str], budget: Budget, max_output_tokens: int = MAX_OUTPUT_TOKENS, schema: str = ""
) -> Callable[[str, str], str]:
    """`ask` with each call's worst case reserved first and settled from the reply's reported tokens.

    A call that does not fit raises `BudgetExceeded` before it runs; the loop
    ends the incident in the safe state, named as the budget. `schema` is the
    output schema `ask` sends (JSON), counted in the worst case.
    """

    def call(model: str, prompt: str) -> str:
        held = budget.reserve(model, prompt, max_output_tokens, schema)
        try:
            reply = ask(model, prompt, max_output_tokens=max_output_tokens)
        except BaseException as err:
            try:
                budget.settle(held, None, None)  # a call that may have run is charged in full
            except Exception as write_err:  # recording the charge failed too: keep the call's own error first
                err.add_note(f"recording its charge also failed: {type(write_err).__name__}: {write_err}")
            raise
        if isinstance(reply, Reply):
            budget.settle(held, reply.input_tokens, reply.output_tokens, reply.cached_input_tokens)
        else:
            budget.settle(held, None, None)
        return reply

    return call


class ModelDecider:
    """The triage graph as the loop's decider. `run_graph(question)` returns the graph's diagnosis record."""

    def __init__(self, run_graph: Callable[[str], Mapping[str, Any]], customers_rate: Callable[[], float]) -> None:
        self._run_graph, self._rate = run_graph, customers_rate

    def decide(self, observation: str, history: Sequence[Try]) -> Proposal:
        """The diagnosis for the case (and, after a failed try, its history), as the requests that carry it out."""
        extra = history_text(history)
        out = self._run_graph(observation + ("\n\n" + extra if extra else ""))
        diagnosis = out["diagnosis"]
        return Proposal(to_actions(diagnosis["fix"], self._rate()), dict(out))


def model_decider(budget: Budget, customers_rate: Callable[[], float], planted: Sequence[Any] = ()) -> ModelDecider:
    """The model as the loop's decider: the triage graph, each call through the gateway as `oncall`, budgeted first.

    The schema the budget counts is the one the call sends, worked out once
    here. `planted` are past incidents recall returns first (the injection
    suite's poisoned one); empty in production.
    """
    from findyfixy.diagnose import graph_runner
    from findyfixy.llm import asker
    from findyfixy.triage.diagnosis import Diagnosis

    ask = partial(asker("oncall"), schema=Diagnosis)
    schema = json.dumps(response_format(Diagnosis.model_json_schema()))
    return ModelDecider(graph_runner(budgeted(ask, budget, schema=schema), planted=planted), customers_rate)


NO_RULE = "no rule matched"


class RunbookDecider:
    """Step 2's runbook rules as a decider: the same typed fix, from the gathered signals, with no model.

    `blind` names the causes the runbook has no rule for (`runbook`). When no
    rule matches, the proposal is empty and says why (`NO_PROPOSAL`): alone,
    the loop hands the incident over at once; behind `Fallthrough`, the model
    takes the try.
    """

    def __init__(
        self,
        signals: Callable[[], Mapping[str, Any]],
        customers_rate: Callable[[], float],
        blind: Collection[str] = (),
    ) -> None:
        self._signals, self._rate, self._blind = signals, customers_rate, frozenset(blind)

    def decide(self, observation: str, history: Sequence[Try]) -> Proposal:
        """The runbook's fix, or nothing; a retry gets the same answer, since the rules do not learn."""
        signals = dict(self._signals())
        signals["deploys"] = signals.get("deploys") or []
        found = runbook({"signals": signals}, self._blind)
        if found is None:
            return Proposal((), {"runbook": None, NO_PROPOSAL: NO_RULE})
        fix = [_fix_item(part) for part in found["fix"].split(",") if part]
        return Proposal(to_actions(fix, self._rate()), {"runbook": found})


def _fix_item(label: str) -> dict[str, str]:
    """One action of a fix label (`rate_cap:acct-0098`) as the diagnosis writes it. Pure."""
    name, _, target = label.partition(":")
    return {"action": name, "target": target} if target else {"action": name}


class ClassifierDecider:
    """Code's first answer as a decider: the classifier's top cause and its usual fix, with no model.

    `classifier` is any ranker of causes from signals (the harness's
    `CauseRanker`; FindyFixy's default is findyfixy/wiring.py
    `cause_ranker`); the answer is findyfixy/triage/answer.py
    `code_answer`, the one the eval grades. It always proposes, so behind
    `Fallthrough` it answers the first try and the model every try after. The
    detail keeps the top causes with their probabilities for the record, never
    for a decision.
    """

    def __init__(
        self,
        signals: Callable[[], Mapping[str, Any]],
        customers_rate: Callable[[], float],
        classifier: CauseRanker,
    ) -> None:
        self._signals, self._rate, self._classifier = signals, customers_rate, classifier

    def decide(self, observation: str, history: Sequence[Try]) -> Proposal:
        """The top cause's usual fix, from the signals gathered now."""
        signals = self._signals()
        cause, fix, shown = code_answer(self._classifier.rank(signals), signals)
        detail = {"classifier": {"cause": cause, "fix": fix_label(fix), "ranking": shown}}
        return Proposal(to_actions([a.model_dump() for a in fix], self._rate()), detail)
