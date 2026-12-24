import json
import os
import subprocess
import sys

import pytest

from relay import owner_token

TOKEN = "t" * 20 + "_-AbC123"


def test_without_the_keychain_the_file_is_the_token(tmp_path):
    (tmp_path / "owner").write_text(TOKEN)
    assert not owner_token.in_keychain(tmp_path)
    assert owner_token.read(tmp_path) == TOKEN


@pytest.mark.skipif(sys.platform == "darwin", reason="off macOS only")
def test_off_macos_the_move_is_refused_and_the_file_stays(tmp_path):
    (tmp_path / "owner").write_text(TOKEN)
    with pytest.raises(owner_token.KeychainError):
        owner_token.to_keychain(tmp_path)
    assert (tmp_path / "owner").read_text() == TOKEN


@pytest.fixture
def keychain(tmp_path):
    """A throwaway keychain file, never the login keychain."""
    if sys.platform != "darwin":
        pytest.skip("macOS Keychain")
    path = str(tmp_path / "relay-test.keychain-db")
    subprocess.run([owner_token.SECURITY, "create-keychain", "-p", "throwaway", path], check=True)
    subprocess.run([owner_token.SECURITY, "unlock-keychain", "-p", "throwaway", path], check=True)
    yield path
    subprocess.run([owner_token.SECURITY, "delete-keychain", path], check=False)


def test_the_token_moves_into_the_keychain_and_back(tmp_path, keychain):
    state = tmp_path / "state"
    state.mkdir()
    (state / "owner").write_text(TOKEN)
    owner_token.to_keychain(state, keychain)
    assert not (state / "owner").exists()
    item = json.loads(owner_token.marker(state).read_text())
    assert TOKEN not in owner_token.marker(state).read_text()
    assert item == {"service": owner_token.SERVICE, "account": str(state.resolve()), "keychain": keychain}
    assert oct(os.stat(owner_token.marker(state)).st_mode & 0o777) == "0o600"
    assert owner_token.read(state) == TOKEN
    with pytest.raises(owner_token.KeychainError):
        owner_token.to_keychain(state, keychain)

    owner_token.to_file(state)
    assert (state / "owner").read_text() == TOKEN and oct(os.stat(state / "owner").st_mode & 0o777) == "0o600"
    assert not owner_token.in_keychain(state)
    with pytest.raises(owner_token.KeychainError):
        owner_token._find(owner_token.SERVICE, str(state.resolve()), keychain)


def test_the_token_never_reaches_a_command_line(tmp_path, keychain, monkeypatch):
    seen = []
    real = subprocess.run

    def spy(args, *rest, **kwargs):
        seen.append(list(args))
        return real(args, *rest, **kwargs)

    monkeypatch.setattr(owner_token.subprocess, "run", spy)
    (tmp_path / "owner").write_text(TOKEN)
    owner_token.to_keychain(tmp_path, keychain)
    owner_token.read(tmp_path)
    owner_token.to_file(tmp_path)
    assert seen and not any(TOKEN in arg for args in seen for arg in args)


def test_a_file_that_is_not_a_token_is_not_moved(tmp_path, keychain):
    (tmp_path / "owner").write_text("has spaces\nand a newline")
    with pytest.raises(owner_token.KeychainError):
        owner_token.to_keychain(tmp_path, keychain)
    assert (tmp_path / "owner").exists() and not owner_token.in_keychain(tmp_path)
