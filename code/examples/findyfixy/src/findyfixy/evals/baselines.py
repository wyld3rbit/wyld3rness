"""Day 7: run the two no-model baselines on the golden set, through the same harness eval as the agent.

Run it:  uv run findyfixy-baselines        (make eval-baselines; needs the database, no model)

Each baseline is a `SystemUnderTest`, so its report has the same shape, the
same per-cause groups and the same exact-match grading as the agent's, and the
two can be read side by side (`make case`, `--compare`). Neither calls a
model, so no judge and no model server are needed; the nearest neighbour reads
the memory through the same retriever and the same holdout as the agent.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
import sys
from typing import Any

from findyfixy.evals.adapter import Candidates, holdout
from findyfixy.evals.diagnosis import GOLDEN_PATH, load_golden, nearest_neighbour, runbook, to_case
from findyfixy.paths import REPORTS, ROOT
from findyfixy.recorded import read_recorded
from findyfixy.triage.record import RECALL_K
from wyld3rness.eval.attest import file_sha256
from wyld3rness.eval.case import Case
from wyld3rness.eval.provenance import NO_JUDGE, build_provenance, source_info
from wyld3rness.eval.report import format_table, write_report
from wyld3rness.eval.runner import run_eval
from wyld3rness.eval.sut import Answer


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
    """Run both baselines on the golden set, print each table and write each report."""
    del argv
    from findyfixy.evals.answers import check_database
    from findyfixy.wiring import SharedRetrieval

    stale = check_database()  # the nearest neighbour reads the memory: a stale table gives wrong numbers
    if stale:
        for reason in stale:
            print(f"error: {reason}", file=sys.stderr)
        return 2
    by_id = {r["id"]: r for r in read_recorded()}
    cases = [to_case(g) for g in load_golden(GOLDEN_PATH)]
    shared = SharedRetrieval()
    try:
        for sut in (rules(by_id), nearest(shared.candidates, by_id)):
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
