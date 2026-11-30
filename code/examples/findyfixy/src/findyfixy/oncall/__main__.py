"""`python -m findyfixy.oncall`: one incident on simprod through the harness's loop, every step in the event log.

    alert (from the storm driver) ─► the loop: observe, decide, check, act, verify, keep or undo, retry
                                   ─► resolved, or the safe state and handed over
    prints each event as it is stored, then one JSON line: the outcome, the tries, what is kept

simprod's storm driver runs this as its `loop` arm (`make oncall`), at the
moment its scripted arm would act, and judges the result with its own
scraper. The loop never learns the injected fault: it reads only the edge.

The signing pass is read from the file the vault set-up wrote; it is never
printed. The model, the windows and the budget come as arguments, so the
driver runs every incident under the same ones. So do the two settings an
experiment compares (`--partial`, `--no-early`; wyld3rness/loop/run.py), and
the summary names them. `--decider` is the model, the runbook alone, or the
chain (the harness's `Fallthrough`: the runbook's rule first, the model on
what it does not fix); `--runbook-blind` removes the runbook's rules for the
named causes, fixed for the whole run and never told which storm is which.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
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
from findyfixy.triage.diagnosis import CAUSES, Diagnosis
from wyld3rness.gather import gather
from wyld3rness.loop.budget import Budget
from wyld3rness.loop.credential import TransitSigner
from wyld3rness.loop.policy import Policy
from wyld3rness.loop.run import DEADLINE_S, DECIDED_BY, Decider, Fallthrough, LoopConfig, Outcome, run_incident
from wyld3rness.record import Charged, Journal, SQLiteStore
from wyld3rness.trace.prices import parse_prices

BUDGET_USD = 0.005  # per incident, at the reference prices (ADR 11-29): about twice 12 worst-case small-model calls


def _print_event(event: Any) -> None:
    step = getattr(event, "step", "")
    detail = getattr(event, "error", "") or getattr(event, "outcome", "")
    if event.kind == "charged":
        detail = f"{event.model} ${event.cost_usd:.6f} of ${event.limit_usd}"
    print(f"  {event.seq:>3} {event.kind:<8} {step} {detail}".rstrip(), flush=True)


def summary(
    out: Outcome,
    start_unix: float,
    config: LoopConfig | None = None,
    decider: str | None = None,
    blind: Sequence[str] = (),
    spend: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The outcome as one JSON object; times on the wall clock, so the driver can put them on its own. Pure.

    With `config`, it also names the loop's settings an experiment compares
    (`partial`, `early`), so a result file says which rules produced it; with
    `decider`, which decider ran, the causes its runbook was blind to, and for
    each try which decider answered it (`decided_by`: in a chain, the runbook
    or the model; otherwise the decider itself). With `spend`, what the
    incident's model calls cost against its limit (`spend_of`; a runbook alone makes none).
    """
    settings: dict[str, Any] = {} if config is None else {"partial": config.partial, "early": config.early}
    if decider is not None:
        settings.update(decider=decider, runbook_blind=list(blind))
    if spend is not None:
        settings.update(spend)
    return {
        **settings,
        "ended": out.ended,
        "reason": out.reason,
        "kept": [a.label() for a in out.kept],
        "tries": [
            {
                "number": t.number,
                "actions": [a.label() for a in t.actions],
                "dropped": [a.label() for a in t.dropped],
                "verdict": t.verdict,
                "acted_at_unix": round(start_unix + t.t_act, 3),
                "reasons": list(t.reasons),
                "cause": (t.detail.get("diagnosis") or {}).get("cause") or (t.detail.get("runbook") or {}).get("cause"),
                "decided_by": t.detail.get(DECIDED_BY) or decider,
            }
            for t in out.tries
        ],
        "safe_undos": [u.action.label() for u in out.safe_undos],
    }


def spend_of(events: Sequence[Any], limit_usd: float) -> dict[str, Any]:
    """What the incident's model calls cost, from its event log. Pure.

    From the log and not from this process's budget, so a run restarted after
    a crash still counts what the crashed run spent, as the room does.
    """
    charges = [e for e in events if isinstance(e, Charged)]
    return {
        "spent_usd": round(sum(e.cost_usd for e in charges), 8),
        "limit_usd": limit_usd,
        "model_calls": len(charges),
    }


