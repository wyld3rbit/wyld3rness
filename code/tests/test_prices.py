"""Tests for the price table and its sync to the trace backend (Day 6, step 7).

What these tests cover
    `parse_prices` rejects every malformed entry by name instead of defaulting
    to zero, and names that differ only in case or spaces. `plan_sync` touches
    only the project's own definitions, converges to one definition per
    model, and reports a definition under another name whose pattern would
    also price a table model. `sync` refuses on such a conflict and creates
    each model's new definition before deleting its old ones. FindyFixy's
    own table and its check of configured models are tested with the app.

What a staff+ reader should notice
    The backend is a fake `ModelsApi`: no network. The match pattern is
    tested against a near-miss name, because a loose pattern would silently
    price the wrong model.
"""

from __future__ import annotations

from dataclasses import replace
import re
from typing import Any

import pytest

from wyld3rness.trace.prices import (
    LangfuseModels,
    ModelPrice,
    PriceConflict,
    PriceTableError,
    call_cost,
    parse_prices,
    plan_sync,
    sync,
)

ONE = """
[[model]]
name = "qwen3:4b"
input_per_token = 0.00000005
cache_read_per_token = 0.000000005
output_per_token = 0.0000004
reference = "gpt-5-nano"
byte_level = true
"""


def test_a_valid_table_parses() -> None:
    """Every field lands where it belongs."""
    assert parse_prices(ONE) == [ModelPrice("qwen3:4b", 5e-8, 4e-7, "gpt-5-nano", True, cache_read_per_token=5e-9)]


@pytest.mark.parametrize(
    "change, message",
    [
        (("input_per_token = 0.00000005\n", ""), "missing"),
        (("cache_read_per_token = 0.000000005\n", ""), "missing"),
        (("0.000000005", "-1"), ">= 0"),
        (('reference = "gpt-5-nano"\n', 'reference = "gpt-5-nano"\nprice = 1\n'), "unknown"),
        (("0.00000005", "-1"), ">= 0"),
        (("0.00000005", "true"), ">= 0"),
        (("0.00000005", '"cheap"'), ">= 0"),
        (("0.00000005", "nan"), ">= 0"),
        (('"gpt-5-nano"', '""'), "reference"),
        (('"qwen3:4b"', '" "'), "name"),
        (('"qwen3:4b"', '"qwen3:4b "'), "spaces"),
    ],
)
def test_a_malformed_entry_is_rejected_by_name(change: tuple[str, str], message: str) -> None:
    """No default fills a gap: a typo cannot price a model at zero."""
    with pytest.raises(PriceTableError, match=message):
        parse_prices(ONE.replace(*change))


def test_a_model_listed_twice_and_an_empty_table_are_rejected() -> None:
    """Two prices for one model would leave the backend to pick one; it matches names in any case."""
    with pytest.raises(PriceTableError, match="twice"):
        parse_prices(ONE + ONE)
    with pytest.raises(PriceTableError, match="twice"):
        parse_prices(ONE + ONE.replace('"qwen3:4b"', '"Qwen3:4B"'))
    with pytest.raises(PriceTableError, match="table"):
        parse_prices("model = [1]")
    with pytest.raises(PriceTableError, match="no"):
        parse_prices("")
    with pytest.raises(PriceTableError, match="TOML"):
        parse_prices("[[model]\n")


def test_the_match_pattern_is_exact() -> None:
    """Anchored and escaped: the 4B price never matches the 4B-instruct model or a lookalike."""
    pattern = ModelPrice("qwen2.5:7b", 0, 0, "x", cache_read_per_token=0).match_pattern
    assert re.fullmatch(pattern[4:], "qwen2.5:7b")  # strip (?i) for Python; Postgres reads it
    assert not re.fullmatch(pattern[4:], "qwen2x5:7b")
    assert not re.fullmatch(pattern[4:], "qwen2.5:7b-instruct")


def own(price: ModelPrice, id_: str, **changes: object) -> dict[str, object]:
    """A backend definition for `price`, as the API returns it."""
    return {
        "id": id_,
        "modelName": price.name,
        "matchPattern": price.match_pattern,
        "unit": "TOKENS",
        "prices": {usage: {"price": value} for usage, value in price.usage_prices.items()},
        "isLangfuseManaged": False,
        **changes,
    }


PRICE = ModelPrice("qwen3:4b", 5e-8, 4e-7, "gpt-5-nano", cache_read_per_token=5e-9)


def test_a_matching_definition_is_left_alone() -> None:
    """A re-run changes nothing."""
    plan = plan_sync([PRICE], [own(PRICE, "a")])
    assert (plan.create, plan.delete, plan.unchanged) == ([], [], [PRICE])


