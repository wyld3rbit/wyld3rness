"""Tests for wyld3rness/model.py: one call through the gateway, the caller's key, the reply and the errors."""

from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import threading
from typing import Any

import pytest

from wyld3rness.model import Gateway, ModelError, Reply

KEY = "vk-test-key"


@pytest.fixture
def fake_gateway() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """An HTTP server that answers like the gateway: 401 without the key, 403 for a model outside the list."""
    seen: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
            if self.headers.get("Authorization") != f"Bearer {KEY}":
                self._send(401, {"error": {"message": "invalid API key"}})
            elif body["model"] != "m":
                self._send(403, {"error": {"message": "Model is not allowed for this API key"}})
            else:
                answer = {"model": "m-served", "choices": [{"message": {"content": '{"ok": true}'}}]}
                self._send(200, {**answer, "usage": {"prompt_tokens": 21, "completion_tokens": 5}})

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
    assert (reply.served_by, reply.input_tokens, reply.output_tokens) == ("m-served", 21, 5)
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
