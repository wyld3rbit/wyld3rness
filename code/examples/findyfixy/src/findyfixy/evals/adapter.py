"""FindyFixy as a system under test for the evaluation harness.

What it does
    Implements `wyld3rness.eval.sut.SystemUnderTest` for the triage graph:
    converts each golden row into a harness `Case`, runs the graph with that
    case's own storm held out of recall, on both simprod paths, and returns the answer, what the
    model saw, the severity label and the twin data the report keeps.

Why this is the only app module the harness touches
    The harness owns the policy (metrics, gate, baseline) and knows nothing
    about incidents, severities or twins. Everything FindyFixy-specific lives
    here: the holdout, the `severity` label, the `twin`/`no_twin` groups, and
    `twin_recall_rate`. Keeping it in one module means a second app needs one
    adapter of its own and no change to the harness.

Why holdout
    The golden question is built from one incident. If recall returns that
    incident, the model reads the answer. The score then measures lookup of
    the exact record, not triage. Recall fetches k + HELD_OUT candidates,
    drops the source incident and its twin on simprod's other path (the same
    storm, the same answer: findyfixy/recorded.py `storm_of`), keeps k. A
    synthetic case's twin (same incident, other voice) stays eligible: that is
    what the twin group measures.

What the judge sees
    `contexts` are the prior incidents the model saw, one string per
    incident, formatted and capped by `format_prior`, the same function the
    prompt uses. The judge never sees more than the model saw.

Thread safety
    `answer` keeps its per-case state (the recall sink) local, so several
    workers can call it at once. The injected `candidates` must be thread-safe;
    the live wiring in findyfixy/evals/answers.py puts it behind a lock.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol

from findyfixy.evals.golden import GoldenCase
from findyfixy.recorded import LEDGER_PATHS, storm_of
from findyfixy.triage.answer import code_answer
from findyfixy.triage.diagnosis import CAUSES, fix_label
from findyfixy.triage.graph import THRESHOLD, Recall
from findyfixy.triage.record import RECALL_K, Prior, Triage, format_prior
from findyfixy.triage.search import Searched, case_with_map, probabilities, search
from wyld3rness.eval.case import Case
from wyld3rness.eval.stats import brier, context_recall, reliability
from wyld3rness.eval.sut import Answer

if TYPE_CHECKING:
    from findyfixy.observability.adapter import EventSpans, RunTracer

# (question, n) -> up to n prior incidents, best first. The live one wraps
# `Retriever.hybrid_rerank` and `Retriever.brief`.
Candidates = Callable[[str, int], Sequence[Prior]]

# The triage's one label (the synthetic set, frozen). Its record keys are `severity`,
# `severity_match` and `expected_severity`, as in every saved report.
SEVERITY = "severity"


class Invokable(Protocol):
    """What the adapter needs from a compiled graph: `invoke(state) -> state`."""

    def invoke(self, state: Any, /) -> Mapping[str, Any]:
        """Run the graph on `{"question": ...}` and return the final state.

        `state` is `Any` because a compiled graph types its input as its own
        state class, which this pure module does not import.
        """
        ...


class SearchGraph:
    """A graph that answers a ranking, then the cause search on the case's own signals: an `Invokable`.

    The case gets the service map, each service's health and failed answers,
    and the past incidents nearest by their numbers after it; the graph ranks
    causes, with a grammar that allows only `passing` (the causes the checks
    let through, findyfixy/triage/search.py `passing_causes`) when the caller
    built it so; and the search checks each against the same signals the case
    was rendered from. The record in `triage` becomes the `Searched` answer;
    the model's ranking stays in it with every check. Replay has no service
    logs, so no read happens here: `read` only names the services a live
    incident would read.
    """

    def __init__(
        self,
        graph: Invokable,
        signals: Mapping[str, Any],
        *,
        near: Sequence[Mapping[str, Any]] = (),
        passing: Sequence[str] = (),
    ) -> None:
        self._graph, self._signals, self._near, self._passing = graph, signals, list(near), list(passing)

    def invoke(self, state: Any, /) -> Mapping[str, Any]:
        """Rank on the case with its map and nearest incidents, then check; other state passes through."""
        question = case_with_map(state["question"], self._signals, self._near)
        out = dict(self._graph.invoke({**state, "question": question}))
        searched = search(out["triage"], self._signals)
        out["triage"] = searched.model_copy(
            update={
                "passing": self._passing,
                "near": [{k: r[k] for k in ("id", "cause", "fix_label")} for r in self._near],
            }
        )
        return out


class CodeFirst:
    """Code's answer first, then the model's cause search, both graded: an `Invokable`.

    `ranked` is the classifier's ranking for this case, fit without the case's
    own storm (findyfixy/retrieval/classify.py). The answer graded is code's
    (findyfixy/triage/answer.py `code_answer`, the same function the on-call
    decider proposes from). The model's cause search still runs on every case
    and is recorded beside it as `second`. It is not the model's live turn: a
    live incident's second try is the diagnosis graph told what code tried
    (findyfixy/oncall/decide.py), while this is the search with no history, so
    `second` measures the model's own diagnosis, not the retry. When the
    model's run fails, code's answer still stands, as it does live, and
    `second` names the failure.
    """

    def __init__(self, graph: Invokable, signals: Mapping[str, Any], ranked: Sequence[tuple[str, float]]) -> None:
        if not ranked:
            raise ValueError("code answers first only with a ranking")
        self._graph, self._signals, self._ranked = graph, signals, list(ranked)

    def invoke(self, state: Any, /) -> Mapping[str, Any]:
        """Code's answer, with the model's search kept as the second; a failed model run leaves code's answer."""
        cause, fix, shown = code_answer(self._ranked, self._signals)
        code: dict[str, Any] = {"cause": cause, "fix": fix, "first_by": "classifier", "classifier": shown}
        try:
            out = dict(self._graph.invoke(state))
        except Exception as err:  # the model's run failed: code answered without it, as on a live incident
            second = {"error": f"{type(err).__name__}: {err}"}
            searched = Searched(ranking=[], roots=[], read=[], cause=cause, fix=fix, first_by="classifier")
            return {**state, "triage": searched.model_copy(update={"classifier": shown, "second": second})}
        model: Searched = out["triage"]
        second = {"cause": model.cause, "fix": fix_label(model.fix)}
        out["triage"] = model.model_copy(update={**code, "second": second})
        return out


