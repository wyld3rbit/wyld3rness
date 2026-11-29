"""`python -m findyfixy.oncall`: one incident on simprod through the harness's loop, every step in the event log.

    alert (from the storm driver) ─► the loop: observe, decide, check, act, verify, keep or undo, retry
                                   ─► resolved, or the safe state and handed over
    prints each event as it is stored, then one JSON line: the outcome, the tries, what is kept

simprod's storm driver runs this as its `loop` arm (`make oncall`), at the
moment its scripted arm would act, and judges the result with its own
scraper. The loop never learns the injected fault: it reads only the edge.

The signing pass is read from the file the vault set-up wrote; it is never
printed. The model, the windows and the budget come as arguments, so the
driver runs every incident under the same ones.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
from pathlib import Path
import sys
import time
from typing import Any

from findyfixy.diagnose import DEFAULT_EDGE, DEFAULT_LOG, RULE, graph_runner
from findyfixy.gather import live_sources, signals_of
from findyfixy.oncall.decide import ModelDecider, RunbookDecider, budgeted
from findyfixy.oncall.env import CustomerScraper, SimprodEnv
from findyfixy.oncall.rules import rules
from findyfixy.paths import PRICES
from wyld3rness.gather import gather
from wyld3rness.loop.budget import Budget
from wyld3rness.loop.credential import TransitSigner
from wyld3rness.loop.policy import Policy
from wyld3rness.loop.run import DEADLINE_S, Decider, LoopConfig, Outcome, run_incident
from wyld3rness.record import Journal, SQLiteStore
from wyld3rness.trace.prices import parse_prices

BUDGET_USD = 0.005  # per incident, at the reference prices (ADR 0008): about twice 12 worst-case small-model calls


def _print_event(event: Any) -> None:
    step = getattr(event, "step", "")
    detail = getattr(event, "error", "") or getattr(event, "outcome", "")
    print(f"  {event.seq:>3} {event.kind:<8} {step} {detail}".rstrip(), flush=True)


def summary(out: Outcome, start_unix: float) -> dict[str, Any]:
    """The outcome as one JSON object; times on the wall clock, so the driver can put them on its own. Pure."""
    return {
        "ended": out.ended,
        "reason": out.reason,
        "kept": [a.label() for a in out.kept],
        "tries": [
            {
                "number": t.number,
                "actions": [a.label() for a in t.actions],
                "verdict": t.verdict,
                "acted_at_unix": round(start_unix + t.t_act, 3),
                "reasons": list(t.reasons),
                "cause": t.detail.get("diagnosis", {}).get("cause") or t.detail.get("runbook", {}).get("cause"),
            }
            for t in out.tries
        ],
        "safe_undos": [u.action.label() for u in out.safe_undos],
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Run one incident; exit 0 when resolved, 1 when handed over."""
    p = argparse.ArgumentParser(prog="findyfixy-oncall", description=__doc__.splitlines()[0])
    p.add_argument("--incident", required=True, help="the incident id; one log per id")
    p.add_argument("--edge", default=DEFAULT_EDGE)
    p.add_argument("--vault", default="http://127.0.0.1:8200", help="the vault that signs each action")
    p.add_argument("--sign-pass", type=Path, required=True, help="file holding the sign-only vault pass")
    p.add_argument("--wait", type=float, required=True, help="WAIT, from the environment's pilot")
    p.add_argument("--hold", type=float, required=True, help="HOLD, from the environment's pilot")
    p.add_argument("--decider", choices=["model", "runbook"], default="model")
    p.add_argument("--budget-usd", type=float, default=BUDGET_USD)
    p.add_argument("--deadline", type=float, default=DEADLINE_S, help="no new try after this many seconds")
    p.add_argument("--log", type=Path, default=DEFAULT_LOG)
    args = p.parse_args(argv)

    start_unix = time.time()
    scraper = CustomerScraper(f"{args.edge.rstrip('/')}/customers/metrics").run()
    alert = {"incident": args.incident, "rule": RULE}
    env = SimprodEnv(args.edge, alert, scraper)
    decider: Decider
    if args.decider == "model":
        budget = Budget(args.budget_usd, parse_prices(PRICES.read_text(encoding="utf-8")))
        from findyfixy.llm import ollama_ask
        from findyfixy.triage.diagnosis import Diagnosis

        def ask(model: str, prompt: str, **kw: Any) -> str:
            return ollama_ask(model, prompt, schema=Diagnosis, **kw)

        decider = ModelDecider(graph_runner(budgeted(ask, budget)), env.customers_rate)
    else:
        decider = RunbookDecider(lambda: signals_of(gather(live_sources(args.edge))), env.customers_rate)
    signer = TransitSigner(args.vault, args.sign_pass.read_text().strip())
    config = LoopConfig(wait_s=args.wait, hold_s=args.hold, deadline_s=args.deadline)
    args.log.parent.mkdir(parents=True, exist_ok=True)
    try:
        with SQLiteStore(args.log) as store, Journal(store, args.incident, on_event=_print_event) as journal:
            out = run_incident(env, decider, config, Policy(rules(args.edge)), signer, journal, alert)
    finally:
        scraper.stop()
    print(json.dumps(summary(out, start_unix)), flush=True)
    return 0 if out.resolved else 1


if __name__ == "__main__":
    sys.exit(main())
