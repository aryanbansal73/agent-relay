"""Phase 5 operator controls on the hub: modes and policies, budgets and costs, pause and stop."""
import json
import socket
import subprocess
import sys
import time

import httpx
import pytest

from pairing_kit import B09, Hub
from relay.routing import iso
from relay.store import LEASE_SECONDS

USAGE = {"source": "client_estimate", "cost_usd": 0}
RESULT = {"outcome": "no_change", "handoff_id": "ho_x"}
POLICY = {"project": "b09-demo", "allowed_adapters": ["claude-code"], "classifications": ["restricted"],
          "allowed_actions": ["read_inputs", "edit_sandbox", "run_scoped_tests", "return_patch"],
          "max_cost_usd": 3, "expires_at": "2099-01-01T00:00:00Z"}


@pytest.fixture
def hub(tmp_path):
    hub = Hub(tmp_path)
    yield hub
    hub.close()


@pytest.fixture
def device(hub):
    device = hub.enroll("desktop-a")
    assert device.beat().status_code == 200
    return device


def task_of(**changes):
    return dict(B09, **changes)


def limits(**changes):
    return dict(B09["limits"], **changes)


def post(hub, url, **body):
    return hub.owner.post(url, json=body)


def add_policy(hub, approve=True, **changes):
    created = post(hub, "/v1/policies", **(POLICY | changes))
    assert created.status_code == 200, created.text
    created = created.json()
    if approve:
        decided = post(hub, f"/v1/policies/{created['policy_id']}/decisions", digest=created["digest"], decision="approve")
        assert decided.status_code == 200, decided.text
    return created


def running(hub, device, task, key):
    submitted = hub.submit(task, key)
    assert submitted["plan"]["worker_id"] == "desktop-a", submitted["plan"]
    assert hub.approve(submitted).status_code == 200
    lease = device.claim().json()
    assert lease["task_id"] == submitted["task_id"]
    return submitted, lease


# Modes: manual

def test_manual_mode_proposes_nothing_until_the_owner_assigns(hub, device):
    task = hub.submit(task_of(mode="manual"), "manual")
    assert task["status"] == "queued" and task["plan"]["worker_id"] is None
    view = hub.plan(task["task_id"])
    assert {(p["worker_id"], p["adapter"]) for p in view["eligible"]} == {("desktop-a", "claude-code"), ("desktop-a", "codex")}
    assert all(set(p) == {"worker_id", "adapter", "reason"} for p in view["eligible"])
    assert device.claim().json() is None  # nothing is assigned, so nothing is claimable
    assign = f"/v1/tasks/{task['task_id']}/assign"
    pair = dict(worker_id="desktop-a", adapter="codex")
    assert post(hub, assign, digest="sha256:old", **pair).status_code == 409
    assert post(hub, assign, digest=task["digest"], worker_id="desktop-a", adapter="ollama").status_code == 409
    assert post(hub, assign, digest=task["digest"], worker_id="nobody", adapter="codex").status_code == 409
    assigned = post(hub, assign, digest=task["digest"], **pair)
    assert assigned.status_code == 200, assigned.text
    assigned = assigned.json()
    assert assigned["status"] == "queued" and assigned["approved_by"] == "owner"
    assert (assigned["plan"]["worker_id"], assigned["plan"]["adapter"]) == ("desktop-a", "codex")
    assert assigned["version"] == 2 and assigned["digest"] != task["digest"]
    assert post(hub, assign, digest=task["digest"], **pair).status_code == 409  # the old digest is stale
    lease = device.claim().json()
    assert lease["task_id"] == task["task_id"] and lease["plan"]["adapter"] == "codex"


