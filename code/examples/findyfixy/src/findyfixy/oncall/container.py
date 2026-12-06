"""How the on-call agent is started in its own container: the command, the addresses it sees, the probe.

    probe:   docker compose ... run --rm -T agent python -m wyld3rness.loop.boundary --allow ... --unreachable ...
    loop:    docker compose ... run --rm -T agent python -m findyfixy.oncall ...   (one container per incident)
    view:    the edge, the actuator and the token file as the agent reaches them on its own network

The console's Start button (console/oncall.py) uses these; `make oncall` and
`make oncall-test` carry the same values (AGENT_RUN, AGENT_VIEW, AGENT_PROBE in
code/Makefile), and a test fails if the two drift apart.
"""

from __future__ import annotations

from findyfixy.paths import ROOT

COMPOSE = ROOT / "docker-compose.yml"
RUN = ["docker", "compose", "-f", str(COMPOSE), "--profile", "agent", "run", "--rm", "-T", "agent"]
VIEW = ["http://edge:8000", "http://actuator:8400", "/run/bao/callers/oncall/token"]
# Each mount the agent is given, with the end of the host path it must come from (boundary.py).
ALLOW = [
    "/repo/code/examples/findyfixy/.gateway/oncall.key=/oncall.key",
    "/run/bao/callers/oncall=/callers/oncall",
    "/repo/code/examples/findyfixy/reports=/reports",
    "/hf=/hub",
]
UNREACHABLE = ["openbao:8200", "host.docker.internal:8200", "host.docker.internal:11434", "1.1.1.1:443", "loki:3100"]


def probe() -> list[str]:
    """The boundary probe, run in a fresh agent container. Pure."""
    return [*RUN, "python", "-m", "wyld3rness.loop.boundary", "--allow", *ALLOW, "--unreachable", *UNREACHABLE]
