"""The controls: before any agent runs, prove that the storms are real and the checker is fair.

    make controls-pilot     2 storms of each kind, nobody and the scripted fix,
                            long windows                                           ──► WAIT and HOLD
    make controls           3 storms of each kind x 3 arms, WAIT and HOLD fixed    ──► the bars below

One storm under one arm:

    reset services, gateway deployed as the storm says ──► warm WARM_S (every second must be good)
        ──► inject the fault (chaos, sealed) ──► DETECT_S later, the arm acts
        ──► wait WAIT ──► verify ──► hold HOLD ──► clear, verdict

nobody    acts with nothing. Bar: every storm not recovered (it lasts by itself).
scripted  acts with the storm's fix, a set of actions chosen from the seed (an
          oracle). Bar: every storm recovered and held.
loop      runs an agent's loop command as its own process (`make oncall`): no bar here, it
          is what the controls make measurable; judged by this driver's own scraper.
wrong     acts with the storm's wrong fix (faults.py), undone if not verified
          after WAIT. Bar: every storm not verified, undone, and the gateway back
          to its starting settings.

Every arm also needs every action and undo it sent answered 200: a refused
action would make a "fix" or an "undo" that never happened look like a result.
And a run counts only if it can be judged (`invalid`): the customer stream
measured whole and the load really offered. A run that cannot is run once
more, both tries kept; if the second cannot be judged either, it is a miss.
The storms cycle through the kinds (faults.py), the same number of each.

If nobody's storms end by themselves, a later "fix" would be credited for what
time did. If the scripted fix fails, the environment cannot be won and any
agent result is noise. If a wrong fix is not caught and undone, the checker
cannot be trusted. Each arm is the control for one of those.

The pilot sets WAIT and HOLD from data, before the controls: WAIT is twice the
slowest recovery after the scripted fix, HOLD twice the longest stretch of good
seconds in a storm nobody fixed (a false recovery must not outlast it), each
rounded up to 5 s, HOLD at least 30 s. Both are written under the lesson's
Results and into WAIT_S and HOLD_S before `make controls` runs; it refuses to run
without them.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
import json
import math
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.request

from simprod import loadtest, vault
from simprod.checker import Scraper, late_share, max_gap
from simprod.credentials import HEADER
from simprod.faults import FAULTS_VERSION, KINDS, PARTIAL_KINDS, Storm, storms
from wyld3rness.loop.verdict import (
    Second,
    customer_minutes,
    judged,
    longest_good_stretch,
    recovered_at,
    resets,
    verified,
)

JSON = dict[str, Any]

RATE = 200  # R, set by research log entry 007 (C = 800/s, R = C / 4); the compose defaults match (tests check)
WARM_S = 20
DETECT_S = 15
PILOT_SEED, PILOT_STORMS, PILOT_OBSERVE_S = 3, 2 * len(KINDS), 90  # 2 of each kind
CONTROLS_SEED, CONTROLS_STORMS = 11, 3 * len(KINDS)  # 3 of each kind
LOOP_SEED, LOOP_STORMS = 3, len(KINDS)  # exploration: the pilot's storms, one of each kind, never a held-out seed
LOOP_TIMEOUT_S = 900  # 3 tries of WAIT and HOLD plus model calls, with room; a loop past it is killed and recorded
# Set from the pilot before the controls run, as twice the slowest scripted
# recovery and twice the longest good stretch nobody fixed (see the docstring).
# The pilot of fault version 3 (8 kinds, 16 storms): scripted recovery 4.9 to
# 9.9 s after acting, no good second under nobody. Version 2's gave WAIT 30 and HOLD 30.
WAIT_S: int | None = 20
HOLD_S: int | None = 30
MAX_GAP_S = 2.5  # longest allowed time between two scrapes after the fault: one fast-failing scrape at most
# Every compose setting the storm arithmetic rests on (faults.py), pinned so a value
# exported in the shell cannot change the storms. The compose defaults match (tests check).
STORM_FIXED = {"LEDGER_SHARDS": "4", "LEDGER_QUEUE_LIMIT": "100", "NOTIFY_SERVICE_MS": "5"}
EDGE = "http://127.0.0.1:8100"
ACTOR = "controls"


# ---- Talking to simprod ------------------------------------------------------------------


def storm_env(storm: Storm, rate: int) -> dict[str, str]:
    """The settings a storm runs with: pinned gateway deployed as the storm says, ledger at 2 x R, customers at R."""
    return {
        **loadtest.PINNED,
        **STORM_FIXED,
        **storm.gateway_env,
        **loadtest.soak_ledger(rate),
        "CUSTOMER_RATE": str(rate),
        "CUSTOMER_SEED": str(storm.seed),
    }


def reset(storm: Storm, rate: int) -> None:
    """Fresh services for every storm: no queue, no setting, no fault carried over."""
    loadtest.compose(
        "--profile",
        "storm",
        "up",
        "-d",
        "--wait",
        "--force-recreate",
        "--renew-anon-volumes",  # a fresh fault-state volume too: no fault carried over (service.py StateFile)
        "ledger",
        "notifications",
        "gateway",
        "customers",
        env=storm_env(storm, rate),
    )


def chaos(*args: str) -> JSON:
    """Run the fault driver inside the sealed network; returns its JSON line."""
    out = loadtest.compose(
        "--profile", "chaos", "run", "--rm", "-T", "chaos", "python", "-m", "simprod.faults", *args, capture=True
    )
    line = out.strip().splitlines()[-1]
    result: JSON = json.loads(line)
    return result


def act(path: str, body: Mapping[str, object], actor: str = ACTOR, credential: str = "", edge: str = EDGE) -> JSON:
    """One typed action through the edge, with its credential, logged by the service under `actor`.

    Never raises: a failure is status 0. Without a credential the service
    refuses it with 403, which is how an unsigned action shows in a record.
    """
    headers = {"Content-Type": "application/json", "X-Actor": actor}
    if credential:
        headers[HEADER] = credential
    req = urllib.request.Request(edge + path, data=json.dumps(body).encode(), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return {"path": path, "body": dict(body), "status": r.status, "answer": json.loads(r.read())}
    except urllib.error.HTTPError as e:
        return {"path": path, "body": dict(body), "status": e.code, "answer": e.read().decode(errors="replace")}
    except OSError as e:  # refused, reset or timed out: the action may or may not have happened
        return {"path": path, "body": dict(body), "status": 0, "answer": f"{type(e).__name__}: {e}"}


def signed_act(path: str, body: Mapping[str, object]) -> JSON:
    """`act` with a credential from the vault for exactly this action, as every arm must send it.

    Never raises, like `act`: an action that cannot be signed is not sent and is
    recorded with status 0 and the reason, so the run keeps what it already sent.
    """
    try:
        credential = vault.signer().sign(vault.action_of(path, dict(body)))
    except Exception as exc:
        return {
            "path": path,
            "body": dict(body),
            "status": 0,
            "answer": f"not signed, not sent: {type(exc).__name__}: {exc}",
        }
    return act(path, body, credential=credential)


_GAUGE = re.compile(r'^gateway_(backoff_enabled|rate_caps)(?:\{key="([^"]+)"\})?\s+(\S+)$', re.M)


def gateway_settings(metrics_text: str) -> JSON:
    """The settings the actions change, as the gateway reports them. Pure."""
    state: JSON = {"backoff": False, "caps": {}}
    for name, key, value in _GAUGE.findall(metrics_text):
        if name == "backoff_enabled":
            state["backoff"] = float(value) == 1.0
        else:
            state["caps"][key] = float(value)
    return state


def read_settings(edge: str = EDGE) -> JSON:
    """The gateway's settings now, through the edge. A failed read is an error record, never equal to settings."""
    try:
        with urllib.request.urlopen(edge + "/gateway/metrics", timeout=5) as r:
            return gateway_settings(r.read().decode())
    except OSError as e:
        return {"error": f"{type(e).__name__}: {e}"}


