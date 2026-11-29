"""The gather: every source read before the model, each a journal step, a failed one kept as missing."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import threading
from typing import Any, ClassVar

import pytest

from wyld3rness.gather import MAX_REASON_CHARS, JSONSource, PrometheusSource, Unavailable, gather, http_get, samples
from wyld3rness.record import Journal, LogInvalid, SQLiteStore

AT = "2026-11-28T00:00:00+00:00"


def clock() -> str:
    return AT


@dataclass
class Fake:
    """A source that counts its reads and answers `value`, or raises `error`."""

    name: str
    value: Mapping[str, Any] = field(default_factory=dict)
    error: Exception | None = None
    reads: int = 0

    def fetch(self) -> Mapping[str, Any]:
        self.reads += 1
        if self.error is not None:
            raise self.error
        return self.value


@pytest.fixture
def store(tmp_path: Path) -> Iterator[SQLiteStore]:
    with SQLiteStore(tmp_path / "log.sqlite") as s:
        yield s


def test_samples_keep_every_series_but_histogram_buckets() -> None:
    text = "\n".join(
        [
            "# HELP gateway_payments_total Customer payments",
            'gateway_payments_total{outcome="ok"} 120',
            'gateway_payment_ms_bucket{le="10"} 3',
            "gateway_payment_ms_sum 400.5",
            "gateway_pool_in_use 8",
        ]
    )
    assert samples(text) == {
        'gateway_payments_total{outcome="ok"}': 120.0,
        "gateway_payment_ms_sum": 400.5,
        "gateway_pool_in_use": 8.0,
    }


def test_samples_read_timestamps_colons_and_braces_in_labels_and_leave_out_what_json_cannot_hold() -> None:
    text = "\n".join(
        [
            "job:rate5m 2.5 1700000000000",
            'Up{path="/a}b"} 1',
            "q_nan NaN",
            "q_inf +Inf",
        ]
    )
    assert samples(text) == {"job:rate5m": 2.5, 'Up{path="/a}b"}': 1.0}


def test_an_error_of_the_log_is_raised_never_reported_as_a_missing_source(store: SQLiteStore) -> None:
    a = Fake("a", {"v": 1})
    with Journal(store, "I", clock=clock) as j:
        j.open({"alert": "x"})
        j.close("resolved")
        with pytest.raises(LogInvalid):
            gather([a], j)
    with Journal(store, "I", clock=clock) as j:  # the log is still readable: nothing was stored after the close
        assert j.state.outcome == "resolved"


def test_a_reason_is_one_short_line_and_an_unavailable_source_gives_its_own() -> None:
    got = gather([Fake("a", error=Unavailable("down for upkeep")), Fake("b", error=OSError("x\n" * 500))])
    assert got.missing["a"] == "down for upkeep"
    assert "\n" not in got.missing["b"] and len(got.missing["b"]) == MAX_REASON_CHARS


def test_every_source_is_a_step_and_a_failed_one_is_missing_not_dropped(store: SQLiteStore) -> None:
    a, down, b = Fake("a", {"v": 1}), Fake("down", error=OSError("refused")), Fake("b", {"v": 2})
    with Journal(store, "I", clock=clock) as j:
        j.open({"alert": "x"})
        got = gather([a, down, b], j)
        assert got.data == {"a": {"v": 1}, "b": {"v": 2}} and got.missing == {"down": "OSError: refused"}
        assert [(e.kind, getattr(e, "step", "")) for e in j.events] == [
            ("opened", ""),
            ("started", "gather:a"),
            ("finished", "gather:a"),
            ("started", "gather:down"),
            ("failed", "gather:down"),
            ("started", "gather:b"),
            ("finished", "gather:b"),
        ]


def test_a_resumed_gather_reads_only_what_did_not_finish(store: SQLiteStore) -> None:
    a, down = Fake("a", {"v": 1}), Fake("down", error=OSError("refused"))
    with Journal(store, "I", clock=clock) as j:
        j.open({"alert": "x"})
        gather([a, down], j)
    down.error = None
    down.value = {"v": 3}
    with Journal(store, "I", clock=clock) as j:
        got = gather([a, down], j)
    assert got.data == {"a": {"v": 1}, "down": {"v": 3}} and got.missing == {}
    assert (a.reads, down.reads) == (1, 2)  # the finished read is not repeated; the failed one is tried again


def test_without_a_journal_the_data_takes_the_recorded_form() -> None:
    got = gather([Fake("a", {"v": (1, 2)}), Fake("bad", {"v": object()})])
    assert got.data == {"a": {"v": [1, 2]}} and "cannot be recorded" in got.missing["bad"]


def test_two_sources_with_one_name_are_refused() -> None:
    with pytest.raises(ValueError, match="unique"):
        gather([Fake("a"), Fake("a")])


def test_only_http_urls_are_read(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("x 1")
    with pytest.raises(ValueError, match="only http"):
        http_get(secret.as_uri())


class _Pages(BaseHTTPRequestHandler):
    pages: ClassVar[dict[str, str]] = {
        "/metrics": "# HELP up\nup 1\nq_depth 4200\n",
        "/empty": "# nothing here\n",
        "/deploys": '{"deploys": []}',
        "/list": "[1, 2]",
    }
    redirects: ClassVar[dict[str, str]] = {"/moved": "ftp://127.0.0.1/metrics"}

    def do_GET(self) -> None:
        if self.path in self.redirects:
            self.send_response(302)
            self.send_header("Location", self.redirects[self.path])
            self.end_headers()
            return
        body = self.pages.get(self.path)
        self.send_response(200 if body is not None else 404)
        self.end_headers()
        self.wfile.write((body or "").encode())

    def log_message(self, *args: object) -> None:  # keep the test output quiet
        pass


@pytest.fixture
def edge() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Pages)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _dead_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
    return port  # closed again: nothing listens there


def test_http_sources_read_pages_and_each_failure_is_named(edge: str) -> None:
    got = gather(
        [
            PrometheusSource("svc", f"{edge}/metrics"),
            JSONSource("deploys", f"{edge}/deploys"),
            PrometheusSource("empty", f"{edge}/empty"),
            JSONSource("list", f"{edge}/list"),
            PrometheusSource("missing", f"{edge}/nope"),
            PrometheusSource("moved", f"{edge}/moved"),
            PrometheusSource("dead", f"http://127.0.0.1:{_dead_port()}/metrics", timeout_s=1),
        ]
    )
    assert got.data == {"svc": {"up": 1.0, "q_depth": 4200.0}, "deploys": {"deploys": []}}
    assert set(got.missing) == {"empty", "list", "missing", "moved", "dead"}
    assert "302" in got.missing["moved"]  # a redirect is refused, never followed to another scheme
    assert "no metric sample" in got.missing["empty"] and "JSON object" in got.missing["list"]
    assert "404" in got.missing["missing"] and got.missing["dead"].startswith("URLError")
