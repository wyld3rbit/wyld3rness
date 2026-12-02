"""A trace-backend dashboard defined in a file, and a sync that makes Langfuse match it.

What it does
    `parse_dashboard` reads a dashboard file (JSON): a name, a description and
    its tiles, each one widget in Langfuse's own create-request shape (view,
    dimensions, metrics, filters, chart type) with its place on the backend's
    12-column grid. `sync_dashboard` makes the backend hold exactly that
    dashboard. `LangfuseDashboards` is the backend's dashboard API.

Why a file
    A dashboard built by hand lives only in the backend's database: a fresh
    set-up does not have it, and a change to it is never reviewed. Kept in a
    file, it is versioned with the code whose numbers it shows and rebuilt by
    every set-up. The file uses the backend's own request shape rather than a
    format of ours, so the backend's API reference documents every field and
    nothing here translates it.

How the sync matches
    The dashboard is found by its name, and kept, so its link stays the same.
    Its widgets are the sync's own. Each sync first creates the file's
    widgets, so the backend checks every one before anything shown changes;
    then it swaps the dashboard's tiles for the new ones, with its description
    and with no dashboard-level filter, in one update; then it deletes the old
    widgets, except any another dashboard also shows. That rebuilds a handful
    of widgets on every set-up instead of diffing the backend's stored form
    against the file, which the backend normalizes (defaults filled in,
    fields renamed), so a diff would be fragile. The trade-off: a change made
    by hand in the backend is overwritten by the next sync; to keep it, put it
    in the file.

Failure model
    An operator command, not part of a run. A malformed file raises
    `DashboardFileError` naming the problem before anything is sent; two
    dashboards with the file's name raise it too, since the sync could not
    tell which is its own. A widget the backend refuses, or a failed swap,
    deletes the widgets this sync created and propagates the error: the
    dashboard still shows its old tiles. A failure while the old widgets are
    deleted leaves the rest of them in the backend's widget library, shown on
    no dashboard; the dashboard is already right. The backend marks this API
    unstable: with its image pinned, the API changes only on an upgrade, and
    the sync then fails loudly.

What changes at scale
    Several apps or teams would each keep a file per dashboard, and the sync
    would own dashboards by a prefix or a tag instead of one name.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Protocol
from urllib.parse import quote
import uuid

from wyld3rness.trace.tracing import API_TIMEOUT_S, TraceConfig

DASHBOARDS_PATH = "/api/public/unstable/dashboards"
WIDGETS_PATH = "/api/public/unstable/dashboard-widgets"
GRID_COLUMNS = 12  # the backend's grid width
# Fields the backend requires in a widget create request; the file may carry its optional ones too.
_WIDGET_REQUIRED = ("name", "view", "dimensions", "metrics", "filters", "chartType")


class DashboardFileError(ValueError):
    """The dashboard file is malformed, or its name is ambiguous in the backend. Nothing was changed."""


@dataclass(frozen=True)
class Tile:
    """One widget and its place on the grid (0-based column `x` and row `y`, size in cells)."""

    widget: dict[str, Any]
    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True)
class Dashboard:
    """A parsed dashboard file."""

    name: str
    description: str
    tiles: tuple[Tile, ...]


@dataclass(frozen=True)
class SyncResult:
    """What a sync did: the dashboard's id, whether it was new, and how many widgets it replaced and placed."""

    dashboard_id: str
    created: bool
    removed: int
    placed: int


def parse_dashboard(text: str) -> Dashboard:
    """Parse and check a dashboard file. Pure. Raises `DashboardFileError` naming the problem."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as err:
        raise DashboardFileError(f"not JSON: {err}") from None
    name = data.get("name") if isinstance(data, dict) else None
    if not isinstance(name, str) or not name.strip():
        raise DashboardFileError("the dashboard needs a name")
    raw_tiles = data.get("tiles")
    if not isinstance(raw_tiles, list) or not raw_tiles:
        raise DashboardFileError(f"{name}: no tiles")
    tiles = tuple(_tile(name, i, raw) for i, raw in enumerate(raw_tiles))
    names = [t.widget["name"] for t in tiles]
    if len(set(names)) != len(names):
        raise DashboardFileError(f"{name}: two tiles share a name")
    return Dashboard(name, str(data.get("description") or ""), tiles)


def _tile(dashboard: str, index: int, raw: Any) -> Tile:
    """One tile, checked: its widget has every required field and it fits the grid."""
    where = f"{dashboard}, tile {index + 1}"
    if not isinstance(raw, dict) or not isinstance(raw.get("widget"), dict):
        raise DashboardFileError(f"{where}: needs a widget")
    widget = raw["widget"]
    missing = [f for f in _WIDGET_REQUIRED if f not in widget]
    if missing:
        raise DashboardFileError(f"{where}: the widget has no {', '.join(missing)}")
    if not isinstance(widget["name"], str) or not widget["name"].strip():
        raise DashboardFileError(f"{where}: the widget's name must be text")
    if not all(isinstance(widget[f], list) for f in ("dimensions", "metrics", "filters")):
        raise DashboardFileError(f"{where}: dimensions, metrics and filters must be lists")
    if not widget["metrics"]:
        raise DashboardFileError(f"{where}: the widget has no metric")
    place = [raw.get(k) for k in ("x", "y", "width", "height")]
    numbers = [v for v in place if isinstance(v, int) and not isinstance(v, bool)]
    if len(numbers) != len(place):
        raise DashboardFileError(f"{where}: x, y, width and height must be whole numbers")
    x, y, width, height = numbers
    if x < 0 or y < 0 or width < 1 or height < 1 or x + width > GRID_COLUMNS:
        raise DashboardFileError(f"{where}: does not fit the {GRID_COLUMNS}-column grid")
    return Tile(widget, x, y, width, height)


class DashboardsApi(Protocol):
    """The backend's dashboards. `LangfuseDashboards` is the real one; tests pass a fake."""

    def list(self) -> list[dict[str, Any]]:
        """Every dashboard of the project, each with its `definition` (its placed tiles)."""
        ...

    def create_dashboard(self, name: str, description: str, definition: dict[str, Any]) -> str:
        """Add a dashboard showing `definition`'s tiles; its id."""
        ...

    def update_dashboard(self, dashboard_id: str, description: str, definition: dict[str, Any]) -> None:
        """Replace a dashboard's description and tiles, and clear its dashboard-level filters, in one update."""
        ...

    def create_widget(self, widget: dict[str, Any]) -> str:
        """Add a widget; its id."""
        ...

    def delete_widget(self, widget_id: str) -> None:
        """Remove a widget that no dashboard shows."""
        ...