def test_manual_assignment_needs_a_pair_that_is_eligible_now(hub, device):
    task = hub.submit(task_of(mode="manual", allowed_adapters=["claude-code"]), "narrow")
    assert [p["adapter"] for p in hub.plan(task["task_id"])["eligible"]] == ["claude-code"]
    refused = post(hub, f"/v1/tasks/{task['task_id']}/assign", digest=task["digest"],
                   worker_id="desktop-a", adapter="codex")
    assert refused.status_code == 409 and "not eligible" in refused.json()["detail"]
    other = hub.submit(task_of(mode="manual", project="elsewhere"), "elsewhere")
    view = hub.plan(other["task_id"])
    assert view["eligible"] == [] and "elsewhere" in view["eligible_reason"]


def test_assign_is_for_manual_tasks_that_have_not_started(hub, device):
    assisted = hub.submit(B09, "assisted")
    assert "eligible" not in hub.plan(assisted["task_id"])
    url = f"/v1/tasks/{assisted['task_id']}/assign"
    assert post(hub, url, digest=assisted["digest"], worker_id="desktop-a", adapter="claude-code").status_code == 409
    manual, lease = None, None
    manual = hub.submit(task_of(mode="manual"), "m")
    done = post(hub, f"/v1/tasks/{manual['task_id']}/assign", digest=manual["digest"],
                worker_id="desktop-a", adapter="claude-code").json()
    lease = device.claim().json()
    assert lease["task_id"] == manual["task_id"]
    again = post(hub, f"/v1/tasks/{manual['task_id']}/assign", digest=done["digest"],
                 worker_id="desktop-a", adapter="claude-code")
    assert again.status_code == 409 and "running" in again.json()["detail"]


def test_manual_task_never_falls_back_on_its_own(hub, device):
    task = hub.submit(task_of(mode="manual", limits=limits(max_attempts=2)), "fallback")
    assigned = post(hub, f"/v1/tasks/{task['task_id']}/assign", digest=task["digest"],
                    worker_id="desktop-a", adapter="claude-code").json()
    lease = device.claim().json()
    reset = iso(hub.clock() + 600)
    device.send(lease, "failure", failure={"category": "rate_limited", "retryable": True, "resets_at": reset})
    moved = hub.plan(task["task_id"])
    assert moved["status"] == "queued" and moved["plan"]["worker_id"] is None and moved["digest"] != assigned["digest"]
    assert [p["adapter"] for p in moved["eligible"]] == ["codex"]
    assert device.claim().json() is None


# Modes: autonomous and standing policies

def test_policy_lifecycle_and_digest_binding(hub):
    created = add_policy(hub, approve=False)
    assert set(created) == {"policy_id", "digest"} and created["digest"].startswith("sha256:")
    url = f"/v1/policies/{created['policy_id']}/decisions"
    assert post(hub, url, digest="sha256:old", decision="approve").status_code == 409
    assert post(hub, "/v1/policies/nope/decisions", digest="x", decision="approve").status_code == 404
    assert post(hub, url, digest=created["digest"], decision="approve").json()["status"] == "approved"
    assert post(hub, url, digest=created["digest"], decision="approve").status_code == 409
    assert post(hub, url, digest=created["digest"], decision="revoke").json()["status"] == "revoked"
    assert post(hub, url, digest=created["digest"], decision="revoke").status_code == 409
    assert post(hub, url, digest=created["digest"], decision="approve").status_code == 409
    assert [p["status"] for p in hub.owner.get("/v1/policies").json()] == ["revoked"]
    assert post(hub, "/v1/policies", **dict(POLICY, extra=1)).status_code == 422
    assert post(hub, "/v1/policies", **dict(POLICY, expires_at="tomorrow")).status_code == 422
    assert post(hub, "/v1/policies", **dict(POLICY, max_cost_usd=-1)).status_code == 422
    assert post(hub, "/v1/policies", **dict(POLICY, allowed_adapters=[])).status_code == 422
    expired = add_policy(hub, approve=False, expires_at="2001-01-01T00:00:00Z")
    assert post(hub, f"/v1/policies/{expired['policy_id']}/decisions", digest=expired["digest"],
                decision="approve").status_code == 409


