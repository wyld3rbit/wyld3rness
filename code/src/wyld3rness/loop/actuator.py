"""The actuator: the one place an action is checked, signed and carried out, and its undo kept.

    driver ── POST /incidents {incident, alert_unix} (operator's token) ──► actuator
    agent  ── POST /act {incident, action}            (caller's token)  ──► actuator
                 an undo it kept for this incident and caller? ─► run that undo, no other check
                 otherwise: the app's rules, read now ─► refused: not signed, not sent
                                                      └► OpenBao signs (the pass names the caller)
                                                         ─► the app's apply ─► the service checks the pass
           ◄── {ok, detail, undo} ──┘  the undo, taken from the service's reply, is kept here

Why the agent does not sign, apply or undo itself: a process that holds a
signing pass can sign anything, and the vault's policy only says who may sign,
not what. Here the agent holds one token that lets it ask, and the actuator
decides. Why the actuator keeps the undo: for most actions the undo's value
exists only in the service's reply (the pool size it was), and the rules
cannot judge an undo (they refuse turning backoff off, which is the undo of
turning it on). An agent that sends an undo can therefore only trigger one
the actuator kept for its own incident: anything else goes through the rules
like any other action.

Why the driver, not the agent, names the alert time: a rule can depend on it
(a rollback only of a deploy made just before the alert), so an agent that
chose it could widen what the rule allows.

The rules are checked per action: each action's kind and precondition, read
from the live system when the action is asked for. A rule about the whole
decision (an action that must be alone) stays with the loop, which checks the
decision before its first action (`run.py`).

The agent's side is `ActuatorEnv`, a wrapper around the app's `Environment`
whose `apply` asks the actuator, and `ActuatorSigns`, the signer the loop is
handed, which holds no key. The loop itself does not change.

Not built: kept undos and incidents live in this process's memory, so an
actuator restart forgets them; an undo asked for after that is checked by the
rules like a new action and is usually refused, and the loop then hands the
incident over with the action still in force named.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from typing import Any
import urllib.error
import urllib.request

from wyld3rness.loop.credential import Signer, presents_token
from wyld3rness.loop.env import Action, Applied, Environment
from wyld3rness.loop.policy import Policy
from wyld3rness.loop.run import NOT_SENT, decode_action, encode_action
from wyld3rness.loop.verdict import Second

JSON = dict[str, Any]


def _canonical(action: Action) -> str:
    """One spelling for equal actions, whatever their argument order or number spelling. Pure."""

    def normal(value: Any) -> Any:
        """`value` with every whole float as an int, recursively, so 10 and 10.0 compare equal."""
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, dict):
            return {k: normal(v) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [normal(v) for v in value]
        return value

    return json.dumps({"name": action.name, "args": normal(dict(action.args))}, sort_keys=True)


def encode(applied: Applied) -> JSON:
    """What became of an action, as the actuator answers it. Pure."""
    return {
        "ok": applied.ok,
        "detail": applied.detail,
        "undo": None if applied.undo is None else encode_action(applied.undo),
    }


def decode(action: Action, data: Mapping[str, Any]) -> Applied:
    """The actuator's answer as the loop records it. Pure."""
    undo = data.get("undo")
    return Applied(
        action,
        bool(data.get("ok")),
        str(data.get("detail", "")),
        decode_action(undo) if isinstance(undo, dict) else None,
    )


@dataclass
class _Incident:
    """One registered incident: its alert time and the undos kept for it, per caller."""

    alert_unix: float
    undos: dict[str, list[tuple[str, Action]]] = field(default_factory=dict)  # caller -> [(canonical, undo)]


