"""`python -m findyfixy.oncall`: one incident on simprod through the harness's loop, every step in the event log.

    alert (from the storm driver) ─► the loop: observe, decide, check, act, verify, keep or undo, retry
                                   ─► resolved, or the safe state and handed over
    prints each event as it is stored, then one JSON line: the outcome, the tries, what is kept

simprod's storm driver runs this as its `loop` arm (`make oncall`), at the
moment its scripted arm would act, and judges the result with its own
scraper. The loop never learns the injected fault: it reads only the edge.

Every action goes to the actuator (wyld3rness/loop/actuator.py), which checks
it against the rules, has it signed and carries it out, and keeps its undo:
this process is given only its caller token, read from the file the vault
set-up wrote and never printed, and no signing pass. It runs in the `agent`
container (findyfixy/oncall/container.py), which holds that token, its gateway
key and the event log and nothing else. The
model, the windows and the budget come as arguments, so the driver runs every
incident under the same ones. So do the two settings an
experiment compares (`--partial`, `--no-early`; wyld3rness/loop/run.py), and
the summary names them. `--decider` is code first (the harness's
`Fallthrough`: the classifier's answer first, the model on every try after;
the default, ADR 12-01, Part 10), the model alone, the runbook alone, or the
chain (the runbook's rule first, the model on what it does not fix);
`--runbook-blind` removes the runbook's rules for the named causes and
`--classifier-blind` leaves them out of code's ranker's training, each fixed
for the whole run and never told which storm is which.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import sys
import time
from typing import Any

from findyfixy.diagnose import DEFAULT_EDGE, DEFAULT_LOG, RULE
from findyfixy.gather import live_sources, signals_of
from findyfixy.observability.prices import read_prices
from findyfixy.oncall.decide import ClassifierDecider, RunbookDecider, model_decider
from findyfixy.oncall.env import CustomerScraper, SimprodEnv
from findyfixy.oncall.rules import rules
from findyfixy.triage.diagnosis import CAUSES
from wyld3rness.gather import gather
from wyld3rness.loop.actuator import ActuatorEnv, ActuatorSigns
from wyld3rness.loop.budget import Budget
from wyld3rness.loop.policy import Policy
from wyld3rness.loop.run import DEADLINE_S, DECIDED_BY, Decider, Fallthrough, LoopConfig, Outcome, run_incident
from wyld3rness.record import Journal, SQLiteStore
from wyld3rness.record import spend as incident_spend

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
    classifier_blind: Sequence[str] = (),
) -> dict[str, Any]:
    """The outcome as one JSON object; times on the wall clock, so the driver can put them on its own. Pure.

    With `config`, it also names the loop's settings an experiment compares
    (`partial`, `early`), so a result file says which rules produced it; with
    `decider`, which decider ran, the causes its runbook and its ranker were blind to, and for
    each try which decider answered it (`decided_by`: in an order of two, the
    classifier or the runbook, or the model; otherwise the decider itself). With `spend`, what the
    incident's model calls cost against its limit (`wyld3rness.record.spend`; a runbook alone makes none).
    """
    settings: dict[str, Any] = {} if config is None else {"partial": config.partial, "early": config.early}
    if decider is not None:
        settings.update(decider=decider, runbook_blind=list(blind), classifier_blind=list(classifier_blind))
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
                "cause": next(
                    (d["cause"] for key in ("classifier", "diagnosis", "runbook") if (d := t.detail.get(key))), None
                ),
                "decided_by": t.detail.get(DECIDED_BY) or decider,
            }
            for t in out.tries
        ],
        "safe_undos": [u.action.label() for u in out.safe_undos],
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
    p.add_argument("--actuator", required=True, help="the actuator that checks, signs and carries out each action")
    p.add_argument("--caller-token", type=Path, required=True, help="file holding this agent's actuator token")
    p.add_argument("--wait", type=float, required=True, help="WAIT, from the environment's pilot")
    p.add_argument("--hold", type=float, required=True, help="HOLD, from the environment's pilot")
    p.add_argument(
        "--decider",
        choices=["code", "model", "runbook", "chain"],
        default="code",
        help="code: the classifier's answer on the first try, the model after; "
        "chain: the runbook's rule on the first try, the model on every try it does not fix",
    )
    p.add_argument(
        "--runbook-blind",
        type=blind_kinds,
        default=(),
        metavar="CAUSE,CAUSE",
        help="causes the runbook has no rule for (comma list); code first and the model alone ignore it",
    )
    p.add_argument(
        "--classifier-blind",
        type=blind_kinds,
        default=(),
        metavar="CAUSE,CAUSE",
        help="causes code's ranker is not trained on (comma list), standing in for a model that never saw them; "
        "only code first reads it",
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
    simprod = SimprodEnv(args.edge, alert, scraper)
    env = ActuatorEnv(simprod, args.actuator, args.caller_token, args.incident)

    def live_signals() -> Mapping[str, Any]:
        """The incident's signals, gathered now from the edge."""
        return signals_of(gather(live_sources(args.edge)))

    rulebook = RunbookDecider(live_signals, simprod.customers_rate, args.runbook_blind)
    decider: Decider = rulebook
    budget: Budget | None = None
    if args.decider in ("code", "model", "chain"):
        budget = Budget(args.budget_usd, read_prices())
        model = model_decider(budget, simprod.customers_rate)
        if args.decider == "model":
            decider = model
        elif args.decider == "chain":
            decider = Fallthrough(rulebook, model, "runbook", "model")
        else:
            from findyfixy.wiring import cause_ranker

            ranker = cause_ranker(args.classifier_blind)
            code = ClassifierDecider(live_signals, simprod.customers_rate, ranker)
            decider = Fallthrough(code, model, "classifier", "model")
    signer = ActuatorSigns()  # holds no key: the actuator signs
    config = LoopConfig(
        wait_s=args.wait, hold_s=args.hold, deadline_s=args.deadline, partial=args.partial, early=not args.no_early
    )
    args.log.parent.mkdir(parents=True, exist_ok=True)
    try:
        with SQLiteStore(args.log) as store, Journal(store, args.incident, on_event=_print_event) as journal:
            if budget is not None:
                limit = budget.limit_usd
                budget.on_charge = lambda c: journal.charge(
                    c.model, c.reserved_usd, c.cost_usd, limit, c.input_tokens, c.output_tokens, c.cached_input_tokens
                )
            policy = Policy(rules(args.edge, alert_unix=start_unix))
            out = run_incident(env, decider, config, policy, signer, journal, alert)
            spend = incident_spend(journal.events)  # from the log, so a restart counts the crashed run's calls too
    finally:
        scraper.stop()
    line = summary(out, start_unix, config, args.decider, args.runbook_blind, spend, args.classifier_blind)
    print(json.dumps(line), flush=True)
    return 0 if out.resolved else 1


if __name__ == "__main__":
    sys.exit(main())
