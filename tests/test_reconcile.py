"""Phase 4 disconnects on the hub: lease expiry, revocation, safe reassignment and reconciliation."""
from datetime import datetime, timezone

import pytest

from pairing_kit import B09, DIAGNOSE, Hub
from relay.reproduce import diagnose
from relay.store import LEASE_SECONDS

USAGE = {"source": "client_estimate", "cost_usd": 0}
HANDOFF_TASK = dict(B09, allowed_actions=["read_inputs", "run_scoped_tests", "propose_handoff"])


@pytest.fixture
def hub(tmp_path):
    hub = Hub(tmp_path)
    yield hub
    hub.close()


def running(hub, device, task, key):
    submitted = hub.submit(task, key)
    assert submitted["plan"]["worker_id"] == device.worker_id, submitted["plan"]
    assert hub.approve(submitted).status_code == 200
    lease = device.claim().json()
    assert lease["task_id"] == submitted["task_id"]
    return submitted, lease


def reconcile(hub, task_id, digest, resolution):
    return hub.owner.post(f"/v1/tasks/{task_id}/reconcile", json={"digest": digest, "resolution": resolution})


def test_expired_lease_refuses_late_results(hub):
    a = hub.enroll("desktop-a")
    a.beat()
    task, lease = running(hub, a, dict(B09, limits=dict(B09["limits"], max_attempts=1)), "late")
    assert a.send(lease, "renew").status_code == 200
    hub.clock.now += LEASE_SECONDS + 1  # The worker went offline and could not renew.
    assert hub.plan(task["task_id"])["status"] == "uncertain"
    a.beat()
    assert a.upload(lease).status_code == 409
    late = a.send(lease, "result", result={"outcome": "no_change", "handoff_id": "ho_late"}, usage=USAGE)
    assert late.status_code == 409
    assert a.send(lease, "renew").status_code == 409
    # No attempts left, so it stays uncertain until the owner resolves it.
    view = hub.owner.get(f"/v1/tasks/{task['task_id']}/reconcile").json()
    assert view["handoffs"] == [] and view["attempts"] == view["max_attempts"] == 1
    assert reconcile(hub, task["task_id"], view["digest"], "retry").status_code == 409
    assert reconcile(hub, task["task_id"], view["digest"], "fail").json()["status"] == "failed"


def test_safe_task_moves_only_after_replanning_and_fresh_approval(hub):
    a, b = hub.enroll("desktop-a"), hub.enroll("desktop-b")
    a.beat(projects=["b09-demo"])
    task, lease = running(hub, a, B09, "safe")
    b.beat(projects=["b09-demo"])
    hub.clock.now += LEASE_SECONDS + 1  # desktop-a is unplugged: no renewal, no heartbeat.
    b.beat(projects=["b09-demo"])
    moved = hub.plan(task["task_id"])
    assert moved["status"] == "awaiting_approval"
    assert moved["plan"]["worker_id"] == "desktop-b" and moved["version"] == 2
    assert moved["digest"] != task["digest"]
    assert b.claim().json() is None  # Not before the owner approves the new pair.
    assert hub.approve(task).status_code == 409  # The old approval digest is stale.
    assert hub.approve(moved).json()["status"] == "queued"
    second = b.claim().json()
    assert second["task_id"] == task["task_id"] and second["attempt_id"] != lease["attempt_id"]
    assert hub.plan(task["task_id"])["attempts"] == 2
    # desktop-a comes back: its old lease is dead.
    a.beat(projects=["b09-demo"])
    assert a.send(lease, "renew").status_code == 409
    assert a.upload(lease).status_code == 409


def test_safe_task_with_the_same_pair_keeps_its_approval(hub):
    a = hub.enroll("desktop-a")
    a.beat(projects=["b09-demo"])
    task, lease = running(hub, a, B09, "same-pair")
    hub.clock.now += LEASE_SECONDS + 1
    a.beat(projects=["b09-demo"])  # Still live, but it lost the lease.
    again = hub.plan(task["task_id"])
    assert again["status"] == "queued" and again["digest"] == task["digest"]
    assert a.claim().json()["attempt_id"] != lease["attempt_id"]


def test_safe_task_waits_when_no_worker_is_left(hub):
    a = hub.enroll("desktop-a")
    a.beat(projects=["b09-demo"])
    task, _ = running(hub, a, B09, "alone")
    hub.clock.now += LEASE_SECONDS + 1
    waiting = hub.plan(task["task_id"])
    assert waiting["status"] == "queued" and waiting["plan"]["worker_id"] is None
    assert "No live worker" in waiting["plan"]["reason"]


