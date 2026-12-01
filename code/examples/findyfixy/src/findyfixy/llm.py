"""FindyFixy's model call: every request goes through the harness's gateway port, with this caller's own key.

    asker("oncall") ──► ask(model, prompt, schema, cap) ──► wyld3rness.model.Gateway ──► the gateway ──► the model

Why a caller name
    Each part of FindyFixy that calls a model has its own gateway key, so the
    gateway can say who may call which model and how much each may spend:

    - `oncall`: the on-call loop, `make diagnose` and the injection suite;
    - `eval`: the evaluation gate, both the answering model and the judge;
    - `tools`: the triage command and the Day 2 tool paths.

    The key sits in `GATEWAY_KEYS/<caller>.key` (git-ignored, written by
    `make up`), or wherever `MODEL_GATEWAY_KEY_FILE` points. This module never
    reads a provider key: the gateway holds those.

Why temperature 0 and the schema
    Greedy decoding gives the same alert the same answer in practice, which an
    on-call tool needs for trust and audit and a quality gate needs to be
    reproducible (without it, the same eval scored 9, 11 and 16 of 30 on
    severity). The schema becomes structured output: the gateway passes it to
    Ollama as constrained decoding, so the reply is JSON of the right shape;
    its values are still checked later, in `ask_validated`.

Nothing runs at import time.
"""

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel

from findyfixy.paths import GATEWAY_KEYS
from findyfixy.triage.record import Triage
from wyld3rness.model import Gateway, Reply

# Each caller's key file, spelled out so every path the evaluation reads is a literal a test can check
# (tests/test_eval_attestation.py): the keys are secrets, read at run time and never attested.
KEY_FILES = {
    "oncall": GATEWAY_KEYS / "oncall.key",
    "eval": GATEWAY_KEYS / "eval.key",
    "tools": GATEWAY_KEYS / "tools.key",
}


def gateway(caller: str) -> Gateway:
    """The gateway as `caller` reaches it: its URL and the file that holds this caller's key."""
    if caller not in KEY_FILES:
        raise ValueError(f"unknown caller {caller!r}: one of {', '.join(KEY_FILES)}")
    return Gateway.from_env(KEY_FILES[caller])


def asker(caller: str) -> Callable[..., Reply]:
    """The real `ask` for `caller`: one model call through the gateway, returning its raw reply text.

    `schema` is the reply's pydantic model (the triage record by default); its
    JSON schema is sent as structured output. We return text, not a parsed
    object, so a bad value fails in our code with a readable message.
    `max_output_tokens` caps the reply, for a caller that budgets the call's
    worst case (findyfixy/oncall/decide.py); None leaves it uncapped.

    Fails (`wyld3rness.model.ModelError`) when the gateway is down, refuses the
    key or the model, or the model fails. Nothing here retries.
    """
    door = gateway(caller)

    def ask(model: str, prompt: str, schema: type[BaseModel] = Triage, max_output_tokens: int | None = None) -> Reply:
        return door.complete(model, prompt, schema.model_json_schema(), max_output_tokens)

    return ask


def chat_model(caller: str, model: str, **kwargs: Any) -> Any:
    """A LangChain chat model for `caller`, pointed at the gateway: for the Day 2 tool paths, which bind tools.

    The key is read from its file at each request, as `asker` does, so a rotated key needs no restart.
    """
    from langchain_openai import ChatOpenAI

    door = gateway(caller)
    url = f"{door.url.rstrip('/')}/v1"
    return ChatOpenAI(
        model=model, base_url=url, api_key=lambda: door.key_file.read_text().strip(), temperature=0, **kwargs
    )