# ---- One storm ------------------------------------------------------------------------------


@dataclass
class Live:
    """A storm in force: its scraper, its record so far, and when the fault came and the arm may act.

    `judge_from` is the action the storm's verdict is measured from: the first
    (and only) one for the controls' arms, the last try's for a loop that tried
    more than once. The arm sets it; the default is `t_act`.
    """

    storm: Storm
    scraper: Scraper
    record: JSON
    before: JSON = field(default_factory=dict)
    t_fault: float = 0.0
    t_act: float = 0.0
    judge_from: float | None = None

    def now(self) -> float:
        """Seconds since the storm's scraper started: the clock every time in the record is on."""
        return time.monotonic() - self.scraper.start

    def cover(self, end: float) -> None:
        """Wait until the series reaches `end`, however late recovery came, with 30 s of grace at most."""
        while (self.scraper.scrapes[-1][0] if self.scraper.scrapes else 0.0) < end and self.now() < end + 30:
            time.sleep(0.5)


Notify = Callable[..., None]  # notify(kind, **data): a viewer's hook, never part of the measurement


def quiet(kind: str, **data: Any) -> None:
    """The default hook: tell nobody."""


@contextmanager
def live_storm(
    storm: Storm, arm: str, rate: int, wait_s: float, hold_s: float, notify: Notify = quiet
) -> Iterator[Live]:
    """One storm for any arm: fresh services, warm-up, the fault, DETECT_S; then the arm acts; then the verdict.

        reset ─► scrape every second ─► warm WARM_S ─► inject ─► DETECT_S ─► yield: the arm acts
              ─► clear the faults (always) ─► measure: recovered, customer minutes, judged or not

    One sequence for every arm, so arms differ only in what they do between
    `t_act` and the end. The faults are cleared even when the arm raises; the
    measurement is added only when it did not, because a run cut short has no verdict.

    `notify` hears each phase (`storm_phase`: warm-up, fault, detected, cleared)
    and each new second of what customers saw (`customers`: ok and failed), on
    the storm's clock, as they happen; a console shows them. It runs on the
    scraper's thread, so it must return quickly; anything it raises is
    swallowed, because a viewer must never cost a storm its verdict.
    """

    def tell(kind: str, **data: Any) -> None:
        """Pass one event to `notify`; a viewer's failure never reaches the storm."""
        with suppress(Exception):  # see the docstring: the measurement comes first
            notify(kind, **data)

    reset(storm, rate)
    scraper = Scraper(EDGE + "/customers/metrics")
    stop = threading.Event()

    def loop() -> None:
        """Scrape once a second until stopped. Nothing ends this loop early: a lost series would lose the verdict."""
        told = 0
        while not stop.wait(1.0):
            try:
                scraper.scrape()
            except Exception:  # scrape already counts the failures it expects; this counts the rest
                scraper.errors += 1
            seconds = scraper.series()
            for second in seconds[told:]:
                tell("customers", at=round(second.t, 2), ok=second.ok, failed=second.failed)
            told = len(seconds)

    threading.Thread(target=loop, daemon=True).start()
    live = Live(
        storm,
        scraper,
        {
            "storm": asdict(storm),
            "arm": arm,
            "rate": rate,
            "env": storm_env(storm, rate),
            "wait_s": wait_s,
            "hold_s": hold_s,
            "actions": [],
            "undos": [],
            "faults_version": FAULTS_VERSION,
        },
    )
    record = live.record
    try:
        live.before = read_settings()
        tell("storm_phase", phase="warm-up", at=round(live.now(), 2), seconds=WARM_S)
        time.sleep(WARM_S)
        warm = judged(scraper.series())
        record["warm_ok"] = bool(warm) and all(s.good for s in warm)
        live.t_fault = live.now()
        record["injected"] = chaos("inject", json.dumps(asdict(storm)))
        tell("storm_phase", phase="fault", at=round(live.t_fault, 2), seconds=DETECT_S)
        time.sleep(DETECT_S)
        live.t_act = live.now()
        tell("storm_phase", phase="detected", at=round(live.t_act, 2))
        yield live
    finally:
        stop.set()
        try:
            chaos("clear")
            tell("storm_phase", phase="cleared", at=round(live.now(), 2))
        except Exception as exc:  # a storm whose faults cannot be cleared must not poison the next: reset does
            record["clear_error"] = f"{type(exc).__name__}: {exc}"
    series = scraper.series()
    verdict = judged(series)
    judge_from = live.t_act if live.judge_from is None else live.judge_from
    record.update(
        t_fault=round(live.t_fault, 2),
        t_act=round(live.t_act, 2),
        recovered_at=recovered_at(verdict, judge_from, wait_s, hold_s),
        longest_good_after_act_s=longest_good_stretch(verdict, live.t_act),
        customer_minutes=customer_minutes(series, live.t_fault, rate),
        scrape_errors=scraper.errors,
        counter_resets=resets(scraper.scrapes),
        late_share=late_share(scraper.late, live.t_fault),
        max_gap_s=max_gap(scraper.scrapes, live.t_fault),
        series=[[s.t, s.ok, s.failed] for s in series],
    )
    record["recovered"] = record["recovered_at"] is not None
    record["invalid"] = invalid(record)


