"""The validated contract: a model's reply becomes a typed record, or the caller learns it never did.

    prompt ──ask(model, prompt)──► reply text ──validate──► record   (returned)
                                        │ invalid
                                        ▼
                     the same prompt, the reply and the error ──ask──► ... at most 1 + max_retries calls
                                        │ still invalid
                                        ▼
                                  ContractError   (the caller escalates or fails loudly)

What it is
    One of the controls the harness owns, so every agent gets it the same
    way: FindyFixy's triage and diagnosis (findyfixy/triage/record.py) and
    the tiny second agent (examples/tinyagent) both call `ask_validated`.

Why a schema, and why validate on top of constrained decoding
    A model server such as Ollama compiles the record's JSON Schema into a
    grammar, which guarantees the reply's shape: keys, types, enum members.
    It does not enforce meaning (a 0-to-1 confidence answered as 75). The
    pydantic record checks the values, and the one retry shows the model its
    own reply and the validation error, which fixes slips, not incapacity.

Why the model function returns text
    Parsing stays here, so the only exception for bad output is pydantic's
    `ValidationError`, whose message names the field and the rule: that
    message is what the retry feeds back. Connection errors and timeouts are
    not caught: they are infrastructure faults, and a retry would hide them.

Cost
    Each retry is one more full model call; the bound (`max_retries`, 1 by
    default) is the point. An unbounded retry with a stubborn model is a cost
    leak. What changes at scale: the retry rate per model is a cost metric
    worth tracking, and escalation to a larger model is usually the better fix.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

# (model name, prompt) in, raw reply text out. Production passes a model
# client; tests pass a fake. A reply may be a `str` subclass carrying extra
# fields (which model served it, token counts): `ask_validated` reads them
# with getattr and never requires them.
Ask = Callable[[str, str], str]
# How progress is reported: emit(kind, **details). The default reports nothing.
Emit = Callable[..., None]

RETRY_MARKER = "\n\nYour previous reply was rejected."
RETRY_PROMPT = (
    "{prompt}" + RETRY_MARKER + "\n"
    "Previous reply: {reply}\n"
    "Validation error: {error}\n"
    "Reply again with one corrected JSON object."
)
# How much of a rejected reply the retry echoes: enough to show the mistake,
# bounded so a runaway reply cannot double the next prompt.
MAX_ECHO_CHARS = 500


def no_emit(kind: str, /, **data: Any) -> None:
    """The default emitter: report nothing."""


@dataclass(frozen=True)
class Contract[R: BaseModel]:
    """What the model is asked for, and the record its reply must validate as.

    `prompt` holds `{question}`. The record is also the JSON Schema a model
    server compiles into a grammar, so the two travel together.
    """

    record: type[R]
    prompt: str


class ContractError(Exception):
    """The model never produced a valid record, even after its retries. Carries the last validation error."""

    def __init__(self, model: str, attempts: int, last_error: ValidationError):
        super().__init__(f"{model} gave no valid record after {attempts} attempt(s): {last_error}")
        self.model = model
        self.attempts = attempts
        self.last_error = last_error


def ask_validated[R: BaseModel](
    ask: Ask,
    model: str,
    prompt: str,
    record: type[R],
    *,
    max_retries: int = 1,
    emit: Emit = no_emit,
) -> R:
    """Ask `model` with `prompt`, validate the reply as `record`, retry with the error up to `max_retries`.

    At most `1 + max_retries` calls. Raises `ContractError` when every reply
    is invalid. Each retry is `prompt` itself plus the rejected reply and its
    error, so a retry sees every fact the first attempt saw.

    `emit` reports each request (`model_request`), reply (`model_reply`, with
    the serving model and token counts when the reply carries them),
    validation result (`validation`) and retry (`retry`).
    """
    attempts = 0
    asked = prompt
    while True:
        attempts += 1
        emit("model_request", model=model, attempt=attempts, prompt=asked)
        reply = ask(model, asked)
        served_by = getattr(reply, "served_by", None)
        emit(
            "model_reply",
            model=model,
            attempt=attempts,
            reply=reply,
            served_by=served_by,
            # Only a reported, different name is a mismatch. Unknown is not one.
            mismatch=served_by is not None and served_by != model,
            input_tokens=getattr(reply, "input_tokens", None),
            output_tokens=getattr(reply, "output_tokens", None),
        )
        try:
            result = record.model_validate_json(reply)
        except ValidationError as err:
            emit("validation", model=model, attempt=attempts, ok=False, error=str(err))
            if attempts > max_retries:
                raise ContractError(model, attempts, err) from err
            asked = RETRY_PROMPT.format(prompt=prompt, reply=reply[:MAX_ECHO_CHARS], error=err)
            emit("retry", model=model, attempt=attempts + 1)
        else:
            emit("validation", model=model, attempt=attempts, ok=True, error=None)
            return result