def test_revocation_expires_running_leases(hub):
    a, b = hub.enroll("desktop-a"), hub.enroll("desktop-b")
    a.beat(projects=["b09-demo"])
    handoff, handoff_lease = running(hub, a, HANDOFF_TASK, "revoke-handoff")
    safe, safe_lease = running(hub, a, B09, "revoke-safe")
    waiting = hub.submit(dict(B09, objective="Not yet claimed"), "revoke-queued")
    hub.approve(waiting)
    b.beat(projects=["b09-demo"])

    result = hub.revoke("desktop-a").json()
    assert result["state"] == "revoked"
    assert sorted(result["expired_leases"]) == sorted([handoff["task_id"], safe["task_id"]])
    assert result["replanned"] == [waiting["task_id"]]
    # The task that may have written memory is uncertain; the safe one is re-planned onto desktop-b.
    assert hub.plan(handoff["task_id"])["status"] == "uncertain"
    moved = hub.plan(safe["task_id"])
    assert moved["status"] == "awaiting_approval" and moved["plan"]["worker_id"] == "desktop-b"
    queued = hub.plan(waiting["task_id"])
    assert queued["status"] == "awaiting_approval" and queued["plan"]["worker_id"] == "desktop-b"
    # A revoked device's heartbeat no longer counts, even within its 30 seconds.
    assert all(p["worker_id"] != "desktop-a" for p in (moved["plan"], queued["plan"]))


def test_propose_handoff_task_requires_reconciliation(hub):
    a = hub.enroll("desktop-a")
    a.beat(projects=["parser-demo"], adapters=("claude-code",))
    task, lease = running(hub, a, DIAGNOSE, "diagnose")
    assert lease["memory_token"]
    lease["created_at"] = datetime.now(timezone.utc).isoformat()
    with a.client() as client:
        proposed = client.post("/v1/memory/handoffs", json=diagnose(lease),
                               headers={"Authorization": "Bearer " + lease["memory_token"]})
    assert proposed.status_code == 200, proposed.text
    handoff_id = proposed.json()["handoff_id"]

    hub.clock.now += LEASE_SECONDS + 1  # The worker disappears before reporting a result.
    a.beat(projects=["parser-demo"], adapters=("claude-code",))
    assert hub.plan(task["task_id"])["status"] == "uncertain"
    assert a.claim().json() is None

    view = hub.owner.get(f"/v1/tasks/{task['task_id']}/reconcile").json()
    assert view["attempt_id"] == lease["attempt_id"] and view["worker_id"] == "desktop-a"
    assert [h["handoff_id"] for h in view["handoffs"]] == [handoff_id]
    assert view["handoffs"][0]["author"]["worker_id"] == "desktop-a"
    assert reconcile(hub, task["task_id"], "sha256:" + "0" * 64, "retry").status_code == 409
    # The owner removes the provisional handoff: the earlier view is now stale.
    assert hub.owner.delete(f"/v1/memory/parser-demo/{handoff_id}").status_code == 200
    assert reconcile(hub, task["task_id"], view["digest"], "retry").status_code == 409
    fresh = hub.owner.get(f"/v1/tasks/{task['task_id']}/reconcile").json()
    assert fresh["handoffs"] == [] and fresh["digest"] != view["digest"]
    retried = reconcile(hub, task["task_id"], fresh["digest"], "retry").json()
    # desktop-a is live with the same pair, so the approval stands and it can claim again.
    assert retried["status"] == "queued" and retried["digest"] == task["digest"]
    assert a.claim().json()["attempt_id"] != lease["attempt_id"]
    assert hub.owner.get(f"/v1/tasks/{task['task_id']}/reconcile").status_code == 409


def test_reconcile_retry_replans_onto_another_pair(hub):
    a, b = hub.enroll("desktop-a"), hub.enroll("desktop-b")
    a.beat(projects=["b09-demo"])
    task, _ = running(hub, a, HANDOFF_TASK, "handoff-move")
    hub.clock.now += LEASE_SECONDS + 1
    b.beat(projects=["b09-demo"])
    assert hub.plan(task["task_id"])["status"] == "uncertain"
    view = hub.owner.get(f"/v1/tasks/{task['task_id']}/reconcile").json()
    retried = reconcile(hub, task["task_id"], view["digest"], "retry").json()
    assert retried["status"] == "awaiting_approval" and retried["plan"]["worker_id"] == "desktop-b"
    assert retried["digest"] != task["digest"]
    # Only the owner reconciles.
    assert hub.local_worker.get(f"/v1/tasks/{task['task_id']}/reconcile").status_code == 403


def test_reconcile_needs_an_uncertain_task(hub):
    task = hub.submit(B09, "not-uncertain")
    assert hub.owner.get(f"/v1/tasks/{task['task_id']}/reconcile").status_code == 409
    assert hub.owner.get("/v1/tasks/missing/reconcile").status_code == 404
    assert reconcile(hub, task["task_id"], task["digest"], "fail").status_code == 409
