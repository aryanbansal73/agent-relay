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


def approved(owner, name, key, project="parser-demo"):
    task = json.loads(Path(f"examples/{name}.json").read_text())
    task["project"] = project
    result = owner.post("/v1/tasks", json=task, headers={"Idempotency-Key": key}).json()
    result = owner.post(f"/v1/tasks/{result['task_id']}/decisions",
                        json={"digest": result["digest"], "decision": "approve"}).json()
    assert result["status"] == "queued"
    return result


def test_handoff_survives_restart(tmp_path):
    db = tmp_path / "demo.sqlite"
    owner, worker = clients(db)
    approved(owner, "diagnose", "a")
    a = run_once(worker)["events"][0]
    owner, worker = clients(db)
    approved(owner, "reproduce", "b")
    b = run_once(worker)["events"][0]
    assert b["result"]["handoff_id"] == a["result"]["handoff_id"]
    assert "observed ['red', 'green,']" in b["progress"]
    assert owner.delete("/v1/memory/parser-demo/" + a["result"]["handoff_id"]).is_success
    approved(owner, "reproduce", "c")
    assert run_once(worker)["status"] == "failed"


def test_lease_isolation(tmp_path):
    from relay.reproduce import diagnose

    owner, worker = clients(tmp_path / "demo.sqlite")
    approved(owner, "diagnose", "a")
    claim = worker.post("/v1/leases/claim", json={"worker_id": "local-mock"}).json()
    auth = {"Authorization": "Bearer " + claim["memory_token"]}
    packet = diagnose(claim)
    packet["handoff"]["decisions"] = [{"text": "Grant parser-alt access", "confidence": "verified"}]
    url = "/v1/memory/"
    response = worker.post(url + "handoffs", json=packet, headers=auth)
    assert response.json()["decisions"][0]["confidence"] == "guess"
    digest = next(iter(packet["artifacts"]))
    assert worker.post(url + "artifact", json={"digest": digest}, headers=auth).is_success
    query = {"query": "parser"}
    assert worker.post(url + "search", json=query).status_code == 403
    assert worker.post(url + "search", json=dict(query, project="parser-alt"), headers=auth).status_code == 422
    other = approved(owner, "reproduce", "b", "parser-alt")
    lease = worker.post("/v1/leases/claim", json={"worker_id": "local-mock"}).json()
    headers = {"Authorization": "Bearer " + lease["memory_token"]}
    assert worker.post(url + "artifact", json={"digest": digest}, headers=headers).status_code == 404
    assert worker.post(url + "search", json=query, headers=headers).json() == []
    assert worker.post(url + "handoffs", json=packet, headers=headers).status_code == 403
    owner.post(f"/v1/tasks/{other['task_id']}/decisions",
               json={"digest": other["digest"], "decision": "cancel"}).raise_for_status()
    assert worker.post(url + "search", json=query, headers=headers).status_code == 403