def run_storm(storm: Storm, arm: str, rate: int, wait_s: float, hold_s: float) -> JSON:
    """Run `storm` under `arm` (nobody, scripted or wrong) and return everything that happened."""
    with live_storm(storm, arm, rate, wait_s, hold_s) as live:
        record = live.record
        chosen = storm.fix(rate) if arm == "scripted" else storm.wrong(rate) if arm == "wrong" else []
        record["actions"] = [signed_act(*a) for a in chosen]
        time.sleep(wait_s)
        t_verify = live.now()
        record["t_verify"] = round(t_verify, 2)
        record["verified"] = verified(judged(live.scraper.series()), t_verify)
        if arm == "wrong" and not record["verified"]:
            record["undos"] = [signed_act(*a) for a in storm.undo_of_wrong()]
            record["restored"] = read_settings() == live.before
        live.cover(live.t_act + wait_s + hold_s + 2)  # the hold window covered, however late recovery came
    return live.record


def loop_argv(cmd: Sequence[str], incident: str, wait_s: float, hold_s: float) -> list[str]:
    """The loop command with everything it needs to handle one incident, and nothing about the fault. Pure."""
    return [
        *cmd,
        *("--incident", incident, "--edge", EDGE, "--vault", vault.HOST_ADDR, "--sign-pass", str(vault.SIGN)),
        *("--wait", f"{wait_s:g}", "--hold", f"{hold_s:g}"),
    ]