def test_autonomous_task_inside_an_approved_policy_dispatches_without_approval(hub, device):
    policy = add_policy(hub)
    task = hub.submit(task_of(mode="autonomous"), "auto")
    assert task["status"] == "queued" and task["approved_by"] == f"policy:{policy['policy_id']}"
    lease = device.claim().json()
    assert lease["task_id"] == task["task_id"] and lease["plan"]["adapter"] == "claude-code"
    assert hub.plan(task["task_id"])["approved_by"] == f"policy:{policy['policy_id']}"


def test_autonomous_task_waits_until_a_policy_is_approved(hub, device):
    task = hub.submit(task_of(mode="autonomous"), "early")
    assert task["status"] == "awaiting_approval" and task["approved_by"] is None
    policy = add_policy(hub)
    assert hub.plan(task["task_id"])["status"] == "queued"
    assert hub.plan(task["task_id"])["approved_by"] == f"policy:{policy['policy_id']}"


@pytest.mark.parametrize("task_changes, policy_changes", [
    ({"project": "parser-demo"}, {}),
    ({"allowed_adapters": ["codex"]}, {}),
    ({"classification": "standard"}, {}),
    ({"allowed_actions": ["read_inputs", "propose_handoff"]}, {}),
    ({"limits": limits(max_cost_usd=3.5)}, {}),
    ({"trigger": {"kind": "schedule", "source_ref": "schedule:1"}}, {}),
    ({"trigger": {"kind": "github_label", "source_ref": "o/r#1"}}, {}),
    ({"mode": "assisted"}, {}),
])
def test_tasks_outside_a_policy_wait_for_approval(hub, device, task_changes, policy_changes):
    add_policy(hub, **policy_changes)
    task = hub.submit(task_of(**({"mode": "autonomous"} | task_changes)), "outside")
    assert task["status"] == "awaiting_approval" and task["approved_by"] is None


def test_owner_trigger_is_covered_and_manual_approval_is_recorded(hub, device):
    add_policy(hub)
    owner = hub.submit(task_of(mode="autonomous", trigger={"kind": "owner", "source_ref": "cli"}), "owner")
    assert owner["status"] == "queued" and owner["approved_by"].startswith("policy:")
    assisted = hub.submit(task_of(), "assisted")
    assert hub.approve(assisted).json()["approved_by"] == "owner"


def test_replan_outside_the_policy_needs_owner_approval(hub, device):
    add_policy(hub)
    task = hub.submit(task_of(mode="autonomous", limits=limits(max_attempts=2)), "fallback")
    assert task["status"] == "queued" and task["plan"]["adapter"] == "claude-code"
    lease = device.claim().json()
    reset = iso(hub.clock() + 600)
    device.send(lease, "failure", failure={"category": "rate_limited", "retryable": True, "resets_at": reset})
    moved = hub.plan(task["task_id"])
    # codex is outside the policy's adapter list, so the fallback waits for the owner.
    assert moved["plan"]["adapter"] == "codex"
    assert moved["status"] == "awaiting_approval" and moved["approved_by"] is None
    assert device.claim().json() is None
    assert hub.approve(moved).json()["approved_by"] == "owner"


def test_revoking_or_expiring_a_policy_returns_queued_tasks_to_approval(hub, device):
    policy = add_policy(hub)
    task = hub.submit(task_of(mode="autonomous"), "revoked")
    assert task["status"] == "queued"
    revoked = post(hub, f"/v1/policies/{policy['policy_id']}/decisions", digest=policy["digest"], decision="revoke")
    assert revoked.status_code == 200
    after = hub.plan(task["task_id"])
    assert after["status"] == "awaiting_approval" and after["approved_by"] is None and device.claim().json() is None
    add_policy(hub, expires_at=iso(hub.clock() + 120).replace("+00:00", "Z"))
    second = hub.submit(task_of(mode="autonomous"), "expiring")
    assert second["status"] == "queued"
    hub.clock.now += 200
    device.beat()
    assert hub.plan(second["task_id"])["status"] == "awaiting_approval"
    assert device.claim().json() is None