class Actuator:
    """Checks, signs and carries out each action, and keeps its undo. Thread-safe. No HTTP: `serve` adds it.

    `rules_for(alert_unix)` is the app's policy for one incident; `apply(action,
    credential)` carries an action out (the app's `Environment.apply`, which
    must not need the incident's other state); `signer_for(caller)` signs with
    the caller named in the pass.
    """

    def __init__(
        self,
        rules_for: Callable[[float], Policy],
        apply: Callable[[Action, str], Applied],
        signer_for: Callable[[str], Signer],
    ) -> None:
        """No incident yet: the driver registers each one before its agent asks for anything."""
        self._rules_for, self._apply, self._signer_for = rules_for, apply, signer_for
        self._incidents: dict[str, _Incident] = {}
        self._lock = threading.Lock()

    def register(self, incident: str, alert_unix: float) -> None:
        """Open an incident at its alert time, with nothing kept. Registering an id again starts it afresh.

        A rerun of a storm under the same id must not inherit the undos of a run
        whose system state is gone: an undo that matched them would skip the rules.
        """
        with self._lock:
            self._incidents[incident] = _Incident(alert_unix)

    def close(self, incident: str) -> None:
        """Forget an incident and every undo kept for it: its loop has ended."""
        with self._lock:
            self._incidents.pop(incident, None)

    def act(self, caller: str, incident: str, action: Action) -> Applied:
        """Carry out `action` for `caller` in `incident`, or say why not. Never raises."""
        with self._lock:
            open_ = self._incidents.get(incident)
            kept = self._take_undo(open_, caller, action) if open_ else None
        if open_ is None:
            return Applied(action, False, f"{NOT_SENT}: incident {incident!r} is not open at the actuator", None)
        if kept is None:
            reasons = self._rules_for(open_.alert_unix).refusals([action])[0]
            if reasons:
                return Applied(action, False, f"{NOT_SENT}: refused by the actuator: {'; '.join(reasons)}", None)
        try:
            credential = self._signer_for(caller).sign(action)
        except Exception as exc:
            self._keep(open_, caller, kept)  # an undo not run stays kept for the next ask
            return Applied(action, False, f"{NOT_SENT}: {type(exc).__name__}: {exc}", None)
        try:
            applied = self._apply(action, credential)
        except Exception as exc:  # it may have reached the system: in force, undo unknown; not kept again
            return Applied(action, False, f"apply raised: {type(exc).__name__}: {exc}", None)
        if kept is not None:
            if not applied.ok:  # the service did not carry the undo out: keep it, so the loop can ask again
                self._keep(open_, caller, kept)
        elif applied.undo is not None:
            self._keep(open_, caller, applied.undo)
        return applied

    def _keep(self, incident: _Incident, caller: str, undo: Action | None) -> None:
        """Keep `undo` for `caller` in `incident`; nothing when there is none."""
        if undo is not None:
            with self._lock:
                incident.undos.setdefault(caller, []).append((_canonical(undo), undo))

    @staticmethod
    def _take_undo(incident: _Incident, caller: str, action: Action) -> Action | None:
        """The kept undo equal to `action` for this caller, removed from the kept list; None when there is none."""
        kept = incident.undos.get(caller, [])
        key = _canonical(action)
        for i in range(len(kept) - 1, -1, -1):  # the latest first: undos run last first
            if kept[i][0] == key:
                return kept.pop(i)[1]
        return None


def serve(
    actuator: Actuator,
    callers: Mapping[str, Path],
    operator: Path,
    host: str = "0.0.0.0",
    port: int = 8400,
) -> ThreadingHTTPServer:
    """An HTTP server for `actuator`. `callers` maps each caller's name to its token file; `operator`, the driver's.

    Token files are read at every request, so a renewed token needs no restart,
    and a file that cannot be read refuses every caller (`presents_token`).
    """

    class Handler(BaseHTTPRequestHandler):
        """One request: a malformed one gets 400, a failure inside gets 500, never a dropped connection.

        A dropped connection would look to the agent like an action that may have
        run; an error status tells it nothing was done.
        """

        def log_message(self, format: str, *args: Any) -> None:
            """No access log: a request line names the incident, never a token, and the act log below is enough."""

        def _answer(self, status: int, body: JSON) -> None:
            """Send `body` as JSON with `status`."""
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            """The health check."""
            if self.path == "/healthz":
                self._answer(200, {"ok": True})
            else:
                self._answer(404, {"error": "not found"})

        def do_POST(self) -> None:
            """Open an incident (operator) or act (caller)."""
            try:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            except ValueError:
                self._answer(400, {"error": "the body is not JSON"})
                return
            try:
                status, answer = self._dispatch(body, self.headers.get("Authorization"))
            except Exception as exc:  # a bug here must still answer, so the agent knows nothing was done
                status, answer = 500, {"error": f"{type(exc).__name__}: {exc}"}
            self._answer(status, answer)

        def _dispatch(self, body: Any, header: str | None) -> tuple[int, JSON]:
            """The status and answer for one POST."""
            if not isinstance(body, dict) or not isinstance(body.get("incident"), str):
                return 400, {"error": "the body must be an object with a string incident"}
            incident = body["incident"]
            if self.path in ("/incidents", "/incidents/close"):
                if not presents_token(header, operator):
                    return 401, {"error": "not the operator"}
                if self.path == "/incidents/close":
                    actuator.close(incident)
                    return 200, {"ok": True}
                alert = body.get("alert_unix")
                if not isinstance(alert, int | float) or isinstance(alert, bool):
                    return 400, {"error": "alert_unix must be a number"}
                actuator.register(incident, float(alert))
                return 200, {"ok": True}
            if self.path == "/act":
                caller = next((name for name, path in callers.items() if presents_token(header, path)), None)
                if caller is None:
                    return 401, {"error": "not a known caller"}
                raw = body.get("action")
                if not (
                    isinstance(raw, dict) and isinstance(raw.get("name"), str) and isinstance(raw.get("args"), dict)
                ):
                    return 400, {"error": "action must be an object with a string name and an args object"}
                action = Action(raw["name"], dict(raw["args"]))
                applied = actuator.act(caller, incident, action)
                print(json.dumps({"event": "act", "caller": caller, "incident": incident,
                                  "action": action.label(), "ok": applied.ok}), flush=True)  # fmt: skip
                return 200, encode(applied)
            return 404, {"error": "not found"}

    return ThreadingHTTPServer((host, port), Handler)


