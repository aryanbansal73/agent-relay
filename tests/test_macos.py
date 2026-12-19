import json
import os
import sys
from time import monotonic

import pytest
from fastapi.testclient import TestClient

from relay import macos, routing, subscription
from relay.api import TASK, create_app, worker_token_for
from relay.subscription import Refused, envelope, parse


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setattr(macos, "probe", lambda _: ("unused", "tested"))
    app = create_app(tmp_path / "hub.sqlite", "owner", "master")
    with TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": "Bearer owner"}) as owner:
        def worker(name):
            token = worker_token_for("master", "mac-cli-" + name)
            return TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": "Bearer " + token})
        yield owner, worker


def test_subscription_roundtrip(hub, monkeypatch):
    owner, worker = hub
    seen = []
    def answer(provider, exe, prompt, renew):
        seen.append((provider, prompt))
        renew()
        return "Synthetic diagnosis", {"source": "provider_reported", "output_tokens": 3}
    monkeypatch.setattr(macos, "invoke", answer)
    a = macos.run(owner, worker("codex"), "codex", "original brief")
    assert a["status"] == "review"
    context = macos.handoff(owner, a["task_id"])
    assert json.loads(context) == {"report": "Synthetic diagnosis"}
    assert json.loads(macos.handoff(owner, a["task_id"], True))["original_task"] == "original brief"
    b = macos.run(owner, worker("claude"), "claude", "review " + context)
    assert b["status"] == "review"
    assert seen == [("codex", "original brief"), ("claude", "review " + context)]


def test_limits_and_pause(hub, monkeypatch):
    owner, worker = hub
    calls = []
    def limited(*args):
        calls.append(1)
        raise Refused("rate_limited")
    monkeypatch.setattr(macos, "invoke", limited)
    owner.post("/v1/control/pause", json={"paused": True}).raise_for_status()
    with pytest.raises(Refused, match="paused"):
        macos.run(owner, worker("claude"), "claude", "hello")
    owner.post("/v1/control/pause", json={"paused": False}).raise_for_status()
    with pytest.raises(Refused, match="rate_limited"):
        macos.run(owner, worker("claude"), "claude", "hello")
    with pytest.raises(Refused, match="cooldown"):
        macos.run(owner, worker("claude"), "claude", "hello")
    assert len(calls) == 1


def test_native_route_cannot_replace_sandbox_or_dollar_budget():
    t = envelope("codex", "hello")
    assert TASK.is_valid(t)
    hb = dict(os="macos", worker_id="mac-cli-codex", projects=["macos-reports"],
              sandbox="none", slots={"total": 1, "busy": 0}, adapters=[
                  dict(state="ready", adapter="chatgpt-cli", account_alias="subscription", egress="native_cli")])
    def route(task, worker=hb):
        return routing.plan(task, [(worker, 1)], [], 1)["worker_id"]
    assert route(t) == "mac-cli-codex"
    assert not route(t, dict(hb, worker_id="another"))
    for change in (dict(inputs=["/etc/hosts"]), dict(classification="local_only"),
                   dict(mode="autonomous"), dict(allowed_actions=["edit_sandbox"]),
                   dict(limits=dict(t["limits"], max_cost_usd=1))):
        assert not TASK.is_valid(t | change)
        assert not route(t | change)
    normal = t | dict(limits={"max_cost_usd": 1, "max_attempts": 1, "wall_seconds": 30})
    assert not route(normal)


def test_native_process_cancellation(tmp_path, monkeypatch):
    fake = tmp_path / "fake"
    pid = tmp_path / "pid"
    fake.write_text(f"#!{sys.executable}\nimport os, time\nopen({str(pid)!r}, 'w').write(str(os.getpid()))\ntime.sleep(30)\n")
    fake.chmod(0o700)
    def stop():
        raise Refused("cancelled")
    start = monotonic()
    with pytest.raises(Refused, match="cancelled"):
        subscription.invoke("codex", str(fake), "no secrets", stop)
    assert monotonic() - start < 10
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)


def test_no_api_credentials_or_tool_use(monkeypatch):
    for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CODEX_HOME"):
        monkeypatch.setenv(key, "sensitive")
    assert "sensitive" not in subscription.environment().values()
    assert "--safe-mode" in subscription.flags("claude")
    assert "--ignore-user-config" in subscription.flags("codex")
    with pytest.raises(Refused, match="rate_limited"):
        parse("claude", json.dumps({"is_error": True, "result": "You've hit your session limit"}), 1)
    bad = '{"type":"item.completed","item":{"type":"command_execution"}}\n{"type":"turn.completed"}'
    with pytest.raises(Refused, match="sandbox_violation"):
        parse("codex", bad, 0)


def test_changed_lease_is_never_sent(hub, monkeypatch):
    owner, worker = hub
    original = macos.post
    def replaced(client, path, data):
        response = original(client, path, data)
        if path == "/v1/leases/claim":
            response["task"]["objective"] = "different"
        return response
    monkeypatch.setattr(macos, "post", replaced)
    monkeypatch.setattr(macos, "invoke", lambda *args: pytest.fail("unexpected submission"))
    with pytest.raises(Refused, match="Unexpected lease"):
        macos.run(owner, worker("codex"), "codex", "local-only approval")


def test_parser_verifier_does_not_run_unrecognized_code():
    from relay.mac_check import verify
    with pytest.raises(ValueError, match="No supported"):
        verify("for i in range(len(line)): print('untrusted')")


def test_claude_output_and_missing_login():
    body = {"is_error": False, "result": "hello", "usage": {"output_tokens": 1}}
    text, usage = parse("claude", json.dumps(body), 0)
    assert text == "hello" and usage["output_tokens"] == 1
    with pytest.raises(Refused, match="auth_failed"):
        parse("claude", '{"is_error":true,"result":"Not logged in"}', 1)