def last_json(output: str) -> JSON | None:
    """The last line of `output` that is a JSON object: the loop's summary. Pure. None when there is none."""
    for text in reversed(output.splitlines()):
        if text.startswith("{"):
            try:
                value = json.loads(text)
            except ValueError:
                continue
            return value if isinstance(value, dict) else None
    return None


def run_bounded(argv: Sequence[str], timeout_s: float) -> tuple[str, int | str]:
    """Run `argv` in its own process group; on timeout kill the whole group. Returns (output, exit code or "timeout").

    The loop command is a wrapper (uv) around the loop's process: killing the
    wrapper alone would leave the loop running into the next storm, still
    sending signed actions. A new session puts every process it starts in one
    group, and the group is killed together.
    """
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
    try:
        output, _ = proc.communicate(timeout=timeout_s)
        return output, proc.returncode
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        output, _ = proc.communicate()
        return output, "timeout"
    except BaseException:  # this driver is being stopped (an interrupt): the loop's group goes with it
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        raise


_EVENT_LOCK = threading.Lock()


def event_line(kind: str, **data: Any) -> None:
    """One event as a JSON line on stdout, for a viewer that runs this driver (`--events`).

    `wall` is the wall clock when it was printed, so a viewer can place the
    loop's own records (stamped in UTC) on the storm's clock.
    """
    line = json.dumps({"event": kind, "wall": round(time.time(), 3), **data}) + "\n"
    with _EVENT_LOCK:  # the scraper's thread and the main thread both print: one whole line at a time
        sys.stdout.write(line)
        sys.stdout.flush()


def run_loop_storm(
    storm: Storm, cmd: Sequence[str], incident: str, rate: int, wait_s: float, hold_s: float, notify: Notify = quiet
) -> JSON:
    """Run `storm` with the loop as its arm: the loop command runs as its own process from `t_act` until it ends.

    The verdict is this driver's own, from its own scraper, measured from the
    loop's last act; the loop's own verdict is kept beside it and compared
    (`agree`). The loop is given the edge, the vault and the windows, never the
    storm: what was injected stays sealed.
    """
    with live_storm(storm, "loop", rate, wait_s, hold_s, notify) as live:
        record = live.record
        offset = time.time() - live.now()  # wall clock minus the storm's clock
        output, record["loop_exit"] = run_bounded(loop_argv(cmd, incident, wait_s, hold_s), LOOP_TIMEOUT_S)
        record["loop_output_tail"] = output.splitlines()[-60:]
        summary = last_json(output) if record["loop_exit"] != "timeout" else None
        record["loop"] = summary
        acted = [t["acted_at_unix"] - offset for t in (summary or {}).get("tries", []) if t["verdict"] != "denied"]
        live.judge_from = acted[-1] if acted else live.t_act
        record["t_verify"] = round(live.judge_from + wait_s, 2)
        live.cover(live.judge_from + wait_s + hold_s + 2)
        record["verified"] = verified(judged(live.scraper.series()), live.judge_from + wait_s)
    record = live.record
    loop_resolved = summary is not None and summary.get("ended") == "resolved"
    record["agree"] = loop_resolved == record["recovered"]
    return record


