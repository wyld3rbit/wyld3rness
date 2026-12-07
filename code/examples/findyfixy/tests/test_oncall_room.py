"""The incident room: its parsers, its stream, its checks against the services' records, driving, routes, the page.

The route tests use the real HTTP server on a free port, because the Host, Origin,
Content-Type and size checks live in the HTTP layer; calling `Room` directly would
skip them.
"""

from collections.abc import Iterator
import http.client
import json
from pathlib import Path
import re
import shutil
import sys
import textwrap
import threading
import time
from typing import Any, get_args

import pytest

from findyfixy.console.oncall import (
    CHECK_DELAY_S,
    MAX_EVENTS,
    OnCallKind,
    Room,
    StartRequest,
    changes,
    service_record,
    settings_of,
)
from findyfixy.console.server import serve
from findyfixy.paths import MAP_PAGE, ROOM_PAGE
from wyld3rness.record import Journal, SQLiteStore

AT = "2026-11-28T00:00:00+00:00"
JSC = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc")


def room(tmp_path: Path, **kw: Any) -> Room:
    return Room(
        edge="http://edge",
        log_path=tmp_path / "log.sqlite",
        compose_file=tmp_path / "c.yml",
        workspace=tmp_path,
        fetch=kw.pop("fetch", lambda url: ""),
        follow_logs=kw.pop("follow", lambda since: []),
        **kw,
    )


def test_a_service_log_line_becomes_a_record_named_as_the_loop_names_the_action() -> None:
    line = 'gateway-1  | {"ts": 5.0, "service": "gateway", "event": "action", "path": "/actions/rate-cap", '
    line += '"actor": "findyfixy", "credential": "c-1", "signed_for": "oncall", '
    line += '"params": {"key": "k", "rps": 10.0}, "status": 200}'
    r = service_record(line)
    assert r is not None and r["action"] == "rate_cap" and r["args"] == {"key": "k", "rps": 10.0}
    assert r["credential"] == "c-1" and r["signed_for"] == "oncall" and not r["refused"]
    refused = service_record(
        'ledger-1 | {"ts": 6, "service": "ledger", "event": "action_refused", '
        '"path": "/actions/disk-quota", "reason": "expired"}'
    )
    assert refused is not None and refused["refused"] and refused["action"] == "disk_quota"
    assert service_record('gateway-1 | {"event": "listening"}') is None and service_record("noise") is None


def test_settings_are_read_from_the_services_own_metrics_and_changes_name_what_the_loop_touched() -> None:
    gw = 'gateway_backoff_enabled 0\ngateway_rate_caps{key="acct-1"} 10\ngateway_pool_size 8\ngateway_notify_async 0\n'
    led = 'ledger_disk_used_ratio{shard="0"} 1.0\n'
    before = settings_of(gw, led, [{"id": "d-1", "rolled_back": False}])
    after = settings_of(gw.replace("enabled 0", "enabled 1"), led, [{"id": "d-1", "rolled_back": True}])
    assert before["caps"] == {"acct-1": 10.0} and before["live_deploys"] == ["d-1"]
    assert (
        changes(before, after) == ["backoff: 0.0 -> 1.0", "live_deploys: ['d-1'] -> []"]
        and changes(before, before) == []
    )


def test_the_stream_replays_from_any_point_and_keeps_a_bounded_history(tmp_path: Path) -> None:
    r = room(tmp_path)
    for i in range(3):
        r.publish("health", n=i)
    new, after = r.wait_for(1, 0.1)
    assert [e.data["n"] for e in new] == [1, 2] and after == 3
    assert r.wait_for(3, 0.05) == ([], 3)
    for i in range(MAX_EVENTS + 5):
        r.publish("health", n=i)
    new, after = r.wait_for(0, 0.1)  # older than the oldest kept: starts there
    assert len(new) == MAX_EVENTS and after == MAX_EVENTS + 8


