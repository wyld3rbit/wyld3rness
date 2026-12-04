"""Day 7: incidents recorded from simprod, as FindyFixy reads them: a case, a memory row, the true labels.

    simprod results (git-ignored)          data/simprod/incidents.jsonl (versioned)
    incidents-<UTC>.json ──import──────►   one row per recorded incident:
    incidents-partial-<UTC>.json           the alert, the signals, cause, fix, severity
                                                  │
                         ┌────────────────────────┼─────────────────────────┐
                         ▼                        ▼                         ▼
                 render_case(row)          memory_row(row)            labels(row)
                 what a responder has      a past incident in the     cause, fix: what the
                 when the fix goes in:     memory: the case as its    gate grades against
                 alert, metrics, deploys   timeline, its postmortem

Why the data is copied out of simprod's results
    The results folder is git-ignored and every run writes a new file. The
    golden set must be versioned with the code that is graded on it, so the
    import writes one committed file, and the golden set and the memory are
    built from it. FindyFixy never imports simprod: it reads simprod's results
    as data, as an on-call system reads another team's telemetry.

Why the case is rendered by code, from the raw signals
    The case is what the agent reads. Every metric of every service goes in,
    except health and scrape routes and empty counters; a histogram becomes
    its mean. Nothing is chosen for being the symptom of a kind: a selection
    would carry the answer. Live signals are rendered by the same function
(findyfixy/gather.py, findyfixy/diagnose.py).

Why a past incident's postmortem is written by code
    A recorded incident's cause and fix are known: they are what was injected
    and what ended it. Its memory row says so in a fixed form, as a postmortem
    would, so a recalled incident teaches the cause and the kind of fix. The
    summary lists only the failed payments by outcome, which every incident
    has, so no kind gets a richer summary than another.

Counters are cumulative since each service started (every storm starts on
fresh containers): a rate would need two scrapes, and every recorded incident
has one. Step 4 gathers live signals in the same form (findyfixy/gather.py)
and leaves rates out: on these snapshots a nearest neighbour already tells the
kinds apart in 99 of 100 (ADR 11-29, step 4).

Why a queue-path incident has a twin
    simprod runs the same seeded storm on the direct path or the queue path,
    so a storm recorded on both gives two incidents with one draw: the same
    kind, the same hot key, the same deploy. They keep separate ids (the queue
    one ends in QUEUE_SUFFIX) and share a storm (`storm_of`). A case holds out
    its twin with itself: the twin carries the same answer, targets included.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import json
from pathlib import Path
import sys
from typing import Any

from findyfixy.paths import DATA
from findyfixy.triage.diagnosis import CAUSE_SERVICE, CAUSES, PlainAction, TargetedAction, fix_action, fix_label

RECORDED_PATH = DATA / "simprod" / "incidents.jsonl"
LEDGER_PATHS = ("direct", "queue")  # simprod's paths from the gateway to the ledger, direct first
QUEUE_SUFFIX = "-queue"  # a queue-path incident's id: its direct twin's id and this
# simprod's action endpoints as the diagnosis's typed actions, and where each one's target is.
ENDPOINTS: dict[str, tuple[str, str | None]] = {
    "/gateway/actions/backoff": ("backoff_on", None),
    "/gateway/actions/rate-cap": ("rate_cap", "key"),
    "/gateway/actions/rollback": ("rollback", "deploy_id"),
    "/gateway/actions/notify-async": ("notify_async", None),
    "/gateway/actions/rotate-credential": ("rotate_credential", None),
    "/gateway/actions/pool-size": ("raise_pool", None),
    "/ledger/actions/disk-quota": ("raise_quota", "shard"),
}
SKIPPED_ROUTES = ('route="/healthz"', 'route="/metrics"')


def fix_of(actions: Sequence[Mapping[str, Any]]) -> list[TargetedAction | PlainAction]:
    """The typed fix from the actions simprod applied. Raises on an unknown endpoint or a refused action."""
    fix = []
    for applied in actions:
        if applied.get("status") != 200:
            raise ValueError(f"the fix was refused: {applied.get('path')} {applied.get('status')}")
        name, field = ENDPOINTS[applied["path"]]
        target = None if field is None else str(applied["body"][field])
        fix.append(fix_action(name, target))
    return fix


def from_simprod(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    """One row per recorded incident in a simprod results file. Pure. Unrecorded storms are left out."""
    rows = []
    date = str(report["started_utc"])[:10]
    path = report.get("path", "direct")
    if path not in LEDGER_PATHS:  # the id below tells the two apart, and no other
        raise ValueError(f"a results file from an unknown simprod path: {path}")
    for inc in report["incidents"]:
        if not inc.get("recorded"):
            continue
        fix = fix_of(inc["fix"])
        rows.append(
            {
                "id": f"SIM-{inc['storm']['id']}{QUEUE_SUFFIX if path == 'queue' else ''}",
                "date": date,
                "cause": inc["cause"],
                "fix": [a.model_dump() for a in fix],
                "fix_label": fix_label(fix),
                "severity": inc["severity"].lower(),
                "failed_share": inc["impact"]["failed_share"],
                "alert": inc["alert"],
                "signals": inc["signals"],
                "partial": bool(report.get("partial", False)),
                "path": path,
                "faults_version": inc["faults_version"],
                "impact_version": inc["impact_version"],
            }
        )
    return rows


def _metric_lines(metrics: Mapping[str, float]) -> list[str]:
    """One service's metrics as lines: empty counters, health and scrape routes left out, histograms as means."""
    lines, means = [], []
    for name, value in metrics.items():
        if any(route in name for route in SKIPPED_ROUTES):
            continue
        if "_sum" in name:
            count = metrics.get(name.replace("_sum", "_count", 1), 0)
            if count:
                means.append(f"  {name.replace('_sum', '_mean', 1)} {value / count:.1f}")
            continue
        if "_count" in name or ("_total" in name and value == 0):
            continue
        lines.append(f"  {name} {value:g}")
    return lines + means


