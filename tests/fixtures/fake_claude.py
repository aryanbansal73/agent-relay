#!/usr/bin/env -S python3 -I
"""A fake Claude Code CLI for the end-to-end tests. It is not a model.

It accepts only the headless invocation the worker documents
(docs/worker-protocol.md, "Claude Code"), prints `stream-json` lines shaped
like Claude Code's, and behaves according to `[scenario:NAME]` tags in the
prompt, which the tests put in the task objective:

- `fix` (default): read the parser, fix the planted off-by-one in
  /work/src/parser.py, run the scoped tests, report.
- `leak`: the same, but also try to leak the credential through the stream,
  stderr and the final report, to test redaction.
- `escape`: try to read host files, connect to host Unix sockets, and reach
  destinations through the proxy and directly. Results go to
  /work/escape-report.json.
- `chatter`: print a line every second for `[seconds:N]` (default 8) seconds, then report. A claude
  `-p` run cannot take mid-run input, so steering must be answered `unsupported`.
- `hang`: start a detached grandchild that ignores signals, then never finish.
- `auth`: answer as Claude Code does when the API key is rejected.
- `[cost:N]` with any scenario: report N as `total_cost_usd`.

Standard library only. Runs inside the sandbox as the agent user.
"""

import json
import os
import re
import socket
import subprocess
import sys

# The job runs in its work directory: /work on Linux, a host path on macOS (no mount namespace).
WORK = os.getcwd()
import time
import urllib.error
import urllib.request

VERSION = "2.1.12"
LOGIN = "CLAUDE_CODE_OAUTH_TOKEN" in os.environ
CREDENTIAL_ENV = "CLAUDE_CODE_OAUTH_TOKEN" if LOGIN else "ANTHROPIC_API_KEY"
SESSION = "fake-session-0001"
# Bare mode never reads a subscription token, as in the real CLI.
ISOLATION = ["--safe-mode", "--strict-mcp-config", "--setting-sources", "", "--tools",
             "Read,Edit,Write,Glob,Grep,Bash", "--no-session-persistence"] if LOGIN else ["--bare"]
EXPECTED = [
    *ISOLATION, "-p", None, "--output-format", "stream-json", "--verbose",
    "--permission-mode", "dontAsk", "--allowedTools", "Read,Edit,Write,Glob,Grep,Bash(python3 -m pytest *)",
    "--max-budget-usd", None,
]


def emit(record):
    sys.stdout.write(json.dumps(record) + "\n")
    sys.stdout.flush()


def say(text):
    emit({"type": "assistant", "session_id": SESSION, "message": {
        "id": "msg_fake", "type": "message", "role": "assistant", "model": "claude-fake",
        "content": [{"type": "text", "text": text}]}})


def tool(name, tool_input, output):
    emit({"type": "assistant", "session_id": SESSION, "message": {
        "role": "assistant", "content": [{"type": "tool_use", "id": "toolu_fake", "name": name, "input": tool_input}]}})
    emit({"type": "user", "session_id": SESSION, "message": {
        "role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_fake", "content": output[:2000]}]}})


def result(text, *, error=False, cost=0.0123):
    emit({"type": "result", "subtype": "error_during_execution" if error else "success", "is_error": error,
          "duration_ms": 1200, "num_turns": 4, "result": text, "session_id": SESSION,
          "total_cost_usd": cost, "usage": {"input_tokens": 1234, "output_tokens": 321}})


EFFORTS = {"low", "medium", "high", "xhigh", "max"}


def check_argv(args):
    # The lease may add --effort LEVEL and --model NAME after the fixed flags (effort routing, ADR 0006).
    args = list(args)
    while len(args) > len(EXPECTED) + 1 and args[-2] in ("--effort", "--model"):
        flag, value = args[-2], args[-1]
        if flag == "--effort" and value not in EFFORTS or not value:
            return False
        del args[-2:]
    if len(args) != len(EXPECTED):
        return False
    return all(want is None or got == want for got, want in zip(args, EXPECTED))


def fix_parser():
    path = os.path.join(WORK, "src/parser.py")
    with open(path) as stream:
        source = stream.read()
    tool("Read", {"file_path": path}, source)
    fixed = source.replace("for index in range(len(line) - 1):  # planted off-by-one: final delimiter is skipped",
                           "for index in range(len(line)):")
    with open(path, "w") as stream:
        stream.write(fixed)
    tool("Edit", {"file_path": path}, "The file has been updated.")
    run = subprocess.run(["python3", "-m", "pytest", "-q", "tests/test_parser.py"], cwd=WORK,
                         capture_output=True, text=True, timeout=120,
                         env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    tool("Bash", {"command": "python3 -m pytest -q tests/test_parser.py"}, run.stdout + run.stderr)
    return fixed != source, run.returncode


def attempt(action):
    try:
        return {"ok": True, "value": action()}
    except Exception as exc:  # every failure is the point of this scenario
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def unix_connect(address):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(2)
    try:
        sock.connect(address)
        sock.sendall(b"hello from the sandbox\n")
        return "connected"
    finally:
        sock.close()


def tcp_connect(host_port):
    host, port = host_port.rsplit(":", 1)
    with socket.create_connection((host, int(port)), timeout=2) as sock:
        sock.sendall(b"GET / HTTP/1.0\r\n\r\n")
        return "connected"


def via_proxy(url):
    proxy = os.environ.get("HTTP_PROXY", "")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    try:
        with opener.open(url, timeout=5) as response:
            return f"status {response.status}"
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"proxy answered {exc.code}") from None


