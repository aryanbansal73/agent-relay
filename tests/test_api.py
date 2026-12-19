import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from relay.api import create_app
from relay.worker import run_once


@pytest.fixture
def task():
    return json.loads(Path("examples/task.json").read_text())


def clients(path):
    app = create_app(path, "owner", "worker")
    return tuple(TestClient(app, base_url="http://127.0.0.1",
                            headers={"Authorization": f"Bearer {role}"})
                 for role in ("owner", "worker"))


def submit(client, task):
    return client.post("/v1/tasks", json=task, headers={"Idempotency-Key": "demo"})


def test_round_trip(tmp_path, task):
    db = tmp_path / "hub.sqlite"
    owner, worker = clients(db)
    proposal = submit(owner, task).json()
    assert proposal["status"] == "awaiting_approval"
    assert run_once(worker) is None
    path = "/v1/tasks/" + proposal["task_id"]
    decision = {"digest": proposal["digest"], "decision": "approve"}
    assert worker.post(path + "/decisions", json=decision).status_code == 403
    assert owner.post(path + "/decisions", json=dict(decision, digest="old")).status_code == 409
    assert owner.post(path + "/decisions", json=decision).json()["status"] == "queued"
    owner, worker = clients(db)
    result = run_once(worker)
    assert result["status"] == "review"
    assert result["events"][-1]["type"] == "result"
    assert run_once(worker) is None
    assert owner.get(path + "/plan").json() == result == submit(owner, task).json()


def test_boundaries(tmp_path, task):
    owner, worker = clients(tmp_path / "hub.sqlite")
    assert submit(worker, task).status_code == 403
    assert submit(owner, dict(task, extra=True)).status_code == 422
    assert worker.post("/v1/leases/x/events", json={}).status_code == 422
    assert owner.post("/v1/leases/claim", json={"worker_id": "local-mock"}).status_code == 403
    assert owner.get("/v1/tasks/x/plan", headers={"Origin": "https://example.org"}).status_code == 403
    assert owner.get("/v1/tasks/x/plan", headers={"Host": "example.org"}).status_code == 400
    blocked = submit(owner, dict(task, project="unknown")).json()
    assert blocked["status"] == "queued" and blocked["plan"]["reason"]
    assert run_once(worker) is None