@pytest.mark.parametrize(
    "definitions, deleted",
    [
        ([], []),
        ([own(replace(PRICE, input_per_token=1e-6), "a")], ["a"]),
        ([own(replace(PRICE, cache_read_per_token=5e-8), "a")], ["a"]),
        # A definition from before cache reads were priced: input and output only.
        ([own(PRICE, "a", prices={"input": {"price": 5e-8}, "output": {"price": 4e-7}})], ["a"]),
        ([own(PRICE, "a", matchPattern="qwen3")], ["a"]),
        ([own(PRICE, "a"), own(PRICE, "b")], ["a", "b"]),
    ],
)
def test_a_missing_changed_or_duplicated_definition_is_replaced(definitions, deleted) -> None:
    """Every case ends at exactly one definition with the table's prices."""
    plan = plan_sync([PRICE], definitions)
    assert plan.create == [PRICE] and plan.delete == deleted and plan.conflicts == []


def test_built_in_and_unlisted_definitions_are_never_touched() -> None:
    """The backend's hosted-model prices and a hand-added definition for another model stay."""
    managed = own(replace(PRICE, input_per_token=9.0), "m", isLangfuseManaged=True)
    other = own(ModelPrice("other", 1, 1, "x", cache_read_per_token=1), "o")
    plan = plan_sync([PRICE], [managed, other])
    assert plan.delete == [] and plan.create == [PRICE] and plan.conflicts == []


def test_another_definition_that_also_matches_a_table_model_is_a_conflict() -> None:
    """A hand-added catch-all would price the model twice: reported, and `sync` changes nothing."""
    catch_all = {"id": "c", "modelName": "qwen-any", "matchPattern": "(?i)^qwen.*", "isLangfuseManaged": False}
    assert plan_sync([PRICE], [catch_all]).conflicts
    api = FakeModels([catch_all])
    with pytest.raises(PriceConflict, match="qwen-any"):
        sync([PRICE], api)
    assert api.calls == []


class FakeModels:
    """A `ModelsApi` in memory that records the order of calls and, like Langfuse, holds one definition per name."""

    def __init__(self, definitions: list[dict[str, object]]) -> None:
        self.definitions = definitions
        self.calls: list[str] = []

    def list(self) -> list[dict[str, object]]:
        return list(self.definitions)

    def create(self, price: ModelPrice) -> None:
        if any(d["modelName"] == price.name for d in self.definitions):
            raise RuntimeError(f"Model name '{price.name}' already exists in project")
        self.calls.append(f"create {price.name}")
        self.definitions.append(own(price, f"new-{price.name}"))

    def delete(self, definition_id: str) -> None:
        self.calls.append(f"delete {definition_id}")
        self.definitions = [d for d in self.definitions if d["id"] != definition_id]


def test_sync_replaces_a_price_by_deleting_the_old_definition_first_model_by_model() -> None:
    """The backend refuses a second definition under a name it holds, so a replace must delete first."""
    other = ModelPrice("qwen3:8b", 2.5e-7, 2e-6, "gpt-5-mini", cache_read_per_token=2.5e-8)
    api = FakeModels([own(replace(PRICE, output_per_token=1.0), "a"), own(replace(other, input_per_token=1.0), "b")])
    sync([PRICE, other], api)
    assert api.calls == ["delete a", "create qwen3:4b", "delete b", "create qwen3:8b"]
    assert plan_sync([PRICE, other], api.list()).create == []  # a second run changes nothing


def test_a_call_is_priced_uncached_input_cache_reads_and_output_each_at_its_own_price() -> None:
    """1,449 prompt tokens of which 442 cached, 44 out: the numbers of one recorded evaluation call."""
    assert call_cost(PRICE, 1449, 44, 442) == pytest.approx(1007 * 5e-8 + 442 * 5e-9 + 44 * 4e-7, abs=0)


def test_unreported_cache_reads_are_priced_as_uncached_input_never_as_free() -> None:
    assert call_cost(PRICE, 1449, 44, None) == call_cost(PRICE, 1449, 44, 0) == 1449 * 5e-8 + 44 * 4e-7


def test_more_cache_reads_than_input_tokens_is_refused() -> None:
    with pytest.raises(ValueError, match="between 0"):
        call_cost(PRICE, 10, 1, 11)


def test_a_definition_is_created_with_a_price_for_each_usage_type_the_gateway_reports() -> None:
    """The legacy input and output prices cannot price cache reads, so one default tier carries all three."""
    sent: list[tuple[str, str, Any]] = []

    class Config:
        def request(self, method: str, path: str, body: Any, *, timeout_s: float) -> Any:
            sent.append((method, path, body))
            return {}

    LangfuseModels(Config()).create(PRICE)  # type: ignore[arg-type]
    ((_, _, body),) = sent
    assert body["pricingTiers"] == [
        {
            "name": "Standard",
            "isDefault": True,
            "priority": 0,
            "conditions": [],
            "prices": {"input": 5e-8, "input_cached_tokens": 5e-9, "output": 4e-7},
        }
    ]
    assert "inputPrice" not in body and "outputPrice" not in body