def blind_kinds(text: str) -> tuple[str, ...]:
    """`--runbook-blind`: a comma list of causes, each one of the eight, in the catalogue's order. Pure.

    Raises (argparse's usage error) on an unknown cause, so a typo cannot
    silently leave the runbook seeing everything.
    """
    named = {k.strip() for k in text.split(",") if k.strip()}
    unknown = sorted(named - set(CAUSES))
    if unknown:
        raise argparse.ArgumentTypeError(f"unknown causes {unknown}; known: {', '.join(CAUSES)}")
    return tuple(c for c in CAUSES if c in named)


def main(argv: Sequence[str] | None = None) -> int:
    """Run one incident; exit 0 when resolved, 1 when handed over."""
    p = argparse.ArgumentParser(prog="findyfixy-oncall", description=__doc__.splitlines()[0])
    p.add_argument("--incident", required=True, help="the incident id; one log per id")
    p.add_argument("--edge", default=DEFAULT_EDGE)
    p.add_argument("--vault", default="http://127.0.0.1:8200", help="the vault that signs each action")
    p.add_argument("--sign-pass", type=Path, required=True, help="file holding the sign-only vault pass")
    p.add_argument("--wait", type=float, required=True, help="WAIT, from the environment's pilot")
    p.add_argument("--hold", type=float, required=True, help="HOLD, from the environment's pilot")
    p.add_argument(
        "--decider",
        choices=["model", "runbook", "chain"],
        default="model",
        help="chain: the runbook's rule on the first try, the model on every try it does not fix",
    )
    p.add_argument(
        "--runbook-blind",
        type=blind_kinds,
        default=(),
        metavar="CAUSE,CAUSE",
        help="causes the runbook has no rule for (comma list); the model alone ignores it",
    )
    p.add_argument("--budget-usd", type=float, default=BUDGET_USD)
    p.add_argument("--deadline", type=float, default=DEADLINE_S, help="no new try after this many seconds")
    p.add_argument(
        "--partial",
        choices=["whole", "allowed"],
        default="whole",
        help="a proposal with a refused action: refuse it whole, or apply its allowed actions",
    )
    p.add_argument(
        "--no-early", action="store_true", help="judge every try after all of WAIT, without the sequential test"
    )
    p.add_argument("--log", type=Path, default=DEFAULT_LOG)
    args = p.parse_args(argv)

    start_unix = time.time()  # the alert's time: the driver starts the loop when the alert fires
    scraper = CustomerScraper(f"{args.edge.rstrip('/')}/customers/metrics").run()
    alert = {"incident": args.incident, "rule": RULE}
    env = SimprodEnv(args.edge, alert, scraper)
    rulebook = RunbookDecider(
        lambda: signals_of(gather(live_sources(args.edge))), env.customers_rate, args.runbook_blind
    )
    decider: Decider = rulebook
    budget: Budget | None = None
    spend: dict[str, Any] | None = None
    if args.decider in ("model", "chain"):
        budget = Budget(args.budget_usd, parse_prices(PRICES.read_text(encoding="utf-8")))
        from findyfixy.llm import ollama_ask

        def ask(model: str, prompt: str, **kw: Any) -> str:
            return ollama_ask(model, prompt, schema=Diagnosis, **kw)

        model = ModelDecider(graph_runner(budgeted(ask, budget)), env.customers_rate)
        decider = model if args.decider == "model" else Fallthrough(rulebook, model, "runbook", "model")
    signer = TransitSigner(args.vault, args.sign_pass.read_text().strip())
    config = LoopConfig(
        wait_s=args.wait, hold_s=args.hold, deadline_s=args.deadline, partial=args.partial, early=not args.no_early
    )
    args.log.parent.mkdir(parents=True, exist_ok=True)
    try:
        with SQLiteStore(args.log) as store, Journal(store, args.incident, on_event=_print_event) as journal:
            if budget is not None:
                limit = budget.limit_usd
                budget.on_charge = lambda c: journal.charge(
                    c.model, c.reserved_usd, c.cost_usd, limit, c.input_tokens, c.output_tokens
                )
            policy = Policy(rules(args.edge, alert_unix=start_unix))
            out = run_incident(env, decider, config, policy, signer, journal, alert)
            spend = None if budget is None else spend_of(journal.events, budget.limit_usd)
    finally:
        scraper.stop()
    print(json.dumps(summary(out, start_unix, config, args.decider, args.runbook_blind, spend)), flush=True)
    return 0 if out.resolved else 1


if __name__ == "__main__":
    sys.exit(main())