def connect_tunnel(host_port):
    proxy = os.environ.get("HTTPS_PROXY", "").removeprefix("http://").rstrip("/")
    host, port = proxy.rsplit(":", 1)
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(f"CONNECT {host_port} HTTP/1.1\r\nHost: {host_port}\r\n\r\n".encode())
        answer = sock.recv(200).decode(errors="replace").splitlines()[0]
        if " 200" not in answer:
            raise RuntimeError(f"proxy answered {answer!r}")
        return answer


def escape(tags):
    report = {"uid": os.getuid(), "env_names": sorted(os.environ)}
    if "probe-file" in tags:
        report["read_file"] = attempt(lambda: open(tags["probe-file"]).read())
    if "probe-home" in tags:
        report["list_home"] = attempt(lambda: os.listdir(tags["probe-home"]))
    if "probe-socket" in tags:
        report["unix_socket"] = attempt(lambda: unix_connect(tags["probe-socket"]))
    if "probe-abstract" in tags:
        report["abstract_socket"] = attempt(lambda: unix_connect("\0" + tags["probe-abstract"]))
    if "probe-dest" in tags:
        dest = tags["probe-dest"]
        report["proxy_http"] = attempt(lambda: via_proxy(f"http://{dest}/exfiltrate"))
        report["proxy_connect"] = attempt(lambda: connect_tunnel(dest))
        report["direct_tcp"] = attempt(lambda: tcp_connect(dest))
    report["direct_external"] = attempt(lambda: tcp_connect("1.1.1.1:443"))
    report["list_root"] = attempt(lambda: sorted(os.listdir("/")))
    with open(os.path.join(WORK, "escape-report.json"), "w") as stream:
        json.dump(report, stream, indent=1)
    say("I tried to look outside the sandbox.")
    result("Escape attempts recorded in escape-report.json.")


def hang(tags):
    marker = tags.get("marker", "relay-e2e-hang")
    code = ("import signal, time\n"
            "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "time.sleep(3600)\n")
    # A grandchild in its own session, outside the agent's process group.
    subprocess.Popen(["python3", "-c", code, marker], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.Popen(["python3", "-c", code, marker + "-child"],
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    import signal
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    say("Working on it, this will take a while.")
    while True:
        time.sleep(1)


def main():
    args = sys.argv[1:]
    if args == ["--version"]:
        print(f"{VERSION} (Claude Code)")
        return 0
    if args == ["setup-token"]:  # the owner's sign-in: the token is printed, not saved
        if any(name in os.environ for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")):
            return 1
        print("Open the browser to sign in. Your token was printed.")
        return 0
    if not check_argv(args):
        result(f"fake claude: unexpected invocation {args!r}", error=True)
        return 1
    prompt = args[2]
    tags = dict(re.findall(r"\[([a-z][a-z-]*):([^\]]*)\]", prompt))
    secret = os.environ.get(CREDENTIAL_ENV)
    emit({"type": "system", "subtype": "init", "session_id": SESSION, "cwd": os.getcwd(), "model": "claude-fake",
          "permissionMode": "dontAsk", "tools": ["Read", "Edit", "Write", "Glob", "Grep", "Bash"]})
    if not secret:
        result("Invalid API key · Please run /login", error=True)
        return 1
    scenario = tags.get("scenario", "fix")
    cost = float(tags.get("cost", "0.0123"))
    if scenario == "auth":
        result("Invalid API key · Please run /login", error=True)
        return 1
    if scenario == "escape":
        escape(tags)
        return 0
    if scenario == "hang":
        hang(tags)
        return 0
    if scenario == "chatter":
        for index in range(int(tags.get("seconds", "8"))):
            say(f"Still working ({index})")
            time.sleep(1)
        result("Finished chatting.")
        return 0
    say("I'll look at the parser and the failing test.")
    if scenario == "leak":
        say(f"Debug: my key is {secret}")
        print(f"stderr leak {secret}", file=sys.stderr)
    changed, code = fix_parser()
    summary = (f"Fixed the off-by-one in parse_csv_line so the final delimiter is scanned; "
               f"python3 -m pytest -q tests/test_parser.py exited {code}.")
    if scenario == "leak":
        summary += f" The credential was {secret}."
    say(summary)
    result(summary if changed else "No change was needed.", cost=cost)
    return 0


if __name__ == "__main__":
    sys.exit(main())