# ---- Golden rows into harness cases -----------------------------------------


def to_case(golden: GoldenCase) -> Case:
    """One golden row as a harness case. The ids the adapter needs travel in `meta`.

    `source_id` and `twin_id` are copied into the record, so a saved report
    shows which incident was held out and which twin could be recalled.
    """
    return Case(
        id=golden.id,
        group=golden.group,
        question=golden.question,
        reference=golden.reference,
        expected={SEVERITY: golden.expected_severity},
        meta={"source_id": golden.source_id, "twin_id": golden.twin_id},
    )


# ---- Holdout recall ---------------------------------------------------------


HELD_OUT = len(LEDGER_PATHS)  # the most candidates a holdout drops: the case's storm on each simprod path


def holdout(candidates: Sequence[Prior], source_id: str, k: int) -> list[Prior]:
    """Drop the case's own storm, on either simprod path, and keep the first `k` of the rest. Pure.

    The caller must fetch `k + HELD_OUT` candidates, so that after the drop `k`
    remain. A synthetic case's twin has an id of its own and stays if the
    retriever returned it.
    """
    storm = storm_of(source_id)
    return [p for p in candidates if storm_of(p.incident_id) != storm][:k]


def make_holdout_recall(candidates: Candidates, source_id: str, k: int, sink: list[Prior]) -> Recall:
    """Build the recall step for one case, bound to that case's source id.

    Every call asks for `k + HELD_OUT` candidates and filters. The kept priors are
    also written to `sink`, so the adapter knows what the model saw. Clearing
    the sink first means a graph that calls recall twice reports the last call,
    which is the one whose prompt the model answered.
    """

    def recall(question: str) -> list[Prior]:
        """Recall minus the source incident's storm, on both paths."""
        kept = holdout(candidates(question, k + HELD_OUT), source_id, k)
        sink.clear()
        sink.extend(kept)
        return kept

    return recall


# ---- What the judge sees ----------------------------------------------------


