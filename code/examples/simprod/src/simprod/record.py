"""The recorder: one incident per seeded storm, every label computed by code, none by a model.

    for each storm (seeded, the eight kinds in turn):
        reset ─► warm ─► inject the fault (sealed) ─► DETECT_S
            ─► snapshot what an operator would read: every service's metrics, the deploy log
            ─► apply the storm's fix (signed, through the edge) ─► wait WAIT ─► hold HOLD
        then, from what customers saw:
            alert     the harness's alert rule (wyld3rness/loop/impact.py)
            end       the verdict's recovery, or the end of the stream
            impact    the share of customer requests that failed between them
            severity  the harness's rule on that share
        ─► one incident: the alert, the signals, the deploys, the true cause, the fix,
           the impact and the severity, appended to results/incidents-<UTC>.json

Why this replaces the synthetic corpus: its severity was drawn at random for 12
of its 20 kinds, so a model asked for it was graded on a guess. Here the cause
is the injected fault (known because it was injected, and sealed from the
agent), the fix is the one the controls proved, and the severity follows from
the measured stream by a rule written down before any run.

The signals are taken at the moment the fix goes in, DETECT_S after the fault:
what an operator holds when deciding, not a reconstruction. A storm is kept with
`recorded: false` and the reason when its alert never fires before the incident
ends, or when it cannot be judged (a warm-up that was not clean, a counter
reset, a scrape gap: controls.py `invalid`). One that cannot be judged is run
once more, both tries kept, as in the controls. Nothing is dropped silently.

Run with `make record-incidents` (simprod running: `make sim-up`). It needs the
pilot's WAIT_S and HOLD_S (controls.py), like the controls.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import UTC, datetime
import json
import re
import sys
import time
from typing import Any
import urllib.request

from simprod import controls, loadtest, vault
from simprod.faults import FAULTS_VERSION, KINDS, PARTIAL_KINDS, Storm, storms
from wyld3rness.loop.impact import ALERT_BURN, IMPACT_VERSION, SEV1_SHARE, SEV2_SHARE, alert_at, impact
from wyld3rness.loop.verdict import Second

JSON = dict[str, Any]
RECORD_SEED = 23  # fresh: never used by the pilot (3) or the controls (11)
RECORD_STORMS = 100
RECORD_PARTIAL_SEED, RECORD_PARTIAL_STORMS = (
    29,
    13,
)  # the partial draws (faults.py): fresh seed, as many as a kind gets in 100
SERVICES = ("gateway", "ledger", "notifications", "customers")
_SAMPLE = re.compile(r"^([a-z_][a-z0-9_]*)(\{[^}]*\})?\s+(\S+)$")


def samples(metrics_text: str) -> dict[str, float]:
    """Every sample in a Prometheus text page except histogram buckets, by its full name with labels. Pure.

    Buckets are left out because the sum and count carry the same story in a
    tenth of the space, and a record is read by people and by the agent.
    """
    out = {}
    for line in metrics_text.splitlines():
        m = _SAMPLE.match(line)
        if m and not m.group(1).endswith("_bucket"):
            out[m.group(1) + (m.group(2) or "")] = float(m.group(3))
    return out


def get(path: str, edge: str = controls.EDGE) -> str:
    """One GET through the edge. Raises OSError on failure."""
    with urllib.request.urlopen(edge + path, timeout=5) as r:
        body: bytes = r.read()
        return body.decode()


def snapshot(edge: str = controls.EDGE) -> JSON:
    """What an operator reads now: every service's metrics and the deploy log. A failed read is kept as an error."""
    out: JSON = {"metrics": {}, "deploys": None, "errors": []}
    for service in SERVICES:
        try:
            out["metrics"][service] = samples(get(f"/{service}/metrics", edge))
        except OSError as exc:
            out["errors"].append(f"{service}: {type(exc).__name__}: {exc}")
    try:
        out["deploys"] = json.loads(get("/gateway/deploys", edge))["deploys"]
    except (OSError, ValueError, KeyError) as exc:
        out["errors"].append(f"deploys: {type(exc).__name__}: {exc}")
    return out


