"""The judge seam: a model that answers one question with typed JSON, called through the gateway.

What it does
    1. Defines `Judge`: `ask(prompt, schema) -> schema instance`.
    2. Provides `make_judge`, a judge whose calls go through the model gateway
       (wyld3rness/model.py) with the caller's own key.
    3. Validates the raw reply through the harness's contract, which retries
       once with the validation error in the prompt, then raises `JudgeError`.

Why it uses the harness's validated contract
    Constrained decoding guarantees shape, not meaning. The reply is validated
    in OUR code by `wyld3rness.contract.ask_validated`, which retries once with
    the readable Pydantic error in the prompt, the same contract every agent's
    answers go through.

Why a `ChatFn` is injected
    The real call (`Gateway.complete`) is the only code that touches the network.
    Tests pass a fake, so no model or server is needed.

Failure modes (read before trusting a score)
    - Bad output (invalid JSON, wrong shape) is retried, then `JudgeError`.
    - A timeout or connection error from `chat` is also turned into
      `JudgeError`, and is not retried. For a batch evaluator one stuck call
      must cost one failed metric, not the whole run. This differs from
      triage, where an infrastructure fault is allowed to crash: there a
      human is waiting and a retry would hide an outage. Here the runner
      counts failures and reports them, so nothing is hidden.
    - Temperature 0 makes replies close to repeatable, not guaranteed:
      kernels and model reloads can still shift a token.
    - Worst case per call is 1 + retries model calls. At scale this is the
      cost lever: a judge metric costs several calls per sample.
"""

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from pydantic import BaseModel

from wyld3rness.contract import ContractError, ask_validated
from wyld3rness.model import Gateway

if TYPE_CHECKING:
    from opentelemetry.trace import Tracer

T = TypeVar("T", bound=BaseModel)

# (model, prompt, json_schema) -> raw reply text. The schema is a plain dict so
# the seam carries no Pydantic types and a fake can ignore it.
ChatFn = Callable[[str, str, dict[str, Any]], str]


class JudgeError(Exception):
    """The judge gave no usable answer: bad output after retries, or a fault.

    Metrics catch this and report a failed result. They never turn it into a
    score.
    """


class Judge(Protocol):
    """Ask one question, get one validated object back.

    Raises `JudgeError` when no valid answer was obtained.
    """

    def ask(self, prompt: str, schema: type[T]) -> T:
        """Return an instance of `schema`, or raise `JudgeError`."""
        ...


def traced_chat(chat: ChatFn, tracer: "Tracer") -> ChatFn:
    """`chat`, with each call a span under the current span (the metric being judged).

    Every attempt is its own span, so a retry shows up as two calls. The
    serving model comes from a `Reply`; a plain string reply (a fake) records
    none. The call's usage and cost are on the gateway's record, nested in
    the span, so the judge's calls are priced once, there.
    """
    from wyld3rness.trace.spans import model_call

    def call(model: str, prompt: str, json_schema: dict[str, Any]) -> str:
        """One traced judge call; its usage is on the gateway's record, nested in this span."""
        with model_call(tracer, model, prompt, name=f"judge {model}") as span:
            reply = chat(model, prompt, json_schema)
            span.done(reply, response_model=getattr(reply, "served_by", None))
            return reply

    return call


class _ModelJudge:
    """A `Judge` over an injected `ChatFn`. Holds config only, no connection."""

    def __init__(self, model: str, chat: ChatFn, retries: int) -> None:
        self._model = model
        self._chat = chat
        self._retries = retries

    def ask(self, prompt: str, schema: type[T]) -> T:
        """Call and validate through the contract (one retry with the error text), then raise `JudgeError`."""
        json_schema = schema.model_json_schema()
        try:
            return ask_validated(
                lambda model, p: self._chat(model, p, json_schema),
                self._model,
                prompt,
                schema,
                max_retries=self._retries,
            )
        except ContractError as err:
            raise JudgeError(
                f"{self._model} gave no valid {schema.__name__} after {self._retries + 1} attempt(s): {err.__cause__}"
            ) from err
        except Exception as err:  # timeout, connection, a refusal: one outcome, never retried
            raise JudgeError(f"{self._model} call failed: {err!r}") from err


def make_judge(
    model: str,
    *,
    chat: ChatFn | None = None,
    gateway: Gateway | None = None,
    retries: int = 1,
    tracer: "Tracer | None" = None,
) -> Judge:
    """Return a judge for `model`. `chat` defaults to `Gateway.complete` (on `gateway`, else `Gateway.from_env()`).

    A timeout is not retried: a model that hung once will likely hang again,
    and a retry would double the wait. With `tracer`, each call is a
    plain span with the prompt and the reply (`traced_chat`); the gateway's
    record of it is the priced one.
    """
    base = chat or (gateway or Gateway.from_env()).complete
    return _ModelJudge(model, traced_chat(base, tracer) if tracer is not None else base, retries)
