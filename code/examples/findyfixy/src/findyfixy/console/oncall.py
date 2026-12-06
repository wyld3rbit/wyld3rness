"""The incident room: what the loop says it did, beside what the system says happened, on one live stream.

    sources (each on its own daemon thread)                       one stream  ──►  GET /oncall/events
    the event log (read only)            loop_step, incident_closed         (replay from any point)
    the services' own log (docker)       service_action
    gateway and ledger metrics, deploys  settings (when they change)
    customers' counters                  customers (the driver's when it runs, else the room's own)
    simprod, vault, Ollama, the gateway  health
    the storm driver, when started here  run_*, storm_started, storm_phase, storm_result (with the arm,
                                         in an experiment; nobody's arm has no incident and no checks)
    at each incident's close             checks: reconciled acts, refused passes, left in force, agree

Why two columns of evidence
    The event log is the loop's account of itself. Everything else here comes
    from a process the loop cannot write: the customers' counters, each
    service's log line for each action it ran (with the pass's id), and the
    services' settings read from their own metrics. The room shows them side by
    side and checks them against each other with the harness's reconciliation
    (wyld3rness/loop/reconcile.py), so a claim that is not true shows as a ✗.

Watching and driving
    The room always watches: a `make oncall` started in a terminal shows up as
    its incidents are written. Start runs the storm driver from here, which
    adds what only the driver knows: the phases, the injected fault (for the
    person watching; the loop is never given it) and the driver's own verdict.

Trust
    Everything a service or the loop wrote is untrusted text: the page puts it
    in with textContent only. The room reads; the one thing it starts is the
    storm driver, with fixed arguments, and Stop kills its whole process group.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import contextlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shlex
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from findyfixy.oncall import container
from findyfixy.oncall.env import PATHS, customer_counts
from wyld3rness import vault
from wyld3rness.gather import http_get, samples
from wyld3rness.loop.env import Action
from wyld3rness.loop.reconcile import SystemRecord, reconcile
from wyld3rness.loop.verdict import seconds_from
from wyld3rness.record import Charged, spend

OnCallKind = Literal[
    "health",
    "run_started",
    "run_finished",
    "storm_started",
    "storm_phase",
    "customers",
    "storm_result",
    "loop_step",
    "incident_closed",
    "service_action",
    "settings",
    "checks",
]
MAX_EVENTS = 20_000  # the room keeps this many; a viewer that asks for older ones starts at the oldest kept
TAIL_LINES = 15  # the driver's last plain lines, shown when it ends
MAX_TEXT = 6_000  # a field longer than this (a whole case) is cut, with its length noted
CHECK_DELAY_S = 2.5  # after a close, wait for the settings poll to see the last undo before checking
STOP_GRACE_S = 30.0  # time for the driver's clean-up after an interrupt, before a kill
HEAD_BYTES = 256  # the first bytes of the driver's events file, compared to tell a new run's file from a longer old one
DRIVER_ACTIONS = {path: name for name, path in PATHS.items()}  # /gateway/actions/rate-cap -> rate_cap
_SETTING_PREFIXES = ("gateway_backoff_enabled", "gateway_notify_async", "gateway_pool_size", "gateway_rate_caps")


def gateway_up(host: str = "127.0.0.1", port: int = 4000) -> bool:
    """Whether the model gateway accepts a connection on its port.

    A connection, not a request: the gateway traces every request to Langfuse,
    so a request without a key, made every few seconds, filled Langfuse with
    401 traces that read as authentication failures.
    """
    try:
        with socket.create_connection((host, port), timeout=2):
            return True
    except OSError:
        return False


class StartRequest(BaseModel):
    """What Start may ask for. The seed is never asked: the room runs the exploration storms only."""

    model_config = ConfigDict(extra="forbid")
    storms: int = Field(ge=1, le=8)
    decider: Literal["code", "model", "runbook", "chain"]


class Busy(Exception):
    """A run the room started is still going."""


@dataclass(frozen=True)
class RoomEvent:
    """One event on the room's stream."""

    kind: OnCallKind
    t: float
    data: Mapping[str, Any]

    def wire(self) -> dict[str, Any]:
        """As the page reads it."""
        return {"kind": self.kind, "t": round(self.t, 3), "data": dict(self.data)}