class LangfuseDashboards:
    """Langfuse's `/api/public/unstable/` dashboards and widgets, with the project's key pair."""

    def __init__(self, config: TraceConfig, *, timeout_s: float = API_TIMEOUT_S) -> None:
        """Hold the config. Sends nothing until called."""
        self._config = config
        self._timeout_s = timeout_s

    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        """One request through `TraceConfig.request`. HTTP errors propagate."""
        return self._config.request(method, path, body, timeout_s=self._timeout_s)

    def list(self) -> list[dict[str, Any]]:
        """Every dashboard, page by page."""
        return self._config.request_all(DASHBOARDS_PATH, timeout_s=self._timeout_s)

    def create_dashboard(self, name: str, description: str, definition: dict[str, Any]) -> str:
        """Add a dashboard with its tiles."""
        body = {"name": name, "description": description, "definition": definition, "filters": []}
        return str(self._call("POST", DASHBOARDS_PATH, body)["id"])

    def update_dashboard(self, dashboard_id: str, description: str, definition: dict[str, Any]) -> None:
        """Swap a dashboard's tiles and clear its filters, in one update."""
        body = {"description": description, "definition": definition, "filters": []}
        self._call("PATCH", f"{DASHBOARDS_PATH}/{quote(dashboard_id, safe='')}", body)

    def create_widget(self, widget: dict[str, Any]) -> str:
        """Add a widget."""
        return str(self._call("POST", WIDGETS_PATH, widget)["id"])

    def delete_widget(self, widget_id: str) -> None:
        """Remove a widget. The backend refuses (409) while any dashboard still shows it."""
        self._call("DELETE", f"{WIDGETS_PATH}/{quote(widget_id, safe='')}")


def definition(tiles: tuple[Tile, ...], widget_ids: list[str]) -> dict[str, Any]:
    """A dashboard's tiles in the backend's shape: each widget at its tile's place, with a fresh placement id."""
    return {
        "widgets": [
            {
                "type": "widget",
                "id": str(uuid.uuid4()),
                "widgetId": widget_id,
                "x": t.x,
                "y": t.y,
                "width": t.width,
                "height": t.height,
            }
            for t, widget_id in zip(tiles, widget_ids, strict=True)
        ]
    }


def _shown_widgets(dashboard: dict[str, Any]) -> list[str]:
    """The ids of the widgets a dashboard shows, each once, in order (a widget may be placed twice)."""
    placements = (dashboard.get("definition") or {}).get("widgets") or []
    return list(dict.fromkeys(str(p["widgetId"]) for p in placements if p.get("type") == "widget"))


def sync_dashboard(dashboard: Dashboard, api: DashboardsApi) -> SyncResult:
    """Make the backend hold `dashboard`: found by name and kept, its tiles rebuilt from the file.

    Build first, swap second, clean up last (see How the sync matches), so a
    widget the backend refuses leaves the dashboard as it was. A preset tile
    (one of the backend's own) is not recreated: the file is the whole
    dashboard.
    """
    dashboards = api.list()
    same_name = [d for d in dashboards if d.get("name") == dashboard.name]
    if len(same_name) > 1:
        raise DashboardFileError(f"{len(same_name)} dashboards are named {dashboard.name!r}: remove all but one")
    new_ids: list[str] = []
    try:
        for tile in dashboard.tiles:
            new_ids.append(api.create_widget(tile.widget))
        tiles = definition(dashboard.tiles, new_ids)
        if same_name:
            dashboard_id = str(same_name[0]["id"])
            api.update_dashboard(dashboard_id, dashboard.description, tiles)
        else:
            dashboard_id = api.create_dashboard(dashboard.name, dashboard.description, tiles)
    except Exception:
        for widget_id in new_ids:  # nothing shown changed: take back what this sync added
            api.delete_widget(widget_id)
        raise
    old = _shown_widgets(same_name[0]) if same_name else []
    shown_elsewhere = {w for d in dashboards if d.get("name") != dashboard.name for w in _shown_widgets(d)}
    stale = [w for w in old if w not in shown_elsewhere]
    for widget_id in stale:
        api.delete_widget(widget_id)
    return SyncResult(dashboard_id, not same_name, len(stale), len(dashboard.tiles))