def _incident(path: Path, records_ok: bool = True) -> None:
    """Write a closed incident with one act and its undo into the event log at `path`."""
    with SQLiteStore(path) as store, Journal(store, "I", clock=lambda: AT) as j:
        j.open({"rule": "x"})
        cap = {"name": "rate_cap", "args": {"key": "k", "rps": 10.0}}
        j.run_step("try1:act:1", cap, lambda: {"action": cap, "ok": True, "detail": "200", "undo": None})
        j.close("handed over: out of tries")


def test_the_event_log_is_read_and_each_close_is_checked_against_the_services_records(tmp_path: Path) -> None:
    with SQLiteStore(tmp_path / "log.sqlite") as store, Journal(store, "OLD", clock=lambda: AT) as j:
        j.open({"rule": "from before the room started"})
    r = room(tmp_path)
    r._settings = {"backoff": 0.0}
    t = threading.Thread(target=r._journal_loop, daemon=True)
    t.start()
    time.sleep(0.3)  # the room has read where the log ends
    _incident(tmp_path / "log.sqlite")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not any(e.kind == "incident_closed" for e in r._events):
        time.sleep(0.05)
    r.close()
    kinds = [e.kind for e in r._events]
    assert kinds.count("loop_step") == 4 and "incident_closed" in kinds
    assert all(e.data.get("incident") != "OLD" for e in r._events)  # what was there before is not followed
    from findyfixy.console.oncall import _stamp

    record = {
        "service": "gateway",
        "action": "rate_cap",
        "args": {"key": "k", "rps": 10.0},
        "status": 200,
        "credential": "c-1",
        "actor": "findyfixy",
        "refused": False,
        "reason": "",
        "ts": _stamp(AT),  # inside the incident's window: from its opening to its close
    }
    r._records = [record]
    clean = r.check("I")
    assert clean["matched"] == 1 and clean["unrecorded"] == [] and clean["unclaimed"] == []
    assert clean["left_in_force"] == []  # settings unchanged since the incident opened
    r._records = []  # the service never logged the act: the check must fail
    assert r.check("I")["unrecorded"] == ["try1:act:1"]
    r._records = [record, dict(record, credential="c-1", args={"key": "other", "rps": 10.0})]
    broken = r.check("I")
    assert broken["reused"] == ["c-1"] and len(broken["unclaimed"]) == 1


def test_a_run_started_here_reports_the_drivers_lines_and_stop_ends_its_whole_group(tmp_path: Path) -> None:
    script = tmp_path / "driver.py"
    script.write_text(
        textwrap.dedent("""
        import json, subprocess, sys, time
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        print("a line that is not an event", flush=True)
        print(json.dumps({"event": "storm_started", "wall": 1.0, "storm": "s3-00", "kind": "retry_storm",
                          "incident": "I", "number": 1, "of": 1}), flush=True)
        time.sleep(60)
    """)
    )
    r = room(tmp_path, driver_argv=lambda req: [sys.executable, str(script)])
    r.start(StartRequest(storms=1, decider="runbook"))
    with pytest.raises(Exception, match="going"):
        r.start(StartRequest(storms=1, decider="runbook"))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not any(e.kind == "storm_started" for e in r._events):
        time.sleep(0.05)
    assert [e.kind for e in r._events][:2] == ["run_started", "storm_started"] and r.driving
    assert r.stop()  # an interrupt to the group; the driver and its child both go
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and r.driving:
        time.sleep(0.05)
    assert not r.driving and any(e.kind == "run_finished" for e in r._events)