# Budgets

def test_task_cap_refuses_submission_above_it(tmp_path):
    hub = Hub(tmp_path, max_task_usd=5)
    try:
        hub.enroll("desktop-a").beat()
        refused = hub.owner.post("/v1/tasks", json=task_of(limits=limits(max_cost_usd=5.01)),
                                 headers={"Idempotency-Key": "big"})
        assert refused.status_code == 422 and "per-task cap" in refused.json()["detail"]
        assert hub.submit(task_of(limits=limits(max_cost_usd=5)), "edge")["status"] == "awaiting_approval"
    finally:
        hub.close()


def test_default_caps_are_25_per_task_and_50_per_project_day(hub):
    big = hub.owner.post("/v1/tasks", json=task_of(limits=limits(max_cost_usd=25.01)), headers={"Idempotency-Key": "a"})
    assert big.status_code == 422
    assert hub.submit(task_of(limits=limits(max_cost_usd=25)), "b")
    assert hub.ctx.store.max_project_usd_per_day == 50


def test_invalid_caps_are_refused(tmp_path):
    for kwargs in ({"max_task_usd": -1}, {"max_project_usd_per_day": float("nan")}):
        with pytest.raises(ValueError):
            Hub(tmp_path, **kwargs)


def heartbeat(device, *adapters):
    """A heartbeat with explicit (adapter, egress) entries."""
    body = {"schema_version": 1, "worker_id": device.worker_id, "sent_at": iso(device.hub.clock()), "os": "linux",
            "sandbox": "os_native", "slots": {"total": 2, "busy": 0}, "tools": ["git", "python"],
            "projects": ["b09-demo"], "adapters": [{"adapter": a, "version": "1", "account_alias": "acct",
                                                    "egress": e, "state": "ready"} for a, e in adapters]}
    with device.client() as client:
        assert client.post("/v1/workers/heartbeat", json=body).status_code == 200


def test_hard_cap_must_be_enforceable_by_the_adapter(hub, device):
    heartbeat(device, ("claude-code", "provider_only"), ("codex", "provider_only"), ("ollama", "none"))
    ranked = task_of(allowed_adapters=["codex", "ollama", "claude-code"])
    assert hub.submit(ranked, "capped")["plan"]["adapter"] == "ollama"  # codex cannot hold a cap, local spends nothing
    only_codex = hub.submit(task_of(allowed_adapters=["codex"]), "only-codex")
    assert only_codex["plan"]["worker_id"] is None
    assert "cannot enforce a hard budget cap" in only_codex["plan"]["reason"]
    # A task with no budget may only use local or mock adapters, even claude-code does not qualify.
    free = hub.submit(task_of(limits=limits(max_cost_usd=0), allowed_adapters=["claude-code", "ollama"]), "free")
    assert free["plan"]["adapter"] == "ollama"
    refused = hub.submit(task_of(limits=limits(max_cost_usd=0), allowed_adapters=["claude-code"]), "free-cloud")
    assert refused["plan"]["worker_id"] is None
    assert "cannot enforce a hard budget cap" in refused["plan"]["reason"]
    # The built-in mock worker is a mock adapter and takes any cap.
    mock = hub.submit(task_of(project="parser-demo", allowed_adapters=["codex"]), "mock")
    assert mock["plan"]["worker_id"] == "local-mock"


def test_manual_mode_applies_the_same_cap_check(hub, device):
    heartbeat(device, ("codex", "provider_only"))
    task = hub.submit(task_of(mode="manual", allowed_adapters=["codex"]), "manual-cap")
    view = hub.plan(task["task_id"])
    assert view["eligible"] == [] and "cannot enforce a hard budget cap" in view["eligible_reason"]


