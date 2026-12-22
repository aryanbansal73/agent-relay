import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from relay.api import create_app
from relay.worker import run_once

TASK = json.loads(Path("examples/task.json").read_text())
EVENT = json.loads(Path("examples/lease-event.json").read_text())


@pytest.fixture
def hub(tmp_path):
    app = create_app(tmp_path / "hub.sqlite", "owner", "worker")
    mk = lambda role: TestClient(app, base_url="http://127.0.0.1", headers={"Authorization": f"Bearer {role}"})
    return mk("owner"), mk("worker")


def submit(owner, key="k", task=TASK):
    return owner.post("/v1/tasks", json=task, headers={"Idempotency-Key": key}).json()


def approve(owner, task):
    return owner.post(f"/v1/tasks/{task['task_id']}/decisions",
                      json={"digest": task["digest"], "decision": "approve"}).json()


def test_claims_carry_a_trace_id_and_traceparent(hub):
    owner, worker = hub
    task = submit(owner)
    approve(owner, task)
    lease = worker.post("/v1/leases/claim", json={"worker_id": "local-mock"}).json()
    assert re.fullmatch(r"[0-9a-f]{32}", lease["trace_id"])
    assert re.fullmatch(rf"00-{lease['trace_id']}-[0-9a-f]{{16}}-01", lease["traceparent"])
    trace = owner.get(f"/v1/tasks/{task['task_id']}/trace").json()
    assert trace["trace_id"] == lease["trace_id"]
    claim, = [s for s in trace["spans"] if s["name"] == "claim"]
    assert lease["traceparent"].split("-")[2] == claim["span_id"]


def test_each_task_has_its_own_random_trace_id(hub):
    owner, _ = hub
    first, second = submit(owner, "a"), submit(owner, "b", dict(TASK, objective="Another"))
    ids = {owner.get(f"/v1/tasks/{t['task_id']}/trace").json()["trace_id"] for t in (first, second)}
    assert len(ids) == 2 and all(re.fullmatch(r"[0-9a-f]{32}", i) for i in ids)
    # Stable across reads and idempotent resubmission.
    again = submit(owner, "a")
    assert owner.get(f"/v1/tasks/{again['task_id']}/trace").json()["trace_id"] in ids


def test_trace_lists_ordered_spans_with_worker_and_attempt(hub):
    owner, worker = hub
    task = submit(owner)
    approve(owner, task)
    result = run_once(worker)
    assert result["status"] == "review"
    lease = result["events"][0]
    trace = owner.get(f"/v1/tasks/{task['task_id']}/trace").json()
    names = [s["name"] for s in trace["spans"]]
    assert names[:4] == ["submit", "plan", "decision", "claim"]
    assert "event" in names[4:]
    attempt = lease["attempt_id"]
    for span in trace["spans"]:
        assert span["start"] <= span["end"]
        assert set(span) == {"span_id", "parent_span_id", "name", "start", "end", "worker_id", "attempt_id", "attributes"}
    claim = next(s for s in trace["spans"] if s["name"] == "claim")
    assert claim["worker_id"] == "local-mock" and claim["attempt_id"] == attempt
    events = [s for s in trace["spans"] if s["name"] == "event"]
    assert events and all(s["attempt_id"] == attempt and s["worker_id"] == "local-mock" and
                          s["parent_span_id"] == claim["span_id"] for s in events)
    assert [e["attributes"]["seq"] for e in events] == sorted(e["attributes"]["seq"] for e in events)
    assert next(s for s in trace["spans"] if s["name"] == "decision")["attributes"]["decision"] == "approve"
    assert len({s["span_id"] for s in trace["spans"]}) == len(trace["spans"])


def test_artifact_spans(hub):
    owner, worker = hub
    task = submit(owner)
    approve(owner, task)
    lease = worker.post("/v1/leases/claim", json={"worker_id": "local-mock"}).json()
    upload = worker.post(f"/v1/leases/{lease['lease_id']}/artifacts", json={"kind": "report", "content": "hi"})
    assert upload.status_code == 200
    worker.post(f"/v1/leases/{lease['lease_id']}/artifacts", json={"kind": "report", "content": "hi"})  # repeat
    spans = owner.get(f"/v1/tasks/{task['task_id']}/trace").json()["spans"]
    artifacts = [s for s in spans if s["name"] == "artifact"]
    assert len(artifacts) == 1
    assert artifacts[0]["attributes"]["digest"] == upload.json()["digest"]
    assert artifacts[0]["attempt_id"] == lease["attempt_id"]


def test_events_may_carry_the_trace_id_and_a_malformed_one_is_refused(hub):
    owner, worker = hub
    task = submit(owner)
    approve(owner, task)
    lease = worker.post("/v1/leases/claim", json={"worker_id": "local-mock"}).json()
    body = {"schema_version": 1, "lease_id": lease["lease_id"], "attempt_id": lease["attempt_id"], "seq": 1,
            "sent_at": EVENT["sent_at"], "type": "renew", "trace_id": lease["trace_id"]}
    assert worker.post(f"/v1/leases/{lease['lease_id']}/events", json=body).status_code == 200
    bad = dict(body, seq=2, trace_id="XYZ")
    assert worker.post(f"/v1/leases/{lease['lease_id']}/events", json=bad).status_code == 422


def test_replans_and_the_trace_route_boundaries(hub):
    owner, worker = hub
    assert owner.get("/v1/tasks/nope/trace").status_code == 404
    assert worker.get("/v1/tasks/nope/trace").status_code == 403
    assert owner.get("/v1/tasks/nope/trace", headers={"Origin": "https://example.org"}).status_code == 403
    waiting = submit(owner, "w", dict(TASK, project="unknown"))
    spans = owner.get(f"/v1/tasks/{waiting['task_id']}/trace").json()["spans"]
    assert [s["name"] for s in spans] == ["submit", "plan"]
    assert spans[1]["parent_span_id"] == spans[0]["span_id"]
