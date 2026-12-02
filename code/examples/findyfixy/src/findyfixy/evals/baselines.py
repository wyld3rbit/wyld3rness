"""Day 7: run the no-model baselines on the golden set, through the same harness eval as the agent.

Run it:  uv run findyfixy-baselines        (make eval-baselines; needs the database, no model)

Each baseline is a `SystemUnderTest`, so its report has the same shape, the
same per-cause groups and the same exact-match grading as the agent's, and the
two can be read side by side (`make case`, `--compare`). Neither calls a
model, so no judge and no model server are needed; the nearest neighbour reads
the memory through the same retriever and the same holdout as the agent.

Day 8 adds baselines for the cause search, so a win at the gate has to come
from the model: `checks_only` picks among the causes whose usual fix passes
the search's checks, with no model and no memory; `checks_nn` takes the
nearest past incident, by the memory's text search, whose cause passes them;
`nearest_numeric` takes the incident nearest by its metrics, and
`checks_numeric` the nearest by metrics whose cause passes. A pick among
several passing causes is drawn with a seed per case; the report also
carries the expected score of a uniform pick (`mean_pick_cause_score`),
which does not depend on the draw.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
import random
import sys
from typing import Any

from findyfixy.evals.adapter import Candidates, holdout
from findyfixy.evals.diagnosis import GOLDEN_PATH, load_golden, nearest_neighbour, runbook, to_case
from findyfixy.paths import REPORTS, ROOT
from findyfixy.recorded import read_recorded
from findyfixy.retrieval.numeric import NumericMemory
from findyfixy.triage.diagnosis import CAUSE_SERVICE
from findyfixy.triage.record import RECALL_K
from findyfixy.triage.search import passing_causes, topology, usual_labels
from wyld3rness.eval.attest import file_sha256
from wyld3rness.eval.case import Case
from wyld3rness.eval.provenance import NO_JUDGE, build_provenance, source_info
from wyld3rness.eval.report import format_table, write_report
from wyld3rness.eval.runner import run_eval
from wyld3rness.eval.sut import Answer
from wyld3rness.loop.search import health_of, roots


class Baseline:
    """A no-model system under test: `decide(case)` returns the labels, or None for no answer."""

    def __init__(self, name: str, decide: Callable[[Case], Mapping[str, str] | None]) -> None:
        self.name, self._decide = name, decide

    def describe(self) -> dict[str, Any]:
        """The baseline's name, for the report's provenance."""
        return {"baseline": self.name}

    def answer(self, case: Case) -> Answer:
        """The baseline's labels as an answer; no labels is a failed answer."""
        got = self._decide(case)
        if got is None:
            return Answer.failed(f"{self.name}: no answer", {})
        return Answer(text=f"Cause {got['cause']}. Fix {got['fix']}.", contexts=[], action=got["fix"], labels=dict(got))

    def summarise(self, records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """No extra aggregates."""
        return {}


def nearest(candidates: Candidates, by_id: Mapping[str, Mapping[str, Any]]) -> Baseline:
    """The closest past incident's labels, the case's own incident held out, as the agent's recall does."""

    def decide(case: Case) -> Mapping[str, str] | None:
        kept = holdout(candidates(case.question, RECALL_K + 1), case.meta["source_id"], RECALL_K)
        return nearest_neighbour([by_id[p.incident_id] for p in kept])

    return Baseline("nearest_neighbour", decide)


NO_RULE = {"cause": "no rule matched", "fix": "no rule matched"}  # never a cause or fix label: graded as a miss


def rules(by_id: Mapping[str, Mapping[str, Any]]) -> Baseline:
    """The runbook on the case's own incident's signals (the same signals the case renders).

    A case no rule matches is answered NO_RULE, a label no case expects, so it
    is graded as a miss. Returning None instead would make it a run error,
    which every mean leaves out: the runbook would score higher by knowing less.
    """
    return Baseline("runbook", lambda case: runbook(by_id[case.meta["source_id"]]) or NO_RULE)


def _roots_of(signals: Mapping[str, Any]) -> frozenset[str]:
    """The root candidates of one incident's snapshot, on FindyFixy's map. Pure."""
    return roots(topology(), health_of(signals.get("metrics") or {}, topology()))


class ChecksBaseline(Baseline):
    """A checks baseline: it also reports the expected cause score of a uniform pick among the passing causes."""

    def __init__(
        self, name: str, decide: Callable[[Case], Mapping[str, str] | None], expected: Callable[[Case], float]
    ) -> None:
        super().__init__(name, decide)
        self._expected = expected

    def answer(self, case: Case) -> Answer:
        """The pick's labels, with the expected score of a uniform pick in the answer's meta."""
        got = super().answer(case)
        if got.error is not None:
            return got
        return Answer(got.text, got.contexts, got.action, got.labels, {"pick_cause_score": self._expected(case)})

    def summarise(self, records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """The mean expected cause score, which does not depend on the seeded draw."""
        ran = [r["pick_cause_score"] for r in records if r.get("run_error") is None and "pick_cause_score" in r]
        return {"mean_pick_cause_score": round(sum(ran) / len(ran), 4) if ran else None}


def checks_only(by_id: Mapping[str, Mapping[str, Any]]) -> ChecksBaseline:
    """A seeded pick among the passing causes, with no model and no memory; a miss when none passes."""

    def decide(case: Case) -> Mapping[str, str] | None:
        signals = by_id[case.meta["source_id"]]["signals"]
        passing = passing_causes(signals)
        return usual_labels(random.Random(case.id).choice(passing), signals) if passing else NO_RULE

    def expected(case: Case) -> float:
        row = by_id[case.meta["source_id"]]
        passing = passing_causes(row["signals"])
        return 1 / len(passing) if row["cause"] in passing else 0.0

    return ChecksBaseline("checks_only", decide, expected)


Near = Callable[[Case], list[str]]  # a case -> the causes of its nearest past incidents, its own held out


def text_near(candidates: Candidates, by_id: Mapping[str, Mapping[str, Any]]) -> Near:
    """The causes of the 3 incidents the memory's text search returns, as the agent's recall gets them."""

    def near(case: Case) -> list[str]:
        kept = holdout(candidates(case.question, RECALL_K + 1), case.meta["source_id"], RECALL_K)
        return [by_id[p.incident_id]["cause"] for p in kept]

    return near


def numeric_near(memory: NumericMemory, by_id: Mapping[str, Mapping[str, Any]]) -> Near:
    """The causes of the 3 incidents nearest by their metrics (findyfixy/retrieval/numeric.py)."""

    def near(case: Case) -> list[str]:
        own = by_id[case.meta["source_id"]]
        return [r["cause"] for r in memory.nearest(own["signals"].get("metrics") or {}, RECALL_K, own["id"])]

    return near


def nearest_numeric(memory: NumericMemory, by_id: Mapping[str, Mapping[str, Any]]) -> Baseline:
    """The incident nearest by its metrics: its cause and that cause's usual fix, with no checks."""
    near = numeric_near(memory, by_id)

    def decide(case: Case) -> Mapping[str, str] | None:
        causes = near(case)
        return usual_labels(causes[0], by_id[case.meta["source_id"]]["signals"]) if causes else NO_RULE

    return Baseline("nearest_numeric", decide)


def checks_nn(name: str, near: Near, by_id: Mapping[str, Mapping[str, Any]]) -> ChecksBaseline:
    """The nearest past incident whose cause passes the checks; a seeded pick among the passing when none of 3 does."""

    def pick(case: Case) -> tuple[str | None, list[str]]:
        passing = passing_causes(by_id[case.meta["source_id"]]["signals"])
        found = [c for c in near(case) if c in passing]
        return (found[0] if found else None), passing

    def decide(case: Case) -> Mapping[str, str] | None:
        signals = by_id[case.meta["source_id"]]["signals"]
        cause, passing = pick(case)
        if cause is None and not passing:
            return NO_RULE
        return usual_labels(cause or random.Random(case.id).choice(passing), signals)

    def expected(case: Case) -> float:
        cause, passing = pick(case)
        truth = by_id[case.meta["source_id"]]["cause"]
        if cause is not None:
            return 1.0 if cause == truth else 0.0
        return 1 / len(passing) if truth in passing else 0.0

    return ChecksBaseline(name, decide, expected)


def leave_one_out(memory: NumericMemory, rows: Sequence[Mapping[str, Any]]) -> int:
    """How many recorded incidents' nearest other incident, by metrics, has the same cause. Pure."""
    return sum(
        1
        for r in rows
        if (n := memory.nearest(r["signals"].get("metrics") or {}, 1, r["id"])) and n[0]["cause"] == r["cause"]
    )


def run_baseline(sut: Baseline, cases: Sequence[Case], now: datetime) -> dict[str, Any]:
    """One labels-only run of a baseline. The provenance names no judge: none is used."""
    provenance = build_provenance(
        judge_model=NO_JUDGE,
        digest=lambda _model: NO_JUDGE,
        golden_sha256=file_sha256(GOLDEN_PATH),
        describe=sut.describe(),
        git=lambda: source_info(ROOT),
        now=lambda: now,
        metrics=(),
    )
    return run_eval(cases, sut=sut, judge=_NoJudge(), embed=_no_embed, provenance=provenance, metrics=())


class _NoJudge:
    """The judge seam, never called: a labels-only run has no metrics."""

    def ask(self, prompt: str, schema: Any) -> Any:
        raise AssertionError("a baseline run never calls the judge")


def _no_embed(_texts: Sequence[str]) -> list[list[float]]:
    raise AssertionError("a baseline run never embeds")


def main(argv: Sequence[str] | None = None) -> int:
    """Run every baseline on the golden set, print each table and write each report.

    First it prints how often the search's locality check holds on the whole
    memory: the true cause's service among the root candidates. The checks
    baselines rest on it, and so does the cause search.
    """
    del argv
    from findyfixy.evals.answers import check_database
    from findyfixy.wiring import SharedRetrieval

    stale = check_database()  # the nearest neighbour reads the memory: a stale table gives wrong numbers
    if stale:
        for reason in stale:
            print(f"error: {reason}", file=sys.stderr)
        return 2
    by_id = {r["id"]: r for r in read_recorded()}
    located = sum(1 for r in by_id.values() if CAUSE_SERVICE[r["cause"]] in _roots_of(r["signals"]))
    print(f"locality: the true service is a root candidate in {located} of {len(by_id)} recorded incidents")
    memory = NumericMemory(list(by_id.values()))
    same = leave_one_out(memory, list(by_id.values()))
    print(f"numbers: the nearest other incident by metrics has the same cause in {same} of {len(by_id)}")
    cases = [to_case(g) for g in load_golden(GOLDEN_PATH)]
    shared = SharedRetrieval()
    try:
        suts = (
            rules(by_id),
            nearest(shared.candidates, by_id),
            nearest_numeric(memory, by_id),
            checks_only(by_id),
            checks_nn("checks_nn", text_near(shared.candidates, by_id), by_id),
            checks_nn("checks_numeric", numeric_near(memory, by_id), by_id),
        )
        for sut in suts:
            now = datetime.now(UTC)
            report = run_baseline(sut, cases, now)
            # Each in its own folder, so the agent's latest report (make case, score reuse) is never a baseline's.
            path = write_report(report, now, REPORTS / sut.name)
            print(f"\n{sut.name}\n{format_table(report)}\nreport: {path.relative_to(ROOT)}")
    finally:
        shared.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
