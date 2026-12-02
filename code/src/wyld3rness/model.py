"""The one door to every model: the gateway's OpenAI-compatible endpoint, called with the caller's own key.

    agent ──complete(model, prompt, schema, cap)──► gateway (agentgateway) ──► Ollama, Anthropic, OpenAI
              Authorization: Bearer <this agent's key>      │
                                                            ├─ no key or a wrong key ─► 401
                                                            ├─ a model outside the key's list ─► 403
                                                            └─ the provider's key: held by the gateway, never here

What it does
    `Gateway.complete` sends one chat request and returns a `Reply`: the text,
    the model the server says answered, and the token counts it reported,
    with the prompt tokens read from the provider's prompt cache apart. With
    a JSON schema the request asks for structured output (`response_format`),
    which the gateway passes on: Ollama turns it into constrained decoding, a
    hosted provider into its own structured-output mode.

Why the harness owns the call
    A budget, a route or a model list enforced in one client is bypassed by
    every other client. With one door, the gateway enforces them for every
    caller, and an architecture test fails if any other module builds a model
    client (tests/test_harness_rules.py). The harness holds no provider key and
    no provider client: plain HTTP from the standard library, plus
    OpenTelemetry's API, a harness dependency, for the trace header.

One trace per call
    A request made inside a trace carries it in a W3C `traceparent` header, so
    the gateway's record of the call joins the trace of the code that made it.
    That record is the one the trace backend prices; the caller's own span of
    the call carries no usage, so a call is never priced twice. With no span
    current (tracing off, or a caller that opens no trace) no header is sent,
    and the gateway's record is a trace of its own: still priced once.

What each call used
    Inside `recorded_usage()`, every call made on that thread (and in any
    context copied from it) appends a `CallUsage`: the model asked for and
    the tokens the reply reported. The evaluation runner wraps each case in
    it, so an app's calls through this port are counted with no code of its
    own; a call that does not go through this port is not counted.

Where the key comes from
    `Gateway.from_env(key_file)` takes the URL from `MODEL_GATEWAY_URL` and the
    key from the file the app names for this caller, or, when it names none,
    from `MODEL_GATEWAY_KEY_FILE`. An app with several callers names each one's
    file, so one environment variable can never hand them all the same key.
    The file holds only this caller's key and is read at every call, so a
    rotated key needs no restart; the harness never prints the key.

Failure model
    Any HTTP error, timeout or malformed answer raises `ModelError` naming the
    status and the gateway's own message. Nothing here retries: the caller's
    budget has already reserved this call, and the loop decides what a failure
    means.

What changes at scale
    The key file becomes a short-lived token from the vault, and the gateway a
    replicated service; the call stays the same.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any
import urllib.error
import urllib.request

from opentelemetry import propagate

DEFAULT_URL = "http://127.0.0.1:4000"  # the gateway as `make up` publishes it, on loopback only
DEFAULT_TIMEOUT_S = 120.0  # covers a cold load of a 7B-8B local model


class ModelError(RuntimeError):
    """The gateway refused or failed the call, or its answer could not be read."""


class Reply(str):
    """Reply text that also carries what the server reported: the model that answered and the tokens.

    It IS a `str`, so parsing and every fake that returns a plain string keep
    working. None means not reported (a fake, a server that omits it), never
    zero, and never "matches what was asked for".
    """

    served_by: str | None
    input_tokens: int | None  # every prompt token, cache reads included
    output_tokens: int | None
    cached_input_tokens: int | None  # the prompt tokens read from the provider's prompt cache

    def __new__(
        cls,
        text: str,
        served_by: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cached_input_tokens: int | None = None,
    ) -> Reply:
        obj = super().__new__(cls, text)
        obj.served_by, obj.input_tokens, obj.output_tokens = served_by, input_tokens, output_tokens
        obj.cached_input_tokens = cached_input_tokens
        return obj


@dataclass(frozen=True)
class CallUsage:
    """What one call through the port used: the model asked for and the tokens its reply reported.

    None means not reported, never zero. `input_tokens` counts every prompt
    token; `cached_input_tokens` is the part read from the prompt cache.
    """

    model: str
    input_tokens: int | None
    output_tokens: int | None
    cached_input_tokens: int | None


# The calls of the block `recorded_usage` is running, or None outside one. A context variable, so
# two cases answered on two threads never share a list; a context copied into a worker (as a graph
# library does for its nodes) keeps the same list, so its calls are still counted.
_RECORDING: ContextVar[list[CallUsage] | None] = ContextVar("wyld3rness_usage", default=None)


@contextmanager
def recorded_usage() -> Iterator[list[CallUsage]]:
    """Collect the usage of every call made through the port inside the block, in call order."""
    calls: list[CallUsage] = []
    token = _RECORDING.set(calls)
    try:
        yield calls
    finally:
        _RECORDING.reset(token)


@dataclass(frozen=True)
class Gateway:
    """Where the gateway is, and the file that holds this caller's key."""

    url: str
    key_file: Path
    timeout_s: float = DEFAULT_TIMEOUT_S

    @classmethod
    def from_env(cls, key_file: Path | None = None) -> Gateway:
        """The gateway at `MODEL_GATEWAY_URL`, called with `key_file`, else the file `MODEL_GATEWAY_KEY_FILE` names."""
        named = key_file or os.environ.get("MODEL_GATEWAY_KEY_FILE")
        if not named:
            raise ModelError("no key for the model gateway: set MODEL_GATEWAY_KEY_FILE")
        return cls(os.environ.get("MODEL_GATEWAY_URL", DEFAULT_URL), Path(named))

    def _key(self) -> str:
        try:
            key = self.key_file.read_text().strip()
        except OSError as err:
            raise ModelError(f"cannot read the gateway key at {self.key_file}: {err.strerror}") from None
        if not key:
            raise ModelError(f"the gateway key file {self.key_file} is empty")
        return key

    def complete(
        self,
        model: str,
        prompt: str,
        json_schema: dict[str, Any] | None = None,
        max_output_tokens: int | None = None,
    ) -> Reply:
        """One chat call at temperature 0, greedy, so the same prompt gets the same answer in practice."""
        body: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            # Asks for no thinking before the answer. Ollama 0.40.18 thinks anyway once a schema is
            # sent (research log, 2026-11-30); a provider that honors it answers sooner and cheaper.
            "reasoning_effort": "none",
        }
        if json_schema is not None:
            body["response_format"] = response_format(json_schema)
        if max_output_tokens is not None:
            body["max_tokens"] = max_output_tokens
        answer = self._post("/v1/chat/completions", body)
        try:
            text = answer["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            raise ModelError(f"{model}: the gateway's answer has no message") from None
        usage = answer.get("usage") or {}
        cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        counted = usage.get("prompt_tokens")
        if cached is not None and not (isinstance(counted, int) and 0 <= cached <= counted):
            # A server that counts cache reads outside the prompt total, or not at all, cannot be split
            # safely: drop the cached count, so every input token is priced in full, an upper bound.
            cached = None
        reply = Reply(text, answer.get("model"), usage.get("prompt_tokens"), usage.get("completion_tokens"), cached)
        recording = _RECORDING.get()
        if recording is not None:
            recording.append(CallUsage(model, reply.input_tokens, reply.output_tokens, reply.cached_input_tokens))
        return reply

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self._key()}", "Content-Type": "application/json"}
        propagate.inject(headers)  # the current trace, if any, as traceparent (see One trace per call)
        req = urllib.request.Request(f"{self.url.rstrip('/')}{path}", json.dumps(body).encode(), headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as r:
                answer: dict[str, Any] = json.load(r)
                return answer
        except urllib.error.HTTPError as err:
            raise ModelError(f"{body.get('model')}: the gateway answered {err.code}: {_message(err)}") from None
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as err:
            raise ModelError(f"{body.get('model')}: the gateway at {self.url} failed: {err}") from None


def response_format(json_schema: dict[str, Any]) -> dict[str, Any]:
    """The structured-output request for `json_schema`, exactly as sent. A hosted API bills all of it as input,
    so a budget counts its bytes (`wyld3rness.loop.budget`)."""
    return {"type": "json_schema", "json_schema": {"name": "reply", "schema": json_schema}}


def _message(err: urllib.error.HTTPError) -> str:
    """The gateway's own error message, never the request (which carries the key in a header, not the body)."""
    try:
        detail = json.load(err).get("error") or {}
        return str(detail.get("message") if isinstance(detail, dict) else detail)[:300]
    except (json.JSONDecodeError, AttributeError, ValueError):
        return err.reason if isinstance(err.reason, str) else "no message"
