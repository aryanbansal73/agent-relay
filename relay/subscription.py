"""Native macOS CLI sessions. Only user-supplied text, never a repository or an API key."""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
from tempfile import TemporaryDirectory
import time

VERSIONS = {"codex": "codex-cli 0.179.0-alpha.5.1", "claude": "2.1.251 (Claude Code)"}
ADAPTERS = {"codex": "chatgpt-cli", "claude": "claude-pro-cli"}


def envelope(provider, prompt):
    return {
        "schema_version": 1, "project": "macos-reports", "objective": prompt,
        "mode": "assisted", "classification": "standard", "account_scope": "personal",
        "allowed_actions": ["read_inputs"], "allowed_adapters": [ADAPTERS[provider]],
        "requires_approval": ["dispatch"],
        "limits": {"subscription_invocations": 1, "max_attempts": 1, "wall_seconds": 55},
    }


def eligible(task, worker, entry):
    return any(task == envelope(name, task.get("objective"))
               and worker["worker_id"] == "mac-cli-" + name and worker["os"] == "macos"
               and entry["adapter"] == adapter and entry.get("account_alias") == "subscription"
               and entry.get("egress") == "native_cli" and worker.get("sandbox") == "none"
               for name, adapter in ADAPTERS.items())


class Refused(Exception):
    pass


def binary(provider):
    path = shutil.which(provider)
    if not path and provider == "codex":
        path = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
    if not path or not Path(path).is_file():
        raise Refused("cli_missing")
    return str(Path(path).resolve())


def environment():
    # macOS Keychain lookup by Claude requires the OS user identity.
    return {**{k: os.environ[k] for k in ("USER", "LOGNAME", "HOME", "SHELL") if k in os.environ},
            "PATH": "/usr/bin:/bin:/opt/homebrew/bin"}


def probe(provider):
    exe = binary(provider)
    with TemporaryDirectory() as d:
        def read(*args):
            result = subprocess.run([exe, *args], env=environment(), cwd=d, capture_output=True,
                                    stdin=subprocess.DEVNULL, timeout=8, text=True)
            if result.returncode:
                raise Refused("auth_failed")
            return (result.stdout + result.stderr).strip()
        version = read("--version")
        if version != VERSIONS[provider]:
            raise Refused("Unsupported CLI version. Revalidate flags before using this build.")
        if provider == "codex":
            authenticated = read("login", "status") == "Logged in using ChatGPT"
        else:
            auth = json.loads(read("--safe-mode", "auth", "status", "--json"))
            authenticated = (auth.get("loggedIn") and auth.get("authMethod") == "claude.ai"
                             and auth.get("apiProvider") == "firstParty")
        if not authenticated:
            raise Refused("auth_failed")
        return exe, version


def flags(provider):
    if provider == "claude":
        return ["--safe-mode", "-p", "--no-session-persistence", "--strict-mcp-config",
                "--tools", "", "--permission-mode", "dontAsk", "--output-format", "json"]
    return ["-a", "never", "exec", "--ignore-user-config", "--ignore-rules", "--no-subagents",
            "--ephemeral", "--skip-git-repo-check", "-s", "read-only", "--disable", "shell_tool",
            "--disable", "unified_exec", "--disable", "hooks", "--disable", "plugins",
            "-c", 'web_search="disabled"', "--json", "-"]


def parse(provider, output, code):
    try:
        if provider == "claude":
            value = json.loads(output)
            if value.get("is_error") is not False:
                raise ValueError
            report, counts = value["result"], value["usage"]
        else:
            events = [json.loads(line) for line in output.splitlines() if line.strip()]
            if events[-1]["type"] != "turn.completed":
                raise ValueError
            items = [e["item"] for e in events if e["type"] == "item.completed"]
            if any(i["type"] not in ("agent_message", "reasoning") for i in items):
                raise Refused("sandbox_violation")
            report = [i["text"] for i in items if i["type"] == "agent_message"][-1]
            counts = events[-1]["usage"]
        if code or not isinstance(report, str) or not report.strip() or len(report.encode()) > 65536:
            raise ValueError
        return report, {"source": "provider_reported", **{
            k: counts[k] for k in ("input_tokens", "output_tokens")
            if type(counts.get(k)) is int and counts[k] >= 0}}
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        message = output.lower()
        if any(s in message for s in ("session limit", "rate limit", "usage limit", "rate_limit")):
            raise Refused("rate_limited") from None
        if "not logged in" in message:
            raise Refused("auth_failed") from None
        raise Refused("adapter_error") from None


def invoke(provider, exe, prompt, renew):
    with TemporaryDirectory() as d, subprocess.Popen(
        [exe, *flags(provider)], cwd=d, env=environment(), start_new_session=True,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as proc:
        payload = prompt.encode()
        deadline = time.monotonic() + 43
        try:
            while time.monotonic() < deadline:
                try:
                    output, _ = proc.communicate(payload, timeout=3)
                    return parse(provider, output.decode(), proc.returncode)
                except subprocess.TimeoutExpired:
                    payload = None
                    renew()
            raise Refused("timeout")
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
