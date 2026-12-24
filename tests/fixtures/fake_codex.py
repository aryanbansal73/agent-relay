#!/usr/bin/env -S python3 -I
"""A fake Codex CLI for the end-to-end tests. It is not a model.

It accepts only `codex exec --json ... -o FILE PROMPT` as the worker runs it
(docs/worker-protocol.md, "Codex"), prints `--json` events shaped like
`codex exec`'s, writes its last message to the `-o` file, and behaves
according to `[scenario:NAME]` tags in the prompt:

- `review` (default): inspect the last commit in /work (git log and diff),
  run the scoped tests, and report a review. It does not judge code like a
  model does: it checks that the commit touches the planted off-by-one line
  and that the tests pass.
- `memory-probe`: with the lease's memory token, search memory and read the
  artifact named by `[digest:...]`, and report the HTTP statuses.

Standard library only. Runs inside the sandbox as the agent user.
"""

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

# The job runs in its work directory: /work on Linux, a host path on macOS (no mount namespace).
WORK = os.getcwd()

VERSION = "0.80.0"
# Inside the macOS worker sandbox Codex cannot start its own, so the worker turns it off there only.
SANDBOX_MODE = "danger-full-access" if sys.platform == "darwin" else "workspace-write"
EXPECTED = ["exec", "--json", "--sandbox", SANDBOX_MODE, "--ephemeral", "--skip-git-repo-check", "-o", None, None]

LOGIN_FLAGS = ["-c", "analytics.enabled=false", "-c", 'otel.metrics_exporter="none"', "-c", "check_for_update_on_startup=false",
               "-c", 'cli_auth_credentials_store="file"', "--disable", "apps",
               "--disable", "plugins"]


def emit(record):
    sys.stdout.write(json.dumps(record) + "\n")
    sys.stdout.flush()


def command(argv, item_id):
    run = subprocess.run(argv, cwd=WORK, capture_output=True, text=True, timeout=120,
                         env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
    emit({"type": "item.completed", "item": {
        "id": item_id, "type": "command_execution", "command": " ".join(argv),
        "aggregated_output": (run.stdout + run.stderr)[:2000], "exit_code": run.returncode, "status": "completed"}})
    return run


def review():
    git = ["git", "-c", "safe.directory=*", "--no-pager"]
    log = command(git + ["log", "--oneline", "-2"], "item_1")
    diff = command(git + ["diff", "HEAD~1", "HEAD", "--", "src/parser.py"], "item_2")
    tests = command(["python3", "-m", "pytest", "-q", "tests/test_parser.py"], "item_3")
    removed = [line for line in diff.stdout.splitlines() if line.startswith("-") and "range(len(line) - 1)" in line]
    findings = []
    findings.append("The last commit changes the loop bound in parse_csv_line."
                    if removed else "The last commit does not touch the planted loop bound.")
    findings.append("The scoped tests pass." if tests.returncode == 0 else
                    f"The scoped tests fail (exit {tests.returncode}).")
    verdict = "approve" if removed and tests.returncode == 0 else "request_changes"
    head = log.stdout.splitlines()[0] if log.stdout else "unknown"
    return f"Review of {head}: {verdict}. " + " ".join(findings)


def memory_probe(tags):
    job = json.load(open(os.environ["RELAY_JOB"]))
    hub = job.get("hub_url", "")
    token = os.environ.get("RELAY_LEASE_TOKEN", "")
    proxy = os.environ.get("HTTP_PROXY", "")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy}))
    out = {"project": job["task"]["project"], "has_token": bool(token), "has_hub": bool(hub)}

    def call(tool, payload):
        request = urllib.request.Request(
            f"{hub}/v1/memory/{tool}", data=json.dumps(payload).encode(), method="POST",
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        try:
            with opener.open(request, timeout=10) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode()
        except OSError as exc:
            return 0, str(exc)

    status, body = call("search", {"query": "parser"})
    found = json.loads(body) if status == 200 else []
    out["search"] = [status, [item.get("handoff_id") for item in found]]
    if "digest" in tags:
        out["artifact"] = list(call("artifact", {"digest": tags["digest"]}))
    return "memory-probe " + json.dumps(out, sort_keys=True)


def main():
    args = sys.argv[1:]
    # The lease may add -c model_reasoning_effort="LEVEL" and -m NAME before the prompt (ADR 0006).
    while len(args) > len(EXPECTED) and args[-3] in ("-c", "-m"):
        if args[-3] == "-c" and not re.fullmatch(r'model_reasoning_effort="(low|medium|high|xhigh)"', args[-2]):
            break
        del args[-3:-1]
    if args == ["--version"]:
        print(f"codex-cli {VERSION}")
        return 0
    auth = os.path.join(os.environ.get("CODEX_HOME", ""), "auth.json")
    if args[:3] == ["-c", 'cli_auth_credentials_store="file"', "login"]:  # the owner's sign-in
        if args[3:] != ["--device-auth"] or os.path.exists(auth) or "OPENAI_API_KEY" in os.environ:
            return 1
        account = sys.stdin.readline().strip()
        if not account:  # cancelled in the browser
            return 1
        with open(auth, "w") as stream:
            json.dump({"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "last_refresh": "2026-12-24T00:00:00Z", "tokens": {
                "id_token": "id-" + account, "access_token": "at-" + account, "refresh_token": "rt-" + account,
                "account_id": "acc-" + account}}, stream)
        return 0
    login = json.load(open(auth)) if os.path.isfile(auth) else None
    if login and args[8:8 + len(LOGIN_FLAGS)] != LOGIN_FLAGS:
        emit({"type": "error", "message": f"fake codex: unexpected sign-in flags {args!r}"})
        return 1
    if login:
        args = args[:8] + args[8 + len(LOGIN_FLAGS):]
    if len(args) != len(EXPECTED) or any(w is not None and a != w for a, w in zip(args, EXPECTED)):
        emit({"type": "error", "message": f"fake codex: unexpected invocation {args!r}"})
        return 1
    last_message, prompt = args[7], args[8]
    tags = dict(re.findall(r"\[([a-z][a-z-]*):([^\]]*)\]", prompt))
    emit({"type": "thread.started", "thread_id": "fake-thread-0001"})
    emit({"type": "turn.started"})
    if login:  # renew the tokens, as the real CLI does while it runs
        login["tokens"]["refresh_token"] = login["tokens"]["refresh_token"] + "-renewed"
        with open(auth, "w") as stream:
            json.dump(login, stream)
    elif not os.environ.get("OPENAI_API_KEY"):
        emit({"type": "turn.failed", "error": {"message": "401 Unauthorized: invalid api key"}})
        return 1
    scenario = tags.get("scenario", "review")
    time.sleep(int(tags.get("seconds", "0")))
    text = memory_probe(tags) if scenario == "memory-probe" else review()
    emit({"type": "item.completed", "item": {"id": "item_9", "type": "agent_message", "text": text}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 2048, "cached_input_tokens": 0, "output_tokens": 256}})
    with open(last_message, "w") as stream:
        stream.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
