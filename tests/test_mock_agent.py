"""Run relay/mock_agent.py directly (no sandbox) against a live loopback hub."""
from datetime import datetime, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import httpx
import pytest
import uvicorn

from relay.api import create_app


ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / "relay" / "mock_agent.py"
OWNER, WORKER = "owner-token-test", "worker-token-test"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def hub(tmp_path):
    port = free_port()
    app = create_app(tmp_path / "hub.sqlite", OWNER, WORKER)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    else:
        raise AssertionError("Hub did not start")
    url = f"http://127.0.0.1:{port}"
    with httpx.Client(base_url=url, trust_env=False, timeout=10) as client:
        yield url, client
    server.should_exit = True
    thread.join(timeout=10)


class RecordingProxy(BaseHTTPRequestHandler):
    """Forwards absolute-form http:// requests, like the sandbox egress proxy."""

    seen = []

    def do_POST(self):
        self.seen.append(self.path)
        assert self.path.startswith("http://127.0.0.1:"), self.path
        body = self.rfile.read(int(self.headers["Content-Length"]))
        headers = {k: v for k, v in self.headers.items() if k.lower() in ("authorization", "content-type")}
        request = urllib.request.Request(self.path, data=body, headers=headers, method="POST")
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with direct.open(request, timeout=10) as response:
                status, payload = response.status, response.read()
        except urllib.error.HTTPError as exc:
            status, payload = exc.code, exc.read()
        self.send_response(status)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture
def proxy():
    RecordingProxy.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), RecordingProxy)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", RecordingProxy.seen
    server.shutdown()


def claim(client, example, key):
    owner = {"Authorization": f"Bearer {OWNER}"}
    task = json.loads((ROOT / "examples" / f"{example}.json").read_text())
    submitted = client.post("/v1/tasks", json=task, headers={**owner, "Idempotency-Key": key}).raise_for_status().json()
    client.post(f"/v1/tasks/{submitted['task_id']}/decisions", headers=owner,
                json={"digest": submitted["digest"], "decision": "approve"}).raise_for_status()
    lease = client.post("/v1/leases/claim", json={"worker_id": "local-mock"},
                        headers={"Authorization": f"Bearer {WORKER}"}).raise_for_status().json()
    assert lease is not None
    return lease


