"""Run the hub as an always-on service (docs/backend-roadmap.md, step 9).

`python -m relay service` writes a launchd agent on macOS or a systemd user unit on Linux that
starts `relay serve` at login, restarts it if it exits and logs to STATE/hub.log. It runs as you,
from this checkout and this Python, with the serve options given after `--`. It only writes the
file and prints the command that loads it, so nothing starts behind your back.
"""
import platform
import shlex
import sys
from pathlib import Path
from xml.sax.saxutils import escape

LABEL = "dev.agentrelay.hub"


def command(state: Path, port: int, serve_args) -> list[str]:
    return [sys.executable, "-m", "relay", "--port", str(port), "--state", str(state.resolve()), "serve",
            *serve_args]


def launchd_plist(argv, workdir: Path, log: Path) -> str:
    args = "\n".join(f"    <string>{escape(a)}</string>" for a in argv)
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>{LABEL}</string>
  <key>ProgramArguments</key>
  <array>
{args}
  </array>
  <key>WorkingDirectory</key>
  <string>{escape(str(workdir))}</string>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <dict>
    <key>SuccessfulExit</key>
    <false/>
  </dict>
  <key>ThrottleInterval</key>
  <integer>10</integer>
  <key>Umask</key>
  <integer>63</integer>
  <key>StandardOutPath</key>
  <string>{escape(str(log))}</string>
  <key>StandardErrorPath</key>
  <string>{escape(str(log))}</string>
</dict>
</plist>
"""


def systemd_unit(argv, workdir: Path, log: Path) -> str:
    return f"""[Unit]
Description=Agent Relay hub
After=network-online.target

[Service]
WorkingDirectory={workdir}
ExecStart={shlex.join(argv)}
Restart=on-failure
RestartSec=10
UMask=0077
StandardOutput=append:{log}
StandardError=append:{log}
NoNewPrivileges=true

[Install]
WantedBy=default.target
"""


def install(state: Path, port: int, serve_args, *, system=None, home=None):
    """Write the service file. Returns (path, the command that loads it)."""
    system = system or platform.system()
    home = Path(home or Path.home())
    workdir = Path(__file__).resolve().parent.parent
    log = state.resolve() / "hub.log"
    argv = command(state, port, serve_args)
    if system == "Darwin":
        path = home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
        text = launchd_plist(argv, workdir, log)
        load = f"launchctl bootstrap gui/$(id -u) {shlex.quote(str(path))}"
    elif system == "Linux":
        path = home / ".config" / "systemd" / "user" / "agent-relay-hub.service"
        text = systemd_unit(argv, workdir, log)
        load = "systemctl --user daemon-reload && systemctl --user enable --now agent-relay-hub"
    else:
        raise ValueError(f"No service manager support for {system}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o644)
    return path, load


def main(args):
    serve_args = list(args.serve_args)
    if serve_args[:1] == ["--"]:
        serve_args = serve_args[1:]
    path, load = install(args.state, args.port, serve_args)
    print(f"Wrote {path}")
    print("Stop any hub you started by hand, then load it with:")
    print(f"  {load}")
    if platform.system() == "Darwin":
        print(f"Stop it with: launchctl bootout gui/$(id -u)/{LABEL}")
