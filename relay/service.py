"""Keep the hub running: write a systemd or launchd service for it (docs/always-on.md).

It only writes one file and prints what to run. It never starts, stops or replaces a running hub.
"""
import json
import plistlib
import shutil
import subprocess
import sys
from ipaddress import ip_address
from pathlib import Path

LABEL = "dev.agentrelay.hub"
MAC_TAILSCALE = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"


class ServiceProblem(ValueError):
    pass


def tailnet(run=subprocess.run):
    """(DNS name, IPv4 address) of this computer on its tailnet."""
    binary = shutil.which("tailscale") or (MAC_TAILSCALE if Path(MAC_TAILSCALE).exists() else None)
    if not binary:
        raise ServiceProblem("Tailscale is not installed on this computer: https://tailscale.com/download")
    try:
        out = run([binary, "status", "--json"], capture_output=True, text=True, timeout=15)
        status = json.loads(out.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise ServiceProblem("Tailscale did not answer. Is it running?") from None
    me = status.get("Self") or {}
    name = (me.get("DNSName") or "").rstrip(".").lower()
    address = next((a for a in me.get("TailscaleIPs") or [] if ip_address(a).version == 4), None)
    if status.get("BackendState") != "Running" or not name or not address:
        raise ServiceProblem("This computer is not signed in to Tailscale: run `tailscale up`")
    return name, address


def arguments(state, port, *, python=sys.executable, name=None, address=None, worker_port=8766, extra=()):
    args = [python, "-m", "relay", "--port", str(port), "--state", str(Path(state).resolve()), "serve"]
    if name:
        args += ["--origin", f"https://{name}", "--rp-id", name, "--worker-listen", f"{address}:{worker_port}"]
    return [*args, *extra]


def _quote(value):
    """One word of a systemd command line."""
    if any(ord(c) < 32 for c in value):
        raise ServiceProblem("A path or option has a control character in it")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def systemd(args, code):
    # Working directory: a path, not a word, so only % is special there.
    return f"""[Unit]
Description=Agent Relay hub
StartLimitIntervalSec=0

[Service]
WorkingDirectory={str(code).replace("%", "%%")}
ExecStart={" ".join(map(_quote, args))}
Restart=always
RestartSec=5
UMask=0077
NoNewPrivileges=yes

[Install]
WantedBy=default.target
"""


def launchd(args, code, log):
    return plistlib.dumps({
        "Label": LABEL, "ProgramArguments": args, "WorkingDirectory": str(code), "RunAtLoad": True,
        "KeepAlive": True, "ThrottleInterval": 5, "Umask": 0o077, "ProcessType": "Background",
        "StandardOutPath": str(log), "StandardErrorPath": str(log)}).decode()


def plan(state, args, *, system=sys.platform, home=None):
    """(file, its text, the commands that start it) for this computer."""
    home, code = Path(home or Path.home()), Path(__file__).resolve().parent.parent
    if system == "darwin":
        file = home / "Library/LaunchAgents" / f"{LABEL}.plist"
        return file, launchd(args, code, Path(state).resolve() / "hub.log"), [
            f"launchctl bootstrap gui/$(id -u) '{file}'"]
    if system.startswith("linux"):
        file = home / ".config/systemd/user/agent-relay-hub.service"
        return file, systemd(args, code), [
            "sudo loginctl enable-linger $USER    # keep it running when you are logged out",
            "systemctl --user daemon-reload", "systemctl --user enable --now agent-relay-hub"]
    raise ServiceProblem("Services are supported on Linux and macOS")


def write(file, text):
    file.parent.mkdir(parents=True, exist_ok=True)
    try:
        with file.open("x") as stream:
            stream.write(text)
    except FileExistsError:
        if file.read_text() != text:
            raise ServiceProblem(f"{file} exists and is different. Compare it with --print, then move it away yourself") from None
