"""FindyFixy's images and simprod's share one patched base: a rescan that moves one must move both."""

from pathlib import Path
import re

CODE = Path(__file__).resolve().parents[3]


def _base(dockerfile: Path) -> tuple[str, list[str]]:
    """The FROM line and the pinned Debian fixes of a Dockerfile."""
    text = dockerfile.read_text()
    return re.search(r"^FROM (\S+)", text, re.M).group(1), sorted(re.findall(r"\b[\w.-]+=[\w.:+~-]+", text))  # type: ignore[union-attr]


def test_findyfixys_images_and_simprods_carry_the_same_base_and_pins() -> None:
    findyfixy = _base(CODE / "examples" / "findyfixy" / "Dockerfile")
    simprod = _base(CODE / "examples" / "simprod" / "Dockerfile")
    assert findyfixy[0] == simprod[0]
    pins = [p for p in simprod[1] if p.startswith(("zlib1g=", "libc6=", "libc-bin="))]
    assert pins and set(pins) <= set(findyfixy[1])


def test_the_callers_agree_across_the_actuator_the_vault_and_the_services() -> None:
    """A caller the actuator serves but the services do not know gets every action refused (403)."""
    actuator_cmd = (CODE / "examples" / "findyfixy" / "docker-compose.yml").read_text()
    served = set(re.search(r'"--callers", ([^\]]+)\]', actuator_cmd).group(1).replace('"', "").split(", "))  # type: ignore[union-attr]
    made = set(re.search(r"--callers ([\w ]+)\n", (CODE / "Makefile").read_text()).group(1).split())  # type: ignore[union-attr]
    known = set(
        re.findall(
            r"ACTION_CALLERS: ([\w ]+?)\s+#", (CODE / "examples" / "simprod" / "docker-compose.yml").read_text()
        )[0].split()
    )
    assert served == made and served | {"operator"} == known


def test_the_makefile_starts_the_agent_as_the_console_does() -> None:
    """make oncall and the console's Start must run the same container, view and probe."""
    from findyfixy.oncall import container

    make = (CODE / "Makefile").read_text()
    assert "AGENT_RUN := docker compose -f $(APP_COMPOSE) --profile agent run --rm -T agent" in make
    assert container.RUN[-5:] == ["--profile", "agent", "run", "--rm", "-T", "agent"][-5:]
    assert f"AGENT_VIEW := --loop-view {' '.join(container.VIEW)}" in make
    assert f"--allow {' '.join(container.ALLOW)}" in make
    assert f"--unreachable {' '.join(container.UNREACHABLE)}" in make


def test_the_key_writer_renders_exactly_the_providers_make_up_gives_slots_to() -> None:
    """A provider with a slot but no template, or a template but no slot, never reaches the gateway."""
    rendered = set(
        re.findall(
            r'destination = "/run/llm-keys/([\w-]+)"',
            (CODE / "examples" / "findyfixy" / "gateway" / "llm-keys.hcl").read_text(),
        )
    )
    slots = set(re.search(r"--providers ([\w -]+)\n", (CODE / "Makefile").read_text()).group(1).split())  # type: ignore[union-attr]
    assert rendered == slots and rendered
