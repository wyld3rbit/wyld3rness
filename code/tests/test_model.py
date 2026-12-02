"""Tests for wyld3rness/model.py: one call through the gateway, the caller's key, the reply and the errors."""

from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import threading
from typing import Any

import pytest

from wyld3rness.model import CallUsage, Gateway, ModelError, Reply, recorded_usage

KEY = "vk-test-key"


@pytest.fixture
def fake_gateway() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """An HTTP server that answers like the gateway: 401 without the key, 403 for a model outside the list."""
    seen: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(
                {
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "traceparent": self.headers.get("traceparent"),
                    "body": body,
                }
            )
            if self.headers.get("Authorization") != f"Bearer {KEY}":
                self._send(401, {"error": {"message": "invalid API key"}})
            elif body["model"] != "m":
                self._send(403, {"error": {"message": "Model is not allowed for this API key"}})
            else:
                answer = {"model": "m-served", "choices": [{"message": {"content": '{"ok": true}'}}]}
                usage = {"prompt_tokens": 21, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 16}}
                self._send(200, {**answer, "usage": usage})

        def _send(self, code: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", seen
    server.shutdown()


def _key(tmp_path: Path, value: str = KEY) -> Path:
    path = tmp_path / "caller.key"
    path.write_text(value + "\n")
    return path


def test_a_call_carries_the_key_the_schema_and_the_cap_and_returns_text_model_and_tokens(
    fake_gateway: tuple[str, list[dict[str, Any]]], tmp_path: Path
) -> None:
    url, seen = fake_gateway
    reply = Gateway(url, _key(tmp_path)).complete("m", "hello", {"type": "object"}, max_output_tokens=50)
    assert isinstance(reply, Reply) and reply == '{"ok": true}'
    assert (reply.served_by, reply.input_tokens, reply.output_tokens, reply.cached_input_tokens) == (
        "m-served",
        21,
        5,
        16,
    )
    sent = seen[0]
    assert sent["path"] == "/v1/chat/completions" and sent["auth"] == f"Bearer {KEY}"
    assert sent["body"]["response_format"]["json_schema"]["schema"] == {"type": "object"}
    assert sent["body"]["max_tokens"] == 50 and sent["body"]["temperature"] == 0


def test_a_refusal_raises_with_the_gateways_message_and_never_the_key(
    fake_gateway: tuple[str, list[dict[str, Any]]], tmp_path: Path
) -> None:
    url, _ = fake_gateway
    with pytest.raises(ModelError, match="403: Model is not allowed") as err:
        Gateway(url, _key(tmp_path)).complete("other", "hello")
    assert KEY not in str(err.value)
    with pytest.raises(ModelError, match="401"):
        Gateway(url, _key(tmp_path, "vk-wrong")).complete("m", "hello")


def test_a_missing_or_empty_key_file_raises_before_any_call(tmp_path: Path) -> None:
    with pytest.raises(ModelError, match="cannot read the gateway key"):
        Gateway("http://127.0.0.1:9", tmp_path / "absent.key").complete("m", "x")
    with pytest.raises(ModelError, match="is empty"):
        Gateway("http://127.0.0.1:9", _key(tmp_path, "")).complete("m", "x")


def test_from_env_takes_the_callers_own_key_file_first_and_needs_a_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("MODEL_GATEWAY_KEY_FILE", raising=False)
    monkeypatch.delenv("MODEL_GATEWAY_URL", raising=False)
    with pytest.raises(ModelError, match="MODEL_GATEWAY_KEY_FILE"):
        Gateway.from_env()
    assert Gateway.from_env(tmp_path / "d.key").url == "http://127.0.0.1:4000"
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://127.0.0.1:5000")
    monkeypatch.setenv("MODEL_GATEWAY_KEY_FILE", str(tmp_path / "e.key"))
    assert Gateway.from_env().key_file == tmp_path / "e.key"  # no file named: the environment's
    gw = Gateway.from_env(tmp_path / "d.key")  # a caller's own file always wins, so callers never share a key
    assert gw.url == "http://127.0.0.1:5000" and gw.key_file == tmp_path / "d.key"


def test_with_no_current_trace_no_traceparent_is_sent(
    fake_gateway: tuple[str, list[dict[str, Any]]], tmp_path: Path
) -> None:
    url, seen = fake_gateway
    Gateway(url, _key(tmp_path)).complete("m", "hello")
    assert seen[0]["traceparent"] is None


def test_a_call_inside_a_trace_names_it_so_the_gateways_record_joins_it(
    fake_gateway: tuple[str, list[dict[str, Any]]], tmp_path: Path
) -> None:
    from opentelemetry.sdk.trace import TracerProvider

    url, seen = fake_gateway
    with TracerProvider().get_tracer("t").start_as_current_span("case") as span:
        Gateway(url, _key(tmp_path)).complete("m", "hello")
    ctx = span.get_span_context()
    assert seen[0]["traceparent"][:-2] == f"00-{ctx.trace_id:032x}-{ctx.span_id:016x}-"


def test_calls_inside_recorded_usage_are_counted_in_order_and_none_outside(
    fake_gateway: tuple[str, list[dict[str, Any]]], tmp_path: Path
) -> None:
    url, _ = fake_gateway
    gateway = Gateway(url, _key(tmp_path))
    gateway.complete("m", "before")
    with recorded_usage() as calls:
        gateway.complete("m", "one")
        with pytest.raises(ModelError):
            gateway.complete("not-allowed", "refused before any usage")
        gateway.complete("m", "two")
    gateway.complete("m", "after")
    assert calls == [CallUsage("m", 21, 5, 16), CallUsage("m", 21, 5, 16)]


@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": 10, "completion_tokens": 2, "prompt_tokens_details": {"cached_tokens": 16}},
        {"completion_tokens": 2, "prompt_tokens_details": {"cached_tokens": 4}},
        {"prompt_tokens": 10, "completion_tokens": 2, "prompt_tokens_details": {"cached_tokens": -1}},
    ],
    ids=["more-than-the-prompt", "no-prompt-count", "negative"],
)
def test_a_cache_count_that_does_not_fit_in_the_prompt_is_dropped(tmp_path: Path, usage: dict[str, Any]) -> None:
    """Splitting it would price input below what was billed; with no split, all input is priced in full."""

    class Answering(Gateway):
        def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
            return {"model": "m", "choices": [{"message": {"content": "ok"}}], "usage": usage}

    reply = Answering("http://127.0.0.1:9", _key(tmp_path)).complete("m", "hello")
    assert reply.cached_input_tokens is None
