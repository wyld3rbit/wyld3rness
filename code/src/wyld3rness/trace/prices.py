"""Model prices: a committed price table, one formula for a call's cost, and a sync to Langfuse.

What it does
    `parse_prices` reads a TOML price table (one `[[model]]` per model: name,
    price per input token, per prompt token read from the cache and per
    output token, and the hosted model the prices are taken from).
    `price_for` finds a model's row and `call_cost` prices one call from it;
    the budget, the event log and the evaluation report all price calls
    there. `plan_sync` compares the table with the backend's own model
    definitions and says what to create, replace or leave. `LangfuseModels`
    is the backend's models API; `sync` applies a plan through it.

Why the same prices in two places
    Langfuse prices each generation it ingests: a model definition is a match
    pattern on the model name plus a price per usage type (here uncached
    input, cache reads and output, the types the gateway reports). It prices
    the gateway's record of every call, which puts cost on every trace, on
    the dashboard and in its filters. The budget cannot wait for that: it
    has to settle a call the moment it returns, so `call_cost` prices the
    same token counts from the same table, and a run costs the same in both.
    The trade-off: the backend computes cost at ingestion, so a price change
    applies to new traces only, and stored traces keep the cost they arrived
    with. The table in git stays the source of truth; the backend holds a copy.

Failure model
    This is an operator command, not part of a run. It fails loudly: a bad
    table raises `PriceTableError` naming the problem before anything is
    sent; a definition already in the backend whose pattern would also price
    a table model raises `PriceConflict` before anything changes; an HTTP
    error from the backend propagates. The backend allows one definition per
    model name, so a model's old definition is deleted before its new one is
    created: a failure between the two leaves that model unpriced until the
    command runs again, and its calls in that gap carry no cost. A run never
    waits on this and never depends on it.

What changes at scale
    Real per-token prices vary by tier, region and contract. A larger system
    keeps a price table per provider with start dates, so a cost report can
    be recomputed for any past month. Langfuse definitions support
    `startDate` for that; this table does not need it yet.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import math
import re
import tomllib
from typing import Any, Protocol

from wyld3rness.trace.tracing import TraceConfig

MODELS_PATH = "/api/public/models"
PAGE_SIZE = 100
TIMEOUT_S = 10.0
_FIELDS = {"name", "input_per_token", "cache_read_per_token", "output_per_token", "reference", "byte_level"}
# The usage types the gateway reports, under the names the trace backend prices them by. "input" is
# the prompt tokens that were not read from the prompt cache; the cache reads are counted apart.
USAGE_INPUT = "input"
USAGE_CACHE_READ = "input_cached_tokens"
USAGE_OUTPUT = "output"


class PriceTableError(ValueError):
    """The price table is malformed. The message names the entry and the problem."""


class PriceConflict(RuntimeError):
    """A backend definition outside the table would also price a table model. Nothing was changed."""


@dataclass(frozen=True)
class ModelPrice:
    """One model's reference price per token, in US dollars, and where it comes from."""

    name: str
    input_per_token: float
    output_per_token: float
    reference: str
    # True when the model's tokenizer is byte-level (never more tokens than bytes), so a prompt's
    # bytes bound its tokens and the budget can reserve a worst case (wyld3rness/loop/budget.py).
    byte_level: bool = False
    # A prompt token read from the provider's prompt cache. Required, with no default, so a row can
    # never price cache reads at zero by omission. Hosted providers charge a fraction of the input
    # price for them; a row that copies a hosted model's prices copies this one too.
    cache_read_per_token: float = field(kw_only=True)

    @property
    def usage_prices(self) -> dict[str, float]:
        """The price of each usage type, keyed as the trace backend prices it."""
        return {
            USAGE_INPUT: self.input_per_token,
            USAGE_CACHE_READ: self.cache_read_per_token,
            USAGE_OUTPUT: self.output_per_token,
        }

    @property
    def match_pattern(self) -> str:
        """The exact, case-insensitive pattern the backend matches the model name against.

        Escaped and anchored, so `qwen3:4b` can never also price `qwen3:4b-instruct`.
        """
        return f"(?i)^({re.escape(self.name)})$"


def price_for(prices: Sequence[ModelPrice], model: str) -> ModelPrice | None:
    """`model`'s row, matched case-insensitively as the backend matches names, or None. Pure."""
    return next((p for p in prices if p.name.casefold() == model.casefold()), None)


