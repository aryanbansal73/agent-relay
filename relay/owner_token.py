"""The hub's owner token: in STATE/owner, or, opt-in on macOS, in the login Keychain.

Every reader of the owner token goes through read(). After `relay owner-token to-keychain`
the file is gone and STATE/owner.keychain names the Keychain item (no secret in it); the token
itself only ever passes through the `security` tool's stdin and stdout, never its arguments.
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

SECURITY = "/usr/bin/security"
SERVICE = "dev.agentrelay.owner"
TOKEN = re.compile(r"[A-Za-z0-9_-]{16,256}")


class KeychainError(RuntimeError):
    pass


def marker(state: Path) -> Path:
    return state / "owner.keychain"


def in_keychain(state: Path) -> bool:
    return marker(state).exists()


def read(state: Path) -> str:
    """The owner token, from the Keychain when the state folder says so, else from STATE/owner."""
    if not in_keychain(state):
        return (state / "owner").read_text()
    item = json.loads(marker(state).read_text())
    return _find(item["service"], item["account"], item.get("keychain"))


def to_keychain(state: Path, keychain: str | None = None) -> None:
    """Move STATE/owner into the Keychain: add, read back and compare, then drop the file."""
    _require_macos()
    if in_keychain(state):
        raise KeychainError(f"the owner token is already in the Keychain ({marker(state)})")
    token = (state / "owner").read_text()
    if not TOKEN.fullmatch(token):
        raise KeychainError("STATE/owner does not hold a token this command can move")
    account = str(state.resolve())
    # -U updates an item left by an earlier attempt; -T lets /usr/bin/security read it without a prompt.
    _run(f"add-generic-password -U -s {SERVICE} -a {_quote(account)} -T {SECURITY} -w {token}"
         + (f" {_quote(keychain)}" if keychain else ""))
    if _find(SERVICE, account, keychain) != token:
        raise KeychainError("the Keychain item did not read back the same token; STATE/owner is kept")
    item = {"service": SERVICE, "account": account, **({"keychain": keychain} if keychain else {})}
    fd = os.open(marker(state), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(item, stream)
    (state / "owner").unlink()


def to_file(state: Path) -> None:
    """Move the token back to STATE/owner (mode 600) and delete the Keychain item."""
    if not in_keychain(state):
        raise KeychainError("the owner token is not in the Keychain")
    item = json.loads(marker(state).read_text())
    token = _find(item["service"], item["account"], item.get("keychain"))
    fd = os.open(state / "owner", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(token)
    _run(f"delete-generic-password -s {item['service']} -a {_quote(item['account'])}"
         + (f" {_quote(item['keychain'])}" if item.get("keychain") else ""))
    marker(state).unlink()


def _find(service, account, keychain):
    args = [SECURITY, "find-generic-password", "-s", service, "-a", account, "-w"] + ([keychain] if keychain else [])
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode:
        raise KeychainError(f"no owner token in the Keychain for {account} (security exit {result.returncode})")
    return result.stdout.rstrip("\n")


def _run(command):
    """Run one `security` command through its interactive mode, so the token stays off argv."""
    _require_macos()
    result = subprocess.run([SECURITY, "-i"], input=command + "\n", capture_output=True, text=True)
    if result.returncode or "error" in result.stderr.lower():
        raise KeychainError(f"security failed: {result.stderr.strip().splitlines()[-1] if result.stderr.strip() else result.returncode}")


def _quote(text):
    if '"' in text or "\\" in text or "\n" in text:
        raise KeychainError(f"unsupported character in {text!r}")
    return f'"{text}"'


def _require_macos():
    if sys.platform != "darwin":
        raise KeychainError("the Keychain is only on macOS; the token stays in STATE/owner")
