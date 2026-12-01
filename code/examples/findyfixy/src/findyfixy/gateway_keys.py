"""Each caller's model-gateway key, made once and kept where only this machine's user can read it.

    make up
      └─ findyfixy-gateway-keys     .gateway/ (0700)
           ├─ oncall.key, eval.key, tools.key (0600)   one random key per caller, made if missing
           └─ gateway.env (0600)                       the same keys for the gateway container, plus the
                                                       Langfuse header its traces carry and a session key

Why files, for now
    The gateway checks each caller's key; the caller reads its own file at
    every call (wyld3rness/model.py). A file per caller keeps one caller from
    holding another's key by accident. The next step moves the keys into
    OpenBao, where a policy says which caller may read which key.

Nothing here prints a key. Rerunning keeps the keys that exist, so a caller
never loses its key to a restart; delete a file to rotate that key.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from pathlib import Path
import secrets
import sys

from dotenv import dotenv_values

from findyfixy.llm import KEY_FILES
from findyfixy.paths import GATEWAY_KEYS, LANGFUSE_ENV

ENV_FILE = GATEWAY_KEYS / "gateway.env"


def _write_secret(path: Path, value: str) -> None:
    """Write `value` to `path`, readable by this user only, never echoing it."""
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    path.write_text(value)


def langfuse_header(env: Mapping[str, str | None]) -> str:
    """The Basic credential the gateway's traces carry to Langfuse, from its project keys. Empty when unset."""
    public, secret = env.get("LANGFUSE_INIT_PROJECT_PUBLIC_KEY"), env.get("LANGFUSE_INIT_PROJECT_SECRET_KEY")
    return base64.b64encode(f"{public}:{secret}".encode()).decode() if public and secret else ""


def ensure(keys_dir: Path = GATEWAY_KEYS, langfuse_env: Path = LANGFUSE_ENV) -> list[str]:
    """Make every missing caller key and rewrite the gateway's env file. Returns the callers whose key was new."""
    keys_dir.mkdir(mode=0o700, exist_ok=True)
    keys_dir.chmod(0o700)
    made = []
    env = {}
    for caller, default in KEY_FILES.items():
        path = keys_dir / default.name
        if not path.exists() or not path.read_text().strip():
            _write_secret(path, f"vk-{caller}-{secrets.token_urlsafe(24)}\n")
            made.append(caller)
        env[f"GATEWAY_KEY_{caller.upper()}"] = path.read_text().strip()
    env["LANGFUSE_AUTH_HEADER"] = langfuse_header(dotenv_values(langfuse_env))  # the same parser as `load_env`
    env["SESSION_KEY"] = secrets.token_hex(32)  # MCP is unused; set so the gateway never writes one into its config
    _write_secret(keys_dir / ENV_FILE.name, "".join(f"{k}={v}\n" for k, v in env.items()))
    return made


def main() -> int:
    """`findyfixy-gateway-keys`: run by `make up` before the gateway starts."""
    made = ensure()
    print(f"gateway keys: {', '.join(made) + ' made' if made else 'kept'} in {GATEWAY_KEYS.name}/", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
