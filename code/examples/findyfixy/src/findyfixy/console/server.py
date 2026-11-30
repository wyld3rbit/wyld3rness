"""The console server: the incident room, and a static map of Parts 1 to 6.

What it does
    Serves two pages and the room's live stream. The room (console/oncall.py)
    shows what the loop says beside what the system says; its stream is
    Server-Sent Events (SSE). The map is a static page of how the system stood
    before the loop could act. It runs nothing.

        GET  /              the incident room (console/static/oncall.html)
        GET  /parts-1-6     the map of Parts 1 to 6 (console/static/architecture.html)
        GET  /oncall/events SSE stream of the room, replayed from any point, never ending
        POST /oncall/start  run storms with the loop as the arm: {"storms": 1..8, "decider"}
        POST /oncall/stop   stop that run; the driver cleans up, then is killed if still there
        GET  /version       dev mode only: a fingerprint of the watched files, for the reload poll
        GET  /favicon.ico   204: both pages declare an inline icon

Run it:   uv run findyfixy-console      (then open the printed address)
Develop:  uv run findyfixy-console --reload
          Restarts the server when code changes, and the room reloads itself.
          See findyfixy/console/dev_reload.py. `--port N` picks another port.
Test it:  uv run pytest

Why the standard library, and not FastAPI
    This is a local dev tool with a handful of routes. `http.server` adds
    nothing to the supply chain (no new package, no license, no advisory to
    track). The cost is hand-written plumbing and no async. At gateway scale
    use a real framework. Moving over is cheap: the logic lives in `Room`, and
    the HTTP layer is a thin shell around it.

Why SSE, and not websockets
    The flow is one-way: server to page. SSE is plain HTTP, the browser
    reconnects by itself (sending Last-Event-ID), and there is no framing code.
    The page sends its two commands (Start, Stop) as ordinary POSTs.

Security model (a local tool is still a web server)
    - Binds to 127.0.0.1 only. Nothing on the network can reach it.
    - Host header must be 127.0.0.1 or localhost on our port. That blocks
      DNS rebinding, where a hostile site points its own name at 127.0.0.1
      and drives this API from your browser.
    - POST /oncall/start needs `Content-Type: application/json`. A cross-site
      form cannot send that without a CORS preflight, and we answer no preflight.
    - Origin, when present, must match Host.
    - The body is capped at 32 KB, and Start's fields are strict (StartRequest).
    - One storm run at a time: the room refuses a second Start with 409.

Failure modes
    - A browser that disconnects mid-stream is a broken pipe in the handler.
      It is caught and ends that stream only. The room keeps going.
    - The room keeps its history in memory, bounded. A restart loses it. The
      record is the loop's event log, which the room only reads.
"""

from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import parse_qs, urlparse

from pydantic import ValidationError

from findyfixy.console.dev_reload import fingerprint, snapshot
from findyfixy.console.oncall import Busy, Room, StartRequest
from findyfixy.diagnose import DEFAULT_EDGE, DEFAULT_LOG
from findyfixy.observability.tracing import open_tracing
from findyfixy.paths import MAP_PAGE, ROOM_PAGE, WORKSPACE
from findyfixy.settings import load_env
from wyld3rness.trace.tracing import Tracing

_MAX_BODY = 32 * 1024
_KEEPALIVE_SECONDS = 10.0

# The pages, by path. Read from disk on each request, so an edit shows on reload.
PAGES = {"/": ROOM_PAGE, "/parts-1-6": MAP_PAGE}

# Routes that add only noise: the room polls /version every second in dev mode,
# and browsers ask for /favicon.ico on every load. Neither is logged or traced.
QUIET_ROUTES = ("/version", "/favicon.ico")
# The room's stream is not traced as a request either: it never ends, so its
# span would stay open for as long as a viewer keeps the tab, skew request
# latency, and show a closed tab as a failed request. The loop's runs are
# traced on their own.
UNTRACED_ROUTES = (*QUIET_ROUTES, "/oncall/events")


