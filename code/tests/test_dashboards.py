"""Tests for the dashboard file and its sync to the trace backend (Day 8, part 5).

The file is checked before anything is sent. The sync keeps the dashboard it
finds by name, creates the file's widgets before anything shown changes, swaps
the tiles in one update and deletes the old widgets last, keeping any another
dashboard shows. The real backend is checked live by `findyfixy-dashboard`;
here a fake holds state the way the backend does.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from wyld3rness.trace.dashboards import DashboardFileError, Tile, parse_dashboard, sync_dashboard

WIDGET = {
    "name": "Total cost",
    "view": "observations",
    "dimensions": [],
    "metrics": [{"measure": "totalCost", "agg": "sum"}],
    "filters": [],
    "chartType": "NUMBER",
}


def file(**changes: Any) -> str:
    """A valid dashboard file with two tiles, changed as asked."""
    doc: dict[str, Any] = {
        "name": "cost",
        "description": "d",
        "tiles": [
            {"x": 0, "y": 0, "width": 6, "height": 4, "widget": WIDGET},
            {"x": 6, "y": 0, "width": 6, "height": 4, "widget": {**WIDGET, "name": "Calls"}},
        ],
    }
    return json.dumps({**doc, **changes})


def test_a_valid_file_parses_into_its_tiles_in_order() -> None:
    dashboard = parse_dashboard(file())
    assert dashboard.name == "cost" and [t.widget["name"] for t in dashboard.tiles] == ["Total cost", "Calls"]
    assert dashboard.tiles[1] == Tile({**WIDGET, "name": "Calls"}, 6, 0, 6, 4)


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("{", "not JSON"),
        (file(name=""), "needs a name"),
        (file(tiles=[]), "no tiles"),
        (file(tiles=[{"x": 0, "y": 0, "width": 6, "height": 4}]), "needs a widget"),
        (file(tiles=[{"x": 0, "y": 0, "width": 6, "height": 4, "widget": {"name": "n"}}]), "has no view"),
        (file(tiles=[{"x": 0, "y": 0, "width": 6, "height": 4, "widget": {**WIDGET, "metrics": []}}]), "no metric"),
        (file(tiles=[{"x": 8, "y": 0, "width": 6, "height": 4, "widget": WIDGET}]), "12-column grid"),
        (file(tiles=[{"x": 0, "y": 0, "width": "6", "height": 4, "widget": WIDGET}]), "whole numbers"),
        (file(tiles=[{"x": 0, "y": 0, "width": 6, "height": 4, "widget": WIDGET}] * 2), "share a name"),
        (file(tiles=[{"x": 0, "y": 0, "width": 6, "height": 4, "widget": {**WIDGET, "name": ["n"]}}]), "must be text"),
        (
            file(tiles=[{"x": 0, "y": 0, "width": 6, "height": 4, "widget": {**WIDGET, "metrics": "x"}}]),
            "must be lists",
        ),
    ],
    ids=["json", "name", "tiles", "widget", "field", "metric", "grid", "number", "duplicate", "widget-name", "list"],
)
def test_a_malformed_file_is_refused_naming_the_problem(text: str, problem: str) -> None:
    with pytest.raises(DashboardFileError, match=problem):
        parse_dashboard(text)


class FakeDashboards:
    """The backend's dashboards and widgets in memory, refusing what the backend refuses.

    It refuses to delete a widget any dashboard shows (409), and refuses one
    widget by name (`refuse`), as the backend refuses a widget it cannot read.
    """

    def __init__(self, dashboards: list[dict[str, Any]] | None = None, refuse: str | None = None) -> None:
        self.dashboards = dashboards or []
        self.widgets = {w for d in self.dashboards for w in _ids(d)}
        self.refuse = refuse
        self.calls: list[str] = []

    def list(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self.dashboards)  # parsed afresh, as from the backend

    def create_dashboard(self, name: str, description: str, definition: dict[str, Any]) -> str:
        self.calls.append(f"create dashboard {name}")
        self.dashboards.append({"id": "new", "name": name, "description": description, "definition": definition})
        return "new"

    def update_dashboard(self, dashboard_id: str, description: str, definition: dict[str, Any]) -> None:
        self.calls.append(f"update dashboard {dashboard_id}")
        target = next(d for d in self.dashboards if d["id"] == dashboard_id)
        target.update(description=description, definition=definition)

    def create_widget(self, widget: dict[str, Any]) -> str:
        if widget["name"] == self.refuse:
            raise RuntimeError("400: invalid widget")
        widget_id = f"w-{widget['name']}"
        self.calls.append(f"create widget {widget['name']}")
        self.widgets.add(widget_id)
        return widget_id

    def delete_widget(self, widget_id: str) -> None:
        if any(widget_id in _ids(d) for d in self.dashboards):
            raise RuntimeError("409: the widget is still on a dashboard")
        self.calls.append(f"delete widget {widget_id}")
        self.widgets.discard(widget_id)


def _ids(dashboard: dict[str, Any]) -> list[str]:
    return [p["widgetId"] for p in dashboard["definition"]["widgets"] if p.get("type") == "widget"]


def _ours(old_widgets: list[str], *extra: dict[str, Any]) -> list[dict[str, Any]]:
    """Our dashboard showing `old_widgets` (and a preset tile), plus any other dashboards."""
    placements = [{"id": f"p-{w}", "type": "widget", "widgetId": w} for w in old_widgets]
    placements.append({"id": "p-preset", "type": "preset", "presetId": "langfuse-cost"})
    return [{"id": "d1", "name": "cost", "definition": {"widgets": placements}}, *extra]


def test_a_new_dashboard_is_created_with_its_widgets_at_their_places() -> None:
    api = FakeDashboards()
    result = sync_dashboard(parse_dashboard(file()), api)
    assert api.calls == ["create widget Total cost", "create widget Calls", "create dashboard cost"]
    shown = api.dashboards[0]["definition"]["widgets"]
    assert [(p["widgetId"], p["x"], p["y"], p["width"], p["height"]) for p in shown] == [
        ("w-Total cost", 0, 0, 6, 4),
        ("w-Calls", 6, 0, 6, 4),
    ]
    assert len({p["id"] for p in shown}) == 2
    assert (result.dashboard_id, result.created, result.removed, result.placed) == ("new", True, 0, 2)


def test_an_existing_dashboard_is_kept_its_tiles_swapped_in_one_update_and_old_widgets_deleted_last() -> None:
    api = FakeDashboards(_ours(["old"]))
    result = sync_dashboard(parse_dashboard(file()), api)
    assert api.calls == ["create widget Total cost", "create widget Calls", "update dashboard d1", "delete widget old"]
    assert _ids(api.dashboards[0]) == ["w-Total cost", "w-Calls"]  # the preset is not recreated
    assert api.widgets == {"w-Total cost", "w-Calls"}  # nothing left behind
    assert (result.dashboard_id, result.created, result.removed) == ("d1", False, 1)


def test_a_widget_the_backend_refuses_leaves_the_dashboard_as_it_was_and_nothing_behind() -> None:
    api = FakeDashboards(_ours(["old"]), refuse="Calls")
    with pytest.raises(RuntimeError, match="400"):
        sync_dashboard(parse_dashboard(file()), api)
    assert _ids(api.dashboards[0]) == ["old"] and api.widgets == {"old"}
    assert api.calls == ["create widget Total cost", "delete widget w-Total cost"]


def test_a_widget_another_dashboard_also_shows_is_kept_and_one_placed_twice_is_deleted_once() -> None:
    theirs = {
        "id": "d2",
        "name": "someone else's",
        "definition": {"widgets": [{"id": "p", "type": "widget", "widgetId": "shared"}]},
    }
    api = FakeDashboards(_ours(["shared", "twice", "twice"], theirs))
    result = sync_dashboard(parse_dashboard(file()), api)
    assert [c for c in api.calls if c.startswith("delete")] == ["delete widget twice"]
    assert "shared" in api.widgets and _ids(api.dashboards[1]) == ["shared"] and result.removed == 1


def test_two_dashboards_with_the_files_name_are_refused_before_anything_changes() -> None:
    twins = [{"id": i, "name": "cost", "definition": {"widgets": []}} for i in ("a", "b")]
    api = FakeDashboards(twins)
    with pytest.raises(DashboardFileError, match="2 dashboards"):
        sync_dashboard(parse_dashboard(file()), api)
    assert api.calls == []


def test_the_api_sends_each_call_to_the_backends_unstable_paths() -> None:
    """The bodies are the backend's own request shapes; an update clears dashboard-level filters."""
    from wyld3rness.trace.dashboards import LangfuseDashboards

    sent: list[tuple[str, str, Any]] = []

    class Config:
        def request(self, method: str, path: str, body: Any = None, *, timeout_s: float) -> Any:
            sent.append((method, path, body))
            return {"id": "x"}

        def request_all(self, path: str, *, timeout_s: float) -> list[Any]:
            sent.append(("GET all", path, None))
            return []

    api = LangfuseDashboards(Config())  # type: ignore[arg-type]
    tiles = {"widgets": []}
    api.list()
    api.create_widget(WIDGET)
    api.create_dashboard("cost", "d", tiles)
    api.update_dashboard("d 1", "d", tiles)
    api.delete_widget("x")
    assert sent == [
        ("GET all", "/api/public/unstable/dashboards", None),
        ("POST", "/api/public/unstable/dashboard-widgets", WIDGET),
        (
            "POST",
            "/api/public/unstable/dashboards",
            {"name": "cost", "description": "d", "definition": tiles, "filters": []},
        ),
        ("PATCH", "/api/public/unstable/dashboards/d%201", {"description": "d", "definition": tiles, "filters": []}),
        ("DELETE", "/api/public/unstable/dashboard-widgets/x", None),
    ]