def call_cost(
    price: ModelPrice, input_tokens: int, output_tokens: int, cached_input_tokens: int | None = None
) -> float:
    """One call's cost at `price`: uncached input, cache reads and output, each at its own price. Pure.

    `input_tokens` is every prompt token, cache reads included, as an OpenAI-compatible reply reports
    it; `cached_input_tokens` is the part read from the cache. None means the server did not say, so
    every input token is priced as uncached: an overestimate, never an underestimate. The budget,
    the event log and the evaluation report all price calls here, and the trace backend gets the
    same prices per usage type, so one run costs the same in each.
    """
    cached = cached_input_tokens or 0
    if not 0 <= cached <= input_tokens:
        raise ValueError(f"{cached} cached input tokens is not between 0 and the call's {input_tokens} input tokens")
    return (
        (input_tokens - cached) * price.input_per_token
        + cached * price.cache_read_per_token
        + output_tokens * price.output_per_token
    )


def _price(entry: dict[str, Any], key: str, where: str) -> float:
    """One price, checked: a finite number, zero or more. bool is rejected (it is an int in Python)."""
    value = entry[key]
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value < 0:
        raise PriceTableError(f"{where}: {key} must be a number >= 0, got {value!r}")
    return float(value)


def parse_prices(text: str) -> list[ModelPrice]:
    """The price table in `text` (TOML), validated. Raises `PriceTableError` on any problem.

    Every entry needs exactly the six fields; a missing or unknown field is
    an error, not a default, so a typo cannot silently price a model at zero or
    declare a tokenizer byte-level that is not.
    """
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise PriceTableError(f"not valid TOML: {exc}") from None
    entries = data.get("model")
    if not isinstance(entries, list) or not entries:
        raise PriceTableError("no [[model]] entries")
    prices: list[ModelPrice] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        where = f"model {index + 1}"
        if not isinstance(entry, dict):
            raise PriceTableError(f"{where}: must be a [[model]] table, got {entry!r}")
        if set(entry) != _FIELDS:
            missing, unknown = sorted(_FIELDS - set(entry)), sorted(set(entry) - _FIELDS)
            raise PriceTableError(f"{where}: missing {missing}, unknown {unknown}")
        name, reference = entry["name"], entry["reference"]
        if not isinstance(name, str) or not name or name != name.strip():
            raise PriceTableError(f"{where}: name must be a non-empty string with no surrounding spaces, got {name!r}")
        if not isinstance(reference, str) or not reference.strip():
            raise PriceTableError(f"{where} ({name}): reference must name the source of the price")
        # The backend matches case-insensitively, so "Qwen3:8b" and "qwen3:8b" are one model.
        if name.casefold() in seen:
            raise PriceTableError(f"{where}: {name} is listed twice")
        seen.add(name.casefold())
        if not isinstance(entry["byte_level"], bool):
            raise PriceTableError(f"{where} ({name}): byte_level must be true or false")
        input_price, output_price = _price(entry, "input_per_token", where), _price(entry, "output_per_token", where)
        cache_read = _price(entry, "cache_read_per_token", where)
        prices.append(
            ModelPrice(name, input_price, output_price, reference, entry["byte_level"], cache_read_per_token=cache_read)
        )
    return prices


@dataclass(frozen=True)
class SyncPlan:
    """What a sync does. `replace` maps each model to create to the backend ids of the definitions it replaces."""

    create: list[ModelPrice] = field(default_factory=list)
    replace: dict[str, list[str]] = field(default_factory=dict)
    unchanged: list[ModelPrice] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)

    @property
    def delete(self) -> list[str]:
        """Every backend id this plan removes."""
        return [definition_id for ids in self.replace.values() for definition_id in ids]


def _same(price: ModelPrice, definition: dict[str, Any]) -> bool:
    """True when a backend definition already says what the table says."""

    def close(a: object, b: float) -> bool:
        return isinstance(a, int | float) and math.isclose(a, b, rel_tol=1e-9, abs_tol=0.0)

    # The backend lists each usage type's price as {"price": x}; a definition with any other usage
    # type priced is not the table's, so it is replaced.
    listed = definition.get("prices")
    if not isinstance(listed, dict) or set(listed) != set(price.usage_prices):
        return False
    return (
        definition.get("matchPattern") == price.match_pattern
        and definition.get("unit") == "TOKENS"
        and all(
            isinstance(listed[usage], dict) and close(listed[usage].get("price"), value)
            for usage, value in price.usage_prices.items()
        )
    )


def _matches(pattern: object, name: str) -> bool:
    """Whether a backend match pattern matches `name`, read with Python's regex engine.

    The backend evaluates patterns in its database; Python's engine agrees on
    the anchored, escaped patterns this module writes and on common hand-written
    ones. A pattern Python cannot read is treated as a match, so it is reported
    as a conflict for a person to look at rather than ignored.
    """
    if not isinstance(pattern, str):
        return False
    flags = re.IGNORECASE if pattern.startswith("(?i)") else 0
    try:
        return re.search(pattern.removeprefix("(?i)"), name, flags) is not None
    except re.error:
        return True