def test_project_daily_cap_withholds_claims_and_the_task_waits_with_the_reason(tmp_path):
    hub = Hub(tmp_path, max_project_usd_per_day=5)
    try:
        a = hub.enroll("desktop-a")
        a.beat()
        first = hub.submit(B09, "one")
        second = hub.submit(task_of(objective="second"), "two")
        other = hub.submit(task_of(project="parser-demo", objective="elsewhere"), "other")
        for item in (first, second):
            hub.approve(item)
        lease = a.claim().json()
        assert lease["task_id"] == first["task_id"]
        assert a.claim().json() is None  # 3 reserved + 3 more would pass the 5 cap
        waiting = hub.plan(second["task_id"])
        assert waiting["status"] == "queued" and "daily budget of $5.00" in waiting["waiting"]
        assert "$3.00 is reserved or spent" in waiting["waiting"]
        # A measured result replaces the reservation.
        a.send(lease, "result", result=RESULT, usage={"source": "provider_reported", "cost_usd": 0.5})
        assert a.claim().json()["task_id"] == second["task_id"]
        assert hub.plan(second["task_id"])["waiting"] is None
        # Other projects have their own budget; the mock worker spends nothing.
        hub.approve(other)
        assert a.claim().json()["task_id"] == other["task_id"]
    finally:
        hub.close()