def render_case(row: Mapping[str, Any]) -> str:
    """What a responder has when the fix goes in: the alert, recent deploys, every service's metrics. Pure."""
    # The alert's rule only: when the fault began is the injected truth, which a responder never has.
    lines = [f"Alert: customers' payment failures are {row['alert']['rule']}."]
    deploys = row["signals"]["deploys"]
    if deploys is None:
        lines.append("Recent deploys: not available")
    else:
        lines.append("Recent deploys:" + ("" if deploys else " none"))
    for d in deploys or []:
        state = "rolled back" if d["rolled_back"] else "live"
        lines.append(f"  {d['id']}: {d['setting']} {d['previous']:g} -> {d['value']:g} ({state})")
    lines.append("Metrics now (counters since each service started):")
    for service, metrics in row["signals"]["metrics"].items():
        lines.append(f"{service}:")
        lines.extend(_metric_lines(metrics))
    # A source that could not be read is named, never left out: a case with a
    # service missing must not read as complete (wyld3rness/gather.py).
    errors = row["signals"].get("errors") or []
    if errors:
        lines.append("Not available (the read failed):")
        lines.extend(f"  {e}" for e in errors)
    return "\n".join(lines)


def _failed_by_outcome(row: Mapping[str, Any]) -> str:
    """The customers' failed payments by outcome, from the gateway's counter."""
    prefix = 'gateway_payments_total{outcome="'
    failed = {
        name[len(prefix) : -2]: value
        for name, value in row["signals"]["metrics"].get("gateway", {}).items()
        if name.startswith(prefix) and not name.startswith(prefix + 'ok"') and value
    }
    return ", ".join(f"{outcome} {value:g}" for outcome, value in sorted(failed.items())) or "none counted"


def memory_row(row: Mapping[str, Any]) -> dict[str, str]:
    """A recorded incident as a past incident in memory, in the memory's four sections. Pure."""
    return {
        "id": row["id"],
        "service": CAUSE_SERVICE[row["cause"]],
        "severity": row["severity"],
        "date": row["date"],
        "summary": f"Payments failed ({row['failed_share']:.0%}); failed by outcome: {_failed_by_outcome(row)}.",
        "timeline": render_case(row),
        "root_cause": f"{row['cause']}: {CAUSES[row['cause']]}.",
        "remediation": row["fix_label"],
    }


def labels(row: Mapping[str, Any]) -> dict[str, str]:
    """The labels a diagnosis is graded on."""
    return {"cause": row["cause"], "fix": row["fix_label"]}


def storm_of(incident_id: str) -> str:
    """The storm an incident was recorded from: its direct-path id, which its queue-path twin shares. Pure."""
    return incident_id.removesuffix(QUEUE_SUFFIX)


def read_recorded(path: Path = RECORDED_PATH) -> list[dict[str, Any]]:
    """Every recorded incident in the versioned file."""
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def write_recorded(rows: Iterable[Mapping[str, Any]], path: Path = RECORDED_PATH) -> int:
    """Write the rows, sorted by id, one JSON object a line. Returns how many. Raises on a duplicate id."""
    ordered = sorted(rows, key=lambda r: r["id"])
    ids = [r["id"] for r in ordered]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate incident ids across the results files")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in ordered), encoding="utf-8")
    return len(ordered)


def main(argv: Sequence[str] | None = None) -> int:
    """`findyfixy-import-incidents RESULTS.json...`: write data/simprod/incidents.jsonl from simprod's results."""
    paths = [Path(a) for a in (sys.argv[1:] if argv is None else argv)]
    if not paths:
        print("usage: findyfixy-import-incidents <simprod incidents results .json>...", file=sys.stderr)
        return 2
    rows = [row for p in paths for row in from_simprod(json.loads(p.read_text(encoding="utf-8")))]
    n = write_recorded(rows)
    print(f"wrote {n} incidents to {RECORDED_PATH.relative_to(DATA.parent)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
