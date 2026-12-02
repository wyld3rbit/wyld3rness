"""The vault's set-up against a fake OpenBao API: what persists across `make up`, and what is renewed."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from wyld3rness import vault


class FakeBao:
    """OpenBao's HTTP API as `vault._call` sees it: initialised, unsealed, holding what it was given."""

    def __init__(self, *, has_key: bool, sealed: bool = False) -> None:
        self.has_key, self.sealed = has_key, sealed
        self.calls: list[tuple[str, str, Any]] = []
        self.issued = 0

    def __call__(self, method: str, path: str, body: dict[str, object] | None, token: str = "") -> dict[str, object]:
        self.calls.append((method, path, body))
        if path.startswith("sys/health"):
            return {"initialized": True, "sealed": self.sealed}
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
    (bao_dir / "sign.token").write_text("old-sign")
    (bao_dir / "verify.token").write_text("old-verify")
    bao = FakeBao(has_key=True)
    monkeypatch.setattr(vault, "_call", bao)
    vault.setup(vault.Folder(bao_dir))
    revoked = [body["token"] for method, path, body in bao.calls if path == "auth/token/revoke"]
    assert revoked == ["old-sign", "old-verify"]
    assert (bao_dir / "sign.token").read_text() == "pass-1" and (bao_dir / "verify.token").read_text() == "pass-2"
    assert (bao_dir / "sign.token").stat().st_mode & 0o777 == 0o600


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