def plan_sync(prices: list[ModelPrice], definitions: list[dict[str, Any]]) -> SyncPlan:
    """Compare the table with the backend's definitions. Pure: sends nothing.

    Only the project's own definitions count (`isLangfuseManaged` false): the
    backend's built-in prices for hosted models are never touched. A model
    with exactly one definition of its name that says what the table says is
    unchanged; anything else (none, different prices, duplicates) is
    replaced, so a re-run converges to one definition per model. A project
    definition under another name whose pattern also matches a table model
    is a conflict: the model would be priced twice, and which price the
    backend uses is not defined. Conflicts are listed for `sync` to refuse.
    """
    own: dict[str, list[dict[str, Any]]] = {}
    for definition in definitions:
        if not definition.get("isLangfuseManaged"):
            own.setdefault(str(definition.get("modelName", "")).casefold(), []).append(definition)
    plan = SyncPlan()
    for price in prices:
        current = own.get(price.name.casefold(), [])
        if len(current) == 1 and _same(price, current[0]):
            plan.unchanged.append(price)
        else:
            plan.replace[price.name] = [d["id"] for d in current]
            plan.create.append(price)
    table = {price.name.casefold() for price in prices}
    for name, others in own.items():
        if name in table:
            continue
        for definition in others:
            hit = [p.name for p in prices if _matches(definition.get("matchPattern"), p.name)]
            if hit:
                plan.conflicts.append(
                    f"{definition.get('modelName')!r} (pattern {definition.get('matchPattern')!r}) "
                    f"also matches {', '.join(hit)}"
                )
    return plan


class ModelsApi(Protocol):
    """The backend's model definitions. `LangfuseModels` is the real one; tests pass a fake."""

    def list(self) -> list[dict[str, Any]]:
        """Every model definition the backend holds."""
        ...

    def create(self, price: ModelPrice) -> None:
        """Add a definition for `price`."""
        ...

    def delete(self, definition_id: str) -> None:
        """Remove one definition."""
        ...


class LangfuseModels:
    """Langfuse's `/api/public/models`, authenticated with the project's key pair."""

    def __init__(self, config: TraceConfig, *, timeout_s: float = TIMEOUT_S) -> None:
        """Hold the config. Sends nothing until called."""
        self._config = config
        self._timeout_s = timeout_s

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        """One request through `TraceConfig.request`. HTTP errors propagate."""
        return self._config.request(method, path, body, timeout_s=self._timeout_s)

    def list(self) -> list[dict[str, Any]]:
        """Every definition, page by page (the backend holds about 190 built-in ones)."""
        definitions: list[dict[str, Any]] = []
        page = 1
        while True:
            reply = self._call("GET", f"{MODELS_PATH}?limit={PAGE_SIZE}&page={page}")
            definitions.extend(reply["data"])
            if page >= reply["meta"]["totalPages"]:
                return definitions
            page += 1

    def create(self, price: ModelPrice) -> None:
        """Add a token-priced definition that matches the model name exactly."""
        self._call(
            "POST",
            MODELS_PATH,
            {
                "modelName": price.name,
                "matchPattern": price.match_pattern,
                "unit": "TOKENS",
                # One tier, the default, with a price per usage type: the legacy input and output
                # prices cannot price cache reads.
                "pricingTiers": [
                    {
                        "name": "Standard",
                        "isDefault": True,
                        "priority": 0,
                        "conditions": [],
                        "prices": price.usage_prices,
                    }
                ],
            },
        )

    def delete(self, definition_id: str) -> None:
        """Remove one of the project's own definitions."""
        from urllib.parse import quote

        self._call("DELETE", f"{MODELS_PATH}/{quote(definition_id, safe='')}")


def sync(prices: list[ModelPrice], api: ModelsApi) -> SyncPlan:
    """Make the backend's definitions match the table, and return what was done.

    Refuses with `PriceConflict`, changing nothing, when another definition
    would also price a table model. Otherwise, model by model, it deletes
    the old definitions, then creates the new one: Langfuse refuses a second
    definition with a model name it already holds (measured on v4.72.0, HTTP
    400 "already exists in project"), so create-then-delete cannot replace a
    price. A failure between the two leaves that one model unpriced, and the
    error says so; a re-run converges, since a missing definition is created.
    """
    plan = plan_sync(prices, api.list())
    if plan.conflicts:
        raise PriceConflict("; ".join(plan.conflicts))
    for price in plan.create:
        for definition_id in plan.replace[price.name]:
            api.delete(definition_id)
        api.create(price)
    return plan