def test_two_starts_at_once_launch_one_driver(tmp_path: Path) -> None:
    r = room(tmp_path, driver_argv=lambda req: [sys.executable, "-c", "import time; time.sleep(5)"])
    spawn = r._spawn

    def slow(req: StartRequest) -> Any:
        time.sleep(0.3)  # a wide window between the check and the launch
        return spawn(req)

    r._spawn = slow  # type: ignore[method-assign]
    outcomes: list[str] = []

    def press() -> None:
        try:
            r.start(StartRequest(storms=1, decider="runbook"))
            outcomes.append("started")
        except Exception:
            outcomes.append("busy")

    threads = [threading.Thread(target=press) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    r.stop()
    assert sorted(outcomes) == ["busy", "started"]


def test_the_check_sums_the_incidents_model_spend_from_its_charges(tmp_path: Path) -> None:
    r = room(tmp_path)

    def charged(seq: int, cost: float) -> dict:
        return {
            "kind": "charged",
            "incident": "I",
            "seq": seq,
            "at": AT,
            "model": "m",
            "reserved_usd": 0.002,
            "cost_usd": cost,
            "limit_usd": 0.005,
        }

    opened = {"kind": "opened", "incident": "I", "seq": 1, "at": AT, "trigger": {}}
    closed = {"kind": "closed", "incident": "I", "seq": 4, "at": AT, "outcome": "resolved"}
    r._steps["I"] = [opened, charged(2, 0.0004), charged(3, 0.0006), closed]
    assert r.check("I")["spend"] == {"spent_usd": 0.001, "limit_usd": 0.005, "model_calls": 2, "within_limit": True}
    r._steps["R"] = [dict(opened, incident="R"), dict(closed, incident="R", seq=2)]
    assert r.check("R")["spend"] is None  # a runbook alone: no model call, nothing to charge


def test_the_check_counts_every_sender_compares_results_and_keeps_the_settings_it_closed_with(tmp_path: Path) -> None:
    r = room(tmp_path)
    cap = {"name": "rate_cap", "args": {"key": "k", "rps": 10.0}}
    r._steps["I"] = [
        {"kind": "opened", "at": "2026-11-28T00:00:00+00:00"},
        {"kind": "started", "step": "try1:act:1", "input": cap, "at": "2026-11-28T00:00:01+00:00"},
        {"kind": "finished", "step": "try1:act:1", "output": {"ok": True}, "at": "2026-11-28T00:00:02+00:00"},
        {"kind": "closed", "outcome": "handed over: x", "at": "2026-11-28T00:00:03+00:00"},
    ]
    from findyfixy.console.oncall import _stamp

    t0 = _stamp("2026-11-28T00:00:00+00:00")
    base = {"service": "gateway", "credential": "c-1", "refused": False, "reason": "", "ts": t0 + 1}
    r._records = [
        dict(base, action="rate_cap", args=cap["args"], status=409, actor="findyfixy"),
        dict(base, action="backoff", args={"enabled": True}, status=200, actor="someone-else", credential="c-2"),
    ]
    r._opened["I"] = {"backoff": 0.0}
    r._settings = {"backoff": 0.0}
    first = r.check("I")
    assert first["unclaimed"] == ["gateway backoff {'enabled': True}"]  # another sender's action is not hidden
    assert first["disagree"] == ["try1:act:1: loop says carried out, service answered 409"]
    r._settings = {"backoff": 1.0}  # the next storm's reset has begun
    assert r.check("I")["left_in_force"] == first["left_in_force"] == []


def test_start_takes_only_a_storm_count_and_a_decider() -> None:
    assert StartRequest.model_validate({"storms": 8, "decider": "model"}).storms == 8
    assert StartRequest.model_validate({"storms": 1, "decider": "chain"}).decider == "chain"  # runbook, then model
    for bad in (
        {"storms": 0, "decider": "model"},
        {"storms": 9, "decider": "model"},
        {"storms": 1, "decider": "x"},
        {"storms": 1, "decider": "model", "seed": 23},
    ):
        with pytest.raises(ValueError):
            StartRequest.model_validate(bad)


@pytest.fixture
def served(tmp_path: Path) -> Iterator[tuple[Room, int]]:
    r = room(tmp_path, driver_argv=lambda req: [sys.executable, "-c", "import time; time.sleep(30)"])
    srv = serve(r, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield r, srv.server_address[1]
    r.close()
    srv.shutdown()
    srv.server_close()


def call(
    port: int, method: str, path: str, body: Any = None, headers: dict[str, str] | None = None, raw: bytes | None = None
) -> tuple[int, bytes]:
    """One request with this server's Host; `body` goes as JSON, `raw` as is; `headers` override."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    sent = {"Host": f"127.0.0.1:{port}"}
    data = raw
    if body is not None:
        data = json.dumps(body).encode()
        sent["Content-Type"] = "application/json"
    sent.update(headers or {})
    conn.request(method, path, body=data, headers=sent)
    resp = conn.getresponse()
    out = resp.read()
    conn.close()
    return resp.status, out


def test_the_room_is_home_the_map_is_beside_it_and_start_is_checked(served: tuple[Room, int]) -> None:
    _, port = served
    status, home = call(port, "GET", "/")
    assert status == 200 and b"Incident room" in home and b'href="/parts-1-6"' in home
    status, diagram = call(port, "GET", "/parts-1-6")
    assert status == 200 and b"data-status" in diagram and b'href="/"' in diagram
    assert call(port, "GET", "/architecture")[0] == 404  # the old run page is gone
    assert call(port, "POST", "/oncall/start", {"storms": 99, "decider": "model"})[0] == 422
    assert call(port, "POST", "/oncall/start", {"storms": 1, "decider": "runbook"})[0] == 202
    assert call(port, "POST", "/oncall/start", {"storms": 1, "decider": "runbook"})[0] == 409
    status, body = call(port, "POST", "/oncall/stop")
    assert status == 200 and json.loads(body) == {"stopping": True}


def test_a_foreign_host_is_refused_on_get_and_a_foreign_origin_on_post(served: tuple[Room, int]) -> None:
    """DNS rebinding sends another Host; a cross-site page sends its own Origin. Both are 403."""
    _, port = served
    assert call(port, "GET", "/", headers={"Host": "evil.example"})[0] == 403
    start = {"storms": 1, "decider": "runbook"}
    assert call(port, "POST", "/oncall/start", start, headers={"Origin": "http://evil.example"})[0] == 403


def test_start_needs_a_json_content_type(served: tuple[Room, int]) -> None:
    """A cross-site form cannot send application/json without a preflight, which is never answered."""
    _, port = served
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    assert call(port, "POST", "/oncall/start", raw=b"storms=1", headers=form)[0] == 415


def test_a_body_over_32_kb_is_refused(served: tuple[Room, int]) -> None:
    _, port = served
    big = {"Content-Type": "application/json"}
    assert call(port, "POST", "/oncall/start", raw=b"x" * 40000, headers=big)[0] == 413


def test_favicon_requests_get_no_content_and_are_not_logged(served: tuple[Room, int], capsys) -> None:
    _, port = served
    status, body = call(port, "GET", "/favicon.ico")
    call(port, "GET", "/")
    err = capsys.readouterr().err
    assert status == 204 and body == b""
    assert "GET / " in err and "favicon" not in err


def test_both_pages_declare_an_inline_icon_so_browsers_do_not_ask_for_one() -> None:
    for page in (ROOM_PAGE, MAP_PAGE):
        html = page.read_text()
        assert 'rel="icon"' in html and 'href="data:' in html, page.name


def test_a_reconnecting_viewer_gets_only_what_it_has_not_seen(served: tuple[Room, int]) -> None:
    r, port = served
    for i in range(3):
        r.publish("health", n=i, simprod=True, vault=True, ollama=True, driving=False)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", "/oncall/events?from=0", headers={"Host": f"127.0.0.1:{port}", "Last-Event-ID": "1"})
    resp = conn.getresponse()
    first = b""
    while b"\n\n" not in first:
        first += resp.read1(4096)
    conn.close()
    assert first.startswith(b"id: 2\n") and b'"n": 2' in first


def test_the_rooms_stream_sends_what_was_published(served: tuple[Room, int]) -> None:
    r, port = served
    r.publish("health", simprod=True, vault=True, ollama=False, driving=False)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", "/oncall/events?from=0", headers={"Host": f"127.0.0.1:{port}"})
    resp = conn.getresponse()
    first = b""
    while b"\n\n" not in first:
        first += resp.read1(4096)
    conn.close()
    data = json.loads(first.split(b"data: ", 1)[1].split(b"\n", 1)[0])
    assert data["kind"] == "health" and data["data"]["ollama"] is False


def page_kinds(page: str) -> set[str]:
    """The keys of the page's DESCRIBE table. Pure."""
    block = page.split("const DESCRIBE = {\n", 1)[1].split("\n};", 1)[0]
    return set(re.findall(r"^  (\w+): ", block, re.M))


def test_the_page_handles_every_kind_the_room_emits_and_nothing_else() -> None:
    page = ROOM_PAGE.read_text()
    assert page_kinds(page) == set(get_args(OnCallKind))
    assert "innerHTML" not in page and "eval(" not in page and page.count("<script>") == 1
    assert "http://" not in page.split("<script>")[1].replace("http://www.w3.org/2000/svg", "")


STUB = r"""
const say = (typeof console !== "undefined" && console.log) ? (s) => console.log(s) : (s) => print(s);
function node(tag) {
  return { tag, textContent: "", className: "", children: [], attrs: {}, scrollTop: 0, scrollHeight: 0, disabled: false,
    get firstChild() { return this.children[0] || null; },
    append(...a) { this.children.push(...a); }, appendChild(c) { this.children.push(c); return c; },
    removeChild(c) { this.children = this.children.filter((x) => x !== c); return c; },
    replaceChildren() { this.children = []; }, setAttribute(k, v) { this.attrs[k] = v; }, addEventListener() {} };
}
const ELS = {};
var document = { getElementById: (id) => ELS[id] || (ELS[id] = node("div")), createElement: (t) => node(t),
  createElementNS: (ns, t) => node(t) };
var __es = null;
function EventSource() { __es = this; }
async function fetch() { return { status: 404, json: async () => ({}) }; }
// The dev reload poll: never ticks here, so the engine exits when the script ends.
function setInterval() { return 0; }
function clearInterval() {}
// An element's own text, then its children's, as a browser keeps both.
function text(n) { return [n.textContent].concat(n.children.map(text)).filter((x) => x).join(" | "); }
"""


def run_page(events: list[dict[str, Any]], ids: list[str]) -> dict[str, str]:
    """Play `events` through the page's own script with a stub DOM; return what each element ends up showing."""
    runner = shutil.which("node") or (str(JSC) if JSC.exists() else None)
    if runner is None:
        pytest.skip("no JavaScript engine (node, or macOS's jsc)")
    script = ROOM_PAGE.read_text().split("<script>", 1)[1].split("</script>", 1)[0].replace('"use strict";', "")
    feed = "".join(f"__es.onmessage({{data: {json.dumps(json.dumps(e))}}});\n" for e in events)
    report = (
        "say(JSON.stringify({"
        + ",".join(f"{json.dumps(i)}: text(document.getElementById({json.dumps(i)}))" for i in ids)
        + "}));"
    )
    import subprocess
    import tempfile

    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
        f.write(STUB + script + feed + report)
    out = subprocess.run([runner, f.name], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def storm_events(service_logged: bool = True, spend: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """A recorded storm as the room streams it: phases, customers, the loop's steps, the services' records, checks."""
    cap = {"name": "rate_cap", "args": {"key": "acct-1", "rps": 10.0}}
    ev = lambda kind, t, **d: {"kind": kind, "t": t, "data": d}  # noqa: E731
    out = [
        ev("health", 0, simprod=True, vault=True, ollama=True, driving=True),
        ev("storm_started", 1, wall=1, storm="s3-01", fault="hot_shard", incident="I", number=1, of=1),
        ev("storm_phase", 2, wall=21, phase="fault", at=20),
        ev("customers", 3, wall=22, ok=100, failed=90, source="driver", at=21),
        ev("settings", 4, backoff=0, caps={}, pool_size=1024),
        ev(
            "loop_step",
            5,
            incident="I",
            seq=1,
            event="opened",
            at=AT,
            step="",
            body={"kind": "opened", "trigger": {"rule": "x"}},
        ),
        ev(
            "loop_step",
            6,
            incident="I",
            seq=2,
            event="started",
            at=AT,
            step="try1:act:1",
            body={"kind": "started", "input": cap},
        ),
    ]
    if service_logged:
        out.append(
            ev(
                "service_action",
                7,
                service="gateway",
                action="rate_cap",
                args=cap["args"],
                status=200,
                credential="c-1",
                actor="findyfixy",
                refused=False,
                reason="",
                ts=7,
            )
        )
    out += [
        ev("settings", 8, backoff=0, caps={"acct-1": 10.0}, pool_size=1024),
        ev("customers", 9, wall=40, ok=200, failed=0, source="driver", at=39),
        ev(
            "checks",
            10,
            incident="I",
            outcome="resolved",
            acts=1,
            matched=1 if service_logged else 0,
            unrecorded=[] if service_logged else ["try1:act:1"],
            unclaimed=[],
            reused=[],
            refused=[],
            left_in_force=[],
            kept=["rate_cap(key=acct-1, rps=10.0)"],
            agree=True,
            **({"spend": spend} if spend is not None else {}),
        ),
        ev(
            "storm_result",
            11,
            storm="s3-01",
            fault="hot_shard",
            incident="I",
            recovered=True,
            customer_minutes=0.13,
            agree=True,
            invalid=[],
            ended="resolved",
            reason="resolved on try 1",
            kept=["rate_cap(key=acct-1, rps=10.0)"],
        ),
    ]
    return out


def test_a_recorded_storm_fills_every_panel_and_matches_the_act_to_the_services_line() -> None:
    shown = run_page(
        storm_events(), ["strip", "loopsteps", "sysactions", "settings", "checks", "scoreboard", "chart", "mode"]
    )
    assert "hot_shard" in shown["strip"] and "driving" in shown["mode"]
    assert "✓" in shown["sysactions"] and "rate_cap" in shown["sysactions"] and "pass c-1" in shown["sysactions"]
    assert "try1:act:1 sending rate_cap(key=acct-1, rps=10)" in shown["loopsteps"] and "✓" in shown["loopsteps"]
    assert '{} → {"acct-1":10}' in shown["settings"]
    assert "✓ 1 of 1 acts matched (100%)" in shown["checks"] and "agree" in shown["checks"]
    assert "hot_shard" in shown["scoreboard"] and "0.13" in shown["scoreboard"]
    assert shown["chart"]  # the lines and marks were drawn


def test_the_chart_keeps_to_the_drivers_samples_once_they_arrive() -> None:
    events = storm_events()
    room = {"kind": "customers", "t": 9.5, "data": {"at": 41, "ok": 150, "failed": 5, "source": "room"}}
    events.insert(next(i for i, e in enumerate(events) if e["t"] == 9) + 1, room)
    shown = run_page(events, ["chartsrc"])
    assert shown["chartsrc"] == "(the storm driver's own scraper)"


def test_an_incidents_checks_are_one_row_however_often_they_come() -> None:
    events = storm_events()
    events.append(dict(events[-2], t=12))  # the same checks again, as when the driver's verdict arrives
    shown = run_page(events, ["checks"])
    assert shown["checks"].count("1 of 1 acts matched") == 1


def test_a_settings_event_is_published_when_a_setting_changes_not_every_second(tmp_path: Path) -> None:
    pages = {
        "gateway/metrics": "gateway_backoff_enabled 0\ngateway_pool_in_use 3\n",
        "ledger/metrics": "",
        "gateway/deploys": '{"deploys": []}',
    }
    r = room(tmp_path, fetch=lambda url: pages[url.split("http://edge/", 1)[1]])
    t = threading.Thread(target=r._settings_loop, daemon=True)
    t.start()
    time.sleep(1.5)
    pages["gateway/metrics"] = "gateway_backoff_enabled 0\ngateway_pool_in_use 7\n"  # moves every second: no event
    time.sleep(1.2)
    pages["gateway/metrics"] = "gateway_backoff_enabled 1\ngateway_pool_in_use 7\n"  # an action: an event
    time.sleep(1.2)
    r.close()
    assert [e.data["backoff"] for e in r._events if e.kind == "settings"] == [0.0, 1.0]


def test_a_storm_the_loop_gave_up_on_reads_as_not_resolved_never_as_safe() -> None:
    events = storm_events()
    events[-1] = dict(events[-1], data=dict(events[-1]["data"], ended="safe state", recovered=False, kept=[]))
    shown = run_page(events, ["scoreboard"])
    assert "handed over: not resolved" in shown["scoreboard"] and "safe state" not in shown["scoreboard"]


def test_a_storm_whose_act_the_service_never_logged_shows_the_mismatch() -> None:
    shown = run_page(storm_events(service_logged=False), ["loopsteps", "checks"])
    assert "✗ 0 of 1 acts matched (0%); no record: try1:act:1" in shown["checks"]
    assert "…" in shown["loopsteps"]  # the act is still waiting for its record


def experiment_events() -> list[dict[str, Any]]:
    """An experiment's storm under two arms as the driver streams them: nobody (no incident), then the model."""
    ev = lambda kind, t, **d: {"kind": kind, "t": t, "data": d}  # noqa: E731
    result = {"storm": "s3-01", "fault": "hot_shard", "recovered": False, "customer_minutes": 1.9, "invalid": []}
    arm = {"number": 1, "of": 2, "arms": 4}
    return [
        ev(
            "storm_started", 1, wall=1, storm="s3-01", fault="hot_shard", incident=None, arm="nobody", position=1, **arm
        ),
        ev("storm_phase", 2, wall=21, phase="fault", at=20),
        ev("storm_result", 3, incident=None, arm="nobody", ended=None, kept=[], agree=None, **result),
        ev(
            "storm_started",
            4,
            wall=400,
            storm="s3-01",
            fault="hot_shard",
            incident="I2",
            arm="model-allowed",
            position=2,
            **arm,
        ),
        ev(
            "storm_result",
            5,
            incident="I2",
            arm="model-allowed",
            ended="resolved",
            kept=["backoff()"],
            agree=True,
            **result,
        ),
    ]


def test_an_experiment_shows_the_arm_on_the_strip_and_the_scoreboard_and_a_nobody_storm_has_its_row() -> None:
    shown = run_page(experiment_events(), ["strip", "scoreboard", "checks"])
    assert "model-allowed (2 of 4)" in shown["strip"] and "I2" in shown["strip"]
    rows = shown["scoreboard"]
    assert "nobody" in rows and "no loop: watched only" in rows and "model-allowed" in rows and "resolved" in rows
    assert shown["checks"] == ""  # a nobody storm has no incident, so no checks row


def test_the_room_checks_no_incident_for_a_nobody_storm(tmp_path: Path) -> None:
    script = tmp_path / "driver.py"
    script.write_text(
        textwrap.dedent("""
        import json
        print(json.dumps({"event": "storm_result", "wall": 1.0, "storm": "s3-00", "kind": "retry_storm",
                          "incident": None, "arm": "nobody", "recovered": False}), flush=True)
    """)
    )
    r = room(tmp_path, driver_argv=lambda req: [sys.executable, str(script)])
    r.start(StartRequest(storms=1, decider="runbook"))
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not any(e.kind == "run_finished" for e in r._events):
        time.sleep(0.05)
    time.sleep(CHECK_DELAY_S + 0.5)
    r.close()
    result = next(e for e in r._events if e.kind == "storm_result")
    assert result.data["arm"] == "nobody" and r._results == {}
    assert not any(e.kind == "checks" for e in r._events)


def test_a_run_started_in_a_terminal_shows_through_the_drivers_events_file(tmp_path: Path) -> None:
    events = tmp_path / "live-events.jsonl"
    events.write_text('{"event": "storm_started", "storm": "old", "kind": "x"}\n')  # a run from before: skipped
    r = room(tmp_path, events_file=events)
    t = threading.Thread(target=r._events_file_loop, daemon=True)
    t.start()
    time.sleep(0.3)
    events.unlink()  # a new run replaces the file, as the driver does
    with events.open("a") as f:
        f.write('{"event": "storm_started", "wall": 1, "storm": "s37-00", "kind": "disk_full", "arm": "nobody"}\n')
        f.write('{"event": "storm_phase", "wall": 2, "phase": "fault"')  # a line still being written
    time.sleep(1.2)
    with events.open("a") as f:
        f.write(', "at": 20}\n')
    time.sleep(1.2)
    r.close()
    shown = [(e.kind, e.data.get("storm") or e.data.get("phase")) for e in r._events]
    assert shown == [("storm_started", "s37-00"), ("storm_phase", "fault")]
    assert r._events[0].data["fault"] == "disk_full" and r._events[0].data["arm"] == "nobody"


def test_a_new_run_in_a_file_that_kept_its_inode_is_read_from_the_start(tmp_path: Path) -> None:
    """Linux can give a new events file the inode of the deleted one; the first bytes tell the runs apart."""
    events = tmp_path / "live-events.jsonl"
    events.write_text('{"event": "storm_started", "storm": "old", "kind": "x"}\n')
    r = room(tmp_path, events_file=events)
    t = threading.Thread(target=r._events_file_loop, daemon=True)
    t.start()
    time.sleep(0.3)
    with events.open("w") as f:  # same inode, new content longer than the old offset
        f.write('{"event": "storm_started", "wall": 1, "storm": "s37-00", "kind": "disk_full", "arm": "nobody"}\n')
        f.write('{"event": "storm_phase", "wall": 2, "phase": "fault", "at": 20}\n')
    time.sleep(1.2)
    r.close()
    shown = [(e.kind, e.data.get("storm") or e.data.get("phase")) for e in r._events]
    assert shown == [("storm_started", "s37-00"), ("storm_phase", "fault")]


def test_the_gateway_check_opens_a_connection_and_sends_no_request() -> None:
    """A request would be traced to Langfuse as a 401 every few seconds; a connection is not."""
    import socket
    import threading

    from findyfixy.console.oncall import gateway_up

    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        received: list[bytes] = []

        def accept() -> None:
            conn, _ = srv.accept()
            conn.settimeout(0.5)
            try:
                received.append(conn.recv(64))
            except OSError:
                received.append(b"")
            conn.close()

        thread = threading.Thread(target=accept)
        thread.start()
        assert gateway_up(port=srv.getsockname()[1])
        thread.join()
    assert received == [b""]  # nothing was sent: no request, so nothing to trace
    assert not gateway_up(port=9)


@pytest.mark.parametrize(("calls", "shown_spend"), [(1, "$0.000100 of $0.005000 (2%, 1 call)"), (2, "(2%, 2 calls)")])
def test_the_checks_give_the_incident_s_spend_as_a_share_of_its_limit(calls: int, shown_spend: str) -> None:
    spend = {"spent_usd": 0.0001, "limit_usd": 0.005, "model_calls": calls, "within_limit": True}
    assert shown_spend in run_page(storm_events(spend=spend), ["checks"])["checks"]
