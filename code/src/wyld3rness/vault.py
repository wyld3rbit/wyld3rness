"""The vault's set-up, from the host: OpenBao's signing key, and passes that can each do one thing.

    make up
      1. wyld3rness-vault init   the vault folder, `--dir` (here code/infra/openbao/.bao/), 0700,
                                 with the subfolders the containers mount (Layout below)
      2. docker compose up       OpenBao starts as a server with Raft storage on a named volume
                                 (infra/openbao/), sealed: empty the first time, keeping
                                 everything after
      3. wyld3rness-vault setup  initialise it if it is empty and unseal it if sealed, through the
                                 API, keeping the root token and the unseal key in .bao/ (0600);
                                 then the Transit engine, the Ed25519 key `actions` (never
                                 exportable, made once), a policy that may only sign with it and
                                 one that may only verify, and a fresh pass for each, revoking the
                                 one it replaces: the sign pass (actuator/, mounted into the
                                 actuator) and the verify pass (verify/, mounted into the
                                 services); and the actuator's tokens, made once: the
                                 operator's (actuator/) and one per agent (callers/<name>/)

Nothing here prints a key, a token or a pass. `.bao/` is git-ignored and kept
out of every build context (.dockerignore).

Layout and modes: the folder is 0700, which keeps every other user of the host
out; the root token and the unseal key sit at its top, 0600. What a container
reads sits in a subfolder of its own, which the container mounts: verify/ (the
services), actuator/ (the sign pass and the operator's token), callers/<name>/
(one agent's token; the actuator mounts callers/ whole). A folder, not a file,
is mounted because a pass is renewed by writing a new file and renaming it over
the old one, and a container that mounted the file keeps the old one, which the
renewal revokes. Subfolders are 0755 and the files 0644, because a file shared
into the VM shows as owned by root there, so a container's non-root user can
read only what every user may read.

Why a server and not dev mode: dev mode prints its root token and unseal key to
the container log, where anyone running `docker compose logs` sees them.
Initialising through the API returns both to this process only.

Why storage that persists: a restart of the VM or the machine used to start
OpenBao empty, so the signing key and every pass were made again, and anything
stored in it was lost. Now a restart leaves it sealed, and `setup` unseals it
with the key in `.bao/unseal.key`. The trade-off: that key and the root token
sit on this machine's disk, readable by this user. The agent therefore does not
run as this user's process when it must not reach them (ADR, Day 8). Production
unseals from a key service and revokes the root token after set-up.

`check` runs before every experiment (the controls, `make oncall`): it signs a
probe, so an expired pass or a sealed vault stops the run before any storm, and
it compares this host's clock with the VM's, because tokens are signed here and
checked there and a skew past their lifetime refuses every action.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
import json
from pathlib import Path
import secrets
import sys
import time
import urllib.error
import urllib.request

from wyld3rness.loop.credential import KEY, TTL_S, TransitSigner
from wyld3rness.loop.env import Action

HOST_ADDR = "http://127.0.0.1:8200"
OPERATOR = "operator"  # the caller named in passes the host signs: the driver's scripted arm and the probe
PASS_TTL = "720h"  # 30 days; every `make up` makes fresh ones and revokes the old
INIT_TIMEOUT_S = 120.0  # init and unseal: Raft takes seconds, and an abandoned init loses its keys
MAX_SKEW_S = TTL_S / 4  # a quarter of a token's life
POLICIES = {
    "sign": f'path "transit/sign/{KEY}" {{ capabilities = ["update"] }}',
    "verify": f'path "transit/verify/{KEY}" {{ capabilities = ["update"] }}',
}


@dataclass(frozen=True)
class Folder:
    """The vault's folder on the host and the files in it. The app names it; the harness never assumes a layout."""

    dir: Path

    @property
    def root(self) -> Path:
        """The root token (0600)."""
        return self.dir / "root.token"

    @property
    def unseal(self) -> Path:
        """The unseal key (0600)."""
        return self.dir / "unseal.key"

    @property
    def verify_dir(self) -> Path:
        """The folder the services mount: the verify-only pass alone."""
        return self.dir / "verify"

    @property
    def actuator_dir(self) -> Path:
        """The folder the actuator mounts: the sign-only pass and the operator's token."""
        return self.dir / "actuator"

    @property
    def callers_dir(self) -> Path:
        """The folder of the agents' tokens, one subfolder each: the actuator mounts it whole, an agent its own."""
        return self.dir / "callers"

    @property
    def sign(self) -> Path:
        """The sign-only pass (0644): the actuator and the host's driver sign with it."""
        return self.actuator_dir / "sign.token"

    @property
    def verify(self) -> Path:
        """The verify-only pass (0644): the services check passes with it."""
        return self.verify_dir / "verify.token"

    @property
    def operator(self) -> Path:
        """The operator's token for the actuator (0644): the driver opens each incident with it."""
        return self.actuator_dir / "operator.token"

    def caller(self, name: str) -> Path:
        """Agent `name`'s token for the actuator (0644): the one secret that agent holds."""
        return self.callers_dir / name / "token"