def test_daily_cap_resets_at_the_utc_day_and_unmeasured_attempts_keep_their_reservation(tmp_path):
    hub = Hub(tmp_path, max_project_usd_per_day=4)
    try:
        a = hub.enroll("desktop-a")
        a.beat()
        first, second = hub.submit(B09, "one"), hub.submit(task_of(objective="second"), "two")
        hub.approve(first)
        hub.approve(second)
        lease = a.claim().json()
        a.send(lease, "failure", failure={"category": "adapter_error", "retryable": False})  # no usage at all
        assert a.claim().json() is None  # still reserved at its cost limit of 3
        hub.clock.now = (hub.clock.now // 86400 + 1) * 86400 + 1  # just past UTC midnight, inside the 24h certificate
        a.beat()
        claimed = a.claim()
        assert claimed.json()["task_id"] == second["task_id"], claimed.text
    finally:
        hub.close()


def test_usage_is_stored_per_attempt_with_its_source_and_the_cost_view_never_mixes_them(hub, device):
    results = [
        ("measured", {"source": "provider_reported", "input_tokens": 10, "output_tokens": 5, "cost_usd": 1.25}),
        ("estimate", {"source": "client_estimate", "cost_usd": 0.5}),
        ("no-cost", {"source": "provider_reported", "input_tokens": 1}),
        ("unknown", {"source": "unknown"}),
    ]
    tasks = {}
    for name, usage in results:
        submitted, lease = running(hub, device, task_of(objective=name), name)
        tasks[name] = submitted["task_id"]
        assert device.send(lease, "result", result=RESULT, usage=usage).status_code == 200
    rows = {r["key"]: r for r in hub.owner.get("/v1/costs?group_by=task").json()}
    assert rows[tasks["measured"]] == {"key": tasks["measured"], "measured_usd": 1.25, "estimated_usd": 0,
                                       "unknown_count": 0, "tasks": 1}
    assert (rows[tasks["estimate"]]["measured_usd"], rows[tasks["estimate"]]["estimated_usd"]) == (0, 0.5)
    assert rows[tasks["no-cost"]]["unknown_count"] == rows[tasks["unknown"]]["unknown_count"] == 1
    by_project = hub.owner.get("/v1/costs?group_by=project").json()
    assert by_project == [{"key": "b09-demo", "measured_usd": 1.25, "estimated_usd": 0.5, "unknown_count": 2, "tasks": 4}]
    by_adapter = hub.owner.get("/v1/costs?group_by=adapter").json()
    assert [(r["key"], r["tasks"]) for r in by_adapter] == [("claude-code", 4)]
    by_alias = hub.owner.get("/v1/costs?group_by=account_alias").json()
    assert [(r["key"], r["measured_usd"], r["estimated_usd"]) for r in by_alias] == [("test", 1.25, 0.5)]
    assert hub.owner.get("/v1/costs").json() == hub.owner.get("/v1/costs?group_by=task").json()


def test_cost_view_filters_by_time_and_validates_arguments(hub, device):
    submitted, lease = running(hub, device, B09, "old")
    device.send(lease, "result", result=RESULT, usage={"source": "provider_reported", "cost_usd": 1})
    hub.clock.now += 3600
    device.beat()
    later, lease = running(hub, device, task_of(objective="later"), "later")
    device.send(lease, "result", result=RESULT, usage={"source": "provider_reported", "cost_usd": 2})
    since = iso(hub.clock() - 1800)
    rows = hub.owner.get("/v1/costs", params={"group_by": "task", "since": since}).json()
    assert [(r["key"], r["measured_usd"]) for r in rows] == [(later["task_id"], 2)]
    assert hub.owner.get("/v1/costs?group_by=colour").status_code == 422
    assert hub.owner.get("/v1/costs?since=yesterday").status_code == 422
    assert hub.owner.get("/v1/costs", headers={"Authorization": "Bearer worker"}).status_code == 403


def test_budget_exhausted_failure_usage_is_recorded(hub, device):
    submitted, lease = running(hub, device, B09, "burn")
    device.send(lease, "failure", failure={"category": "budget_exhausted", "retryable": False},
                usage={"source": "provider_reported", "cost_usd": 3.2})
    assert hub.owner.get("/v1/costs?group_by=project").json()[0]["measured_usd"] == 3.2


# Pause and stop

def test_pause_blocks_claims_but_not_submissions_or_running_jobs(hub, device):
    assert hub.owner.get("/v1/control").json() == {"paused": False, "changed_at": None}
    submitted, lease = running(hub, device, B09, "running")
    queued = hub.submit(task_of(objective="queued"), "queued")
    hub.approve(queued)
    paused = post(hub, "/v1/control/pause", paused=True)
    assert paused.status_code == 200 and paused.json()["paused"] is True and paused.json()["changed_at"]
    assert hub.owner.get("/v1/control").json()["paused"] is True
    assert device.claim().json() is None
    assert hub.plan(queued["task_id"])["waiting"] == "Dispatch is paused by the owner."
    assert device.send(lease, "renew").status_code == 200  # running jobs continue
    submitted_while_paused = hub.submit(task_of(objective="while paused"), "while-paused")
    assert submitted_while_paused["status"] == "awaiting_approval"
    hub.approve(submitted_while_paused)
    assert device.claim().json() is None
    assert post(hub, "/v1/control/pause", paused=False).json()["paused"] is False
    assert device.claim().json()["task_id"] == queued["task_id"]
    assert hub.plan(queued["task_id"])["waiting"] is None
    assert post(hub, "/v1/control/pause", paused="maybe").status_code == 422
    assert hub.local_worker.post("/v1/control/pause", json={"paused": True}).status_code == 403


def test_pause_also_blocks_the_local_mock_worker(hub):
    task = hub.submit(task_of(project="parser-demo"), "mock")
    hub.approve(task)
    post(hub, "/v1/control/pause", paused=True)
    assert hub.local_worker.post("/v1/leases/claim", json={"worker_id": "local-mock"}).json() is None
    post(hub, "/v1/control/pause", paused=False)
    assert hub.local_worker.post("/v1/leases/claim", json={"worker_id": "local-mock"}).json()["task_id"] == task["task_id"]


def stop(hub, task, digest=None):
    return post(hub, f"/v1/tasks/{task['task_id']}/stop", digest=digest or hub.plan(task["task_id"])["digest"])


def test_stop_of_a_running_task_is_pending_until_the_worker_confirms(hub, device):
    task, lease = running(hub, device, B09, "stop")
    assert hub.plan(task["task_id"])["stop"] is None
    assert stop(hub, task, "sha256:old").status_code == 409
    pending = stop(hub, task)
    assert pending.status_code == 200
    body = pending.json()
    assert body["status"] == "running" and body["stop"]["state"] == "pending" and body["stop"]["requested_at"]
    assert body["stop_pending"] is True and body["stop_confirmed"] is False
    assert stop(hub, task).json()["stop"] == body["stop"]  # asking again changes nothing
    # The next renew carries the stop; renewals after that are refused as lost leases.
    carried = device.send(lease, "renew")
    assert carried.status_code == 200 and carried.json()["stop"] is True
    refused = device.send(lease, "renew")
    assert refused.status_code == 409 and refused.json()["detail"] == "Lease no longer active"
    assert hub.plan(task["task_id"])["stop"]["state"] == "pending"
    # Other events still arrive, and the worker's `stopped` confirms the stop.
    progress = device.send(lease, "progress", progress="stopping")
    assert progress.status_code == 200 and progress.json()["stop"] is True
    stopped = device.send(lease, "stopped")
    assert stopped.status_code == 200
    done = hub.plan(task["task_id"])
    assert done["status"] == "cancelled" and done["stop"]["state"] == "confirmed" and done["stop"]["confirmed_at"]
    assert done["stop_pending"] is False and done["stop_confirmed"] is True
    assert stopped.json()["stop"] != True  # noqa: E712  (confirmed: the task read's object, not the flag)


def test_a_progress_event_can_deliver_the_stop(hub, device):
    task, lease = running(hub, device, B09, "progress")
    stop(hub, task)
    assert device.send(lease, "progress", progress="working").json()["stop"] is True
    assert device.send(lease, "renew").status_code == 409


def test_cancelled_failure_confirms_a_pending_stop(hub, device):
    task, lease = running(hub, device, B09, "cancelled")
    stop(hub, task)
    failed = device.send(lease, "failure", failure={"category": "cancelled", "retryable": False})
    assert failed.status_code == 200
    done = hub.plan(task["task_id"])
    assert done["status"] == "cancelled" and done["stop"]["state"] == "confirmed"


def test_lease_expiry_confirms_a_pending_stop(hub, device):
    task, lease = running(hub, device, B09, "expiry")
    stop(hub, task)
    assert device.send(lease, "renew").json()["stop"] is True
    assert hub.plan(task["task_id"])["stop"]["state"] == "pending"
    hub.clock.now += LEASE_SECONDS + 1
    done = hub.plan(task["task_id"])
    assert done["status"] == "cancelled" and done["stop"]["state"] == "confirmed"
    device.beat()
    assert device.claim().json() is None  # the cancelled task is not re-dispatched


def test_lease_expiry_confirms_the_stop_even_when_it_is_swept_first(hub, device):
    task, lease = running(hub, device, task_of(allowed_actions=["read_inputs"]), "swept")
    stop(hub, task)
    hub.clock.now += LEASE_SECONDS + 1
    device.beat()  # a heartbeat refreshes the queue; a safe expired task would otherwise be re-dispatched
    done = hub.plan(task["task_id"])
    assert done["status"] == "cancelled" and done["stop"]["state"] == "confirmed"


def test_stop_of_a_task_that_is_not_running_cancels_it_at_once(hub, device):
    waiting = hub.submit(B09, "waiting")
    cancelled = stop(hub, waiting).json()
    assert cancelled["status"] == "cancelled" and cancelled["stop"]["state"] == "confirmed"
    assert cancelled["stop_confirmed"] is True and cancelled["stop_pending"] is False
    queued = hub.submit(task_of(objective="queued"), "queued")
    hub.approve(queued)
    assert stop(hub, queued).json()["stop"]["state"] == "confirmed"
    assert device.claim().json() is None
    assert hub.owner.post(f"/v1/tasks/{waiting['task_id']}/decisions",
                          json={"digest": cancelled["digest"], "decision": "approve"}).status_code == 409


def test_finished_tasks_cannot_be_stopped(hub, device):
    task, lease = running(hub, device, B09, "finished")
    device.send(lease, "result", result=RESULT, usage=USAGE)
    refused = stop(hub, task)
    assert refused.status_code == 409 and "review" in refused.json()["detail"]
    assert stop(hub, {"task_id": "missing"}, "x").status_code == 404
    assert hub.local_worker.post(f"/v1/tasks/{task['task_id']}/stop", json={"digest": "x"}).status_code == 403


def test_a_result_that_beats_the_stop_leaves_it_pending(hub, device):
    task, lease = running(hub, device, B09, "late-stop")
    stop(hub, task)
    device.send(lease, "result", result=RESULT, usage=USAGE)
    done = hub.plan(task["task_id"])
    assert done["status"] == "review" and done["stop"]["state"] == "pending"


def test_stop_does_not_leak_into_a_redispatched_lease(hub, device):
    task, lease = running(hub, device, task_of(allowed_actions=["read_inputs"], limits=limits(max_attempts=3)), "re")
    device.send(lease, "failure", failure={"category": "timeout", "retryable": True})
    again = hub.plan(task["task_id"])
    assert again["stop"] is None and again["status"] != "cancelled"
    assert device.send(lease, "renew").status_code == 409


def test_cli_flags_and_owner_commands(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    cli = [sys.executable, "-m", "relay", "--state", str(tmp_path), "--port", str(port)]

    def run(*args):
        return json.loads(subprocess.check_output([*cli, *args], timeout=15))

    server = subprocess.Popen([*cli, "serve", "--max-task-usd", "2", "--max-project-usd-per-day", "7"])
    try:
        for _ in range(100):
            assert server.poll() is None
            try:
                httpx.get(f"http://127.0.0.1:{port}/v1/control", trust_env=False, timeout=1)
                break
            except httpx.ConnectError:
                time.sleep(0.1)
        refused = subprocess.run([*cli, "submit", "examples/task.json", "--key", "big"], capture_output=True, text=True)
        assert refused.returncode != 0 and "422" in refused.stderr and "per-task cap of 2" in refused.stderr
        assert run("control") == {"paused": False, "changed_at": None}
        assert run("pause")["paused"] is True and run("resume")["paused"] is False
        policy_file = tmp_path / "policy.json"
        policy_file.write_text(json.dumps(dict(POLICY, project="parser-demo")))
        created = run("policies", "add", str(policy_file))
        assert run("policies", "approve", created["policy_id"], created["digest"])["status"] == "approved"
        assert run("policies", "list")[0]["status"] == "approved"
        assert run("policies", "revoke", created["policy_id"], created["digest"])["status"] == "revoked"
        small = json.loads(open("examples/task.json").read())
        small.update(mode="manual", limits=dict(small["limits"], max_cost_usd=2))
        (tmp_path / "task.json").write_text(json.dumps(small))
        task = run("submit", str(tmp_path / "task.json"), "--key", "manual")
        shown = run("show", task["task_id"])
        assert {p["adapter"] for p in shown["eligible"]} == {"claude-code", "codex"}
        assigned = run("assign", task["task_id"], task["digest"], "local-mock", "codex")
        assert assigned["status"] == "queued" and assigned["approved_by"] == "owner"
        assert run("work")["status"] == "review"
        assert run("costs", "--group-by", "project")[0]["key"] == "parser-demo"
        (tmp_path / "other.json").write_text(json.dumps(dict(small, mode="assisted", objective="Stop this")))
        other = run("submit", str(tmp_path / "other.json"), "--key", "stop-me")
        assert run("stop", other["task_id"], other["digest"])["stop"]["state"] == "confirmed"
    finally:
        server.terminate()
        server.wait(timeout=10)
