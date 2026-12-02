"""The actuator's image and simprod's share one patched base: a rescan that moves one must move both."""

from pathlib import Path
import re

CODE = Path(__file__).resolve().parents[3]


def _base(dockerfile: Path) -> tuple[str, list[str]]:
    """The FROM line and the pinned Debian fixes of a Dockerfile."""
    text = dockerfile.read_text()
    return re.search(r"^FROM .+$", text, re.M).group(0), sorted(re.findall(r"\b[\w.-]+=[\w.:+~-]+", text))  # type: ignore[union-attr]


def test_the_actuator_image_and_simprods_carry_the_same_base_and_pins() -> None:
    actuator = _base(CODE / "examples" / "findyfixy" / "Dockerfile")
    simprod = _base(CODE / "examples" / "simprod" / "Dockerfile")
    assert actuator[0] == simprod[0]
    pins = [p for p in simprod[1] if p.startswith(("zlib1g=", "libc6=", "libc-bin="))]
    assert pins and set(pins) <= set(actuator[1])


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