def run_agent(tmp_path, lease, hub_url=None, simulate=None, proxy=None):
    """Write job.json as the supervisor does and run the agent with a clean environment."""
    job = {k: lease[k] for k in ("task_id", "attempt_id", "lease_id", "task", "plan")}
    if lease.get("memory_token"):
        job["hub_url"] = hub_url
    job["simulate"] = simulate
    job_dir = tmp_path / f"job-{lease['attempt_id']}"
    job_dir.mkdir()
    (job_dir / "job.json").write_text(json.dumps(job))
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "RELAY_JOB": str(job_dir / "job.json")}
    if lease.get("memory_token"):
        env["RELAY_LEASE_TOKEN"] = lease["memory_token"]
    if proxy:
        env.update(HTTP_PROXY=proxy, HTTPS_PROXY=proxy, NO_PROXY="")
    done = subprocess.run([sys.executable, "-I", str(AGENT)], env=env, cwd=job_dir,
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    lines = [json.loads(line) for line in done.stdout.splitlines()]
    assert all(isinstance(line, dict) and "type" in line for line in lines)
    return lines


def report(client, lease, line):
    """Turn the agent's terminal line into a lease event and post it, as the supervisor does."""
    event = {"schema_version": 1, "lease_id": lease["lease_id"], "attempt_id": lease["attempt_id"],
             "seq": 1, "sent_at": datetime.now(timezone.utc).isoformat(), "type": "result",
             "result": {"outcome": line["outcome"], "handoff_id": line["handoff_id"]}, "usage": line["usage"]}
    if line.get("evidence"):
        event["progress"] = line["evidence"][:500]
    response = client.post(f"/v1/leases/{lease['lease_id']}/events", json=event,
                           headers={"Authorization": f"Bearer {WORKER}"})
    return response.raise_for_status().json()


def test_no_change_matches_the_python_mock_worker(hub, tmp_path):
    url, client = hub
    lease = claim(client, "task", "mock-agent-plain")
    lines = run_agent(tmp_path, lease)
    assert lines[0]["type"] == "progress"
    result = lines[-1]
    adapter = lease["plan"]["adapter"]
    assert result == {
        "type": "result", "outcome": "no_change",
        "handoff_id": "ho_" + sha256(f"{adapter}:{lease['attempt_id']}".encode()).hexdigest(),
        "usage": {"source": "client_estimate", "input_tokens": 0, "output_tokens": 0, "cost_usd": 0},
    }
    assert report(client, lease, result)["status"] == "review"


def test_diagnose_then_reproduce_through_the_memory_api(hub, tmp_path, proxy):
    url, client = hub
    proxy_url, seen = proxy
    first = claim(client, "diagnose", "mock-agent-diagnose")
    assert first["memory_token"]
    result = run_agent(tmp_path, first, hub_url=url, proxy=proxy_url)[-1]
    assert result["type"] == "result" and result["outcome"] == "report"
    assert result["evidence"] == "Published a provisional parser failure"
    assert seen == [f"{url}/v1/memory/handoffs"], "memory calls must go through HTTP_PROXY"
    report(client, first, result)

    second = claim(client, "reproduce", "mock-agent-reproduce")
    assert second["plan"]["adapter"] != first["plan"]["adapter"]
    again = run_agent(tmp_path, second, hub_url=url)[-1]
    assert again["type"] == "result"
    assert again["handoff_id"] == result["handoff_id"]
    assert "'red,green,'" in again["evidence"] and "observed" in again["evidence"]
    assert report(client, second, again)["events"][0]["result"]["handoff_id"] == result["handoff_id"]


def test_reproduce_without_a_handoff_fails_cleanly(hub, tmp_path):
    url, client = hub
    lease = claim(client, "reproduce", "mock-agent-nothing")
    line = run_agent(tmp_path, lease, hub_url=url)[-1]
    assert line["type"] == "failure"
    assert line["category"] == "adapter_error" and line["retryable"] is False
    assert "No parser handoff" in line["detail"]


def test_simulations(tmp_path):
    lease = {"task_id": "t", "attempt_id": "a1", "lease_id": "l1",
             "task": {"allowed_actions": ["read_inputs"]}, "plan": {"adapter": "codex"}}
    limited = run_agent(tmp_path, lease, simulate={"rate_limited": {"resets_in_seconds": 600}})
    assert len(limited) == 1 and limited[0]["category"] == "rate_limited" and limited[0]["retryable"]
    resets = datetime.fromisoformat(limited[0]["resets_at"])
    assert 590 <= (resets - datetime.now(timezone.utc)).total_seconds() <= 610

    lease["attempt_id"] = "a2"
    started = time.monotonic()
    slept = run_agent(tmp_path, lease, simulate={"sleep_seconds": 1})
    assert time.monotonic() - started >= 1
    assert [line["type"] for line in slept] == ["progress", "progress", "progress", "result"]


def test_steering_messages_written_during_the_run_are_reflected_once(tmp_path):
    job = tmp_path / "job.json"
    job.write_text(json.dumps({"attempt_id": "att1", "plan": {"adapter": "claude-code"}, "task": {},
                               "simulate": {"sleep_seconds": 2}}))
    process = subprocess.Popen([sys.executable, "-I", str(AGENT)], env={"RELAY_JOB": str(job)},
                               stdout=subprocess.PIPE, text=True)
    time.sleep(0.5)
    line = json.dumps({"steering_message_id": "m1", "message": "do not touch tests/"}) + "\n"
    (tmp_path / "steering.jsonl").write_text(line + '{"steering_message_id": "m2", "mess')  # a partial line is skipped
    out, _ = process.communicate(timeout=30)
    records = [json.loads(item) for item in out.splitlines()]
    assert [r["text"] for r in records if r["type"] == "progress"].count("Mock agent received steering: do not touch tests/") == 1
    result = records[-1]
    assert result["type"] == "result" and result["evidence"] == "Steering received: do not touch tests/"