Post = Callable[[str, JSON, str], JSON]  # (url, body, token) -> answer


def _post(url: str, body: JSON, token: str) -> JSON:
    """One call to the actuator. Raises on any failure, an HTTP error status included."""
    req = urllib.request.Request(
        url, json.dumps(body).encode(), {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    )
    with urllib.request.urlopen(req, timeout=60) as r:  # a precondition may probe the system for seconds
        answer: JSON = json.load(r)
        return answer


def register(url: str, operator_token: str, incident: str, alert_unix: float, post: Post = _post) -> None:
    """The driver's call: open `incident` at the actuator with its alert time. Raises when it cannot."""
    post(f"{url.rstrip('/')}/incidents", {"incident": incident, "alert_unix": alert_unix}, operator_token)


def close(url: str, operator_token: str, incident: str, post: Post = _post) -> None:
    """The driver's call when the incident's loop has ended: the actuator forgets it and its kept undos."""
    post(f"{url.rstrip('/')}/incidents/close", {"incident": incident}, operator_token)


class ActuatorSigns:
    """The `Signer` the loop is handed when an actuator carries actions out: it holds no key and signs nothing.

    The loop still calls `sign` before `apply`; the token it returns is empty
    and `ActuatorEnv.apply` ignores it, because the actuator signs.
    """

    def sign(self, action: Action) -> str:
        """No token: the actuator makes one when it carries the action out."""
        return ""


class ActuatorEnv:
    """The app's `Environment` with `apply` going to the actuator: observe, series, now and wait are the app's own."""

    def __init__(self, inner: Environment, url: str, token_file: Path, incident: str, post: Post = _post) -> None:
        """`token_file` holds this caller's token; it is read at every action, never printed."""
        self._inner, self._url, self._token_file, self._incident, self._post = (
            inner,
            url.rstrip("/"),
            token_file,
            incident,
            post,
        )

    def observe(self) -> str:
        """The app's own observation."""
        return self._inner.observe()

    def apply(self, action: Action, credential: str) -> Applied:
        """Ask the actuator to carry `action` out; `credential` is ignored (the actuator signs).

        An actuator that answered with an error, or could not be reached, did
        not act: the action is not sent. One that was reached and did not answer
        in time may have acted: the action is in force with no known undo.
        """
        body = {"incident": self._incident, "action": encode_action(action)}
        try:
            answer = self._post(f"{self._url}/act", body, self._token_file.read_text().strip())
        except urllib.error.HTTPError as exc:
            return Applied(action, False, f"{NOT_SENT}: the actuator answered {exc.code}", None)
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, ConnectionRefusedError | FileNotFoundError):
                return Applied(action, False, f"{NOT_SENT}: the actuator is not reachable: {exc.reason}", None)
            return Applied(action, False, f"the actuator did not answer: {exc.reason}", None)
        except OSError as exc:
            return Applied(action, False, f"the actuator did not answer: {type(exc).__name__}: {exc}", None)
        return decode(action, answer)

    def series(self) -> list[Second]:
        """The app's own series."""
        return list(self._inner.series())

    def now(self) -> float:
        """The app's own clock."""
        return self._inner.now()

    def wait(self, seconds: float) -> None:
        """The app's own wait."""
        self._inner.wait(seconds)