def incident(storm: Storm, run: JSON, signals: JSON) -> JSON:
    """One incident from a finished storm: the labels follow from the stream and the injected fault. Pure."""
    series = [Second(t, ok, failed) for t, ok, failed in run["series"]]
    base: JSON = {
        "id": f"inc-{storm.id}",
        "faults_version": FAULTS_VERSION,
        "impact_version": IMPACT_VERSION,
        "storm": asdict(storm),
        "cause": storm.kind,
        "fix": run["actions"],
        "signals": signals,
        "invalid": run["invalid"],
    }
    if run["invalid"] or not run["warm_ok"]:
        why = "; ".join(run["invalid"]) or "the warm-up was not clean"
        return {**base, "recorded": False, "reason": f"could not be judged: {why}"}
    end = run["recovered_at"] if run["recovered_at"] is not None else series[-1].t
    t_alert = alert_at(series, after_t=run["t_fault"])
    if t_alert is None or t_alert >= end:
        return {**base, "recorded": False, "reason": "the alert never fired before the incident ended"}
    found = impact(series, t_alert, end)
    return {
        **base,
        "recorded": True,
        "alert": {
            "t": t_alert,
            "after_fault_s": round(t_alert - run["t_fault"], 2),
            "rule": f"more than {ALERT_BURN}x the SLO's failures over the judging window",
        },
        "recovered": run["recovered"],
        "impact": {
            "start": found.start,
            "end": found.end,
            "duration_s": round(found.end - found.start, 2),
            "requests": found.requests,
            "failed": found.failed,
            "failed_share": round(found.failed_share, 4),
            "customer_minutes": run["customer_minutes"],
        },
        "severity": found.severity,
        "severity_rule": f"SEV1 above {SEV1_SHARE:.0%} failed, SEV2 above {SEV2_SHARE:.0%}, else SEV3",
    }


def record_one(storm: Storm, wait_s: int, hold_s: int) -> JSON:
    """Run one storm with its fix and return its incident."""
    with controls.live_storm(storm, "scripted", controls.RATE, wait_s, hold_s) as live:
        signals = snapshot()
        live.record["actions"] = [controls.signed_act(*a) for a in storm.fix(controls.RATE)]
        time.sleep(wait_s)
        live.cover(live.t_act + wait_s + hold_s + 2)
    return incident(storm, live.record, signals)


def record(n: int, seed: int, partial: bool = False) -> int:
    """Record `n` incidents from seed `seed`, of the partial draws if `partial`; saves after every storm."""
    if controls.WAIT_S is None or controls.HOLD_S is None:
        print("WAIT_S and HOLD_S are not set: run `make controls-pilot` and record them first", file=sys.stderr)
        return 2
    report: JSON = {
        "started_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "rate": controls.RATE,
        "seed": seed,
        "partial": partial,
        "wait_s": controls.WAIT_S,
        "hold_s": controls.HOLD_S,
        "conditions": loadtest.conditions(),
        "incidents": [],
    }
    out = controls.results_path("incidents-partial" if partial else "incidents")
    report["not_judged_first"] = []  # first tries that could not be judged, kept
    for storm in storms(n, controls.RATE, seed, PARTIAL_KINDS if partial else KINDS, partial):
        inc = record_one(storm, controls.WAIT_S, controls.HOLD_S)
        if not inc["recorded"] and inc["reason"].startswith("could not be judged"):
            report["not_judged_first"].append(inc)
            inc = {**record_one(storm, controls.WAIT_S, controls.HOLD_S), "second_try": True}
        report["incidents"].append(inc)
        controls.save(report, out)
        level = inc.get("severity", "not recorded")
        share = inc.get("impact", {}).get("failed_share", "-")
        print(f"{storm.id:<8} {storm.kind:<19} {level:<12} failed {share}", flush=True)
    report["complete"] = True
    controls.save(report, out)
    print(f"\nresults: {out}", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    """`simprod-record [--partial] [--n N] [--seed S]`."""
    parser = argparse.ArgumentParser(prog="simprod-record", description=__doc__.splitlines()[0])
    parser.add_argument("--partial", action="store_true", help="the partial draws (faults.py), seed 29, 13 storms")
    parser.add_argument("--n", type=int)
    parser.add_argument("--seed", type=int)
    args = parser.parse_args(argv)
    n = args.n if args.n is not None else (RECORD_PARTIAL_STORMS if args.partial else RECORD_STORMS)
    seed = args.seed if args.seed is not None else (RECORD_PARTIAL_SEED if args.partial else RECORD_SEED)
    if controls.WAIT_S is None or controls.HOLD_S is None:
        return record(n, seed, args.partial)  # refuses with its message before anything is started or restored
    try:
        vault.check()
    except Exception as exc:
        print(f"the vault is not ready ({exc}): run `make sim-up`", file=sys.stderr)
        return 2
    try:
        return record(n, seed, args.partial)
    finally:
        try:
            loadtest.compose("--profile", "storm", "stop", "customers")
        except Exception as exc:
            print(f"could not stop the customers service ({exc})", file=sys.stderr)
        loadtest.restore()


if __name__ == "__main__":
    sys.exit(main())
