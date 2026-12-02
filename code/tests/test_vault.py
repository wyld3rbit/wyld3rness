"""The vault's set-up against a fake OpenBao API: what persists across `make up`, and what is renewed."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from wyld3rness import vault


class FakeBao:
    """OpenBao's HTTP API as `vault._call` sees it: initialised, unsealed, holding what it was given."""

    def __init__(self, *, has_key: bool, sealed: bool = False, initialized: bool = True) -> None:
        self.has_key, self.sealed, self.initialized = has_key, sealed, initialized
        self.calls: list[tuple[str, str, Any]] = []
        self.timeouts: dict[str, float] = {}
        self.issued = 0

    def __call__(
        self, method: str, path: str, body: dict[str, object] | None, token: str = "", timeout: float = 5
    ) -> dict[str, object]:
        self.calls.append((method, path, body))
        self.timeouts[path] = timeout
        if path.startswith("sys/health"):
            return {"initialized": self.initialized, "sealed": self.sealed}
        if path == "sys/init":
            self.initialized = True
            return {"keys_base64": ["new-unseal"], "root_token": "new-root"}
        if path == "sys/unseal":
            self.sealed = False
            return {}
        if path == "sys/mounts":
            return {"data": {"transit/": {}}}
        if method == "GET" and path == f"transit/keys/{vault.KEY}":
            if not self.has_key:
                raise RuntimeError("GET transit/keys/actions: 404")
            return {}
        if path == "auth/token/create":
            self.issued += 1
            return {"auth": {"client_token": f"pass-{self.issued}"}}
        return {}


@pytest.fixture
def bao_dir(tmp_path: Path) -> Path:
    """A vault folder with the root token and unseal key a first set-up left."""
    (tmp_path / "root.token").write_text("root")
    (tmp_path / "unseal.key").write_text("unseal")
    return tmp_path


def test_the_signing_key_is_made_once_and_kept_across_set_ups(bao_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kept = FakeBao(has_key=True)
    monkeypatch.setattr(vault, "_call", kept)
    vault.setup(vault.Folder(bao_dir))
    assert ("POST", f"transit/keys/{vault.KEY}", {"type": "ed25519", "exportable": False}) not in kept.calls

    new = FakeBao(has_key=False)
    monkeypatch.setattr(vault, "_call", new)
    vault.setup(vault.Folder(bao_dir))
    assert ("POST", f"transit/keys/{vault.KEY}", {"type": "ed25519", "exportable": False}) in new.calls


def test_each_set_up_issues_fresh_passes_and_revokes_the_ones_they_replace(
    bao_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = vault.Folder(bao_dir)
    vault.init(folder)
    folder.sign.write_text("old-sign")
    folder.verify.write_text("old-verify")
    bao = FakeBao(has_key=True)
    monkeypatch.setattr(vault, "_call", bao)
    vault.setup(folder)
    revoked = [body["token"] for method, path, body in bao.calls if path == "auth/token/revoke"]
    assert revoked == ["old-sign", "old-verify"]
    assert folder.sign.read_text() == "pass-1" and folder.verify.read_text() == "pass-2"
    assert folder.sign.stat().st_mode & 0o777 == 0o644  # one container reads it (vault.py, Layout and modes)
    assert folder.sign.parent.stat().st_mode & 0o777 == 0o755 and bao_dir.stat().st_mode & 0o777 != 0o755


def test_passes_from_the_flat_layout_are_revoked_and_removed_once(
    bao_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (bao_dir / "sign.token").write_text("flat-sign")
    (bao_dir / "verify.token").write_text("flat-verify")
    bao = FakeBao(has_key=True)
    monkeypatch.setattr(vault, "_call", bao)
    vault.setup(vault.Folder(bao_dir))
    revoked = [body["token"] for method, path, body in bao.calls if path == "auth/token/revoke"]
    assert revoked == ["flat-sign", "flat-verify"]
    assert not (bao_dir / "sign.token").exists() and not (bao_dir / "verify.token").exists()


def test_a_sealed_vault_is_unsealed_with_the_kept_key(bao_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bao = FakeBao(has_key=True, sealed=True)
    monkeypatch.setattr(vault, "_call", bao)
    vault.setup(vault.Folder(bao_dir))
    assert ("PUT", "sys/unseal", {"key": "unseal"}) in bao.calls


def test_a_sealed_vault_without_its_unseal_key_stops_with_how_to_start_over(
    bao_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (bao_dir / "unseal.key").unlink()
    monkeypatch.setattr(vault, "_call", FakeBao(has_key=True, sealed=True))
    with pytest.raises(RuntimeError, match="down -v"):
        vault.setup(vault.Folder(bao_dir))


def test_an_unsealed_vault_without_its_root_token_stops_with_how_to_start_over(
    bao_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (bao_dir / "root.token").unlink()
    monkeypatch.setattr(vault, "_call", FakeBao(has_key=True))
    with pytest.raises(RuntimeError, match="down -v"):
        vault.setup(vault.Folder(bao_dir))


def test_set_up_waits_until_the_vault_is_active_before_its_next_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """Raft elects itself leader a moment after unseal; a call before that fails, so setup waits for it."""
    answers = iter([{"initialized": True, "sealed": False, "standby": True}] * 2 + [{"initialized": True}])
    monkeypatch.setattr(vault, "_health", lambda: next(answers))
    slept: list[float] = []
    vault._await_active(sleep=slept.append)
    assert slept == [0.5, 0.5]


def test_a_vault_that_never_becomes_active_stops_set_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vault, "_health", lambda: {"initialized": True, "sealed": False, "standby": True})
    with pytest.raises(RuntimeError, match="did not become active"):
        vault._await_active(timeout_s=0, sleep=lambda s: None)


def test_init_and_unseal_wait_as_long_as_raft_needs_and_keep_the_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Init took 7.2 s here; a 5 s client gave up and the keys were lost. Init and unseal wait minutes."""
    bao = FakeBao(has_key=False, sealed=True, initialized=False)
    monkeypatch.setattr(vault, "_call", bao)
    vault.setup(vault.Folder(tmp_path))
    assert bao.timeouts["sys/init"] == bao.timeouts["sys/unseal"] == vault.INIT_TIMEOUT_S >= 60
    assert (tmp_path / "unseal.key").read_text() == "new-unseal" and (tmp_path / "root.token").read_text() == "new-root"


def test_the_actuator_tokens_are_made_once_and_kept(tmp_path: Path) -> None:
    folder = vault.Folder(tmp_path)
    assert vault.tokens(folder, ["oncall"]) == ["operator", "oncall"]
    first = folder.caller("oncall").read_text()
    assert vault.tokens(folder, ["oncall"]) == [] and folder.caller("oncall").read_text() == first
    assert len(first) >= 40 and folder.operator.read_text() != first
