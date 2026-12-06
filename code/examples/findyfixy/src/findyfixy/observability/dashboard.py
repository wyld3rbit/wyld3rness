"""`findyfixy-dashboard`, run by `make up`: make FindyFixy's cost dashboard in Langfuse match its file.

Why here and not in the harness
    The harness knows how to read a dashboard file and make the backend match
    it (`wyld3rness/trace/dashboards.py`). Which file, which backend and which
    keys are this app's settings, read at the edge: here. The file,
    `config/dashboard.json`, holds the tiles; every one reads only priced
    records, which are the model gateway's, one per model call, so the
    dashboard's cost is the same cost the event log and the evaluation report
    give.

It runs after `findyfixy-prices`, so a failure here stops nothing else, and
it is itself traced, like every command that touches the network.
"""

from __future__ import annotations

from findyfixy.paths import DASHBOARD
from wyld3rness.trace.dashboards import Dashboard, parse_dashboard


def read_dashboard() -> Dashboard:
    """FindyFixy's dashboard file, parsed and checked."""
    return parse_dashboard(DASHBOARD.read_text(encoding="utf-8"))


def main() -> None:
    """Parse `config/dashboard.json`, sync it to Langfuse, print what was done and where to find it."""
    from findyfixy.observability.tracing import command_trace
    from findyfixy.settings import load_env, read_tracing
    from wyld3rness.trace.dashboards import LangfuseDashboards, sync_dashboard

    dashboard = read_dashboard()  # fails before anything is sent
    load_env()
    config = read_tracing()
    if config is None:
        print("tracing is off (no Langfuse keys, or TRACING=off): no dashboard to make")
        return  # not an error: `make up` runs this on every set-up, tracing or not
    with command_trace("findyfixy-dashboard", input=f"{DASHBOARD.name}: {len(dashboard.tiles)} tiles") as command:
        result = sync_dashboard(dashboard, LangfuseDashboards(config))
        where = config.page_url("dashboards", result.dashboard_id) or f"{config.host.rstrip('/')}, Dashboards"
        line = (
            f"{'created' if result.created else 'updated'} dashboard {dashboard.name!r}: "
            f"{result.placed} tiles placed, {result.removed} replaced. Open it at {where}"
        )
        command.output(line)
    print(line)


if __name__ == "__main__":
    main()