def render_answer(triage: Triage) -> str:
    """Plain-text answer for the judge. Confidence is left out: it is not a claim."""
    return f"Severity {triage.severity}. Component {triage.component}. Next action: {triage.next_action}"


def triage_reading(triage: Triage) -> tuple[str, str | None, dict[str, str]]:
    """What the harness reads from a triage: the judge's text, the proposed action, the labels."""
    return render_answer(triage), triage.next_action, {SEVERITY: triage.severity}


def search_reading(searched: Searched) -> tuple[str, str | None, dict[str, str]]:
    """What the harness reads from a checked ranking: the model's top cause and its fix."""
    fix = fix_label(searched.fix)
    return f"Cause {searched.cause}. Fix {fix}.", fix, {"cause": searched.cause, "fix": fix}


def search_meta(searched: Searched) -> dict[str, Any]:
    """The whole search for the report: each cause's probabilities and checks, the root candidates, the read,
    the causes the checks let through, the incidents nearest by their numbers, and whether the pick is disputed."""
    return {
        "search": {
            "ranking": searched.ranking,
            "roots": searched.roots,
            "read": searched.read,
            "passing": searched.passing,
            "near": searched.near,
            "disputed": searched.disputed,
            "first_by": searched.first_by,
            "classifier": searched.classifier,
            "second": searched.second,
        }
    }


def recall_scores(records: Sequence[Mapping[str, Any]], cause_of: Mapping[str, str]) -> dict[str, Any] | None:
    """Context recall of each retrieval: did what it brought in include the true cause? None with no search.

    Exact match on the cause label, so no judge. `text` is the memory search
    the graph's recall step ran (its `recalled_ids`, labeled by `cause_of`);
    `numbers` the incidents nearest by their metrics; `choices` the causes the
    model was allowed to name (the passing ones, or all when none passed). A
    miss in all three is one no ranking can recover.
    """
    searched = [r for r in records if r.get("run_error") is None and r.get("search") and r.get("expected_cause")]
    if not searched:
        return None
    pairs = [(r, r["expected_cause"]) for r in searched]
    return {
        "n": len(pairs),
        "text": context_recall([([cause_of.get(i, "") for i in r["recalled_ids"]], truth) for r, truth in pairs]),
        "numbers": context_recall([([n["cause"] for n in r["search"]["near"]], truth) for r, truth in pairs]),
        "choices": context_recall([(r["search"]["passing"] or list(CAUSES), truth) for r, truth in pairs]),
    }


