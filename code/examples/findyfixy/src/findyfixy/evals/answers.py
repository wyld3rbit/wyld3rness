"""Day 5: score FindyFixy's answers and gate a release on the scores.

What it does
    Builds the live FindyFixy adapter (findyfixy/evals/adapter.py) over the real
    database, retriever and models, and hands it to the harness command line
    (wyld3rness/eval/cli.py), which runs the cases, writes the report, and gates
    it against the committed baseline (`evals/baseline.json`).

Run it:  uv run findyfixy-eval [--gate | --write-baseline | --no-recall]
Every make target (`make eval`, `make eval-gate`, `make eval-baseline`,
`make eval-negative`, `make case`, `make eval-freeze`) calls this module, so
every way of running the eval uses the same wiring.

Why so thin
    This is the composition root of the evaluation: the one place that reads
    configuration and builds real clients. The policy (metrics, gate,
    baseline) lives in the harness, and the FindyFixy logic (holdout, the
    diagnosis's labels) in the adapter. A change to either does not touch the wiring, and
    the wiring can change without a test of the policy noticing.

What the attestation covers
    `make eval-gate` writes `evals/attestation.json` on a pass (see
    wyld3rness/eval/attest.py). The harness computes the code half of the
    answer-affecting set: the import closure of `ATTEST_ENTRY`. This module
    declares the other half, `ATTEST_EXTRA`: files read at runtime, which no
    import statement reveals. The console and the MCP modules are outside
    the closure, so changing them needs no new run.

    One input is not a file: the database. The run reads its passages from
    Postgres, loaded by `make ingest` from `data/simprod/incidents.jsonl`. A table
    loaded from an older corpus would pass with today's file hashes, so
    `check_database` runs ingest's own diff before the run and again before
    the attestation is written. If a re-ingest would change anything, the
    gate does not run and says "the database is stale: run make ingest".

    Why `.env.example` is not declared: the run never reads it. The model
    names come from the developer's own `.env`, which CI cannot see and which
    is never committed. So the attestation records the models and the judge
    digest the run actually used, and the gate's comparability check
    (judge digest, prompts, golden set) guards what a name cannot.

Failure model
    - A missing SMALL_MODEL or LARGE_MODEL becomes the harness `ConfigError`,
      so the command prints "set the environment variable ..." and exits 2.
    - The database, the retriever and the embedder are opened for the run and
      closed when it ends, even when it fails, by the session's context.

What changes at scale
    Sequential by default: one Ollama on one Apple GPU, with the models loaded
    in shared 16 GB memory. `--workers` runs cases in parallel when the model
    server is started with OLLAMA_NUM_PARALLEL to match.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from functools import partial
from pathlib import Path
import sys
from types import MappingProxyType
from typing import Any

from findyfixy.evals.adapter import CodeFirst, FindyFixy, Invokable, SearchGraph, search_meta, search_reading
from findyfixy.evals.diagnosis import GOLDEN_PATH, load_golden, to_case
from findyfixy.events import Emit, no_emit
from findyfixy.observability.adapter import RunTracer
from findyfixy.observability.prices import read_prices
from findyfixy.observability.tracing import open_tracing
from findyfixy.paths import EVALS, REPORTS, ROOT, WORKSPACE
from findyfixy.recorded import read_recorded
from findyfixy.settings import MissingEnvironment, load_env, read_models
from findyfixy.triage.graph import Recall
from findyfixy.triage.record import RECALL_K
from findyfixy.wiring import SharedRetrieval, stage_spans
from wyld3rness.eval import cli
from wyld3rness.eval.attest import Inputs, file_sha256
from wyld3rness.eval.case import Case
from wyld3rness.eval.cli import AttestationSpec, ConfigError, Session, SessionFactory
from wyld3rness.eval.judge import Judge, make_judge
from wyld3rness.trace.scores import LangfuseScores
from wyld3rness.trace.tracing import Tracing

BASELINE_PATH = EVALS / "baseline.json"
ATTESTATION_PATH = EVALS / "attestation.json"
# The eval path: this module's import closure reaches the adapter, the graph,
# triage, retrieval, ingest (its chunking and embedding model decide what the
# table holds) and the harness itself.
ATTEST_ENTRY: tuple[str, ...] = ("findyfixy.evals.answers",)
# Where first-party packages live, relative to the workspace root (code/): the
# harness and this app. The closure follows imports across both, so a harness
# change on the eval path needs a new run just like an app change.
ATTEST_SOURCE_ROOTS: tuple[str, ...] = ("src", "examples/findyfixy/src", "examples/simprod/src")
# What the eval path reads that no import shows, relative to the workspace root (code/).
#
# The whole data directory, not a hand-picked list: a file added there is
# covered without anyone remembering it, at the cost of a rerun when an
# unused file (the retrieval eval's queries) changes. A test fails when code
# on the eval path builds a path from findyfixy/paths.py that falls outside this set.
#
# The residual gap: a path that is not built from those constants (an
# environment variable, a string, a model downloaded by name into a cache) is
# invisible to that test. The embedding and reranker weights are pinned by
# name and revision in the code, which is fingerprinted, not by their bytes.
ATTEST_EXTRA: tuple[str, ...] = (
    # the golden set, the incidents `make ingest` loads, the frozen synthetic set, the deploy tool's data
    "examples/findyfixy/data/",
    "examples/findyfixy/evals/baseline.json",  # what the gate compared against
    "uv.lock",  # library versions change answers (tokenizers, rerankers, clients)
    "examples/findyfixy/docker-compose.yml",  # pins the Postgres and pgvector image the retrieval runs on
    "examples/findyfixy/config/prices.toml",  # prices each case's calls in the report
)
PROG = "findyfixy-eval"
NO_RECALL_HELP = "negative control: run without the recall step. Never saved as a baseline."
# How FindyFixy marked a control run before the harness had `negative_control`:
# reports written before 2026-11-09 carry `recall_enabled: False` instead. The
# harness refuses such a report as a baseline and keeps the key out of one, which
# is also what lets the committed baseline be refrozen byte for byte.
LEGACY_CONTROL = MappingProxyType({"recall_enabled": False})


def check_database() -> list[str]:
    """Why the live database does not hold the current corpus, or nothing.

    One short read-only connection, no model loaded: ingest's own diff of
    `data/simprod/incidents.jsonl` against the stored hashes and model names. A
    database that cannot be reached is a reason too, with the fix.
    """
    import psycopg

    from findyfixy.retrieval.ingest import database_staleness
    from findyfixy.wiring import connect

    try:
        with connect() as conn:
            return database_staleness(conn)
    except psycopg.Error as err:
        return [f"cannot check that the database is current ({type(err).__name__}): run make up, then make ingest"]


def reuse_identity() -> dict[str, str]:
    """What else decides a judge score here: the embedder response relevancy uses, and the locked libraries.

    The embedder is the shared one (wiring.SharedRetrieval.embed), pinned by
    name and revision in ingest.py, which also prepares and encodes the
    texts; both files are hashed, so a change to how texts are embedded counts
    even when the model pin does not move. The lock file pins every library
    the judge and the embedder run on. Any of them changing makes every
    earlier score ineligible for reuse (wyld3rness/eval/reuse.py).
    """
    import inspect

    from findyfixy import wiring
    from findyfixy.retrieval import ingest

    return {
        "embedder": f"{ingest.MODEL_NAME}@{ingest.MODEL_REVISION}",
        # The loaded modules' own files, both already attested (they are on the eval path).
        "embed_code_sha256": "".join(file_sha256(Path(inspect.getfile(m))) for m in (ingest, wiring)),
        "lock_sha256": file_sha256(WORKSPACE / "uv.lock"),
    }


@contextmanager
def open_live_session(
    negative_control: bool,
    *,
    emit: Emit = no_emit,
    retrieval: SharedRetrieval | None = None,
    tracing: Tracing | None = None,
) -> Iterator[Session]:
    """Open the real database, retriever and embedder, and yield the live adapter.

    Environment: SMALL_MODEL and LARGE_MODEL (required), JUDGE_MODEL (default
    qwen2.5:7b). Everything heavy is imported here, so importing this module
    stays cheap. The retriever is warmed once before the harness stamps the
    time, so model loading does not land in case 1's latency. The Ollama models
    still load on first use, so case 1 may be slower.

    `negative_control` builds the graph without the recall step (`--no-recall`).
    Scores must fall and the gate must fail. The harness records the flag in
    provenance, and such a run cannot be saved as a baseline.

    `emit` receives the graph's own run events (findyfixy/events.py) for every case.
    The command line passes none. A caller that watches each case passes its own sink.

    `retrieval` is the process's shared database, embedder and retriever
    (findyfixy/wiring.py). A long-lived caller that already holds one passes it,
    so an eval run loads no second copy, and it stays open after the session.
    The command line passes none: the session builds its own and closes it at
    the end, even when the run fails. Either way the shared object's lock keeps
    retrieval and embedding to one thread at a time, so `--workers` is safe.

    `tracing` works the same way: a long-lived caller passes the provider it
    already runs. The command line passes none, and the session starts one when
    tracing is configured (`open_tracing`) and closes it at the end, which
    sends what is queued. With tracing, every case's graph run is a trace
    under the harness's case span, and the scores land on it.
    """
    from findyfixy.llm import asker
    from findyfixy.retrieval.classify import CauseClassifier
    from findyfixy.retrieval.numeric import NumericMemory
    from findyfixy.triage.graph import build_graph
    from findyfixy.triage.rank import rank_contract
    from findyfixy.triage.search import passing_causes

    load_env()
    try:
        models = read_models()
    except MissingEnvironment as err:
        raise ConfigError(f"set the environment variable {err}") from err
    small, large = models.small, models.large
    answer = asker("eval")
    goldens = load_golden(GOLDEN_PATH)
    recorded = read_recorded()
    signals = {r["id"]: r["signals"] for r in recorded}  # each case's own snapshot, which the search checks
    numeric = NumericMemory(recorded)  # past incidents by their numbers, beside the text recall
    classifier = CauseClassifier(recorded)  # code's first answer (ADR 12-01, Part 10)
    owned = retrieval is None
    own_tracing = ExitStack()
    shared: SharedRetrieval | None = None
    scores: LangfuseScores | None = None
    try:
        if tracing is None:
            tracing = own_tracing.enter_context(open_tracing())
        run_tracer = RunTracer(tracing.tracer()) if tracing is not None else None
        if run_tracer is not None:
            emit = run_tracer.wrap(emit)
        # The score backend is chosen here, in the composition root; the
        # harness only sees the ScoreSink seam.
        scores = LangfuseScores(tracing.config) if tracing is not None else None
        shared = SharedRetrieval(stage=stage_spans(tracing)) if retrieval is None else retrieval
        shared.candidates(goldens[0].question, 1)  # warm-up, not measured

        def make_graph(recall: Recall, case: Case) -> Invokable:
            """One case answered as a live incident is: code first, then the model's cause search (ADR 12-01, Part 10).

            Code's answer is the classifier's top cause, fit without the case's
            own storm, with its usual fix. The model's search runs on every
            case and is graded beside it as the second answer: code narrows,
            the causes the checks let through set the grammar, and the
            incidents nearest by numbers, the case's own storm held out on both
            paths, go after the map (Part 7). The negative control drops every
            memory, text, numbers and the classifier, so the model answers alone.
            """
            own = signals[case.meta["source_id"]]
            passing = passing_causes(own)
            contract = rank_contract(frozenset(passing))
            near = [] if negative_control else numeric.nearest(own, RECALL_K, case.meta["source_id"])
            graph = build_graph(
                partial(answer, schema=contract.record),  # the grammar is this case's ranking schema
                small_model=small,
                large_model=large,
                emit=emit,
                # The text search reads the case as rendered, not the map and nearest incidents
                # appended to the prompt: those would steer it toward the numeric neighbors' causes.
                recall=None if negative_control else (lambda _prompt: recall(case.question)),
                contract=contract,
            )
            searched = SearchGraph(graph, own, near=near, passing=passing)
            if negative_control:
                return searched
            return CodeFirst(searched, own, classifier.rank(own, exclude=case.meta["source_id"]))

        sut = FindyFixy(
            make_graph=make_graph,
            candidates=shared.candidates,
            small_model=small,
            large_model=large,
            run_tracer=run_tracer,
            reading=search_reading,
            meta_of=search_meta,
            cause_of={r["id"]: r["cause"] for r in recorded},  # labels the text recall for context recall
        )
        yield Session(
            sut=sut,
            cases=[to_case(g) for g in goldens],
            judge_model=models.judge,
            embed=shared.embed,
            tracing=tracing,
            scores=scores,
            reuse_identity=reuse_identity(),
            metrics=(),  # cause and fix are a closed set, graded by exact match: no judge (ADR 11-29, step 2)
            prices=read_prices(),  # each case's calls priced in the report
        )
    finally:
        try:
            if owned and shared is not None:
                shared.close()
            if scores is not None:
                scores.close()
                if scores.dropped:
                    print(f"warning: {scores.dropped} score(s) not sent to the trace backend", file=sys.stderr)
        finally:
            own_tracing.close()  # last, and even if a close above raised: queued spans still go out


def eval_judge(model: str, **kwargs: Any) -> Judge:
    """The harness's judge, calling through the gateway with the evaluation's own key."""
    from findyfixy.llm import gateway

    return make_judge(model, gateway=gateway("eval"), **kwargs)


def main(
    argv: Sequence[str] | None = None,
    *,
    open_session: SessionFactory = open_live_session,
    reports_dir: Path = REPORTS,
    baseline_path: Path = BASELINE_PATH,
    attestation_path: Path = ATTESTATION_PATH,
    database_check: Callable[[], Sequence[str]] = check_database,
) -> int:
    """Run the harness command line on the live FindyFixy wiring. Returns the exit code.

    The session factory and the paths are injected so tests drive this with a
    fake adapter and a temp directory. The attestation is fingerprinted over
    the real tree (`WORKSPACE`) either way; only where it is written moves.
    `database_check` is the attestation's precondition; tests pass a fake.
    """
    return cli.main(
        argv,
        prog=PROG,
        run=cli.live_runner(open_session, golden_path=GOLDEN_PATH, repo_dir=ROOT, make_judge=eval_judge),
        reports_dir=reports_dir,
        baseline_path=baseline_path,
        display_root=ROOT,
        control_flag="--no-recall",
        control_help=NO_RECALL_HELP,
        legacy_control=LEGACY_CONTROL,
        attestation=AttestationSpec(
            path=attestation_path,
            root=WORKSPACE,
            inputs=Inputs(ATTEST_ENTRY, ATTEST_EXTRA, ATTEST_SOURCE_ROOTS),
            case_ids=lambda: [g.id for g in load_golden(GOLDEN_PATH)],
            preconditions=database_check,
        ),
    )


if __name__ == "__main__":
    sys.exit(main())
