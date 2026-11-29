"""The Parts 1 to 6 map must say only what the code makes true.

What this covers
    The map (console/static/architecture.html, served at /parts-1-6) draws the
    system as it stood after Part 6. Status drift would make it lie without
    anyone noticing: a box marked built whose code is gone, a box marked
    planned whose code already exists, or a graph node with no box at all.
    Each box carries `data-code`: a graph node (`graph:small`), a module path
    relative to code/, or `none`. These tests resolve it against the real
    compiled graph and the file tree.

Why parse the page instead of running it in a browser
    The facts checked here are static attributes. A regex over a file we own
    is exact and runs in milliseconds.
"""

import re

from findyfixy.paths import MAP_PAGE, ROOT, WORKSPACE
from findyfixy.tools.deploys import make_deploys_tool
from findyfixy.tools.investigate import build_investigator
from findyfixy.triage.graph import build_graph

_NODE = re.compile(r'<g class="node"([^>]*)>(.*?)</g>', re.S)
_ATTR = re.compile(r'([\w-]+)="([^"]*)"')
_NAME = re.compile(r'<text class="t"[^>]*>([^<]+)</text>')


def page_nodes(page: str) -> list[dict[str, str]]:
    """Every node on the page: its name, status and data-code. Pure."""
    nodes = []
    for attrs, body in _NODE.findall(page):
        found = dict(_ATTR.findall(attrs))
        nodes.append(
            {
                "name": _NAME.search(body).group(1),
                "status": found.get("data-status", ""),
                "code": found.get("data-code", ""),
            }
        )
    return nodes


class _NeverCalled:
    """A tool-calling model stand-in. Compiling the graph calls no model, so it only has to exist."""

    def invoke(self, messages: object, /) -> object:
        """Fail loudly if a test ever runs the graph instead of compiling it."""
        raise AssertionError("the graph was run, not compiled")


def graph_nodes() -> set[str]:
    """Every node of the real graph, compiled with every optional step and fake parts.

    Recall and the tool step are both switched on, so no optional node is
    missed. Compiling calls no model.
    """
    graph = build_graph(
        lambda model, prompt: "",  # never called: compiling runs nothing
        small_model="small",
        large_model="large",
        investigator=build_investigator(_NeverCalled(), make_deploys_tool()),
        recall=lambda question: [],
    )
    return set(graph.get_graph().nodes)


def code_exists(code: str, graph: set[str]) -> bool:
    """True when `data-code` names a real graph node or an existing module in a package's source root."""
    if code.startswith("graph:"):
        return code.removeprefix("graph:") in graph
    return any((src / code).is_file() for src in (WORKSPACE / "src", ROOT / "src"))


def status_problems(page: str, graph: set[str]) -> list[str]:
    """Every way the page's statuses disagree with the code. Empty means honest. Pure."""
    problems = []
    nodes = page_nodes(page)
    for node in nodes:
        name, status, code = node["name"], node["status"], node["code"]
        if status not in ("built", "planned"):
            problems.append(f"{name}: data-status is {status!r}, not built or planned")
        if not code:
            problems.append(f"{name}: no data-code")
        elif status == "built" and (code == "none" or not code_exists(code, graph)):
            problems.append(f"{name}: marked built, but {code!r} does not exist")
        elif status == "planned" and code != "none" and code_exists(code, graph):
            problems.append(f"{name}: marked planned, but {code!r} already exists")
    drawn = {n["code"].removeprefix("graph:") for n in nodes if n["code"].startswith("graph:")}
    problems += [f"the graph has node {g!r} and the page has no box for it" for g in sorted(graph - drawn)]
    return problems


def test_every_node_names_its_code_and_its_status_is_true() -> None:
    """Built means the code exists; planned means it does not; the graph is fully drawn."""
    assert status_problems(MAP_PAGE.read_text(), graph_nodes()) == []


def test_the_check_reads_the_real_graph() -> None:
    """Guard the guard: the compiled graph has the nodes the page is checked against."""
    assert {"__start__", "recall", "investigate", "small", "large", "__end__"} <= graph_nodes()
