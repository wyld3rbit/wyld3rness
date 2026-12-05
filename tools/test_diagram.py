"""Tests for tools/diagram.py: every picture and every copy in the live page equals a fresh render of its spec.

Run from the training root: `make check`.
"""

from pathlib import Path
import re
import tomllib

import pytest

import diagram

PAGE = diagram.PAGE.read_text()
SPEC = """
caption = "A test"
width = 400
height = 200

[[zone]]
label = "Box & co"
x = 0
y = 0
w = 400
h = 200

[[box]]
id = "a"
name = "Policy"
icon = "Policy"
x = 10
y = 20

[[box]]
id = "b"
name = "Act"
icon = "Tracing"
x = 10
y = 120
status = "planned"

[[edge]]
from = "a"
to = "b"
label = "check"
status = "planned"
"""


@pytest.mark.parametrize("spec", diagram.specs(), ids=lambda p: p.stem)
def test_every_committed_picture_equals_a_fresh_render(spec) -> None:
    fresh = diagram.render(spec.read_text(), PAGE)
    assert (diagram.OUT / f"{spec.stem}.svg").read_text() == fresh, "run `make adr-snapshot` and commit the picture"
    copy = diagram.page_copy(PAGE, spec.stem)
    assert copy is None or copy == fresh, "the live page's copy differs: run `make adr-snapshot`"


@pytest.mark.parametrize("spec", diagram.doc_specs(), ids=lambda p: p.stem)
def test_every_docs_picture_equals_a_fresh_render(spec) -> None:
    fresh = diagram.render(spec.read_text(), PAGE)
    assert (diagram.DOC_OUT / f"{spec.stem}.svg").read_text() == fresh, "run `make adr-snapshot` and commit the picture"
    assert diagram.page_copy(PAGE, spec.stem) is None, "a docs picture has no copy in the live page"


def test_there_is_at_least_one_spec() -> None:
    assert diagram.specs(), "no spec found: the check above would pass with nothing to check"


def test_icons_come_from_the_live_page() -> None:
    svg = diagram.render(SPEC, PAGE)
    policy_icon = diagram.page_icons(PAGE)["Policy"]
    assert policy_icon and policy_icon in svg


def test_text_is_escaped_and_status_is_drawn() -> None:
    svg = diagram.render(SPEC, PAGE)
    assert "Box &amp; co" in svg and 'class="dg-box planned"' in svg and 'class="dg-edge planned"' in svg


def test_the_diagram_cannot_be_mistaken_for_a_page_node() -> None:
    """The page's truth test counts <g class="node"> blocks; a diagram uses its own classes."""
    assert 'class="node"' not in diagram.render(SPEC, PAGE)


def test_a_vertical_edge_goes_straight_with_its_label_beside_it() -> None:
    svg = diagram.render(SPEC, PAGE)
    assert 'd="M85,84 L85,120"' in svg and 'text-anchor="start"' in svg


def test_an_edge_bends_through_its_via_points() -> None:
    a = diagram.Box("a", "A", "", "Act", 0, 0, "built")
    b = diagram.Box("b", "B", "", "Act", 300, 200, "built")
    assert diagram.route(a, b, [(75, 150), (375, 150)]) == [(75, 64), (75, 150), (375, 150), (375, 200)]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (('icon = "Tracing"', 'icon = "Nope"'), "no box named 'Nope'"),
        (('to = "b"', 'to = "c"'), "no box with id"),
        (('status = "planned"\n\n[[edge]]', 'status = "maybe"\n\n[[edge]]'), "status must be one of"),
    ],
)
def test_a_spec_naming_something_that_does_not_exist_fails(change, message) -> None:
    with pytest.raises(diagram.SpecError, match=message):
        diagram.render(SPEC.replace(*change), PAGE)


def test_a_page_without_the_region_is_refused() -> None:
    with pytest.raises(diagram.SpecError, match="no <!-- diagram missing --> region"):
        diagram.with_copy(PAGE, "missing", "<svg/>")


# The stack picture names exact versions, so each one is checked against the pin it names.
STACK = diagram.DOC_SPECS / "stack.toml"
VERSION = re.compile(r"\b\d+\.\d+")


def pinned(pin: str, root: Path = diagram.ROOT) -> str:
    """The version a `pin` names: an image tag (before its first `-`), a locked package, an env default or a base note."""
    kind, _, name = pin.partition(":")
    if kind == "image":
        files = [f for f in (root / "code").rglob("*") if f.name.startswith(("docker-compose", "Dockerfile"))
                 and not {".venv", ".gate"} & set(f.parts)]
        line = re.compile(rf"(?:image:\s*|^FROM\s+){re.escape(name)}:([^\s@]+)", re.M)
        tags = {m.group(1).split("-")[0] for f in files for m in line.finditer(f.read_text())}
        assert len(tags) == 1, f"{pin}: found tags {tags}"
        return tags.pop()
    if kind == "uv":
        lock = tomllib.loads((root / "code" / "uv.lock").read_text())
        return next(p["version"] for p in lock["package"] if p["name"] == name)
    if kind == "env":
        env = (root / "code" / "examples" / "findyfixy" / ".env.example").read_text()
        return re.search(rf"^{re.escape(name)}=(\S+)", env, re.M).group(1)
    if kind == "base":
        return re.search(r"^# Base: \S+ (\S+)", (root / name).read_text(), re.M).group(1)
    raise AssertionError(f"unknown pin kind in {pin!r}")


def test_every_version_in_the_stack_picture_matches_its_pin() -> None:
    for box in tomllib.loads(STACK.read_text())["box"]:
        words = f"{box['name']} {box.get('sub', '')}"
        for pin in box.get("pin", []):
            assert pinned(pin) in words, f"{box['id']}: {pin} is {pinned(pin)}, the picture says {words!r}"
        if VERSION.search(words):
            assert box.get("pin"), f"{box['id']}: names a version but no pin to check it against"


def test_every_stack_box_names_records_that_exist() -> None:
    records = {p.name[:5] for p in (diagram.ROOT / "docs" / "adr").glob("[0-9][0-9]-[0-9][0-9]-*.md")}
    for box in tomllib.loads(STACK.read_text())["box"]:
        assert set(box.get("adr", [])) <= records, f"{box['id']}: unknown record in {box['adr']}"
