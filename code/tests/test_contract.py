"""The validated contract: a valid reply becomes the record; an invalid one is retried once with its error."""

from typing import Any

from pydantic import BaseModel, Field
import pytest

from wyld3rness.contract import RETRY_MARKER, ContractError, ask_validated


class Answer(BaseModel):
    cause: str
    confidence: float = Field(ge=0, le=1)


def scripted(*replies: str) -> tuple[list[str], Any]:
    """An `ask` that returns `replies` in turn, and the prompts it was given."""
    prompts: list[str] = []
    queue = list(replies)

    def ask(model: str, prompt: str) -> str:
        prompts.append(prompt)
        return queue.pop(0)

    return prompts, ask


GOOD = '{"cause": "disk", "confidence": 0.9}'
BAD = '{"cause": "disk", "confidence": 90}'


def test_a_valid_reply_is_the_record_after_one_call() -> None:
    prompts, ask = scripted(GOOD)
    assert ask_validated(ask, "m", "P", Answer) == Answer(cause="disk", confidence=0.9) and prompts == ["P"]


def test_an_invalid_reply_is_retried_with_the_prompt_its_reply_and_the_error() -> None:
    prompts, ask = scripted(BAD, GOOD)
    events: list[str] = []
    got = ask_validated(ask, "m", "P", Answer, emit=lambda kind, **data: events.append(kind))
    assert got.confidence == 0.9
    assert prompts[1].startswith("P" + RETRY_MARKER) and "90" in prompts[1] and "less than or equal" in prompts[1]
    assert events == [
        "model_request",
        "model_reply",
        "validation",
        "retry",
        "model_request",
        "model_reply",
        "validation",
    ]


def test_every_reply_invalid_raises_with_the_attempt_count() -> None:
    _, ask = scripted(BAD, BAD, BAD)
    with pytest.raises(ContractError, match="after 2 attempt"):
        ask_validated(ask, "m", "P", Answer)
    _, ask = scripted(BAD)
    with pytest.raises(ContractError, match="after 1 attempt"):
        ask_validated(ask, "m", "P", Answer, max_retries=0)


def test_an_infrastructure_fault_is_not_retried() -> None:
    def ask(model: str, prompt: str) -> str:
        raise ConnectionError("model server down")

    with pytest.raises(ConnectionError):
        ask_validated(ask, "m", "P", Answer)