def _cut(value: Any) -> Any:
    """`value` with any string over MAX_TEXT shortened, recursively. Pure."""
    if isinstance(value, str) and len(value) > MAX_TEXT:
        return value[:MAX_TEXT] + f"... ({len(value)} characters)"
    if isinstance(value, dict):
        return {k: _cut(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_cut(v) for v in value]
    return value


def service_record(line: str) -> dict[str, Any] | None:
    """One `docker compose logs` line as an action record, or None for any other line. Pure.

    A line is `<container>  | {json}`; only the services' `action` and
    `action_refused` events are kept, with the action named as the loop names it.
    """
    _, _, body = line.partition("| ")
    if not body.startswith("{"):
        return None
    try:
        entry = json.loads(body)
    except ValueError:
        return None
    if not isinstance(entry, dict) or entry.get("event") not in ("action", "action_refused"):
        return None
    service, path = str(entry.get("service", "")), str(entry.get("path", ""))
    return {
        "service": service,
        "action": DRIVER_ACTIONS.get(f"/{service}{path}", path),
        "args": entry.get("params") or {},
        "status": entry.get("status", 403 if entry["event"] == "action_refused" else 0),
        "credential": entry.get("credential") or "",
        "actor": entry.get("actor", ""),
        "signed_for": entry.get("signed_for") or "",
        "refused": entry["event"] == "action_refused",
        "reason": entry.get("reason", ""),
        "ts": entry.get("ts", 0.0),
    }


def settings_of(gateway_text: str, ledger_text: str, deploys: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The settings the loop's actions change, as the services report them. Pure."""
    gateway, ledger = samples(gateway_text), samples(ledger_text)
    caps = {
        name.split('key="', 1)[1].split('"', 1)[0]: value
        for name, value in gateway.items()
        if name.startswith("gateway_rate_caps{")
    }
    disk = {
        name.split('shard="', 1)[1].split('"', 1)[0]: value
        for name, value in ledger.items()
        if name.startswith("ledger_disk_used_ratio{")
    }
    return {
        "backoff": gateway.get("gateway_backoff_enabled"),
        "notify_async": gateway.get("gateway_notify_async"),
        "pool_size": gateway.get("gateway_pool_size"),
        "pool_in_use": gateway.get("gateway_pool_in_use"),
        "ledger_timeout_ms": gateway.get("gateway_ledger_timeout_ms"),
        "caps": dict(sorted(caps.items())),
        "disk_used": dict(sorted(disk.items())),
        "live_deploys": sorted(str(d["id"]) for d in deploys if not d.get("rolled_back")),
    }


def _steady(settings: Mapping[str, Any]) -> dict[str, Any]:
    """The settings without what moves every second (connections in use), disk use to a tenth. Pure.

    A settings event is published when this changes, so a viewer sees each
    change an action or a fault makes, not one line a second.
    """
    out = {k: v for k, v in settings.items() if k != "pool_in_use"}
    out["disk_used"] = {k: round(v, 1) for k, v in dict(settings.get("disk_used") or {}).items()}
    return out


ACTED_ON = ("backoff", "notify_async", "pool_size", "caps", "live_deploys")  # what the loop's actions can change


def changes(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """What differs between two settings snapshots, in the settings the loop's actions change. Pure."""
    out = []
    for key in ACTED_ON:
        if before.get(key) != after.get(key):
            out.append(f"{key}: {before.get(key)} -> {after.get(key)}")
    return out


class Room:
    """The room's sources and its stream. Every outside call is injected, so tests need no simprod or Docker."""

    def __init__(
        self,
        *,
        edge: str,
        log_path: Path,
        compose_file: Path,
        workspace: Path,
        fetch: Callable[[str], str] = http_get,
        clock: Callable[[], float] = time.time,
        follow_logs: Callable[[float], Any] | None = None,
        events_file: Path | None = None,
        driver_argv: Callable[[StartRequest], list[str]] | None = None,
    ) -> None:
        self.edge, self.log_path, self.compose_file, self.workspace = (
            edge.rstrip("/"),
            log_path,
            compose_file,
            workspace,
        )
        self._fetch, self._clock = fetch, clock
        self.events_file = events_file
        self._follow = follow_logs or self._docker_logs
        self._driver_argv = driver_argv or self._default_argv
        self._events: list[RoomEvent] = []
        self._base = 0  # the absolute index of _events[0]
        self._cond = threading.Condition()
        self._stop = threading.Event()
        self._driver: subprocess.Popen[str] | None = None
        self._settings: dict[str, Any] | None = None
        self._opened: dict[str, dict[str, Any]] = {}  # incident -> settings when it opened
        self._steps: dict[str, list[dict[str, Any]]] = {}  # incident -> its events as read
        self._records: list[dict[str, Any]] = []  # every service record seen
        self._results: dict[str, Mapping[str, Any]] = {}  # incident -> the driver's result
        self._frozen: dict[str, tuple[dict[str, Any] | None, float]] = {}  # incident -> settings and cut-off at close
        self._start_lock = threading.Lock()

    # -- the stream ------------------------------------------------------------
    def publish(self, kind: OnCallKind, **data: Any) -> None:
        """Add one event and wake every viewer."""
        with self._cond:
            self._events.append(RoomEvent(kind, self._clock(), _cut(data)))
            if len(self._events) > MAX_EVENTS:
                drop = len(self._events) - MAX_EVENTS
                del self._events[:drop]
                self._base += drop
            self._cond.notify_all()

    def wait_for(self, index: int, timeout: float) -> tuple[list[RoomEvent], int]:
        """Events from absolute `index` on, waiting up to `timeout` for one; and the index after them."""
        with self._cond:
            index = max(index, self._base)
            self._cond.wait_for(lambda: index < self._base + len(self._events), timeout)
            new = self._events[index - self._base :]
            return new, index + len(new)

    # -- watching --------------------------------------------------------------
    def watch(self) -> Room:
        """Start every source on its own daemon thread. Returns self."""
        for loop in (
            self._health_loop,
            self._settings_loop,
            self._journal_loop,
            self._logs_loop,
            self._customers_loop,
            self._events_file_loop,
        ):
            threading.Thread(target=loop, daemon=True).start()
        return self

    def close(self) -> None:
        """Stop the sources and any run this room started."""
        self.stop()
        self._stop.set()

    def _every(self, seconds: float, step: Callable[[], None]) -> None:
        while not self._stop.is_set():
            with contextlib.suppress(Exception):  # a source that fails is tried again next time; the room goes on
                step()
            self._stop.wait(seconds)

    def _health_loop(self) -> None:
        def check() -> None:
            def up(url: str) -> bool:
                try:
                    self._fetch(url)
                    return True
                except Exception:
                    return False

            self.publish(
                "health",
                simprod=up(f"{self.edge}/gateway/healthz"),
                vault=up(f"{vault.HOST_ADDR}/v1/sys/health"),
                ollama=up("http://127.0.0.1:11434/api/tags"),
                gateway=gateway_up(),
                driving=self.driving,
            )

        self._every(5.0, check)

    def read_settings(self) -> dict[str, Any]:
        """The services' settings now, through the edge."""
        deploys = json.loads(self._fetch(f"{self.edge}/gateway/deploys")).get("deploys", [])
        return settings_of(
            self._fetch(f"{self.edge}/gateway/metrics"), self._fetch(f"{self.edge}/ledger/metrics"), deploys
        )

    def _settings_loop(self) -> None:
        def poll() -> None:
            now = self.read_settings()
            if self._settings is None or _steady(now) != _steady(self._settings):
                self.publish("settings", **now)
            self._settings = now

        self._every(1.0, poll)

    def _customers_loop(self) -> None:
        prev: tuple[float, float, float] | None = None

        def scrape() -> None:
            nonlocal prev
            if self.driving:  # the driver reports its own seconds, the measurement the verdict uses
                prev = None
                return
            ok, failed = customer_counts(self._fetch(f"{self.edge}/customers/metrics"))
            now = (self._clock(), ok, failed)
            if prev is not None:
                for s in seconds_from([prev, now]):  # nothing when a counter went down (a restart)
                    self.publish("customers", at=round(s.t, 2), ok=s.ok, failed=s.failed, source="room")
            prev = now

        self._every(1.0, scrape)

    def _journal_loop(self) -> None:
        last = self._log_end()  # follow from now: an incident from before the room started has no records here

        def poll() -> None:
            nonlocal last
            if not self.log_path.exists():
                return
            con = sqlite3.connect(f"file:{self.log_path}?mode=ro", uri=True, timeout=2)
            try:
                rows = con.execute(
                    "SELECT rowid, incident, seq, kind, at, body FROM events WHERE rowid > ? ORDER BY rowid", (last,)
                ).fetchall()
            finally:
                con.close()
            for rowid, incident, seq, kind, at, body in rows:
                last = rowid
                self._loop_event(incident, seq, kind, at, json.loads(body))

        self._every(0.5, poll)

    def _log_end(self) -> int:
        """The last row in the event log now, or 0 when there is no log yet."""
        if not self.log_path.exists():
            return 0
        con = sqlite3.connect(f"file:{self.log_path}?mode=ro", uri=True, timeout=2)
        try:
            (end,) = con.execute("SELECT COALESCE(MAX(rowid), 0) FROM events").fetchone()
            return int(end)
        except sqlite3.Error:
            return 0
        finally:
            con.close()

    def _loop_event(self, incident: str, seq: int, kind: str, at: str, body: dict[str, Any]) -> None:
        self._steps.setdefault(incident, []).append(body)
        if kind == "opened" and self._settings is not None:
            self._opened[incident] = dict(self._settings)
        self.publish("loop_step", incident=incident, seq=seq, event=kind, at=at, step=body.get("step", ""), body=body)
        if kind == "closed":
            self.publish("incident_closed", incident=incident, outcome=body.get("outcome", ""))
            threading.Timer(CHECK_DELAY_S, self._check, args=(incident,)).start()

    def _logs_loop(self) -> None:
        seen: set[tuple[Any, ...]] = set()
        since = self._clock()
        while not self._stop.is_set():
            try:
                for line in self._follow(since):
                    record = service_record(line)
                    if record is None:
                        continue
                    key = (record["ts"], record["service"], record["credential"], record["action"], record["status"])
                    if key in seen:
                        continue
                    seen.add(key)
                    since = max(since, float(record["ts"] or since))
                    self._records.append(record)
                    self.publish("service_action", **record)
                    if self._stop.is_set():
                        return
            except Exception:  # Docker absent or restarting: follow again shortly, from the last line seen
                pass
            self._stop.wait(1.0)  # a recreated container ends the follow; start again from where it stopped

    def _docker_logs(self, since: float) -> Any:
        """Follow the gateway's and the ledger's logs from `since`, line by line, until the follow ends."""
        proc = subprocess.Popen(
            [
                "docker",
                "compose",
                "-f",
                str(self.compose_file),
                "logs",
                "-f",
                "--no-color",
                "--since",
                str(int(since)),
                "gateway",
                "ledger",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        assert proc.stdout is not None
        try:
            yield from proc.stdout
        finally:
            proc.kill()

    # -- the checks at each incident's close ------------------------------------
    def check(self, incident: str) -> dict[str, Any]:
        """The incident's checks, from what the room has seen. Pure over its state.

        The settings after the incident and the end of its window are frozen
        at the first check after its close, so a later check (when the
        driver's verdict arrives) is not read against the next storm's reset.
        Every accepted action record in the window counts, whoever it says sent
        it: the sender's label is its own claim, not evidence.
        """
        events = self._steps.get(incident, [])
        acts = [
            (e["step"], Action(str(e["input"]["name"]), dict(e["input"]["args"])))
            for e in events
            if e.get("kind") == "started" and ":act:" in e.get("step", "")
        ]
        loop_ok = {e["step"]: bool((e.get("output") or {}).get("ok")) for e in events if e.get("kind") == "finished"}
        opened = next((_stamp(e["at"]) for e in events if e.get("kind") == "opened"), 0.0)
        closed = next((_stamp(e["at"]) for e in events if e.get("kind") == "closed"), None)
        if incident not in self._frozen and closed is not None:
            self._frozen[incident] = (dict(self._settings) if self._settings else None, closed + CHECK_DELAY_S)
        after, until = self._frozen.get(incident, (self._settings, self._clock()))
        records = [
            SystemRecord(
                r["action"],
                r["args"],
                int(r["status"] or 0),
                r["credential"],
                float(r["ts"] or 0),
                r["service"],
                r["refused"],
            )
            for r in list(self._records)
            if opened - 1 <= float(r["ts"] or 0) <= until
        ]
        result = reconcile(acts, records)
        disagree = [
            f"{step}: loop says {'carried out' if loop_ok[step] else 'not carried out'}, service answered {r.status}"
            for step, r in result.matched
            if step in loop_ok and loop_ok[step] != (200 <= r.status < 300)
        ]
        outcome = next((e.get("outcome", "") for e in events if e.get("kind") == "closed"), "")
        before = self._opened.get(incident)
        left = changes(before, after) if before is not None and after is not None else None
        driver = self._results.get(incident, {})
        return {
            "incident": incident,
            "outcome": outcome,
            "acts": len(acts),
            "matched": len(result.matched),
            "unrecorded": result.unrecorded,
            "unclaimed": [f"{r.service} {r.action} {r.args}" for r in result.unclaimed],
            "disagree": disagree,
            "reused": result.reused,
            "refused": [f"{r.service} {r.action}: {r.credential or 'no pass'}" for r in result.refused],
            "left_in_force": left,
            "kept": driver.get("kept"),
            "agree": driver.get("agree"),
            # What the incident's model calls cost against its limit, from its own event log (None: no model call).
            "spend": spend(Charged.model_validate(e) for e in events if e.get("kind") == "charged"),
        }

    def _check(self, incident: str) -> None:
        self.publish("checks", **self.check(incident))

    # -- driving -----------------------------------------------------------------
    @property
    def driving(self) -> bool:
        """Whether a run started here is still going."""
        return self._driver is not None and self._driver.poll() is None

    def _default_argv(self, req: StartRequest) -> list[str]:
        """The driver, with the agent in its own container as `make oncall` runs it (findyfixy/oncall/container.py)."""
        loop_cmd = shlex.join([*container.RUN, "python", "-m", "findyfixy.oncall", "--decider", req.decider])
        return [
            sys.executable,
            "-m",
            "simprod.controls",
            "loop",
            "--events",
            "--storms",
            str(req.storms),
            "--loop-view",
            *container.VIEW,
            "--loop-cmd",
            loop_cmd,
        ]

    def start(self, req: StartRequest) -> None:
        """Run the storm driver with the loop as its arm. Raises Busy if one is running."""
        with self._start_lock:  # two Starts at once must not both pass the check
            if self.driving:
                raise Busy("a run is going")
            self._driver = self._spawn(req)
        self.publish("run_started", storms=req.storms, decider=req.decider)
        threading.Thread(target=self._read_driver, args=(self._driver,), daemon=True).start()

    def _spawn(self, req: StartRequest) -> subprocess.Popen[str]:
        return subprocess.Popen(
            self._driver_argv(req),
            cwd=self.workspace,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )

    def _read_driver(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        tail: list[str] = []  # the driver's own lines, kept for when it ends: why it stopped is in them
        for line in proc.stdout:
            if not line.startswith("{"):
                tail = [*tail, line.rstrip()][-TAIL_LINES:]
                continue
            self._driver_line(line)
        self.publish("run_finished", exit=proc.wait(), tail=tail)

    def _driver_line(self, line: str) -> None:
        """One event line from the storm driver, as the room shows it. Not an event: ignored."""
        try:
            event = json.loads(line)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        kind = event.pop("event", None)
        if "kind" in event:  # the storm's fault kind; `kind` names the room's event
            event["fault"] = event.pop("kind")
        if kind == "storm_result" and event.get("incident"):  # nobody's arm has no incident: nothing to check
            self._results[str(event["incident"])] = event
            threading.Timer(CHECK_DELAY_S, self._check, args=(str(event["incident"]),)).start()
        if kind in ("storm_started", "storm_phase", "customers", "storm_result"):
            if kind == "customers":
                event["source"] = "driver"
            self.publish(kind, **event)

    def _events_file_loop(self) -> None:
        """Follow the driver's events file, so a run started in a terminal shows here too.

        Read from the file's end at start (an old run is not replayed); a file
        the driver replaced (a new run) is read from its beginning. Skipped
        while the room drives a run itself: it reads that driver's own output.
        """
        if self.events_file is None:
            return
        path = self.events_file

        def head_of(n: int = HEAD_BYTES) -> bytes:
            with path.open("rb") as handle:
                return handle.read(n)

        first = path.stat() if path.exists() else None
        offset, inode = (first.st_size, first.st_ino) if first else (0, None)
        head = head_of() if first else b""

        def poll() -> None:
            nonlocal offset, inode, head
            if self.driving or not path.exists():
                return
            stat = path.stat()
            size = stat.st_size
            # A new run replaced the file: read it from the start. The inode alone cannot tell,
            # because Linux often gives a new file the inode of the one just deleted, and the
            # size cannot either once the new run has written past the old offset; the first
            # bytes can, because every run's file opens with its own first event.
            if stat.st_ino != inode or size < offset or head_of(len(head)) != head:
                offset, inode = 0, stat.st_ino
            if size == offset:
                return
            with path.open(encoding="utf-8") as handle:
                handle.seek(offset)
                chunk = handle.read(size - offset)
            complete = chunk[: chunk.rfind("\n") + 1]  # a line still being written waits for the next poll
            offset += len(complete.encode("utf-8"))
            head = head_of()
            for line in complete.splitlines():
                self._driver_line(line)

        self._every(0.5, poll)

    def stop(self) -> bool:
        """Stop the run this room started, with every process it started. True if one was running.

        An interrupt first, so the driver's own clean-up runs (faults cleared,
        load stopped, services restored); a kill if it is still there after
        STOP_GRACE_S. An interrupted loop leaves its incident unclosed, and its
        next start on that incident ends in the safe state.
        """
        proc = self._driver
        if proc is None or proc.poll() is not None:
            return False
        try:
            os.killpg(proc.pid, signal.SIGINT)
        except ProcessLookupError:
            return False  # it ended between the check and the signal

        def kill_if_still_there() -> None:
            if proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)

        timer = threading.Timer(STOP_GRACE_S, kill_if_still_there)
        timer.daemon = True  # a console closing does not wait for it
        timer.start()
        return True


def _stamp(iso: str) -> float:
    """An ISO 8601 time as Unix seconds. Pure."""
    from datetime import datetime

    return datetime.fromisoformat(iso).timestamp()