def make_handler(
    room: Room,
    tracing: Tracing | None = None,
    dev_root: Path | None = None,
) -> type[BaseHTTPRequestHandler]:
    """Build the request handler class bound to the room.

    `tracing`, when set, makes every request a trace of its own, except
    `UNTRACED_ROUTES`. None serves the same routes untraced.

    `dev_root`, when given, turns on dev mode: `/version` reports a fingerprint
    of the watched files and this process's start time. The room polls it and
    reloads itself. Off by default: the plain console exposes no file information.
    """
    boot = time.time_ns()  # changes on every restart, even with no file change

    class Handler(BaseHTTPRequestHandler):
        """Routes, header checks and SSE framing. Logic stays in `Room`."""

        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            """Log requests to stderr, except `QUIET_ROUTES`, which only add noise.

            Logged, the dev poll's line every second buries the ones that
            matter (`POST /oncall/start`, `GET /oncall/events`).
            """
            if urlparse(self.path).path in QUIET_ROUTES:
                return
            super().log_message(format, *args)

        # -- tracing ------------------------------------------------------
        # Every request is a trace of its own ("GET /", "POST /oncall/start"),
        # with its method, path and status, so the console's own traffic is
        # observable too, except `UNTRACED_ROUTES`.
        def send_response(self, code: int, message: str | None = None) -> None:
            """Remember the status for the request's span, then send it."""
            self._status = int(code)
            super().send_response(code, message)

        def _traced(self, method: str, route: Callable[[], None]) -> None:
            """Run one route inside a request span when the console traces."""
            path = urlparse(self.path).path
            if tracing is None or path in UNTRACED_ROUTES:
                return route()
            from wyld3rness.trace.command import CommandTrace

            self._status = 0
            attrs = {"http.request.method": method, "url.path": path}
            with CommandTrace(tracing, f"{method} {path}", attributes=attrs) as request:
                route()
                # An attribute, not only text, so the backend can filter by status.
                request.set(**{"http.response.status_code": self._status})

        # -- helpers ------------------------------------------------------
        def _send(self, status: HTTPStatus, body: bytes, ctype: str) -> None:
            """Send a whole response with its length and no caching."""
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: HTTPStatus, payload: object) -> None:
            """Send `payload` as JSON."""
            self._send(status, json.dumps(payload).encode(), "application/json")

        def _host_ok(self) -> bool:
            """True when the Host header names this server on loopback (blocks DNS rebinding)."""
            assert isinstance(self.server, HTTPServer)
            port = self.server.server_port
            return self.headers.get("Host") in {
                f"127.0.0.1:{port}",
                f"localhost:{port}",
            }

        def _origin_ok(self) -> bool:
            """True when there is no Origin, or it matches Host (blocks cross-site POSTs)."""
            origin = self.headers.get("Origin")
            if origin is None:
                return True
            return origin in {
                f"http://{self.headers.get('Host')}",
            }

        # -- routes -------------------------------------------------------
        def do_GET(self) -> None:
            """Serve a GET, traced."""
            self._traced("GET", self._get)

        def do_POST(self) -> None:
            """Serve a POST, traced."""
            self._traced("POST", self._post)

        def _get(self) -> None:
            """The pages, the room's stream, the favicon and, in dev mode, the version."""
            if not self._host_ok():
                return self._json(HTTPStatus.FORBIDDEN, {"error": "bad host"})
            url = urlparse(self.path)
            page = PAGES.get(url.path)
            if page is not None:
                if not page.is_file():
                    return self._send(HTTPStatus.OK, b"page not built yet", "text/plain")
                return self._send(HTTPStatus.OK, page.read_bytes(), "text/html; charset=utf-8")
            if url.path == "/oncall/events":
                return self._room_events(parse_qs(url.query))
            if url.path == "/favicon.ico":
                # Both pages declare an inline icon, so browsers normally never ask.
                # Some still do. Answer "no content" instead of a 404 in the log.
                self.send_response(HTTPStatus.NO_CONTENT)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if url.path == "/version" and dev_root is not None:
                return self._json(
                    HTTPStatus.OK,
                    {"version": f"{boot}:{fingerprint(snapshot(dev_root))}"},
                )
            self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def _post(self) -> None:
            """Start and Stop, after the host, origin, type and size checks."""
            # Early rejects leave the body unread. Close the connection, or the
            # leftover bytes are parsed as the next request on a keep-alive socket.
            self.close_connection = True
            if not self._host_ok() or not self._origin_ok():
                return self._json(HTTPStatus.FORBIDDEN, {"error": "bad host or origin"})
            path = urlparse(self.path).path
            if path == "/oncall/stop":
                # No body is read, and none is needed. Close, as above.
                return self._json(HTTPStatus.OK, {"stopping": room.stop()})
            if path != "/oncall/start":
                return self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "send JSON"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if not 0 < length <= _MAX_BODY:
                return self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "bad body size"})
            self.close_connection = False  # body is about to be read in full
            try:
                room.start(StartRequest.model_validate_json(self.rfile.read(length)))
            except (ValidationError, ValueError) as err:
                return self._json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(err)})
            except Busy:
                return self._json(HTTPStatus.CONFLICT, {"error": "a run is in flight"})
            self._json(HTTPStatus.ACCEPTED, {"started": True})

        def _room_events(self, query: dict[str, list[str]]) -> None:
            """Stream the room's events as SSE from `from`, for as long as the viewer stays."""
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            # No Content-Length and a closed connection mark the stream's end.
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                sent = int(query.get("from", ["0"])[0])
                last = self.headers.get("Last-Event-ID")  # a browser reconnecting says what it already has
                if last is not None:
                    sent = int(last) + 1
            except ValueError:
                sent = 0
            try:
                while True:
                    new, after = room.wait_for(sent, _KEEPALIVE_SECONDS)
                    if not new:
                        self.wfile.write(b": keepalive\n\n")
                    for i, event in enumerate(new):
                        self.wfile.write(f"id: {after - len(new) + i}\ndata: {json.dumps(event.wire())}\n\n".encode())
                    sent = after
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return  # the viewer left; the room goes on

    return Handler


