"""Phase 4 end to end: the real hub (owner app, worker listener, hub CA) and the real relay-worker binary.

Until now each half of phase 4 was tested against an emulation of the other. Here the hub runs
in this process exactly as `python -m relay serve --worker-listen` runs it (the owner app under
uvicorn plus relay.gateway in front of relay.device_api.create_worker_app), with a hub clock the
tests can move, and the owner commands go through the real CLI (`python -m relay pair`,
`devices approve`, `devices revoke`, `reconcile`). The worker is the real binary in the real
sandbox with the mock adapter: it enrolls with a pairing code, then talks mutual TLS only.

Skips like tests/test_rust_worker.py when cargo or user namespaces are unavailable.
"""

import hashlib
import json
import os
import re
import signal
import ssl
import subprocess
import sys
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path

import httpx
import pytest
import uvicorn

import rust_e2e as e2e
from relay import ca as relay_ca, db as dbs
from relay.api import create_app
from relay.device_api import create_worker_app
from relay.gateway import ThreadedGateway, server_context
from rust_e2e import Hub, Worker, mock, task

pytestmark = pytest.mark.skipif(not sys.platform.startswith(("linux", "darwin")), reason="the worker sandbox needs Linux or macOS")

# macOS has no mount namespace: the agent runs the host copy of the mock agent.
MOCK_AGENT = (str(Path(__file__).resolve().parents[1] / "relay" / "mock_agent.py") if sys.platform == "darwin"
              else "/opt/relay/relay/mock_agent.py")
USAGE = {"source": "client_estimate", "cost_usd": 0}


@pytest.fixture(scope="module")
def base_dir():
    import tempfile
    path = Path(tempfile.mkdtemp(prefix="relay-p4-"))
    path.chmod(0o755)
    yield path
    subprocess.run(["chmod", "-R", "u+rwX", str(path)], capture_output=True)
    subprocess.run(["rm", "-rf", str(path)], capture_output=True)


@pytest.fixture(scope="module")
def relay_worker(base_dir):
    binary, reason = e2e.build_worker(base_dir)
    if binary is None:
        pytest.skip(reason)
    return binary


@pytest.fixture(scope="module")
def fixture_repo(base_dir):
    path = base_dir / "fixture-repo"
    return path, e2e.fixture_repo(path)


class Clock:
    """Real time plus an offset the tests move forward to expire leases without waiting."""

    def __init__(self):
        self.offset = 0.0

    def __call__(self):
        return time.time() + self.offset

    def advance(self, seconds):
        self.offset += seconds


class TlsHub(Hub):
    """rust_e2e.Hub plus the mutual TLS worker listener, a movable clock and the owner CLI."""

    def start(self):
        self.clock = getattr(self, "clock", None) or Clock()
        app = create_app(self.state / "hub.sqlite", self.tokens["owner"], self.tokens["worker"], clock=self.clock)
        self.ctx = app.state.hub
        self.ca = self.ctx.devices.ca
        self.gateway = ThreadedGateway(create_worker_app(self.ctx), server_context(self.ca, ["127.0.0.1"]),
                                       port=getattr(self, "tls_port", 0))
        self.gateway.__enter__()
        self.tls_port = self.gateway.port
        self.worker_url = self.ctx.worker_url = f"https://127.0.0.1:{self.tls_port}"
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning", lifespan="on")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 15
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("hub did not start")
            time.sleep(0.02)

    def stop(self):
        self.gateway.__exit__(None, None, None)
        super().stop()

    def cli(self, *args, check=True):
        """`python -m relay ...` against this hub, as the owner would run it. Returns (stdout JSON, stderr)."""
        out = subprocess.run([sys.executable, "-m", "relay", "--port", str(self.port), "--state", str(self.state),
                              *args], cwd=e2e.ROOT, capture_output=True, text=True, timeout=60)
        if check:
            assert out.returncode == 0, f"relay {' '.join(args)}: {out.stderr}"
        return (json.loads(out.stdout) if out.stdout.strip() else None), out.stderr

    def heartbeats(self):
        """The latest heartbeat of every worker, as the hub stored them."""
        with closing(dbs.connect(self.state / "hub.sqlite")) as db:
            return {json.loads(h)["worker_id"]: json.loads(h) for (h,) in db.execute("SELECT heartbeat FROM workers")}


