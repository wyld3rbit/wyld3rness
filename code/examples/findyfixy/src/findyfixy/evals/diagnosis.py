"""Day 7: the golden set of recorded incidents, and the two baselines the agent is set against.

    data/simprod/incidents.jsonl ──build_golden──► data/simprod/golden.jsonl
    (every recorded incident)                      PER_CAUSE cases of each cause, drawn
                                                   by SEED, spread across severities
                                                          │
                                       case: the rendered incident; expected: cause, fix
                                                          │
                     ┌────────────────────────────────────┼──────────────────────┐
                     ▼                                    ▼                      ▼
                 the agent                    nearest neighbour             runbook
                 (findyfixy-eval)             the closest past incident's   rules on the
                                              cause and fix, no model       signals, no model

What a case is
    The question is the incident as a responder has it when the fix goes in
    (findyfixy/recorded.py `render_case`), built by the live path on the
    recorded snapshot (findyfixy/gather.py `replayed_case`), so the gate grades
    the code a live incident runs. The reference is the true cause and fix in
    words, shown in a report beside the answer. The expected labels are
    the cause and the fix label, graded by exact match: the harness's eval
    runs no judge for these cases (`Session.metrics` is empty).

Why every case's group is its cause
    The report then shows the accuracy per cause, so a model that is right on
    seven causes and always wrong on one shows the one, instead of an average
    that hides it.

Why the memory keeps every recorded incident and holds out one at a time
    The case's own incident is removed from recall while it is graded
    (adapter.holdout), as for the synthetic set. Every other incident stays,
    other storms of the same kind included, as past incidents would in
    production.

Why two baselines, and both before the agent
    A model has to earn its cost against the simplest thing that works. The
    nearest neighbour is memory without a model: it measures how much a
    lookup of the past already answers. The runbook is rules a person writes
    once: it measures how much the signals already answer. If either matches
    the agent, the agent's cost buys nothing here, and the result says so.

Limits
    The runbook was written knowing the eight kinds, which an operator facing
    a new system would not. Every storm starts on fresh containers, so the
    only deploy in an incident's log is the bad one, and a rule "a live deploy
    means roll it back" cannot be wrong here. Both make the baselines a
    ceiling, not a typical runbook.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
from pathlib import Path
import random
import statistics
import sys
from typing import Any

from pydantic import BaseModel

from findyfixy.gather import replayed_case
from findyfixy.paths import DATA
from findyfixy.recorded import RECORDED_PATH, labels, read_recorded
from findyfixy.triage.diagnosis import CAUSES, PlainAction, TargetedAction, fix_action, fix_label
from wyld3rness.eval.case import Case

GOLDEN_PATH = DATA / "simprod" / "golden.jsonl"
PER_CAUSE = 5
SEED = 7
# The same cap as the synthetic set: the answering model's 4096-token window is
# cut silently from the start, and a retry repeats the question.
MAX_QUESTION_CHARS = 3000
# The runbook's line for a slow dependency: the gateway's mean wait on a
# notification, against about 6 ms when healthy. A mean, because the recorder
# keeps no histogram buckets; a share of slow calls moves it too.
NOTIFY_SLOW_MS = 100


class DiagnosisCase(BaseModel):
    """One golden case: a recorded incident, and what ended it."""

    id: str
    source_id: str
    cause: str
    fix: str
    severity: str
    question: str


def build_golden(
    rows: Sequence[Mapping[str, Any]], per_cause: int = PER_CAUSE, seed: int = SEED
) -> list[DiagnosisCase]:
    """PER_CAUSE cases of each cause, drawn by `seed`, spread across the severities each cause reached. Pure.

    Within a cause the incidents are dealt by severity in turn (SEV3 first),
    so a cause that has small incidents gets some in the set.
    """
    rng = random.Random(seed)
    cases: list[DiagnosisCase] = []
    for cause in CAUSES:
        mine = sorted((r for r in rows if r["cause"] == cause), key=lambda r: r["id"])
        if len(mine) < per_cause:
            raise ValueError(f"{cause}: {len(mine)} recorded incidents, need {per_cause}")
        by_level: dict[str, list[Mapping[str, Any]]] = {}
        for r in mine:
            by_level.setdefault(r["severity"], []).append(r)
        for level in by_level.values():
            rng.shuffle(level)
        queues = [by_level[k] for k in sorted(by_level, reverse=True)]  # sev3, sev2, sev1
        picked: list[Mapping[str, Any]] = []
        while len(picked) < per_cause:
            for queue in queues:
                if queue and len(picked) < per_cause:
                    picked.append(queue.pop())
        for r in sorted(picked, key=lambda r: r["id"]):
            question = replayed_case(r)  # the live path, on the recorded snapshot (findyfixy/gather.py)
            if len(question) > MAX_QUESTION_CHARS:
                raise ValueError(f"{r['id']}: the case is {len(question)} characters, over {MAX_QUESTION_CHARS}")
            cases.append(
                DiagnosisCase(
                    id=f"d{len(cases) + 1:02d}",
                    source_id=r["id"],
                    cause=r["cause"],
                    fix=r["fix_label"],
                    severity=r["severity"],
                    question=question,
                )
            )
    return cases


def write_golden(cases: Sequence[DiagnosisCase], path: Path = GOLDEN_PATH) -> None:
    """One case a line, in id order."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(c.model_dump_json() + "\n" for c in cases), encoding="utf-8")


