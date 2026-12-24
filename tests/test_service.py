"""The service files that keep the hub running (relay.service)."""
import json
import plistlib
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from relay import service


def answer(monkeypatch, status):
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/bin/tailscale")
    return lambda *a, **k: SimpleNamespace(stdout=status if isinstance(status, str) else json.dumps(status))


ME = {"BackendState": "Running", "Self": {"DNSName": "Hub.tail1.ts.net.", "TailscaleIPs": ["fd7a::1", "100.64.0.5"]}}


def test_tailnet_name_and_address(monkeypatch):
    assert service.tailnet(answer(monkeypatch, ME)) == ("hub.tail1.ts.net", "100.64.0.5")
    for bad in (dict(ME, BackendState="Stopped"), {}, "not json"):
        with pytest.raises(service.ServiceProblem):
            service.tailnet(answer(monkeypatch, bad))
    monkeypatch.setattr(service.shutil, "which", lambda name: None)
    monkeypatch.setattr(service, "MAC_TAILSCALE", "/nonexistent")
    with pytest.raises(service.ServiceProblem, match="not installed"):
        service.tailnet()


def test_only_the_tailnet_address_is_opened(tmp_path):
    plain = service.arguments(tmp_path, 8765, python="py")
    assert plain == ["py", "-m", "relay", "--port", "8765", "--state", str(tmp_path), "serve"]
    assert service.arguments(tmp_path, 8765, python="py", name="h.ts.net", address="100.64.0.5", extra=["--signer", "s"])[8:] == [
        "--origin", "https://h.ts.net", "--rp-id", "h.ts.net", "--worker-listen", "100.64.0.5:8766", "--signer", "s"]


def test_systemd_unit_is_valid_with_awkward_paths(tmp_path):
    state = tmp_path / 'my "relay" 100% $HOME'
    state.mkdir()
    file, text, start = service.plan(state, service.arguments(state, 8765), system="linux", home=tmp_path)
    service.write(file, text)
    assert '\\"relay\\" 100%% $$HOME' in text and any("enable --now" in line for line in start)
    if shutil.which("systemd-analyze"):
        check = subprocess.run(["systemd-analyze", "verify", "--user", "--man=no", str(file)], capture_output=True, text=True)
        assert "agent-relay-hub.service:" not in check.stderr, check.stderr
    with pytest.raises(service.ServiceProblem):
        service.systemd(["a\nExecStartPre=evil"], tmp_path)


def test_launchd_plist_and_no_silent_overwrite(tmp_path):
    args = service.arguments(tmp_path, 8765)
    file, text, _ = service.plan(tmp_path, args, system="darwin", home=tmp_path)
    parsed = plistlib.loads(text.encode())
    assert parsed["ProgramArguments"] == args and parsed["KeepAlive"] and parsed["Umask"] == 0o077
    service.write(file, text)
    service.write(file, text)  # the same again is fine
    file.write_text("mine")
    with pytest.raises(service.ServiceProblem, match="different"):
        service.write(file, text)
    assert file.read_text() == "mine"
