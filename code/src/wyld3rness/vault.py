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
                                 operator's (actuator/) and one per agent (callers/<name>/);
                                 a key store (kv/) with an empty slot per hosted provider, and a
                                 pass that may only read it and look up and renew itself
                                 (llm-keys/), for the gateway's key writer
      make llm-key PROVIDER=…    `put-key`: asks for a provider's key without echoing it and stores
                                 it in OpenBao; nothing touches a file on the host

Nothing here prints a key, a token or a pass. `.bao/` is git-ignored and kept
out of every build context (.dockerignore).

Layout and modes: the folder is 0700, which keeps every other user of the host
out; the root token and the unseal key sit at its top, 0600. What a container
reads sits in a subfolder of its own, which the container mounts: verify/ (the
services), actuator/ (the sign pass and the operator's token), callers/<name>/
(one agent's token; the actuator mounts callers/ whole), llm-keys/ (the gateway's
key writer's pass, which may only read provider keys and look up and renew itself). A folder, not a file,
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
import getpass
import json
from pathlib import Path
import re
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
LLM_KEYS = "kv/data/llm"  # each provider's key at kv/data/llm/<provider>, field api_key
POLICIES = {
    "sign": f'path "transit/sign/{KEY}" {{ capabilities = ["update"] }}',
    "verify": f'path "transit/verify/{KEY}" {{ capabilities = ["update"] }}',
    # The key writer beside the model gateway reads provider keys and nothing else, plus its own
    # token: OpenBao Agent looks up a token from a file before it uses it and renews it while it
    # runs, and a pass made without the default policy is refused both.
    "llm-keys": (
        f'path "{LLM_KEYS}/*" {{ capabilities = ["read"] }}\n'
        'path "auth/token/lookup-self" { capabilities = ["read"] }\n'
        'path "auth/token/renew-self" { capabilities = ["update"] }'
    ),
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

    @property
    def llm_keys_dir(self) -> Path:
        """The folder the gateway's key writer mounts: its read-only pass for provider keys."""
        return self.dir / "llm-keys"

    @property
    def llm_keys_pass(self) -> Path:
        """The key writer's pass (0644): it may read kv/data/llm/*, and look up and renew itself."""
        return self.llm_keys_dir / "token"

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
        folder.llm_keys_dir,
        *(folder.caller(c).parent for c in callers),
    ):
        sub.mkdir(mode=0o755, parents=True, exist_ok=True)
        sub.chmod(0o755)


class VaultError(RuntimeError):
    """An error answer from OpenBao, with its HTTP status, so a caller can tell "not there" (404) from a failure."""

    def __init__(self, status: int, message: str) -> None:
        """`status` is the HTTP status; the message carries OpenBao's own error text."""
        super().__init__(message)
        self.status = status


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
        raise VaultError(e.code, f"{method} {path}: {e.code} {e.read().decode(errors='replace')}") from None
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


def setup(folder: Folder, providers: Sequence[str] = ()) -> None:
    """Initialise and unseal if needed; Transit and its key once; the key store; the policies and a fresh pass each.

    Each of `providers` gets an empty key at kv/data/llm/<provider> if it has
    none, so the gateway's key writer always has something to render: an empty
    key file means "no key entered yet", and a hosted model then answers 401.
    """
    root = _unsealed_root(folder)
    mounts = _call("GET", "sys/mounts", None, root)
    listed = mounts.get("data", mounts)
    if not isinstance(listed, dict) or "transit/" not in listed:
        _call("POST", "sys/mounts/transit", {"type": "transit"}, root)
    if not isinstance(listed, dict) or "kv/" not in listed:
        _call("POST", "sys/mounts/kv", {"type": "kv", "options": {"version": "2"}}, root)
    if not isinstance(listed, dict) or "kv/" not in listed:
        _await_kv(root)
    for provider in providers:
        _check_provider(provider)
        try:
            _call("GET", f"{LLM_KEYS}/{provider}", None, root)
        except VaultError as exc:
            if exc.status != 404:  # only "not there" means empty: never overwrite a key on any other error
                raise
            _call("POST", f"{LLM_KEYS}/{provider}", {"data": {"api_key": ""}}, root)
    try:
        _call("GET", f"transit/keys/{KEY}", None, root)
    except VaultError as exc:  # not there yet: made once, so every pass and token signed before stays valid
        if exc.status != 404:
            raise
        _call("POST", f"transit/keys/{KEY}", {"type": "ed25519", "exportable": False}, root)
    for name, rules in POLICIES.items():
        _call("PUT", f"sys/policies/acl/{name}", {"policy": rules}, root)
    for name, path in (("sign", folder.sign), ("verify", folder.verify), ("llm-keys", folder.llm_keys_pass)):
        body = {"policies": [name], "no_default_policy": True, "ttl": PASS_TTL}
        auth = _call("POST", "auth/token/create", body, root).get("auth")
        if not isinstance(auth, dict) or not auth.get("client_token"):
            raise RuntimeError(f"no {name} pass in OpenBao's answer")
        old = path.read_text().strip() if path.exists() else ""
        _write_secret(path, str(auth["client_token"]), 0o644)  # read by one container each (see Layout and modes)
        _revoke(old, root)  # after the new pass is in place, so a reader never meets a revoked one


def _check_provider(provider: str) -> None:
    """Refuse a provider name that is not a plain lowercase word: it becomes part of a vault path."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", provider):
        raise RuntimeError(f"{provider!r} is not a provider name (lowercase letters, digits, dashes)")


def _await_kv(root: str, timeout_s: float = 30.0, sleep: Callable[[float], None] = time.sleep) -> None:
    """Wait until a just-enabled key store answers: KV version 2 refuses reads and writes for a moment first."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            _call("GET", "kv/config", None, root)
            return
        except VaultError:
            if time.monotonic() > deadline:
                raise
            sleep(0.5)


def put_key(folder: Folder, provider: str, key: str) -> None:
    """Store `provider`'s API key in OpenBao, never on disk; the gateway's key writer picks it up within a minute.

    Only a provider with a slot (made by `setup --providers`) is accepted: a key
    stored anywhere else would never reach the gateway.
    """
    _check_provider(provider)
    if not key.strip():
        raise RuntimeError("no key given: nothing stored")
    root = _unsealed_root(folder)
    try:
        _call("GET", f"{LLM_KEYS}/{provider}", None, root)
    except VaultError as exc:
        if exc.status == 404:
            raise RuntimeError(f"{provider!r} has no key slot: `make up` makes one per configured provider") from None
        raise
    _call("POST", f"{LLM_KEYS}/{provider}", {"data": {"api_key": key.strip()}}, root)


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
    parser.add_argument("--providers", nargs="*", default=[], help="setup: the hosted providers that get a key slot")
    parser.add_argument("cmd", choices=["init", "setup", "check", "put-key"])
    parser.add_argument("provider", nargs="?", help="put-key: the provider whose key is asked for (not echoed)")
    args = parser.parse_args(argv)
    folder = Folder(args.dir)
    if args.cmd == "init":
        init(folder, args.callers)
        print(f"vault folder ready: {folder.dir.name}/")
    elif args.cmd == "setup":
        setup(folder, args.providers)
        made = tokens(folder, args.callers)
        check(folder)
        print(
            f"vault ready: key {KEY!r}, fresh sign, verify and key-writer passes in {folder.dir.name}/; "
            f"actuator tokens {', '.join(made) + ' made' if made else 'kept'} (none shown)"
        )
    elif args.cmd == "put-key":
        if not args.provider:
            parser.error("put-key needs the provider, e.g. put-key anthropic")
        if not sys.stdin.isatty():  # getpass would read with echo on and could print the key
            parser.error("put-key reads the key from a terminal only, so it is never shown")
        put_key(folder, args.provider, getpass.getpass(f"{args.provider} API key (not shown): "))
        print(f"{args.provider} key stored in OpenBao; the gateway reads it within a minute (not shown)")
    else:
        check(folder)
        print(f"vault check passed: signing works, clock skew {clock_skew_s():+.1f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
