import re
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from relay import db as dbs
from relay.api import create_app, worker_token_for
from relay.routing import iso
from relay.store import Store

ROOT = Path(__file__).resolve().parents[1]
TASK = json.loads((ROOT / "examples" / "task.json").read_text())
B09 = dict(TASK, project="b09-demo")


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


class WorkerClient:
    """A test client that sends the credential of whichever worker a request speaks for."""

    def __init__(self, app, default="desktop-a"):
        self.client = TestClient(app, base_url="http://127.0.0.1")
        self.app, self.default = app, default

    def post(self, url, json=None, **kwargs):
        worker_id = (json or {}).get("worker_id") if isinstance(json, dict) else None
        if worker_id is None and url.startswith("/v1/leases/") and url.split("/")[3] != "claim":
            try:
                worker_id = self.app.state.hub.store.lease_worker(url.split("/")[3])
            except KeyError:
                pass  # an unknown lease: the hub answers it
        if not isinstance(worker_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", worker_id) or worker_id == "local-mock":
            token = "worker" if worker_id == "local-mock" else worker_token_for("worker", self.default)
        else:
            token = worker_token_for("worker", worker_id)
        return self.client.post(url, json=json, headers={**kwargs.pop("headers", {}), "Authorization": f"Bearer {token}"}, **kwargs)


    def get(self, url, **kwargs):
        token = worker_token_for("worker", self.default)
        return self.client.get(url, headers={"Authorization": f"Bearer {token}"}, **kwargs)


class Hub:
    def __init__(self, path):
        self.clock = Clock()
        app = create_app(path, "owner", "worker", clock=self.clock)
        self.owner = TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": "Bearer owner"})
        self.worker = WorkerClient(app)
        self.seq = 0

    def beat(self, worker_id="desktop-a", adapters=("claude-code", "codex"), state=None, **quota):
        body = self.beat_body(worker_id, adapters, state, **quota)
        response = self.worker.post("/v1/workers/heartbeat", json=body)
        assert response.status_code == 200, response.text
        return response.json()

    def beat_body(self, worker_id="desktop-a", adapters=("claude-code", "codex"), state=None, **quota):
        return {
            "schema_version": 1, "worker_id": worker_id, "sent_at": iso(self.clock()), "os": "linux",
            "sandbox": "os_native", "slots": {"total": 2, "busy": 0}, "tools": ["git", "python"],
            "projects": ["b09-demo", "parser-demo"],
            "adapters": [{"adapter": a, "version": "0.0.0-synthetic", "account_alias": "test",
                          "egress": "none" if a == "codex" else "provider_only", "state": (state or {}).get(a, "ready"),
                          **({"quota": quota[a]} if a in quota else {})} for a in adapters],
        }

    def submit(self, task, key):
        return self.owner.post("/v1/tasks", json=task, headers={"Idempotency-Key": key}).json()

    def approve(self, task):
        response = self.owner.post(f"/v1/tasks/{task['task_id']}/decisions",
                                   json={"digest": task["digest"], "decision": "approve"})
        return response

    def submit_approved(self, task, key):
        response = self.approve(self.submit(task, key))
        assert response.json()["status"] == "queued", response.text
        return response.json()

    def claim(self, worker_id="desktop-a"):
        return self.worker.post("/v1/leases/claim", json={"worker_id": worker_id})

    def send(self, lease, kind, **fields):
        self.seq += 1
        body = {"schema_version": 1, "lease_id": lease["lease_id"], "attempt_id": lease["attempt_id"],
                "seq": self.seq, "sent_at": iso(self.clock()), "type": kind, **fields}
        return self.worker.post(f"/v1/leases/{lease['lease_id']}/events", json=body)

    def fail(self, lease, category, retryable=True, **extra):
        return self.send(lease, "failure", failure={"category": category, "retryable": retryable, **extra})

    def plan(self, task_id):
        return self.owner.get(f"/v1/tasks/{task_id}/plan").json()


@pytest.fixture
def hub(tmp_path):
    return Hub(tmp_path / "hub.sqlite")


def result(digest=None):
    outcome = {"outcome": "patch" if digest else "no_change", "handoff_id": "ho_test"}
    if digest:
        outcome["patch_digest"] = digest
    return {"result": outcome, "usage": {"source": "client_estimate", "cost_usd": 0}}


def test_heartbeat_boundaries(hub):
    body = {"schema_version": 1, "worker_id": "desktop-a", "sent_at": iso(hub.clock()), "os": "linux",
            "slots": {"total": 1, "busy": 0}, "adapters": []}
    url = "/v1/workers/heartbeat"
    assert hub.owner.post(url, json=body).status_code == 403
    assert hub.worker.post(url, json=dict(body, extra=1)).status_code == 422
    assert hub.worker.post(url, json=dict(body, worker_id="local-mock")).status_code == 422
    assert hub.worker.post(url, json=dict(body, worker_id="Desktop A")).status_code == 422
    assert hub.worker.post(url, json=body).json() == {"accepted": True, "limits": []}
    # Recorded but never eligible without a sandbox, even when everything else matches.
    entry = {"adapter": "claude-code", "version": "1", "account_alias": "t", "egress": "provider_only",
             "state": "ready"}
    unsandboxed = dict(body, projects=["b09-demo"], tools=["git", "python"], adapters=[entry])
    assert hub.worker.post(url, json=unsandboxed).json()["accepted"]
    blocked = hub.submit(B09, "a")
    assert blocked["status"] == "queued" and "desktop-a reports no sandbox" in blocked["plan"]["reason"]
    assert hub.worker.post(url, json=dict(unsandboxed, sandbox="none")).status_code == 200
    assert hub.plan(blocked["task_id"])["plan"]["worker_id"] is None
    assert hub.claim().json() is None


def test_claim_requires_a_live_heartbeat(hub):
    assert hub.claim("desktop-z").status_code == 403
    assert "heartbeat" in hub.claim("desktop-z").json()["detail"]
    assert hub.claim("Bad Id").status_code == 422
    hub.beat()
    assert hub.claim().json() is None
    hub.clock.now += 30
    stale = hub.claim()
    assert stale.status_code == 409 and "30 seconds" in stale.json()["detail"]
    assert hub.claim("local-mock").json() is None
    hub.beat()
    assert hub.claim().status_code == 200


def test_stale_worker_drops_out_of_planning(hub):
    hub.beat()
    assert hub.submit(B09, "a")["plan"]["worker_id"] == "desktop-a"
    hub.clock.now += 31
    waiting = hub.submit(dict(B09, objective="second"), "b")
    assert waiting["status"] == "queued" and waiting["plan"]["worker_id"] is None


def test_b09_rate_limited_pair_falls_back_with_fresh_approval(hub):
    hub.beat()
    first = hub.submit_approved(B09, "a")
    second = hub.submit_approved(dict(B09, objective="second"), "b")
    assert first["plan"]["adapter"] == second["plan"]["adapter"] == "claude-code"
    lease = hub.claim().json()
    assert lease["task_id"] == first["task_id"] and hub.plan(first["task_id"])["attempts"] == 1
    reset = iso(hub.clock() + 600)
    moved = hub.fail(lease, "rate_limited", resets_at=reset, detail="429").json()
    assert moved["status"] == "awaiting_approval"
    assert (moved["plan"]["worker_id"], moved["plan"]["adapter"]) == ("desktop-a", "codex")
    assert moved["version"] == 2 and moved["digest"] != first["digest"]
    assert hub.approve(first).status_code == 409
    limits = hub.beat()["limits"]
    assert limits == [{"adapter": "claude-code", "until": reset, "reason": limits[0]["reason"]}]
    # The approved claude-code task gets no lease while the pair is limited.
    assert hub.claim().json() is None
    assert hub.approve(moved).json()["status"] == "queued"
    retry = hub.claim().json()
    assert retry["task_id"] == first["task_id"] and retry["plan"]["adapter"] == "codex"
    # The superseded lease can replay its own failure but send nothing new.
    hub.seq -= 1
    assert hub.fail(lease, "rate_limited", resets_at=reset, detail="429").status_code == 200
    assert hub.send(lease, "progress", progress="late").status_code == 409
    upload = {"kind": "report", "content": "late"}
    assert hub.worker.post(f"/v1/leases/{lease['lease_id']}/artifacts", json=upload).status_code == 409
    assert hub.claim().json() is None
    assert hub.plan(first["task_id"])["attempts"] == 2
    hub.clock.now += 601
    assert hub.beat()["limits"] == []
    assert hub.claim().json()["task_id"] == second["task_id"]


def test_b09_waits_queued_with_reset_time_then_replans_on_heartbeat(hub):
    hub.beat(adapters=["claude-code"])
    task = hub.submit_approved(B09, "a")
    lease = hub.claim().json()
    reset = iso(hub.clock() + 600)
    waiting = hub.fail(lease, "rate_limited", resets_at=reset).json()
    assert waiting["status"] == "queued" and waiting["plan"]["worker_id"] is None
    assert reset in waiting["plan"]["reason"] and waiting["version"] == 2
    hub.clock.now += 10
    hub.beat(adapters=["claude-code"])
    assert hub.plan(task["task_id"])["digest"] == waiting["digest"]
    hub.clock.now += 591
    hub.beat(adapters=["claude-code"])
    back = hub.plan(task["task_id"])
    assert back["status"] == "awaiting_approval" and back["plan"]["adapter"] == "claude-code"
    assert back["version"] == 3 and back["digest"] != task["digest"]
    assert hub.approve(waiting).status_code == 409
    assert hub.approve(back).json()["status"] == "queued"
    assert hub.claim().json()["attempt_id"] != lease["attempt_id"]


def test_backoff_without_reset_expires_and_claim_replans(hub):
    hub.beat(adapters=["claude-code"])
    task = hub.submit_approved(B09, "a")
    waiting = hub.fail(hub.claim().json(), "rate_limited").json()
    assert iso(hub.clock() + 300) in waiting["plan"]["reason"]
    hub.clock.now += 290
    hub.beat(adapters=["claude-code"])
    hub.clock.now += 11
    assert hub.claim().json() is None
    assert hub.plan(task["task_id"])["status"] == "awaiting_approval"


def test_heartbeat_reported_limit_blocks_the_pair(hub):
    reset = iso(hub.clock() + 900)
    quota = {"source": "provider_reported", "resets_at": reset}
    reply = hub.beat(adapters=["claude-code"], state={"claude-code": "rate_limited"}, **{"claude-code": quota})
    assert reply["limits"][0]["until"] == reset
    blocked = hub.submit(B09, "a")
    assert blocked["status"] == "queued" and reset in blocked["plan"]["reason"]
    assert hub.submit(dict(TASK, objective="mock"), "b")["plan"]["worker_id"] == "local-mock"


def test_auth_failed_limits_for_an_hour_and_fails(hub):
    hub.beat()
    hub.submit_approved(B09, "a")
    failed = hub.fail(hub.claim().json(), "auth_failed", retryable=False).json()
    assert failed["status"] == "failed"
    assert hub.beat()["limits"][0]["until"] == iso(hub.clock() + 3600)


def test_attempts_limit_stops_redispatch(hub):
    hub.beat()
    task = hub.submit_approved(dict(B09, limits=dict(B09["limits"], max_attempts=1)), "a")
    done = hub.fail(hub.claim().json(), "rate_limited").json()
    assert done["status"] == "failed" and done["attempts"] == 1 and done["digest"] == task["digest"]
    assert hub.claim().json() is None


def test_read_only_timeout_retries_same_pair_until_attempts_run_out(hub):
    hub.beat()
    readonly = dict(B09, allowed_actions=["read_inputs", "run_scoped_tests"])
    task = hub.submit_approved(readonly, "a")
    first = hub.claim().json()
    digest = hub.worker.post(f"/v1/leases/{first['lease_id']}/artifacts",
                             json={"kind": "patch", "content": "diff"}).json()["digest"]
    again = hub.fail(first, "timeout").json()
    assert again["status"] == "queued" and again["digest"] == task["digest"]
    second = hub.claim().json()
    assert hub.send(second, "result", **result(digest)).status_code == 409
    assert hub.fail(second, "timeout").json()["status"] == "failed"
    writer = hub.submit_approved(dict(B09, objective="writes"), "b")
    assert hub.fail(hub.claim().json(), "timeout").json()["status"] == "failed"
    assert hub.plan(writer["task_id"])["attempts"] == 1


def test_artifacts_upload_list_read_and_patch_digest(hub):
    hub.submit_approved(TASK, "a")
    lease = hub.claim("local-mock").json()
    url = f"/v1/leases/{lease['lease_id']}/artifacts"
    content = "diff --git a/x b/x\n+café\n"
    digest = "sha256:" + hashlib.sha256(content.encode()).hexdigest()
    patch = {"kind": "patch", "content": content}
    assert hub.owner.post(url, json=patch).status_code == 403
    assert hub.worker.post(url, json=patch).json() == {"digest": digest, "bytes": len(content.encode())}
    assert hub.worker.post(url, json=patch).json()["digest"] == digest
    assert hub.worker.post(url, json=dict(patch, kind="test_log")).status_code == 409
    assert hub.worker.post(url, json=dict(patch, kind="transcript")).status_code == 422
    assert hub.worker.post(url, json=dict(patch, content="x" * 1_000_001)).status_code == 413
    assert hub.worker.post("/v1/leases/nope/artifacts", json=patch).status_code == 404
    log = hub.worker.post(url, json={"kind": "test_log", "content": "1 passed"}).json()["digest"]
    base = f"/v1/tasks/{lease['task_id']}/artifacts"
    listed = hub.owner.get(base).json()
    assert listed == [
        {"digest": digest, "kind": "patch", "bytes": len(content.encode()), "attempt_id": lease["attempt_id"]},
        {"digest": log, "kind": "test_log", "bytes": 8, "attempt_id": lease["attempt_id"]},
    ]
    assert hub.worker.get(base).status_code == 403
    assert hub.owner.get(f"{base}/{digest}").json() == {"digest": digest, "kind": "patch", "content": content}
    assert hub.owner.get(f"{base}/sha256:{'0' * 64}").status_code == 404
    assert hub.owner.get("/v1/tasks/nope/artifacts").status_code == 404
    assert hub.send(lease, "result", **result(log)).status_code == 409
    assert hub.send(lease, "result", **result("sha256:" + "1" * 64)).status_code == 409
    done = hub.send(lease, "result", **result(digest))
    assert done.json()["status"] == "review"
    assert hub.worker.post(url, json={"kind": "report", "content": "late"}).status_code == 409


def test_artifact_upload_refused_after_lease_expiry(hub):
    hub.submit_approved(TASK, "a")
    lease = hub.claim("local-mock").json()
    hub.clock.now += 61
    url = f"/v1/leases/{lease['lease_id']}/artifacts"
    assert hub.worker.post(url, json={"kind": "report", "content": "x"}).status_code == 409


@pytest.mark.skipif(dbs.url() is not None, reason="old hubs are SQLite files")
def test_v1_database_upgrades_in_place(tmp_path):
    path = tmp_path / "hub.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript((ROOT / "tests" / "fixtures" / "hub-v1.sql").read_text())
        assert db.execute("PRAGMA user_version").fetchone()[0] == 1
        keys = dict(db.execute("SELECT submission_key, task_id FROM tasks"))
    Store(path).close()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 4
    hub = Hub(path)
    claimed = hub.plan(keys["v1-claimed"])
    assert claimed["status"] == "review" and claimed["attempts"] == 1 and claimed["events"]
    waiting = hub.plan(keys["v1-waiting"])
    assert waiting["status"] == "awaiting_approval" and waiting["attempts"] == 0
    assert hub.owner.get(f"/v1/tasks/{keys['v1-claimed']}/artifacts").json() == []
    hub.beat()
    blocked = hub.plan(keys["v1-blocked"])
    assert blocked["status"] == "awaiting_approval" and blocked["plan"]["worker_id"] == "desktop-a"
    assert hub.approve(waiting).json()["status"] == "queued"
    assert hub.claim("local-mock").json()["task_id"] == keys["v1-waiting"]
    Store(path).close()


def test_worker_credentials_are_bound_to_their_worker(hub):
    """M4: a credential speaks for one worker; it cannot claim, heartbeat or write leases for another."""
    hub.beat("desktop-a")
    hub.beat("desktop-b")
    hub.submit_approved(B09, "a")
    lease = hub.claim("desktop-a").json()
    assert lease["lease_id"]
    b = {"Authorization": "Bearer " + worker_token_for("worker", "desktop-b")}
    raw = hub.worker.client
    assert raw.post("/v1/leases/claim", json={"worker_id": "desktop-a"}, headers=b).status_code == 403
    heartbeat = hub.beat_body("desktop-a")
    assert raw.post("/v1/workers/heartbeat", json=heartbeat, headers=b).status_code == 403
    url = f"/v1/leases/{lease['lease_id']}"
    assert raw.post(url + "/artifacts", json={"kind": "report", "content": "x"}, headers=b).status_code == 403
    event = {"schema_version": 1, "lease_id": lease["lease_id"], "attempt_id": lease["attempt_id"], "seq": 1,
             "sent_at": iso(hub.clock()), "type": "renew"}
    assert raw.post(url + "/events", json=event, headers=b).status_code == 403
    # The owner's own credential and forged or truncated ones are no worker credential at all.
    for token in ("owner", "rw1:desktop-a:" + "0" * 64, "rw1:desktop-a", worker_token_for("other-secret", "desktop-a")):
        assert raw.post("/v1/leases/claim", json={"worker_id": "desktop-a"},
                        headers={"Authorization": f"Bearer {token}"}).status_code == 403, token
    # The master secret still serves the built-in mock worker only.
    master = {"Authorization": "Bearer worker"}
    assert raw.post("/v1/leases/claim", json={"worker_id": "local-mock"}, headers=master).status_code == 200
    assert raw.post("/v1/leases/claim", json={"worker_id": "desktop-a"}, headers=master).status_code == 403
    # The rightful worker proceeds.
    assert hub.worker.post(url + "/artifacts", json={"kind": "report", "content": "x"}).status_code == 200