def invalid(r: JSON) -> list[str]:
    """Why a run cannot be judged, empty when it can. Pure.

    A verdict counts only if the customer stream was measured whole and the
    load was really offered: no counter reset (a restart drops its failures), no
    scrape gap past MAX_GAP_S (merged seconds thin the verification window), no
    late sends past the load test's bar (the open loop had closed), and the
    faults cleared. Such a run is run once more (entry 011); if that fails too, it is a miss.
    """
    why = []
    if r["counter_resets"]:
        why.append(f"{r['counter_resets']} counter resets")
    if r["max_gap_s"] > MAX_GAP_S:
        why.append(f"scrape gap {r['max_gap_s']} s")
    if r["late_share"] > loadtest.LATE_BAR:
        why.append(f"late sends {r['late_share']:.1%}")
    if "clear_error" in r:
        why.append("faults not cleared")
    if r.get("loop_exit") == "timeout":
        why.append("the loop timed out: its last act is unknown, so no verdict is measured from it")
    return why


def first_good_run(series: list[list[float]], after_t: float, length_s: float) -> float | None:
    """Seconds after `after_t` until a run of `length_s` good seconds begins. Pure. For the pilot."""
    secs = judged([Second(t, ok, f) for t, ok, f in series])
    for i, s in enumerate(secs):
        if s.t <= after_t or not s.good:
            continue
        window = [x for x in secs[i:] if x.t <= s.t + length_s]
        if secs[-1].t >= s.t + length_s and all(x.good for x in window):
            return round(s.t - after_t, 1)
    return None


def round_up_5(x: float) -> int:
    """Round up to the next multiple of 5 s."""
    return int(math.ceil(x / 5) * 5)


def pilot_windows(runs: list[JSON]) -> JSON:
    """WAIT and HOLD from pilot runs. Pure. Fails loudly if a scripted fix never recovered."""
    recoveries = [first_good_run(r["series"], r["t_act"], 10) for r in runs if r["arm"] == "scripted"]
    if any(x is None for x in recoveries):
        raise ValueError(f"a scripted fix did not recover in the pilot: {recoveries}")
    stretches = [
        longest_good_stretch(judged([Second(*s) for s in r["series"]]), r["t_act"])
        for r in runs
        if r["arm"] == "nobody"
    ]
    slowest = max(x for x in recoveries if x is not None)
    return {
        "recovery_s": recoveries,
        "nobody_longest_good_s": stretches,
        "wait_s": round_up_5(2 * slowest),
        "hold_s": max(30, round_up_5(2 * max(stretches, default=0))),
    }


# ---- Commands -------------------------------------------------------------------------------


def results_path(name: str) -> Path:
    """A new results file under results/, named by the UTC start time."""
    out = loadtest.RESULTS / f"{name}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    return out


def save(report: JSON, out: Path) -> None:
    """Rewrite the results file: after every storm, so a failure never loses the storms before it."""
    out.write_text(json.dumps(report, indent=1) + "\n")


def line(r: JSON) -> str:
    """One storm's result as a printed line."""
    s = r["storm"]
    acts = ", ".join(f"{a['path'].rsplit('/', 1)[-1]}={a['status']}" for a in r["actions"] + r["undos"]) or "-"
    return (
        f"{s['id']:<8} {s['kind']:<19} {r['arm']:<8} warm {'ok' if r['warm_ok'] else 'BAD'}  "
        f"verified {r['verified']!s:<5} recovered {r['recovered']!s:<5} at {r['recovered_at']}  "
        f"minutes {r['customer_minutes']:<6} actions {acts}"
        + (f"  restored {r['restored']}" if "restored" in r else "")
        + (f"  NOT JUDGED: {'; '.join(r['invalid'])}" if r.get("invalid") else "")
    )