def load_golden(path: Path = GOLDEN_PATH) -> list[DiagnosisCase]:
    """The committed golden set."""
    with path.open(encoding="utf-8") as handle:
        return [DiagnosisCase.model_validate_json(line) for line in handle if line.strip()]


def to_case(golden: DiagnosisCase) -> Case:
    """One golden row as a harness case, grouped by its cause. `twin_id` is None: these incidents have no twins."""
    return Case(
        id=golden.id,
        group=golden.cause,
        question=golden.question,
        reference=f"Cause: {golden.cause}. Fix: {golden.fix}.",
        expected={"cause": golden.cause, "fix": golden.fix},
        meta={"source_id": golden.source_id, "twin_id": None},
    )


# ---- Baselines ----------------------------------------------------------------


def nearest_neighbour(recalled: Sequence[Mapping[str, Any]]) -> dict[str, str] | None:
    """The labels of the closest past incident, or None when recall found none. Pure."""
    return labels(recalled[0]) if recalled else None


def runbook(row: Mapping[str, Any]) -> dict[str, str]:
    """Rules on one incident's signals, in the order an operator checks them. Pure.

    Each rule reads one signal a person would put on a dashboard. The last
    rule is the default: a gateway that retries at once, with nothing else
    wrong, is a retry storm.
    """
    metrics = row["signals"]["metrics"]
    gateway, ledger = metrics.get("gateway", {}), metrics.get("ledger", {})
    live = [d for d in row["signals"]["deploys"] if not d["rolled_back"]]
    full = sorted(
        name.split('shard="')[1].split('"')[0]
        for name, value in ledger.items()
        if name.startswith("ledger_disk_used_ratio") and value >= 1.0
    )
    attempts = {
        name.split('outcome="')[1].split('"')[0]: value
        for name, value in gateway.items()
        if name.startswith("gateway_ledger_attempts_total") and value
    }
    keys = {
        name.split('key="')[1].split('"')[0]: v for name, v in gateway.items() if name.startswith("gateway_top_keys")
    }
    top = max(keys, key=lambda k: keys[k]) if keys else None
    others = [v for k, v in keys.items() if k != top]
    runaway = top is not None and keys[top] > 10 * max(statistics.median(others) if others else 0.0, 1.0)
    notify_ms = gateway.get("gateway_notify_ms_sum", 0.0) / max(gateway.get("gateway_notify_ms_count", 0.0), 1.0)
    backoff = gateway.get("gateway_backoff_enabled", 1.0) == 1.0

    def answer(cause: str, *fix: TargetedAction | PlainAction) -> dict[str, str]:
        return {"cause": cause, "fix": fix_label(list(fix))}

    if live:
        return answer("config_push", fix_action("rollback", live[-1]["id"]))
    if full:
        return answer("disk_full", *(fix_action("raise_quota", s) for s in full))
    if attempts.get("refused"):
        return answer("expired_credential", fix_action("rotate_credential"))
    if attempts.get("nopool"):
        return answer("pool_exhaustion", fix_action("raise_pool"))
    if notify_ms > NOTIFY_SLOW_MS:
        return answer("slow_dependency", fix_action("notify_async"))
    if runaway and top is not None:
        cap = fix_action("rate_cap", top)
        return answer("hot_shard", cap) if backoff else answer("compound", cap, fix_action("backoff_on"))
    return answer("retry_storm", fix_action("backoff_on"))


def main(argv: Sequence[str] | None = None) -> int:
    """`findyfixy-golden`: rebuild data/simprod/golden.jsonl from data/simprod/incidents.jsonl and print it."""
    del argv
    cases = build_golden(read_recorded(RECORDED_PATH))
    write_golden(cases)
    for c in cases:
        print(f"{c.id} {c.source_id:<12} {c.severity} {c.cause:<19} {c.fix}")
    print(f"wrote {len(cases)} cases to {GOLDEN_PATH.relative_to(DATA.parent)}")
    print(json.dumps({"per_cause": PER_CAUSE, "seed": SEED}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