def calibration(records: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Brier score and reliability of the rankings in `records`, as given and rescaled. None with no ranking.

    Scored over the cases that ran and carry a ranking; `expected_cause` is the truth.
    """
    ranked = [r for r in records if r.get("run_error") is None and r.get("search") and r.get("expected_cause")]
    if not ranked:
        return None
    labels = list(CAUSES)
    out: dict[str, Any] = {"n": len(ranked)}
    for key, name in (("p_model", "model"), ("p", "checked")):
        scores, points = [], []
        for r in ranked:
            probs = probabilities(r["search"]["ranking"], key)
            scores.append(brier(probs, r["expected_cause"], labels))
            top = max(probs, key=lambda c: probs[c])
            points.append((probs[top], top == r["expected_cause"]))
        out[name] = {"brier": round(sum(scores) / len(scores), 4), "reliability": reliability(points)}
    return out


def render_contexts(priors: Sequence[Prior]) -> list[str]:
    """One string per recalled incident, formatted and capped as in the prompt."""
    return [format_prior([p]) for p in priors]


# ---- The adapter ------------------------------------------------------------


def twin_recall_rate(records: Sequence[Mapping[str, Any]]) -> float | None:
    """Share of twin cases (no run error) whose twin came back from recall. Pure.

    None when there is no such case, so a group without twins shows `n/a`, not 0.
    """
    twin_cases = [r for r in records if r["run_error"] is None and r.get("twin_id") is not None]
    hits = sum(1 for r in twin_cases if r.get("twin_recalled"))
    return (hits / len(twin_cases)) if twin_cases else None


class FindyFixy:
    """The triage graph behind the `SystemUnderTest` seam.

    `make_graph(recall, case)` compiles a graph with recall bound to one case;
    the case is passed too, so a graph that checks its answer against the
    case's own recorded signals (the cause search) can read them. Compiling is
    cheap; the model calls are not. The negative control is the caller's
    choice of `make_graph` (one that ignores the recall it is given), so the
    adapter runs the same way in both cases.
    """

    def __init__(
        self,
        *,
        make_graph: Callable[[Recall, Case], Invokable],
        candidates: Candidates,
        small_model: str,
        large_model: str,
        k: int = RECALL_K,
        threshold: float = THRESHOLD,
        run_tracer: RunTracer | None = None,
        reading: Callable[[Any], tuple[str, str | None, dict[str, str]]] = triage_reading,
        meta_of: Callable[[Any], Mapping[str, Any]] = lambda _record: {},
        cause_of: Mapping[str, str] | None = None,
    ) -> None:
        """Hold the wiring. Nothing runs until `answer`.

        `reading` turns the graph's record into the harness's answer: the
        triage's (the default) or the checked ranking's,
        matching the contract the graph was built with. `meta_of` adds that
        record's own fields to the case's record (the ranking's probabilities
        and checks, which `summarise` scores for calibration). `cause_of`
        maps a past incident's id to its cause, so `summarise` can score
        context recall; none skips it.

        `run_tracer`, when tracing is on, opens a FindyFixy run trace around
        each case's graph run; it nests under the harness's case span. The
        graph's events must reach it through the emitter `make_graph` binds
        (`RunTracer.wrap`).
        """
        self._run_tracer = run_tracer
        self._make_graph = make_graph
        self._candidates = candidates
        self._small_model = small_model
        self._large_model = large_model
        self._k = k
        self._threshold = threshold
        self._reading = reading
        self._meta_of = meta_of
        self._cause_of = cause_of

    def describe(self) -> dict[str, Any]:
        """The settings that shape an answer, for the report's provenance."""
        return {
            "small_model": self._small_model,
            "large_model": self._large_model,
            "threshold": self._threshold,
            "recall_k": self._k,
        }

    def answer(self, case: Case) -> Answer:
        """Run the graph on one case with its source incident held out of recall.

        Any graph error (for example `TriageError`) comes back as a failed
        answer that still says what was recalled. The catch is broad on
        purpose: whatever the graph raised, the record must show the context
        the model had when it failed.
        """
        if self._run_tracer is None:
            return self._answer(case, None)
        with self._run_tracer.run(case.question, {"findyfixy.case": case.id}) as spans:
            return self._answer(case, spans)

    def _answer(self, case: Case, spans: EventSpans | None) -> Answer:
        """`answer`, ending the run trace (when there is one) with the triage or the error."""
        seen: list[Prior] = []
        twin_id = case.meta["twin_id"]
        recall = make_holdout_recall(self._candidates, case.meta["source_id"], self._k, seen)
        try:
            state = self._make_graph(recall, case).invoke({"question": case.question})
            triage = state.get("triage")
            if triage is None:
                raise ValueError("graph returned no triage")
        except Exception as err:
            meta = {"recalled_ids": [p.incident_id for p in seen], "twin_recalled": False, "model_used": None}
            if spans is not None:
                spans.finish_run(error=f"{type(err).__name__}: {err}")
            return Answer.failed(f"{type(err).__name__}: {err}", meta)
        if spans is not None:
            spans.finish_run(output=triage.model_dump(), model_used=state.get("model_used"))
        recalled = [p.incident_id for p in seen]
        text, action, answer_labels = self._reading(triage)
        return Answer(
            text=text,
            contexts=render_contexts(seen),
            action=action,
            labels=answer_labels,
            meta={
                "recalled_ids": recalled,
                "twin_recalled": twin_id is not None and twin_id in recalled,
                "model_used": state.get("model_used"),
                **self._meta_of(triage),
            },
        )

    def summarise(self, records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """FindyFixy's extra aggregates: how often the twin was recalled, calibration and context recall."""
        out: dict[str, Any] = {"twin_recall_rate": twin_recall_rate(records)}
        scored = calibration(records)
        if scored is not None:
            out["calibration"] = scored
        recalled = recall_scores(records, self._cause_of) if self._cause_of is not None else None
        if recalled is not None:
            out["context_recall"] = recalled
        return out
