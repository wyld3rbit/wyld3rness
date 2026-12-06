"""Tests for FindyFixy's cost dashboard file (Day 8, part 5).

The parser and the sync are the harness's, tested in the harness suite. Here:
the committed file parses and every tile reads only priced records (the
gateway's, one per model call). That its caller tiles name the gateway's keys
is checked with the other caller lists in test_architecture.
"""

from __future__ import annotations

from findyfixy.observability.dashboard import read_dashboard

PRICED = {"column": "type", "operator": "any of", "type": "stringOptions", "value": ["GENERATION"]}


def test_every_tile_reads_only_priced_records() -> None:
    """A plain span (the app's record of a call) never counts, so a tile's cost is the event log's and the report's."""
    tiles = read_dashboard().tiles
    assert tiles and all(PRICED in t.widget["filters"] for t in tiles)