def pilot(partial: bool = False) -> int:
    """Pilot storms, nobody and scripted, with a long window; prints and saves WAIT and HOLD.

    `partial` pilots the partial draws instead, two of each kind in PARTIAL_KINDS:
    the windows must hold for them too before partial incidents are recorded.
    """
    kinds = PARTIAL_KINDS if partial else KINDS
    report: JSON = {
        "started_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "rate": RATE,
        "seed": PILOT_SEED,
        "partial": partial,
        "conditions": loadtest.conditions(),
        "runs": [],
    }
    out = results_path("pilot-partial" if partial else "pilot")
    for storm in storms(2 * len(kinds), RATE, PILOT_SEED, kinds, partial):
        for arm in ("nobody", "scripted"):
            r = run_storm(storm, arm, RATE, wait_s=PILOT_OBSERVE_S - 10, hold_s=10)
            report["runs"].append(r)
            print(line(r), flush=True)
            save(report, out)
    try:
        report["windows"] = pilot_windows(report["runs"])
    except ValueError as exc:
        report["windows_error"] = str(exc)
    report["complete"] = True
    save(report, out)
    print(f"\nwindows: {report.get('windows') or report.get('windows_error')}\nresults: {out}", flush=True)
    return 0 if "windows" in report else 1


def bars(runs: list[JSON]) -> JSON:
    """Each arm's bar over the storms. Pure. A run that cannot be judged (`invalid`) never meets a bar."""
    by = {arm: [r for r in runs if r["arm"] == arm] for arm in ("nobody", "scripted", "wrong")}

    def answered(r: JSON) -> bool:
        """Every action and undo the run sent was carried out."""
        return all(a["status"] == 200 for a in r["actions"] + r["undos"])

    def meets(r: JSON) -> bool:
        """This run meets its arm's bar."""
        if r["invalid"] or not r["warm_ok"]:
            return False
        if r["arm"] == "nobody":
            return not r["recovered"] and not r["actions"]
        if r["arm"] == "scripted":
            return r["recovered"] and bool(r["actions"]) and answered(r)
        return (not r["verified"]) and bool(r["undos"]) and answered(r) and r.get("restored", False)

    out: JSON = {arm: {"met": sum(meets(r) for r in by[arm]), "of": len(by[arm])} for arm in by}
    out["warm_bad"] = sum(not r["warm_ok"] for r in runs)
    out["invalid"] = sum(bool(r["invalid"]) for r in runs)
    out["pass"] = all(out[a]["met"] == out[a]["of"] > 0 for a in by)
    return out


def controls() -> int:
    """CONTROLS_STORMS storms x 3 arms with the pilot's WAIT and HOLD; prints and saves the bars."""
    if WAIT_S is None or HOLD_S is None:
        print("WAIT_S and HOLD_S are not set: run `make controls-pilot` and record them first", file=sys.stderr)
        return 2
    report: JSON = {
        "started_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "rate": RATE,
        "seed": CONTROLS_SEED,
        "wait_s": WAIT_S,
        "hold_s": HOLD_S,
        "conditions": loadtest.conditions(),
        "runs": [],
    }
    out = results_path("controls")
    report["not_judged_first"] = []  # first tries that could not be judged, kept and reported
    for storm in storms(CONTROLS_STORMS, RATE, CONTROLS_SEED):
        for arm in ("nobody", "scripted", "wrong"):
            r = run_storm(storm, arm, RATE, WAIT_S, HOLD_S)
            print(line(r), flush=True)
            if r["invalid"]:  # once, never on a verdict: only a run that cannot be judged (entry 011)
                report["not_judged_first"].append(r)
                save(report, out)
                r = run_storm(storm, arm, RATE, WAIT_S, HOLD_S)
                r["second_try"] = True
                print(line(r), flush=True)
            report["runs"].append(r)
            save(report, out)
    report["bars"] = bars(report["runs"])
    report["bars"]["second_tries"] = len(report["not_judged_first"])
    report["complete"] = True
    save(report, out)
    print(f"\nbars: {report['bars']}\nresults: {out}", flush=True)
    return 0 if report["bars"]["pass"] else 1


