import plistlib
import sys

from relay import service


def test_launchd_agent(tmp_path):
    path, load = service.install(tmp_path / "state", 8765, ["--signer", "/tmp/s.sock"], system="Darwin",
                                 home=tmp_path)
    assert path == tmp_path / "Library/LaunchAgents/dev.agentrelay.hub.plist"
    plist = plistlib.loads(path.read_bytes())
    assert plist["ProgramArguments"] == [sys.executable, "-m", "relay", "--port", "8765", "--state",
                                         str((tmp_path / "state").resolve()), "serve", "--signer", "/tmp/s.sock"]
    assert plist["KeepAlive"] == {"SuccessfulExit": False} and plist["Umask"] == 0o077
    assert plist["StandardErrorPath"].endswith("state/hub.log")
    assert load.startswith("launchctl bootstrap gui/")


def test_systemd_unit(tmp_path):
    path, load = service.install(tmp_path / "s", 9000, [], system="Linux", home=tmp_path)
    text = path.read_text()
    assert path.name == "agent-relay-hub.service"
    assert "Restart=on-failure" in text and "UMask=0077" in text and "--port 9000" in text
    assert "enable --now agent-relay-hub" in load


def test_paths_with_spaces_and_xml_are_escaped(tmp_path):
    path, _ = service.install(tmp_path / "my <state> & co", 8765, [], system="Darwin", home=tmp_path)
    plist = plistlib.loads(path.read_bytes())
    assert "my <state> & co" in plist["ProgramArguments"][-2]