def serve(
    room: Room,
    tracing: Tracing | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    dev_root: Path | None = None,
) -> ThreadingHTTPServer:
    """Build the server. Port 0 picks a free port (tests use it)."""
    server = ThreadingHTTPServer((host, port), make_handler(room, tracing, dev_root))
    server.daemon_threads = True
    return server


DEFAULT_PORT = 8765


def parse_args(argv: list[str]) -> tuple[bool, int]:
    """Read `--reload` and `--port N`. Returns (reload, port). Pure.

    Anything else is an error: a typo should stop the run, not be ignored.
    """
    reload, port, i = False, DEFAULT_PORT, 0
    while i < len(argv):
        if argv[i] == "--reload":
            reload = True
        elif argv[i] == "--port" and i + 1 < len(argv) and argv[i + 1].isdigit():
            port, i = int(argv[i + 1]), i + 1
        else:
            raise SystemExit(f"usage: findyfixy-console [--reload] [--port N] (got {argv[i]!r})")
        i += 1
    return reload, port


def main(argv: list[str] | None = None) -> None:
    """Read the environment, build tracing and the room, serve until Ctrl-C.

    `--reload` runs this same command under a supervisor that restarts it when
    code changes (findyfixy/console/dev_reload.py). The child is started without the flag and
    with `FINDYFIXY_DEV` set, which turns on `/version` and so the room's auto-reload.

    It reads `.env` at the edge (`load_env`, and again in `open_tracing`;
    loading never overrides a variable already set). The room needs no model:
    it watches the event log and the services, and Start runs the storm driver,
    which reads its own settings.
    """
    args = sys.argv[1:] if argv is None else argv
    reload, port = parse_args(args)
    if reload:
        from findyfixy.console import dev_reload

        dev_reload.run(WORKSPACE, port)
        return

    load_env()
    # One tracer provider for the process, closed last, which sends what is still queued.
    with open_tracing() as tracing:
        dev = WORKSPACE if os.environ.get("FINDYFIXY_DEV") else None
        room = Room(
            edge=DEFAULT_EDGE,
            log_path=DEFAULT_LOG,
            compose_file=WORKSPACE / "examples" / "simprod" / "docker-compose.yml",
            workspace=WORKSPACE,
            events_file=WORKSPACE / "examples" / "simprod" / "results" / "live-events.jsonl",  # make oncall's
        ).watch()
        server = serve(room, tracing, port=port, dev_root=dev)
        port = server.server_address[1]
        print(f"Console: http://127.0.0.1:{port}  (the incident room; Ctrl-C to stop)", flush=True)
        print(f"Parts 1-6, the map before autonomy: http://127.0.0.1:{port}/parts-1-6", flush=True)
        traces = f"on, to {tracing.config.host}" if tracing else "off (start Langfuse: make obs-up)"
        print(f"Tracing: {traces}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            room.close()
            server.server_close()


if __name__ == "__main__":
    main()