class DeviceWorker(Worker):
    """A relay-worker that reaches the hub over mutual TLS with its own device certificate."""

    def __init__(self, binary, hub, root, *, worker_id="desktop-a", projects, adapters, keep_jobs=False,
                 tools=("git", "python")):
        self.binary, self.hub, self.worker_id = binary, hub, worker_id
        self.state_dir = root / f"state-{worker_id}"
        self.config_path = root / f"{worker_id}.json"
        self.env, self.wrap = None, []
        self.config = {
            "worker_id": worker_id, "hub_url": hub.worker_url, "state_dir": str(self.state_dir), "slots": 1,
            "tools": list(tools), "projects": {name: {"checkout": str(path)} for name, path in projects.items()},
            "adapters": adapters, "keep_jobs": keep_jobs,
        }
        self.write()

    @property
    def identity(self):
        return self.state_dir / "identity"

    def enroll(self, hub, *, wait=60):
        """relay pair, relay-worker enroll, relay devices approve. Returns the device fingerprint."""
        paired, hint = hub.cli("pair", self.worker_id)
        assert paired["worker_id"] == self.worker_id and paired["worker_url"] == hub.worker_url
        assert paired["hub_fingerprint"] == hub.ca.hub_fingerprint
        assert "relay-worker enroll" in hint
        process = subprocess.Popen(
            [str(self.binary), "enroll", "--config", str(self.config_path), "--code", paired["code"],
             "--hub-fingerprint", paired["hub_fingerprint"], "--wait-seconds", str(wait)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            assert e2e.wait_for(lambda: hub.cli("devices")[0]["enrollments"], timeout=30), "no enrollment arrived"
            pending = hub.cli("devices")[0]["enrollments"]
            assert [p["worker_id"] for p in pending] == [self.worker_id]
            enrollment = pending[0]
            hub.cli("devices", "approve", enrollment["enrollment_id"], enrollment["device_fingerprint"])
            out, err = process.communicate(timeout=60)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
        assert process.returncode == 0, err
        # The worker printed the same fingerprint the owner approved, and never the code or the key.
        assert enrollment["device_fingerprint"] in out
        assert paired["code"] not in out + err
        assert "PRIVATE KEY" not in out + err
        return enrollment["device_fingerprint"]

    def raw_client(self, hub):
        """An httpx client holding this worker's own certificate, for what the worker binary never does."""
        context = ssl.create_default_context(cafile=str(self.identity / "ca.pem"))
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(self.identity / "cert.pem", self.identity / "key.pem")
        return httpx.Client(base_url=hub.worker_url, verify=context, trust_env=False, timeout=10)

    def cert_serial(self):
        text = subprocess.run(["/usr/bin/openssl", "x509", "-in", str(self.identity / "cert.pem"), "-noout",
                               "-serial"], capture_output=True, text=True, check=True).stdout
        return text.strip().split("=")[1].lower().zfill(32)

    def key_digest(self):
        return hashlib.sha256((self.identity / "key.pem").read_bytes()).hexdigest()


@pytest.fixture
def world(base_dir, relay_worker):
    root = e2e.mkdir(base_dir / uuid.uuid4().hex[:12])
    hub = TlsHub(root / "hub")
    yield root, hub
    hub.close()
    for pid, _ in e2e.processes_with(MOCK_AGENT):  # a failed test must not leave agents behind
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def enrolled(world, relay_worker, fixture_repo, worker_id="desktop-a", adapters=None, projects=None, **kwargs):
    root, hub = world
    repo, _ = fixture_repo
    worker = DeviceWorker(relay_worker, hub, root, worker_id=worker_id,
                          projects=projects or {"parser-demo": repo},
                          adapters=adapters or [mock("claude-code")], **kwargs)
    worker.enroll(hub)
    return worker


def result_event(current):
    terminal = [e for e in current["events"] if e["type"] in ("result", "failure")]
    assert len(terminal) == 1, current["events"]
    return terminal[0]


def running(hub, task_id, timeout=40):
    assert e2e.wait_for(lambda: len(hub.plan(task_id)["events"]) >= 1, timeout=timeout), "the job never started"
    assert hub.plan(task_id)["status"] == "running"


# 1. Enrollment, approval, heartbeat and a task over mutual TLS.


def test_pair_enroll_approve_then_heartbeat_and_run_a_task_over_mutual_tls(world, relay_worker, fixture_repo):
    root, hub = world
    _, head = fixture_repo
    worker = enrolled(world, relay_worker, fixture_repo)
    listed = hub.cli("devices")[0]
    assert [(d["worker_id"], d["state"]) for d in listed["devices"]] == [("desktop-a", "active")]
    assert listed["enrollments"] == []
    identity = oct(worker.identity.stat().st_mode & 0o777), oct((worker.identity / "key.pem").stat().st_mode & 0o777)
    assert identity == ("0o700", "0o600")

    # The worker holds no token: its heartbeat only works with the device certificate.
    assert worker.heartbeat() == {"accepted": True, "limits": []}
    assert "desktop-a" in hub.heartbeats()
    device = hub.cli("devices")[0]["devices"][0]
    assert device["last_seen"] and device["cert_expires_at"]

    current = hub.submit(task(base_commit=head), "p4-review")
    assert current["status"] == "awaiting_approval" and current["plan"]["worker_id"] == "desktop-a"
    assert worker.run_once() is None  # nothing is claimable before approval
    hub.approve(current)
    out = worker.run_once()
    assert out["terminal"]["type"] == "result" and not out["stopped_by_hub"]
    done = hub.plan(current["task_id"])
    assert done["status"] == "review" and done["attempts"] == 1
    assert result_event(done)["result"]["handoff_id"] == e2e.handoff_id("claude-code", out["attempt_id"])
    # The lease was recorded against this device by the worker listener.
    with closing(dbs.connect(str(hub.state / "hub.sqlite") + ".devices.sqlite")) as db:
        assert db.execute("SELECT worker_id FROM device_leases WHERE lease_id = ?",
                          (out["lease_id"],)).fetchone()[0] == "desktop-a"


def test_the_owner_listener_does_not_accept_the_enrolled_device_or_a_wrong_pin(world, relay_worker, fixture_repo):
    root, hub = world
    worker = enrolled(world, relay_worker, fixture_repo)
    # A second worker with a wrong fingerprint never gets a certificate, and leaves nothing pending.
    other = DeviceWorker(relay_worker, hub, root, worker_id="laptop-b", projects={"parser-demo": fixture_repo[0]},
                         adapters=[mock("claude-code")])
    paired, _ = hub.cli("pair", "laptop-b")
    wrong = "sha256:" + "00" * 32
    out = subprocess.run([str(relay_worker), "enroll", "--config", str(other.config_path), "--code", paired["code"],
                          "--hub-fingerprint", wrong, "--wait-seconds", "5"], capture_output=True, text=True,
                         timeout=60)
    assert out.returncode == 1 and paired["code"] not in out.stdout + out.stderr
    assert hub.cli("devices")[0]["enrollments"] == []
    assert not (other.identity / "cert.pem").exists()
    # The enrolled worker id cannot be driven with the shared token on the owner listener.
    token = e2e.worker_token_for(hub.tokens["worker"], "desktop-a")
    response = httpx.post(f"{hub.url}/v1/leases/claim", json={"worker_id": "desktop-a"}, trust_env=False,
                          headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 403 and "enrolled device" in response.text
    assert worker.heartbeat()["accepted"]


def test_a_handoff_task_publishes_through_the_memory_forwarder_over_mutual_tls(world, relay_worker):
    root, hub = world
    if not e2e.has_commit(e2e.ROOT, e2e.HANDOFF_COMMIT):
        pytest.skip("this checkout lacks the handoff revision; fetch full history")
    worker = enrolled(world, relay_worker, (e2e.ROOT, None), projects={"parser-demo": e2e.ROOT},
                      adapters=[mock("claude-code"), mock("codex")])
    worker.heartbeat()
    body = json.loads((e2e.ROOT / "examples" / "diagnose.json").read_text())
    current = hub.approve(hub.submit(body, "p4-diagnose"))
    out = worker.run_once()
    assert out["terminal"]["type"] == "result", worker.last_stderr
    done = hub.plan(current["task_id"])
    assert done["status"] == "review" and result_event(done)["result"]["outcome"] == "report"
    published = hub.cli("reconcile", current["task_id"], check=False)
    assert published[0] is None  # not uncertain: the attempt finished
    assert hub.ctx.memory.by_attempt("parser-demo", out["attempt_id"]), "the handoff reached project memory"


# 2. Unplug mid-task.


def test_killing_the_worker_mid_task_expires_the_lease_and_a_safe_task_is_reassigned(world, relay_worker,
                                                                                    fixture_repo):
    root, hub = world
    _, head = fixture_repo
    worker = enrolled(world, relay_worker, fixture_repo,
                      adapters=[mock("claude-code", simulate={"sleep_seconds": 120})])
    worker.heartbeat()
    current = hub.approve(hub.submit(task(base_commit=head, limits={"wall_seconds": 300}), "p4-unplug"))
    process = worker.popen("run-once")
    running(hub, current["task_id"])
    first_attempt = hub.plan(current["task_id"])["events"][0]["attempt_id"]
    old_lease = hub.plan(current["task_id"])["events"][0]["lease_id"]
    process.kill()  # the plug is pulled: no goodbye, no terminal event
    process.communicate(timeout=30)
    assert e2e.wait_for(lambda: e2e.processes_with(MOCK_AGENT) == [], timeout=15), \
        "the sandbox outlived the killed supervisor"

    # Within the lease the hub still believes it is running.
    assert hub.plan(current["task_id"])["status"] == "running"
    hub.clock.advance(120)  # past the 60 second lease
    # The same worker comes back with a fixed configuration and a fresh heartbeat.
    worker.configure(adapters=[mock("claude-code")])
    assert worker.heartbeat()["accepted"]
    back = hub.plan(current["task_id"])
    # Safe actions, attempts left, identical plan: back to queued with the approval kept.
    assert back["status"] == "queued" and back["plan"]["worker_id"] == "desktop-a", back
    assert back["digest"] == current["digest"] and back["attempts"] == 1

    # The lost attempt cannot report late, even with the right certificate.
    with worker.raw_client(hub) as client:
        late = client.post(f"/v1/leases/{old_lease}/events", json={
            "schema_version": 1, "lease_id": old_lease, "attempt_id": first_attempt, "seq": 99,
            "sent_at": "2026-12-19T00:00:00Z", "type": "result",
            "result": {"outcome": "no_change", "handoff_id": "ho_late"}, "usage": USAGE})
    assert late.status_code in (403, 409), late.text
    assert hub.plan(current["task_id"])["status"] == "queued"

    out = worker.run_once()
    assert out["terminal"]["type"] == "result" and out["attempt_id"] != first_attempt
    done = hub.plan(current["task_id"])
    assert done["status"] == "review" and done["attempts"] == 2


def test_killing_the_worker_during_a_memory_writing_task_makes_it_uncertain_until_the_owner_reconciles(
        world, relay_worker):
    root, hub = world
    if not e2e.has_commit(e2e.ROOT, e2e.HANDOFF_COMMIT):
        pytest.skip("this checkout lacks the handoff revision; fetch full history")
    worker = enrolled(world, relay_worker, (e2e.ROOT, None), projects={"parser-demo": e2e.ROOT},
                      adapters=[mock("claude-code", simulate={"sleep_seconds": 120})])
    worker.heartbeat()
    body = json.loads((e2e.ROOT / "examples" / "diagnose.json").read_text())
    current = hub.approve(hub.submit(body, "p4-uncertain"))
    process = worker.popen("run-once")
    running(hub, current["task_id"])
    process.kill()
    process.communicate(timeout=30)
    hub.clock.advance(120)
    worker.configure(adapters=[mock("claude-code")])
    worker.heartbeat()
    # propose_handoff may have written project memory: never retried automatically.
    uncertain = hub.plan(current["task_id"])
    assert uncertain["status"] == "uncertain", uncertain
    assert worker.run_once() is None
    view, _ = hub.cli("reconcile", current["task_id"])
    assert view["status"] == "uncertain" and view["handoffs"] == []
    stale = hub.cli("reconcile", current["task_id"], "sha256:stale", "retry", check=False)
    assert stale[0] is None
    hub.cli("reconcile", current["task_id"], view["digest"], "retry")
    retried = hub.plan(current["task_id"])
    assert retried["status"] in ("queued", "awaiting_approval") and retried["plan"]["worker_id"] == "desktop-a"
    if retried["status"] == "awaiting_approval":
        hub.approve(retried)
    out = worker.run_once()
    assert out["terminal"]["type"] == "result", worker.last_stderr
    assert hub.plan(current["task_id"])["status"] == "review"


# 3. Revocation mid-task.


def test_revoking_the_device_mid_task_stops_the_sandbox_and_refuses_the_worker(world, relay_worker, fixture_repo):
    root, hub = world
    _, head = fixture_repo
    worker = enrolled(world, relay_worker, fixture_repo,
                      adapters=[mock("claude-code", simulate={"sleep_seconds": 120})])
    worker.heartbeat()
    current = hub.approve(hub.submit(task(base_commit=head, limits={"wall_seconds": 300}), "p4-revoke"))
    process = worker.popen("run-once")
    running(hub, current["task_id"])
    assert e2e.processes_with(MOCK_AGENT), "the agent should be running"
    revoked, _ = hub.cli("devices", "revoke", "desktop-a")
    assert revoked["state"] == "revoked" and revoked["expired_leases"] == [current["task_id"]]

    revoked_at = time.monotonic()
    out, err = process.communicate(timeout=60)  # its next lease renewal or progress event is refused
    assert process.returncode == 0, err
    # Regression: a 403 from the hub used to be retried until the local lease timer (60 s) ran out.
    assert time.monotonic() - revoked_at < 30, "the worker kept running after the hub refused it"
    report = json.loads(out)
    assert report["stopped_by_hub"] is True and report["terminal"] is None
    assert e2e.wait_for(lambda: e2e.processes_with(MOCK_AGENT) == [], timeout=10)
    after = hub.plan(current["task_id"])
    assert {e["type"] for e in after["events"]} == {"progress"}  # nothing was accepted after the revocation
    assert after["status"] in ("queued", "awaiting_approval") and after["plan"]["worker_id"] != "desktop-a"
    assert after["attempts"] == 1

    # Every further request with the old certificate is refused: heartbeat, claim, raw requests.
    heartbeat = worker.popen("heartbeat")
    _, err = heartbeat.communicate(timeout=60)
    assert heartbeat.returncode != 0 and "403" in err
    assert "desktop-a" not in hub.heartbeats()  # it is no longer routed to
    claim = worker.popen("run-once")
    _, err = claim.communicate(timeout=60)
    assert claim.returncode != 0
    with worker.raw_client(hub) as client:
        assert client.post("/v1/leases/claim", json={"worker_id": "desktop-a"}).status_code == 403
    listed = hub.cli("devices")[0]["devices"][0]
    assert listed["state"] == "revoked" and listed["active_certificates"] == []
    # A revoked device is not planned for any more.
    replanned = hub.submit(task(base_commit=head, objective="After the revocation"), "p4-after-revoke")
    assert replanned["plan"]["worker_id"] != "desktop-a"


# 4. Certificate renewal.


def test_the_worker_renews_a_short_lived_certificate_and_keeps_working(world, relay_worker, fixture_repo,
                                                                         monkeypatch):
    root, hub = world
    _, head = fixture_repo
    lifetime = 16
    monkeypatch.setattr(relay_ca, "DEVICE_SECONDS", lifetime)  # test-only; the default stays 24 hours
    started = time.monotonic()
    worker = enrolled(world, relay_worker, fixture_repo)
    first_serial, first_key = worker.cert_serial(), worker.key_digest()
    seen = {first_serial}
    # The certificate is backdated by 5 minutes, so it is already past two thirds of its life: the
    # first heartbeat renews it, and each later one renews again. Keep going past the first expiry.
    while time.monotonic() - started < lifetime + 6:
        assert worker.heartbeat()["accepted"]
        seen.add(worker.cert_serial())
        time.sleep(4)
    assert len(seen) >= 3, seen
    assert worker.key_digest() != first_key  # a renewal makes a new key
    assert not (worker.identity / "key.pem.next").exists() and not (worker.identity / "cert.pem.next").exists()
    assert oct((worker.identity / "key.pem").stat().st_mode & 0o777) == "0o600"
    device = hub.cli("devices")[0]["devices"][0]
    assert device["state"] == "active" and len(device["active_certificates"]) >= 1
    assert device["active_certificates"][-1]["serial"] == worker.cert_serial()
    # The original certificate has expired by now; the renewed one carries a task to review.
    original = hub.ctx.devices._db.execute("SELECT not_after FROM certs WHERE serial = ?", (first_serial,)).fetchone()
    assert original[0] < hub.clock()
    current = hub.approve(hub.submit(task(base_commit=head), "p4-renewed"))
    out = worker.run_once()
    assert out["terminal"]["type"] == "result", worker.last_stderr
    assert hub.plan(current["task_id"])["status"] == "review"


# 5. Two enrolled workers.


def test_two_enrolled_workers_with_different_account_aliases_stay_apart(world, relay_worker, fixture_repo):
    root, hub = world
    repo, head = fixture_repo
    a = enrolled(world, relay_worker, fixture_repo, worker_id="desktop-a", projects={"parser-demo": repo},
                 adapters=[mock("claude-code", account_alias="alice-claude")])
    b = enrolled(world, relay_worker, fixture_repo, worker_id="laptop-b", projects={"b09-demo": repo},
                 adapters=[mock("claude-code", account_alias="bob-claude")])
    a.heartbeat()
    b.heartbeat()
    beats = hub.heartbeats()
    aliases = {w: [x["account_alias"] for x in beats[w]["adapters"]] for w in ("desktop-a", "laptop-b")}
    assert aliases == {"desktop-a": ["alice-claude"], "laptop-b": ["bob-claude"]}
    assert (beats["desktop-a"]["projects"], beats["laptop-b"]["projects"]) == (["parser-demo"], ["b09-demo"])

    first = hub.submit(task(base_commit=head), "p4-for-a")
    second = hub.submit(task(base_commit=head, project="b09-demo"), "p4-for-b")
    assert (first["plan"]["worker_id"], second["plan"]["worker_id"]) == ("desktop-a", "laptop-b")
    hub.approve(first)
    hub.approve(second)

    # A's certificate cannot claim, report or upload for B, nor send B's heartbeat.
    with a.raw_client(hub) as client:
        assert client.post("/v1/leases/claim", json={"worker_id": "laptop-b"}).status_code == 403
        forged = dict(beats["laptop-b"], sent_at="2026-12-19T00:00:00Z")
        assert client.post("/v1/workers/heartbeat", json=forged).status_code == 403
    with b.raw_client(hub) as client:
        lease_b = client.post("/v1/leases/claim", json={"worker_id": "laptop-b"}).json()
    assert lease_b["task_id"] == second["task_id"]
    with a.raw_client(hub) as client:
        event = {"schema_version": 1, "lease_id": lease_b["lease_id"], "attempt_id": lease_b["attempt_id"], "seq": 1,
                 "sent_at": "2026-12-19T00:00:00Z", "type": "result",
                 "result": {"outcome": "no_change", "handoff_id": "ho_x"}, "usage": USAGE}
        assert client.post(f"/v1/leases/{lease_b['lease_id']}/events", json=event).status_code == 403
        upload = client.post(f"/v1/leases/{lease_b['lease_id']}/artifacts", json={"kind": "patch", "content": "x"})
        assert upload.status_code == 403
    assert hub.plan(second["task_id"])["status"] == "running" and hub.plan(second["task_id"])["events"] == []

    # A's own worker runs only A's task. B's lease is still held, so it is not handed out twice.
    out = a.run_once()
    assert out["terminal"]["type"] == "result"
    assert hub.plan(first["task_id"])["status"] == "review"
    assert hub.plan(first["task_id"])["plan"]["worker_id"] == "desktop-a"
    assert a.run_once() is None
    assert b.run_once() is None  # its one task is already leased
    # B finishes its lease with its own certificate.
    with b.raw_client(hub) as client:
        event["type"] = "result"
        ok = client.post(f"/v1/leases/{lease_b['lease_id']}/events", json=event)
    assert ok.status_code == 200, ok.text
    assert hub.plan(second["task_id"])["status"] == "review"

    # A's certificate and key under B's name are refused by the worker before it sends anything.
    stolen = DeviceWorker(relay_worker, hub, root, worker_id="laptop-c", projects={"parser-demo": repo},
                          adapters=[mock("claude-code")])
    (stolen.state_dir).mkdir(parents=True)
    subprocess.run(["cp", "-a", str(a.identity), str(stolen.identity)], check=True)
    result = stolen.popen("heartbeat")
    _, err = result.communicate(timeout=60)
    assert result.returncode != 0 and "laptop-c" in err
    assert "laptop-c" not in hub.heartbeats()


# 6. Two devices, each signed in to the same Claude plan with its own subscription token.


def subscription_claude(base_dir, root, machine, alias="aryan-claude"):
    """A fake Claude Code signed in with a subscription token that only this machine holds."""
    binary = e2e.install_fake("claude", base_dir / "bin")
    secret = f"sk-ant-oat01-relaytest-{machine}-" + uuid.uuid4().hex
    token = e2e.secret_file(root / "creds" / machine / "claude.token", secret)
    return {"adapter": "claude-code", "kind": "claude-code", "account_alias": alias, "binary": str(binary),
            "tested_versions": ["2.1.12"], "egress": ["api.anthropic.com:443"],
            "credential": {"env": "CLAUDE_CODE_OAUTH_TOKEN", "file": str(token)}}, secret


def test_two_devices_on_one_claude_plan_share_one_account_and_split_the_work(world, relay_worker, base_dir, fixture_repo):
    root, hub = world
    repo, head = fixture_repo
    claude_a, secret_a = subscription_claude(base_dir, root, "desktop-a")
    claude_b, secret_b = subscription_claude(base_dir, root, "laptop-b")
    a = enrolled(world, relay_worker, fixture_repo, worker_id="desktop-a", adapters=[claude_a])
    b = enrolled(world, relay_worker, fixture_repo, worker_id="laptop-b", adapters=[claude_b])
    a.heartbeat()
    b.heartbeat()
    beats = hub.heartbeats()
    for machine in ("desktop-a", "laptop-b"):
        (adapter,) = beats[machine]["adapters"]
        assert (adapter["login"], adapter["account_alias"], adapter["state"]) == ("subscription", "aryan-claude", "ready")

    # The hub sees one account on two machines, and nothing of either token.
    (account,) = hub.owner.get("/v1/accounts").json()
    assert (account["account_alias"], account["state"], sorted(account["machines"])) == \
        ("aryan-claude", "ok", ["desktop-a", "laptop-b"])

    # Two tasks go to two machines: the second goes to the machine that is not busy.
    first = hub.approve(hub.submit(task(base_commit=head, allowed_adapters=["claude-code"]), "two-dev-1"))
    second = hub.approve(hub.submit(task(base_commit=head, allowed_adapters=["claude-code"]), "two-dev-2"))
    placed = {hub.plan(t["task_id"])["plan"]["worker_id"]: t["task_id"] for t in (first, second)}
    assert sorted(placed) == ["desktop-a", "laptop-b"]

    for worker in (a, b):
        out = worker.run_once()
        assert out["terminal"]["type"] == "result", worker.last_stderr
    for machine, task_id in placed.items():
        done = hub.plan(task_id)
        assert done["status"] == "review", done["events"]
        assert result_event(done)["usage"]["output_tokens"] > 0

    (account,) = hub.owner.get("/v1/accounts").json()
    assert account["runs_5h"] == 2 and account["tokens_5h"] > 0 and account["state"] == "ok"
    for secret in (secret_a, secret_b):
        assert secret.encode() not in hub.raw_state()

# Two devices, each signed in to its own plan with OAuth. No API key and no hub token anywhere.


def sign_in(worker, adapter, typed, *extra):
    env = dict(os.environ, ANTHROPIC_API_KEY="sk-ant-api-not-this", OPENAI_API_KEY="sk-not-this")
    return subprocess.run([str(worker.binary), "login", "--config", str(worker.config_path), "--adapter", adapter, *extra],
                          input=typed + "\n", capture_output=True, text=True, timeout=60, env=env)


def sign_ins(worker):
    out = subprocess.run([str(worker.binary), "login", "--config", str(worker.config_path), "--status"],
                         capture_output=True, text=True, timeout=60)
    return out.returncode, out.stdout


def test_two_devices_signed_in_with_oauth_work_at_the_same_time(world, relay_worker, base_dir, fixture_repo):
    root, hub = world
    _, head = fixture_repo
    creds = {name: root / name / "creds" for name in ("desktop-a", "laptop-b")}
    claude = {"adapter": "claude-code", "kind": "claude-code", "account_alias": "claude-plan",
              "binary": str(e2e.install_fake("claude", base_dir / "bin")), "tested_versions": ["2.1.12"],
              "egress": ["api.anthropic.com:443"],
              "credential": {"env": "CLAUDE_CODE_OAUTH_TOKEN", "file": str(creds["desktop-a"] / "claude.token")}}
    codex = {"adapter": "codex", "kind": "codex", "account_alias": "chatgpt-plan",
             "binary": str(e2e.install_fake("codex", base_dir / "bin")), "tested_versions": ["0.80.0"],
             "egress": ["chatgpt.com:443", "auth.openai.com:443"],
             "credential": {"env": "CODEX_AUTH_JSON", "file": str(creds["laptop-b"] / "auth.json")}}
    a = enrolled(world, relay_worker, fixture_repo, worker_id="desktop-a", adapters=[claude])
    b = enrolled(world, relay_worker, fixture_repo, worker_id="laptop-b", adapters=[codex])
    assert "token_file" not in a.config and "token_file" not in b.config
    assert sign_ins(a)[0] == 1 and "not signed in" in sign_ins(b)[1]

    # Each device signs in for itself with the provider's own CLI. Mistakes and cancelling change nothing.
    token, account = "sk-ant-oat01-" + uuid.uuid4().hex * 2, uuid.uuid4().hex
    refused = sign_in(a, "claude-code", "sk-ant-api03-" + uuid.uuid4().hex * 2)
    assert refused.returncode == 2 and "API key" in refused.stderr and not (creds["desktop-a"] / "claude.token").exists()
    assert sign_in(b, "codex", "", "--device").returncode == 2 and not list(creds["laptop-b"].iterdir())
    for worker, adapter, typed, extra in ((a, "claude-code", token, []), (b, "codex", account, ["--device"])):
        done = sign_in(worker, adapter, typed, *extra)
        assert done.returncode == 0, done.stderr
        assert typed not in done.stdout + done.stderr and sign_ins(worker)[0] == 0
        assert not any(typed in line for line in sign_ins(worker)[1].splitlines())
    saved = creds["laptop-b"] / "auth.json"
    assert [p.stat().st_mode & 0o777 for p in (creds["desktop-a"] / "claude.token", saved)] == [0o600, 0o600]

    a.heartbeat(), b.heartbeat()
    first = hub.submit(task(base_commit=head, objective="Talk [scenario:chatter] [seconds:6]", allowed_adapters=["claude-code"]), "oauth-a")
    second = hub.submit(task(base_commit=head, objective="Review the last commit [seconds:6]", allowed_adapters=["codex"]), "oauth-b")
    assert [t["plan"]["worker_id"] for t in (first, second)] == ["desktop-a", "laptop-b"]
    hub.approve(first), hub.approve(second)
    runs = [w.popen("run-once") for w in (a, b)]

    def both():
        return [hub.plan(t["task_id"])["status"] for t in (first, second)] == ["running", "running"]
    assert e2e.wait_for(both, timeout=30), "the two devices never ran at the same time"
    printed = [process.communicate(timeout=120) for process in runs]
    assert [process.returncode for process in runs] == [0, 0], printed
    for current in (first, second):
        done = hub.plan(current["task_id"])
        assert done["status"] == "review", done["events"]

    # The renewed ChatGPT sign-in stays on its device, and the hub never saw either plan's tokens.
    assert json.loads(saved.read_text())["tokens"]["refresh_token"] == f"rt-{account}-renewed"
    seen = hub.raw_state() + repr(printed).encode()
    assert token.encode() not in seen and account.encode() not in seen
    assert not (creds["desktop-a"] / "auth.json").exists() and not (creds["laptop-b"] / "claude.token").exists()