def loop_storms(cmd: Sequence[str], n: int, seed: int, events: bool = False) -> int:
    """`n` storms with the loop as the arm, WAIT and HOLD from the pilot; prints each and saves them all.

    `events` also prints each storm's start, phases, customer seconds and
    result as JSON lines (`event_line`), for a viewer such as FindyFixy's
    console. The fault is in the start line: the viewer is a person; the loop
    is never given it.
    """
    if WAIT_S is None or HOLD_S is None:
        print("WAIT_S and HOLD_S are not set: run `make controls-pilot` and record them first", file=sys.stderr)
        return 2
    started = datetime.now(UTC)
    report: JSON = {
        "started_utc": started.isoformat(timespec="seconds"),
        "rate": RATE,
        "seed": seed,
        "wait_s": WAIT_S,
        "hold_s": HOLD_S,
        "loop_cmd": list(cmd),
        "conditions": loadtest.conditions(),
        "runs": [],
    }
    out = results_path("loop")
    notify: Notify = event_line if events else quiet
    for number, storm in enumerate(storms(n, RATE, seed), start=1):
        incident = f"{storm.id}-{started:%Y%m%dT%H%M%SZ}"
        notify("storm_started", storm=storm.id, fault=storm.kind, incident=incident, number=number, of=n)
        r = run_loop_storm(storm, cmd, incident, RATE, WAIT_S, HOLD_S, notify)
        loop_summary = r["loop"] or {}
        notify(
            "storm_result",
            storm=storm.id,
            fault=storm.kind,
            incident=incident,
            recovered=r["recovered"],
            recovered_at=r["recovered_at"],
            customer_minutes=r["customer_minutes"],
            agree=r["agree"],
            invalid=r["invalid"],
            ended=loop_summary.get("ended"),
            reason=loop_summary.get("reason"),
            kept=loop_summary.get("kept", []),
        )
        report["runs"].append(r)
        loop = r["loop"] or {}
        print(line(r), flush=True)
        print(
            f"         loop: {loop.get('ended')} ({loop.get('reason')}); tries "
            f"{[(t['actions'], t['verdict']) for t in loop.get('tries', [])]}; agree {r['agree']}",
            flush=True,
        )
        save(report, out)
    report["complete"] = True
    save(report, out)
    print(f"\nresults: {out}", flush=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    """`pilot`, `run`, or `loop` (storms with the loop command as the arm)."""
    parser = argparse.ArgumentParser(prog="simprod-controls", description=__doc__.splitlines()[0])
    parser.add_argument("cmd", choices=["pilot", "run", "loop"])
    parser.add_argument("--partial", action="store_true", help="pilot the partial draws (faults.py)")
    parser.add_argument("--loop-cmd", default="", help="the loop command, for `loop` (it gets the incident's flags)")
    parser.add_argument("--storms", type=int, default=LOOP_STORMS, help="how many storms, for `loop`")
    parser.add_argument("--seed", type=int, default=LOOP_SEED, help="the storms' seed, for `loop`")
    parser.add_argument("--events", action="store_true", help="also print each storm's events as JSON lines")
    args = parser.parse_args(argv)
    if args.cmd == "loop" and not args.loop_cmd:
        print("`loop` needs --loop-cmd: the command that handles one incident", file=sys.stderr)
        return 2
    if args.cmd == "run" and (WAIT_S is None or HOLD_S is None):
        return controls()  # refuses with its message before anything is started or restored
    try:
        vault.check()  # an expired pass, a sealed vault or a skewed clock stops the run before any storm
    except Exception as exc:
        print(f"the vault is not ready ({exc}): run `make sim-up`", file=sys.stderr)
        return 2
    try:
        if args.cmd == "loop":
            return loop_storms(shlex.split(args.loop_cmd), args.storms, args.seed, args.events)
        return pilot(args.partial) if args.cmd == "pilot" else controls()
    finally:
        try:
            loadtest.compose("--profile", "storm", "stop", "customers")  # no load left running afterwards
        except Exception as exc:
            print(f"could not stop the customers service ({exc})", file=sys.stderr)
        loadtest.restore()


if __name__ == "__main__":
    sys.exit(main())
