"""Day 7: the golden set of recorded incidents, and the two baselines the agent is set against.

    data/simprod/incidents.jsonl ──build_golden──► data/simprod/golden.jsonl
    (every recorded incident)                      PER_CAUSE cases of each cause on each
                                                   simprod path, drawn by SEED, spread
                                                   across severities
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

Why every case's group is its cause, and its path
    The report then shows the accuracy per cause, so a model that is right on
    seven causes and always wrong on one shows the one, instead of an average
    that hides it. A queue-path case's group also names the path: there a fault
    shows in another service than its own, and the report keeps that apart.

Why the direct path's cases come first and stay the same
    The cases are drawn path by path, the direct path first, with one random
    stream, so adding the queue path's incidents leaves the direct path's 40
    cases exactly as they were and appends the queue path's after them. A
    storm already drawn on one path is not drawn again on the other: its twin
    has the same answer, and two cases of one storm would count it twice.

Why the memory keeps every recorded incident and holds out one at a time
    The case's own incident, and its twin on the other path, are removed from
    recall while it is graded (adapter.holdout). Every other incident stays,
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
    ceiling, not a typical runbook. It has no catch-all rule: a storm no rule
    recognises gets no answer, graded as a miss, where the first build's last
    rule called anything else a retry storm (and was right on every golden
    case by that luck). The loop's experiment blinds it to some kinds
    (`runbook(..., blind=...)`) to stand for the runbook a real team has.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
import json
from pathlib import Path
import random
import statistics
import sys
from typing import Any

from pydantic import BaseModel

from findyfixy.gather import replayed_case
from findyfixy.paths import DATA
from findyfixy.recorded import RECORDED_PATH, labels, read_recorded, storm_of
from findyfixy.triage.diagnosis import CAUSES, PlainAction, TargetedAction, fix_action, fix_label
from wyld3rness.eval.case import Case

GOLDEN_PATH = DATA / "simprod" / "golden.jsonl"
PER_CAUSE = 5
PATHS = ("direct", "queue")  # simprod's paths, in the order cases are drawn
SEED = 7
# The answering model's 4096-token window is cut silently from the start, and a retry
# repeats the question. The queue path's cases carry the broker's per-line series and run
# longer than the synthetic set's cap of 3000; at 4000 the whole prompt still fits with
# room to spare (the research log has the largest prompt measured).
MAX_QUESTION_CHARS = 4000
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
    path: str = "direct"  # the simprod path its incident was recorded on (faults.py `LedgerPath`)


def build_golden(
    rows: Sequence[Mapping[str, Any]], per_cause: int = PER_CAUSE, seed: int = SEED
) -> list[DiagnosisCase]:
    """PER_CAUSE cases of each cause on each path recorded, drawn by `seed`, spread across severities. Pure.

    Within a cause the incidents are dealt by severity in turn (SEV3 first),
    so a cause that has small incidents gets some in the set. The direct path
    is drawn first, so a set without queue incidents is the same as before.
    """
    unknown = {r["path"] for r in rows} - set(PATHS)
    if unknown:
        raise ValueError(f"incidents on a path the set does not draw from: {sorted(unknown)}")
    rng = random.Random(seed)
    cases: list[DiagnosisCase] = []
    drawn: set[str] = set()  # the storms already in the set, on either path
    for path, cause in [(p, c) for p in PATHS if any(r["path"] == p for r in rows) for c in CAUSES]:
        mine = sorted(
            (r for r in rows if r["cause"] == cause and r["path"] == path and storm_of(r["id"]) not in drawn),
            key=lambda r: r["id"],
        )
        if len(mine) < per_cause:
            raise ValueError(f"{cause} on the {path} path: {len(mine)} recorded incidents, need {per_cause}")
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
        drawn.update(storm_of(r["id"]) for r in picked)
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
                    path=path,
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
    """One golden row as a harness case, grouped by its cause and, off the direct path, its path.

    `twin_id` is None: the twin on the other path is held out with the case
    (adapter.holdout), never offered as a paraphrase to recall.
    """
    return Case(
        id=golden.id,
        group=golden.cause if golden.path == "direct" else f"{golden.cause} ({golden.path})",
        question=golden.question,
        reference=f"Cause: {golden.cause}. Fix: {golden.fix}.",
        expected={"cause": golden.cause, "fix": golden.fix},
        meta={"source_id": golden.source_id, "twin_id": None, "path": golden.path},
    )


# ---- Baselines ----------------------------------------------------------------


def nearest_neighbour(recalled: Sequence[Mapping[str, Any]]) -> dict[str, str] | None:
    """The labels of the closest past incident, or None when recall found none. Pure."""
    return labels(recalled[0]) if recalled else None


def runbook(row: Mapping[str, Any], blind: Collection[str] = ()) -> dict[str, str] | None:
    """Rules on one incident's signals, in the order an operator checks them; None when no rule matches. Pure.

    Each rule reads one signal a person would put on a dashboard and names one
    cause and its fix. There is no catch-all: a storm the rules do not
    recognise gets no fix (None) instead of a wrong one, so a caller can hand
    it over or pass it on.

    `blind` names causes the runbook has no rule for, as a real runbook misses
    failures nobody has seen yet. Their rules are removed, nothing else: the
    remaining rules still run in order on the same signals. So a blinded
    kind's storm gets None when no other rule reads its signals, and another
    kind's fix when another rule genuinely does (blind to `compound`, a hot
    shard on a gateway that retries at once still shows the retry storm's
    signal, backoff off, and gets the retry storm's fix). Falling through to a
    rule that does not match would be a catch-all again, so it never happens.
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
    cap: list[TargetedAction | PlainAction] = [fix_action("rate_cap", top)] if top is not None else []

    # (cause, its signal, its fix), in the order an operator checks them. The fix is built only when the rule matches.
    rules: list[tuple[str, bool, Callable[[], list[TargetedAction | PlainAction]]]] = [
        ("config_push", bool(live), lambda: [fix_action("rollback", live[-1]["id"])]),
        ("disk_full", bool(full), lambda: [fix_action("raise_quota", s) for s in full]),
        ("expired_credential", bool(attempts.get("refused")), lambda: [fix_action("rotate_credential")]),
        ("pool_exhaustion", bool(attempts.get("nopool")), lambda: [fix_action("raise_pool")]),
        ("slow_dependency", notify_ms > NOTIFY_SLOW_MS, lambda: [fix_action("notify_async")]),
        ("hot_shard", runaway and backoff, lambda: cap),
        ("compound", runaway and not backoff, lambda: [*cap, fix_action("backoff_on")]),
        ("retry_storm", not backoff, lambda: [fix_action("backoff_on")]),
    ]
    for cause, matches, fix in rules:
        if matches and cause not in blind:
            return {"cause": cause, "fix": fix_label(fix())}
    return None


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
