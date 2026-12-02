"""The boundary probe: run inside an agent's container, it fails unless the agent holds only what it should.

    python -m wyld3rness.loop.boundary --allow <mount>... --unreachable <host:port>...
      ├─ every file mount is one it was given (/proc/self/mountinfo), nothing else from the host
      ├─ no container runtime socket, and no address of one in its environment
      ├─ each named address does not answer: the vault, the internet
      └─ exit 0 and one line per check; exit 1 and the failing checks otherwise

Why a probe and not only the compose file: the compose file says what should be
mounted; the probe reads what the running container actually has, from inside,
the way a hijacked package in the agent would see it. Run before every
experiment, so a change to the compose file that hands the agent the vault's
folder or the Docker socket stops the run instead of passing unnoticed.

What it cannot see: a secret passed in an environment variable it is not told
about, or a file baked into the image. The image holds code and data only
(the Dockerfile copies nothing else), and the environment is set in one place.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Sequence
import os
from pathlib import Path
import socket
import sys

# Mount points every container has, not from the host's files.
# /usr/sbin/docker-init is the init process Docker mounts for `init: true`.
SYSTEM = (
    "/",
    "/proc",
    "/dev",
    "/sys",
    "/etc/resolv.conf",
    "/etc/hostname",
    "/etc/hosts",
    "/tmp",
    "/usr/sbin/docker-init",
)
SYSTEM_PREFIXES = ("/proc/", "/dev/", "/sys/")
SOCKETS = ("/var/run/docker.sock", "/run/docker.sock", "/run/containerd/containerd.sock", "/run/podman/podman.sock")


def mounts(mountinfo: str) -> list[str]:
    """The mount points listed in a /proc/self/mountinfo text. Pure."""
    return [line.split()[4] for line in mountinfo.splitlines() if len(line.split()) > 4]


def unexpected_mounts(points: Iterable[str], allowed: Sequence[str]) -> list[str]:
    """Mount points that are neither the system's nor one of `allowed` (or under one). Pure."""
    out = []
    for point in points:
        if point in SYSTEM or point.startswith(SYSTEM_PREFIXES):
            continue
        if any(point == a or point.startswith(a.rstrip("/") + "/") for a in allowed):
            continue
        out.append(point)
    return sorted(set(out))


def runtime_access(environ: dict[str, str], exists: Callable[[str], bool] = os.path.exists) -> list[str]:
    """Any way to the container runtime: a socket file, or an address in DOCKER_HOST or CONTAINER_HOST."""
    found = [path for path in SOCKETS if exists(path)]
    found += [f"{name}={environ[name]}" for name in ("DOCKER_HOST", "CONTAINER_HOST") if environ.get(name)]
    return found


def answers(address: str, timeout: float = 2.0) -> bool:
    """Whether `host:port` accepts a connection. A name that does not resolve does not answer."""
    host, _, port = address.rpartition(":")
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def main(argv: list[str] | None = None) -> int:
    """Run every check; exit 1 if any fails."""
    p = argparse.ArgumentParser(prog="wyld3rness-boundary", description=__doc__.splitlines()[0])
    p.add_argument("--allow", nargs="*", default=[], help="the mount points this agent was given")
    p.add_argument("--unreachable", nargs="*", default=[], help="host:port addresses that must not answer")
    args = p.parse_args(argv)
    failures = []
    extra = unexpected_mounts(mounts(Path("/proc/self/mountinfo").read_text()), args.allow)
    print(f"mounts: {'only the ones given' if not extra else 'UNEXPECTED ' + ', '.join(extra)}")
    failures += extra
    runtime = runtime_access(dict(os.environ))
    print(f"container runtime: {'none reachable' if not runtime else 'REACHABLE ' + ', '.join(runtime)}")
    failures += runtime
    for address in args.unreachable:
        ok = not answers(address)
        print(f"{address}: {'does not answer' if ok else 'ANSWERS'}")
        if not ok:
            failures.append(address)
    print("boundary: holds" if not failures else f"boundary: BROKEN ({len(failures)} finding(s))")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
