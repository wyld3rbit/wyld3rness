"""Tests for FindyFixy's price table and its check of configured models (Day 6, step 7).

The parser and the sync are the harness's, tested in the harness suite. Here:
the committed table parses and prices the four pulled models, and
`findyfixy-prices` (run by `make up`) names any configured model without a price (`unpriced`).
"""

from __future__ import annotations

from findyfixy.observability.prices import read_prices, unpriced
from wyld3rness.trace.prices import ModelPrice


def test_configured_models_without_a_price_are_named() -> None:
    """`findyfixy-prices` refuses these, so no configured model's calls go unpriced."""
    row = ModelPrice("qwen3:4b", 5e-8, 4e-7, "gpt-5-nano", cache_read_per_token=5e-9)
    assert unpriced(["qwen3:4b", "Qwen3:4B", "qwen3:14b"], [row]) == ["qwen3:14b"]


def test_the_committed_table_parses_and_names_a_source_for_each_price() -> None:
    """The file `findyfixy-prices` reads is valid, and prices the four models pulled for this project."""
    prices = {p.name: p for p in read_prices()}
    assert {"qwen2.5:1.5b", "qwen3:4b-instruct", "qwen2.5:7b", "qwen3:8b"} <= set(prices)
    assert all(p.reference for p in prices.values())