def _write_secret(path: Path, value: str, mode: int = 0o600) -> None:
    """Write `value` to `path` with `mode`, never echoing it.

    Written beside it and renamed over it, so a service reading the pass at that
    moment sees the old one or the new one, never a partial one.
    """
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".new")
    tmp.write_text(value)
    tmp.chmod(mode)
    tmp.replace(path)


def init(folder: Folder, callers: Sequence[str] = ()) -> None:
    """Create the folder and the subfolders the containers mount, so compose can mount them before set-up fills them."""
    folder.dir.mkdir(mode=0o700, exist_ok=True)
    for sub in (
        folder.verify_dir,
        folder.actuator_dir,
        folder.callers_dir,
        *(folder.caller(c).parent for c in callers),
    ):
        sub.mkdir(mode=0o755, parents=True, exist_ok=True)
        sub.chmod(0o755)


def _call(
    method: str, path: str, body: dict[str, object] | None, token: str = "", timeout: float = 5
) -> dict[str, object]:
    """One call to OpenBao's HTTP API on the host. Raises with OpenBao's error text on failure."""
    data = json.dumps(body).encode() if body is not None else None
    headers = {"X-Vault-Token": token} if token else {}
    req = urllib.request.Request(f"{HOST_ADDR}/v1/{path}", data, headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {path}: {e.code} {e.read().decode(errors='replace')}") from None
    answer: dict[str, object] = json.loads(raw) if raw else {}
    return answer


def _health() -> dict[str, object]:
    """OpenBao's health, whatever its state (it answers non-200 codes when uninitialised or sealed)."""
    return _call("GET", "sys/health?uninitcode=200&sealedcode=200&standbycode=200", None)


def _await_active(timeout_s: float = 30.0, sleep: Callable[[float], None] = time.sleep) -> None:
    """Wait until OpenBao is unsealed and active, not standby.

    Its integrated storage (Raft) elects itself leader a moment after init or
    unseal; until then every other call fails. A single node wins in about a
    second; `timeout_s` only stops a vault that never becomes active.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        health = _health()
        if health.get("initialized") and not health.get("sealed") and not health.get("standby"):
            return
        if time.monotonic() > deadline:
            raise RuntimeError(f"OpenBao did not become active within {timeout_s:.0f} s: {health}")
        sleep(0.5)


def _unsealed_root(folder: Folder) -> str:
    """Initialise OpenBao if it is empty and unseal it if sealed; return the root token."""
    if not _health().get("initialized"):
        # Raft writes its first keys during init: 7.2 s measured here. A client that gives up
        # sooner leaves a vault initialised with keys nobody received, which no one can unseal.
        answer = _call("PUT", "sys/init", {"secret_shares": 1, "secret_threshold": 1}, timeout=INIT_TIMEOUT_S)
        keys, root = answer.get("keys_base64"), answer.get("root_token")
        if not isinstance(keys, list) or not keys or not isinstance(root, str):
            raise RuntimeError("OpenBao's init answer had no key or root token")
        _write_secret(folder.unseal, str(keys[0]))
        _write_secret(folder.root, root)
    if _health().get("sealed"):
        if not folder.unseal.exists() or not folder.unseal.read_text().strip():
            raise RuntimeError(
                f"OpenBao keeps its data but {folder.unseal} is missing: it cannot be unsealed. "
                "To start over, delete the vault's storage volume (`docker compose down -v` on its compose file)"
            )
        _call("PUT", "sys/unseal", {"key": folder.unseal.read_text().strip()}, timeout=INIT_TIMEOUT_S)
    _await_active()
    if not folder.root.exists() or not folder.root.read_text().strip():
        raise RuntimeError(
            f"OpenBao keeps its data but {folder.root} is missing. "
            "To start over, delete the vault's storage volume (`docker compose down -v` on its compose file)"
        )
    return folder.root.read_text().strip()


def _revoke(old: str, root: str) -> None:
    """Revoke the pass `old`, if any, so a replaced pass stops working at once."""
    if old:
        with suppress(RuntimeError):  # already expired or revoked: nothing left to stop
            _call("POST", "auth/token/revoke", {"token": old}, root)


def tokens(folder: Folder, callers: Sequence[str]) -> list[str]:
    """Make the actuator's tokens that are missing: the operator's and one per caller. Returns the names made.

    Random, made once and kept, so an agent keeps its token across restarts;
    delete a file to rotate that token. They are not OpenBao passes: the
    actuator checks them itself, and only it holds the sign pass.
    """
    made = []
    for name, path in ((OPERATOR, folder.operator), *((c, folder.caller(c)) for c in callers)):
        if not path.exists() or not path.read_text().strip():
            _write_secret(path, secrets.token_urlsafe(32), 0o644)
            made.append(name)
    return made


def _retire_flat_passes(folder: Folder, root: str) -> None:
    """Once: revoke and remove the passes kept at the folder's top before each container got a subfolder."""
    for name in ("sign.token", "verify.token"):
        old = folder.dir / name
        if old.is_file():
            _revoke(old.read_text().strip(), root)
            old.unlink()


def setup(folder: Folder) -> None:
    """Initialise and unseal if needed; Transit and its key once; the two policies and a fresh pass for each."""
    root = _unsealed_root(folder)
    mounts = _call("GET", "sys/mounts", None, root)
    listed = mounts.get("data", mounts)
    if not isinstance(listed, dict) or "transit/" not in listed:
        _call("POST", "sys/mounts/transit", {"type": "transit"}, root)
    try:
        _call("GET", f"transit/keys/{KEY}", None, root)
    except RuntimeError:  # not there yet: made once, so every pass and token signed before stays valid
        _call("POST", f"transit/keys/{KEY}", {"type": "ed25519", "exportable": False}, root)
    for name, rules in POLICIES.items():
        _call("PUT", f"sys/policies/acl/{name}", {"policy": rules}, root)
    _retire_flat_passes(folder, root)
    for name, path in (("sign", folder.sign), ("verify", folder.verify)):
        body = {"policies": [name], "no_default_policy": True, "ttl": PASS_TTL}
        auth = _call("POST", "auth/token/create", body, root).get("auth")
        if not isinstance(auth, dict) or not auth.get("client_token"):
            raise RuntimeError(f"no {name} pass in OpenBao's answer")
        old = path.read_text().strip() if path.exists() else ""
        _write_secret(path, str(auth["client_token"]), 0o644)  # read by one container each (see Layout and modes)
        _revoke(old, root)  # after the new pass is in place, so a reader never meets a revoked one


def clock_skew_s() -> float:
    """This host's clock minus the VM's, from OpenBao's own report of its time."""
    reported = _health().get("server_time_utc")
    if not isinstance(reported, int | float):
        raise RuntimeError("OpenBao did not report its time")
    return time.time() - float(reported)


def check(folder: Folder) -> None:
    """Fail loudly before an experiment if signing cannot work: no pass, a sealed vault, or a skewed clock."""
    skew = clock_skew_s()
    if abs(skew) > MAX_SKEW_S:
        raise RuntimeError(
            f"the host's and the VM's clocks differ by {skew:.0f} s, past {MAX_SKEW_S:.0f} s: tokens would be refused"
        )
    signer(folder).sign(Action("check", {"at": datetime.now(UTC).isoformat(timespec="seconds")}))


def signer(folder: Folder) -> TransitSigner:
    """The host's signer: OpenBao on 127.0.0.1:8200, with the sign-only pass."""
    pass_ = folder.sign.read_text().strip()
    if not pass_:
        raise RuntimeError("no sign pass: run `make up`")
    return TransitSigner(HOST_ADDR, pass_, caller=OPERATOR)


def main(argv: list[str] | None = None) -> int:
    """`init`, `setup` or `check`, on the vault folder `--dir` names."""
    parser = argparse.ArgumentParser(prog="wyld3rness-vault", description=__doc__.splitlines()[0])
    parser.add_argument("--dir", type=Path, required=True, help="the vault's folder on the host (git-ignored)")
    parser.add_argument("--callers", nargs="*", default=[], help="the agents that get an actuator token")
    parser.add_argument("cmd", choices=["init", "setup", "check"])
    args = parser.parse_args(argv)
    folder = Folder(args.dir)
    if args.cmd == "init":
        init(folder, args.callers)
        print(f"vault folder ready: {folder.dir.name}/")
    elif args.cmd == "setup":
        setup(folder)
        made = tokens(folder, args.callers)
        check(folder)
        print(
            f"vault ready: key {KEY!r}, a sign pass and a verify pass in {folder.dir.name}/; "
            f"actuator tokens {', '.join(made) + ' made' if made else 'kept'} (none shown)"
        )
    else:
        check(folder)
        print(f"vault check passed: signing works, clock skew {clock_skew_s():+.1f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
