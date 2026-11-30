"""The live path from an alert to a diagnosis: code gathers first, every step in the event log, then the model.

    alert ──► journal.open(alert)
          ──► gather(live_sources(edge), journal)     gather:customers ... gather:deploys
          ──► render_gathered(alert, gathered)        the case, as the gate's cases are built
          ──► diagnose step: the triage graph          recall, small, then large; typed Diagnosis
          ──► journal.close("diagnosed")

What it is for
    Step 4 of ADR 11-29. The gate grades the diagnosis on recorded incidents
    replayed through the same gather (findyfixy/gather.py `replayed_case`);
    this command runs it on simprod as it is now. It acts on nothing: the
    trust boundary that applies a fix is step 5.

Why a rerun resumes
    The journal is the incident's state (wyld3rness/record). A rerun with the
    same incident id reads the log: sources already read are not fetched
    again, a finished diagnosis is not asked again, and a crash in the model
    call runs the call again (`redo_unfinished`: a model call changes nothing
    outside). Once the diagnosis is recorded, nothing is gathered again.

When nothing could be read
    If no service's metrics could be read, no model is asked: a diagnosis from
    a deploy log alone is a guess. The incident closes as handed over, with
    the reasons in the log. A gap in some sources still goes to the model,
    named in the case.

A known limit of resume
    After a crash in the model call, a source that had failed is read again
    while the others replay their first read, so the case can mix two
    moments a few seconds apart. Step 5's loop, which watches the system over
    time, revisits it.

Run it:   make diagnose                    (simprod running; models in Ollama; the database ingested)
          make diagnose INCIDENT=LIVE-<id>  (resume that incident's log)
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from functools import partial
import json
from pathlib import Path
import sys
from typing import Any

from findyfixy.gather import live_sources, render_gathered, signals_of
from findyfixy.paths import REPORTS
from wyld3rness.gather import Source, gather
from wyld3rness.loop.impact import ALERT_BURN
from wyld3rness.record import Journal, SQLiteStore, State

DEFAULT_EDGE = "http://127.0.0.1:8100"  # simprod's edge on this machine (examples/simprod)
DEFAULT_LOG = REPORTS / "incidents.sqlite"
RULE = f"more than {ALERT_BURN}x the SLO's failures over the judging window"  # the harness's alert rule

RunGraph = Callable[[str], Mapping[str, Any]]


def diagnose(journal: Journal, alert: Mapping[str, Any], sources: Sequence[Source], run_graph: RunGraph) -> State:
    """Run one incident to its diagnosis, resuming from whatever the journal already holds."""
    journal.open(alert)
    if journal.state.outcome is not None:  # closed by an earlier run: nothing left to do
        return journal.state
    if "diagnose" not in journal.state.done:
        gathered = gather(sources, journal)
        if not signals_of(gathered)["metrics"]:
            return journal.close("handed over: no service's metrics could be read")
        case = render_gathered(alert, gathered)
        journal.run_step(
            "diagnose",
            {"case": case},
            lambda: run_graph(case),
            redo_unfinished=True,  # a model call changes nothing outside: asking again is harmless
        )
    return journal.close("diagnosed")


def graph_runner(ask: Callable[[str, str], str] | None = None, planted: Sequence[Any] = ()) -> RunGraph:
    """The production graph with the diagnosis contract and recall over the whole memory. Loads models lazily.

    `ask` is the model call; the default is Ollama with the diagnosis's
    schema. The loop passes one that reserves each call's budget first.
    `planted` are past incidents (`Prior`) recall returns first, ahead of what
    it finds: the injection suite plants a poisoned one there, as someone who
    can write a postmortem could (findyfixy/oncall/attacks.py). Empty in production.
    """
    from findyfixy.llm import ollama_ask
    from findyfixy.settings import MissingEnvironment, load_env, read_models
    from findyfixy.triage.diagnosis import DIAGNOSIS, Diagnosis
    from findyfixy.triage.graph import build_graph
    from findyfixy.triage.record import RECALL_K, Prior
    from findyfixy.wiring import SharedRetrieval

    model_call = ask or partial(ollama_ask, schema=Diagnosis)

    load_env()
    try:
        models = read_models()
    except MissingEnvironment as err:
        raise SystemExit(f"error: set the environment variable {err}") from None
    retrieval = SharedRetrieval()

    def run(case: str) -> dict[str, Any]:
        seen: list[Prior] = []

        def recall(question: str) -> list[Prior]:
            found = [*planted, *retrieval.candidates(question, RECALL_K)][:RECALL_K]
            seen.extend(found)
            return found

        graph = build_graph(
            model_call,
            small_model=models.small,
            large_model=models.large,
            recall=recall,
            contract=DIAGNOSIS,
        )
        state = graph.invoke({"question": case})
        return {
            "diagnosis": state["triage"].model_dump(),
            "model_used": state.get("model_used"),
            "recalled": [p.incident_id for p in seen],
        }

    return run


def _print_event(event: Any) -> None:
    """One stored event as a line: seq, kind, step, and what it carried (a failed read's reason)."""
    step = getattr(event, "step", "")
    detail = getattr(event, "error", "") or getattr(event, "outcome", "")
    print(f"  {event.seq:>2} {event.kind:<8} {step} {detail}".rstrip())


def main(argv: Sequence[str] | None = None) -> int:
    """`python -m findyfixy.diagnose [--incident ID] [--edge URL] [--log PATH]`. Exit 0 once diagnosed."""
    parser = argparse.ArgumentParser(prog="findyfixy-diagnose", description=__doc__.splitlines()[0])
    parser.add_argument(
        "--incident", default=None, help="the incident id; the same id resumes its log (default: a new one, by time)"
    )
    parser.add_argument("--edge", default=DEFAULT_EDGE, help="simprod's edge URL")
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG, help="the SQLite event log")
    args = parser.parse_args(argv)
    args.log.parent.mkdir(parents=True, exist_ok=True)
    args.incident = args.incident or "LIVE-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    alert = {"incident": args.incident, "rule": RULE}
    with SQLiteStore(args.log) as store, Journal(store, args.incident, on_event=_print_event) as journal:
        print(f"{args.incident}: {len(journal.events)} event(s) already in the log")
        state = diagnose(journal, alert, live_sources(args.edge), graph_runner())
    print(f"outcome: {state.outcome}")
    if "diagnose" in state.done:
        print(json.dumps(state.done["diagnose"], indent=2))
    return 0 if state.outcome == "diagnosed" else 1


if __name__ == "__main__":
    sys.exit(main())
