"""Phase 5 pipelines: templates, step expansion, narrowing, must_differ_from, gates and stop cascades."""
import argparse
import json
from pathlib import Path

import pytest

from pairing_kit import B09, Hub
from relay import pipelines

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = json.loads((ROOT / "examples" / "pipeline.json").read_text())
RESULT = {"outcome": "no_change", "handoff_id": "ho_x"}
USAGE = {"source": "client_estimate", "cost_usd": 0}
ALL_ACTIONS = ["read_inputs", "edit_sandbox", "run_scoped_tests", "return_patch", "propose_handoff", "review_patch"]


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


def template(*steps, pipeline_id="t1"):
    return {"schema_version": 1, "pipeline_id": pipeline_id, "description": "test", "steps": list(steps)}


def step(name, **fields):
    return dict({"id": name, "role": "implement", "actions": ["read_inputs"]}, **fields)


def register(hub, body):
    return hub.owner.post("/v1/pipelines", json=body)


def parent_task(pipeline="diagnose-fix-review", **changes):
    return dict(B09, pipeline=pipeline, allowed_actions=ALL_ACTIONS, **changes)


def read(hub, task_id):
    response = hub.owner.get(f"/v1/tasks/{task_id}/plan")
    assert response.status_code == 200, response.text
    return response.json()


def steps_of(hub, parent_id):
    return {s["step_id"]: s for s in read(hub, parent_id)["steps"]}


def child(hub, parent_id, name):
    return read(hub, steps_of(hub, parent_id)[name]["task_id"])


def start(hub, body=TEMPLATE, **changes):
    assert register(hub, body).status_code == 200
    return hub.submit(parent_task(body["pipeline_id"], **changes), "k-" + body["pipeline_id"])


def run_step(hub, device, parent_id, name, *, log=None, send=True):
    """Approve a step's dispatch, claim it and (optionally) return its result. Returns (lease, child)."""
    task = child(hub, parent_id, name)
    assert task["status"] == "awaiting_approval", task
    assert hub.approve(task).status_code == 200
    lease = device.claim().json()
    assert lease and lease["task_id"] == task["task_id"]
    if log is not None:
        assert device.upload(lease, log, kind="test_log").status_code == 200
    if send:
        assert device.send(lease, "result", result=RESULT, usage=USAGE).status_code == 200
    return lease, child(hub, parent_id, name)


# Templates

def test_register_and_list_templates(hub):
    created = register(hub, TEMPLATE)
    assert created.status_code == 200 and created.json() == TEMPLATE
    assert hub.owner.get("/v1/pipelines").json() == [TEMPLATE]
    assert register(hub, TEMPLATE).status_code == 409


def test_pipeline_routes_need_owner_auth(hub):
    from fastapi.testclient import TestClient
    anonymous = TestClient(hub.app, base_url="http://127.0.0.1")
    assert anonymous.post("/v1/pipelines", json=TEMPLATE).status_code == 403
    assert anonymous.get("/v1/pipelines").status_code == 403
    worker = hub.local_worker
    assert worker.get("/v1/pipelines").status_code == 403


def test_the_handoff_pipeline_id_is_reserved(hub):
    refused = register(hub, dict(TEMPLATE, pipeline_id="parser-handoff"))
    assert refused.status_code == 422 and "reserved" in refused.json()["detail"]
    assert hub.owner.get("/v1/pipelines").json() == []


@pytest.mark.parametrize("body", [
    dict(TEMPLATE, schema_version=2),
    dict(TEMPLATE, steps=[]),
    dict(TEMPLATE, extra=1),
    template(step("a", gate="sometimes")),
    template(step("a", actions=[])),
    template(step("a"), step("a")),
    template(step("a", after=["ghost"])),
    template(step("a", must_differ_from=["ghost"])),
    template(step("a", after=["a"])),
    template(step("a", after=["b"]), step("b", after=["a"])),
])
def test_invalid_templates_are_refused(hub, body):
    assert register(hub, body).status_code == 422
    assert hub.owner.get("/v1/pipelines").json() == []


def test_unknown_pipeline_is_refused_at_submit(hub):
    refused = hub.owner.post("/v1/tasks", json=parent_task("nope"), headers={"Idempotency-Key": "k"})
    assert refused.status_code == 422 and "Unknown pipeline" in refused.json()["detail"]


# Expansion

def test_submit_creates_a_parent_and_one_child_per_step(hub, device):
    parent = start(hub)
    assert parent["status"] == "pipeline" and parent["task"]["pipeline"] == "diagnose-fix-review"
    assert [s["step_id"] for s in parent["steps"]] == ["diagnose", "fix", "review"]
    assert set(parent["steps"][0]) == {"step_id", "task_id", "status"}
    assert [s["status"] for s in parent["steps"]] == ["awaiting_approval", "blocked", "blocked"]
    diagnose, fix = child(hub, parent["task_id"], "diagnose"), child(hub, parent["task_id"], "fix")
    assert diagnose["parent_task_id"] == parent["task_id"] and diagnose["step_id"] == "diagnose"
    assert "steps" not in diagnose and "parent_task_id" not in parent
    assert diagnose["plan"]["worker_id"] == "desktop-a" and diagnose["plan"]["adapter"] == "claude-code"
    assert fix["status"] == "blocked" and "diagnose" in fix["waiting"] and "diagnose" in fix["plan"]["reason"]
    assert fix["plan"]["worker_id"] is None
    assert hub.approve(fix).status_code == 409  # a blocked step cannot be approved
    assert device.claim().json() is None  # nothing is dispatched before approval


def test_step_envelopes_only_narrow_the_parents(hub):
    parent = start(hub)
    fix = child(hub, parent["task_id"], "fix")["task"]
    assert fix["allowed_actions"] == ["read_inputs", "edit_sandbox", "run_scoped_tests", "return_patch"]
    assert fix["allowed_adapters"] == ["codex"]
    review = child(hub, parent["task_id"], "review")["task"]
    assert review["allowed_actions"] == ["read_inputs", "review_patch"]
    assert review["allowed_adapters"] == ["claude-code", "codex"]
    for name in ("diagnose", "fix", "review"):
        task = child(hub, parent["task_id"], name)["task"]
        assert "pipeline" not in task
        assert task["limits"] == parent["task"]["limits"] and task["classification"] == parent["task"]["classification"]
        assert set(task["allowed_actions"]) <= set(parent["task"]["allowed_actions"])
        assert set(task["allowed_adapters"]) <= set(parent["task"]["allowed_adapters"])


@pytest.mark.parametrize("changes, word", [
    ({"allowed_actions": ["read_inputs", "edit_sandbox", "run_scoped_tests", "return_patch"]}, "actions"),
    ({"allowed_adapters": ["claude-code"]}, "adapters"),
])
def test_a_step_that_would_widen_the_task_is_refused(hub, changes, word):
    assert register(hub, TEMPLATE).status_code == 200
    refused = hub.owner.post("/v1/tasks", json=dict(parent_task(), **changes), headers={"Idempotency-Key": "w"})
    assert refused.status_code == 422 and "widen" in refused.json()["detail"] and word in refused.json()["detail"]
    with hub.app.state.hub.store._transaction() as db:
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0  # nothing was created


def test_resubmitting_with_the_same_key_returns_the_same_pipeline(hub):
    first = start(hub)
    again = hub.submit(parent_task(), "k-diagnose-fix-review")
    assert again["task_id"] == first["task_id"] and again["steps"] == first["steps"]
    with hub.app.state.hub.store._transaction() as db:
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 4


# Sequencing, modes and must_differ_from

def test_steps_run_in_dependency_order_and_the_parent_completes(hub, device):
    parent = start(hub)
    pid = parent["task_id"]
    _, diagnose = run_step(hub, device, pid, "diagnose")
    assert diagnose["status"] == "review"
    fix = child(hub, pid, "fix")
    assert fix["status"] == "awaiting_approval" and fix["plan"]["adapter"] == "codex"  # unblocked and planned
    assert child(hub, pid, "review")["status"] == "blocked"
    assert "fix" in child(hub, pid, "review")["waiting"] and "diagnose" not in child(hub, pid, "review")["waiting"]
    assert read(hub, pid)["status"] == "pipeline"
    run_step(hub, device, pid, "fix", log="collected 3 items\n3 passed\n[exit 0]\n")
    review = child(hub, pid, "review")
    assert review["status"] == "awaiting_approval" and review["plan"]["adapter"] == "claude-code"  # differs from fix
    _, gated = run_step(hub, device, pid, "review")
    assert gated["status"] == "awaiting_approval" and gated["plan"]["worker_id"] == "desktop-a"
    assert read(hub, pid)["status"] == "pipeline"
    assert hub.approve(child(hub, pid, "review")).status_code == 200
    assert child(hub, pid, "review")["status"] == "review"
    assert read(hub, pid)["status"] == "review"
    assert all(s["status"] == "review" for s in read(hub, pid)["steps"])


def test_steps_obey_manual_mode(hub, device):
    parent = start(hub, mode="manual")
    diagnose = child(hub, parent["task_id"], "diagnose")
    assert diagnose["status"] == "queued" and diagnose["plan"]["worker_id"] is None
    assert [p["adapter"] for p in diagnose["eligible"]] == ["claude-code"]
    assert device.claim().json() is None


def test_steps_obey_global_pause_and_budgets(hub, device):
    parent = start(hub)
    task = child(hub, parent["task_id"], "diagnose")
    assert hub.approve(task).status_code == 200
    assert hub.owner.post("/v1/control/pause", json={"paused": True}).status_code == 200
    assert device.claim().json() is None
    assert "paused" in child(hub, parent["task_id"], "diagnose")["waiting"]
    assert hub.owner.post("/v1/control/pause", json={"paused": False}).status_code == 200
    assert device.claim().json()["task_id"] == task["task_id"]
    over = hub.owner.post("/v1/tasks", json=parent_task(limits=dict(B09["limits"], max_cost_usd=1000)),
                          headers={"Idempotency-Key": "big"})
    assert over.status_code == 422  # the parent's cap check applies to pipelines too


def test_steps_obey_autonomous_policy(hub, device):
    policy = {"project": "b09-demo", "allowed_adapters": ["claude-code", "codex"], "classifications": ["restricted"],
              "allowed_actions": ALL_ACTIONS, "max_cost_usd": 3, "expires_at": "2099-01-01T00:00:00Z"}
    created = hub.owner.post("/v1/policies", json=policy).json()
    hub.owner.post(f"/v1/policies/{created['policy_id']}/decisions",
                   json={"digest": created["digest"], "decision": "approve"})
    parent = start(hub, mode="autonomous")
    diagnose = child(hub, parent["task_id"], "diagnose")
    assert diagnose["status"] == "queued" and diagnose["approved_by"].startswith("policy:")
    assert device.claim().json()["task_id"] == diagnose["task_id"]


def test_must_differ_from_makes_the_step_wait_when_nothing_else_is_eligible(hub, device):
    body = template(step("a", prefer_adapters=["codex"]),
                    step("b", after=["a"], prefer_adapters=["codex"], must_differ_from=["a"]), pipeline_id="solo")
    parent = start(hub, body)
    pid = parent["task_id"]
    run_step(hub, device, pid, "a")
    waiting = child(hub, pid, "b")
    assert waiting["status"] == "queued" and waiting["plan"]["worker_id"] is None
    assert "must_differ_from" in waiting["plan"]["reason"] and "a" in waiting["plan"]["reason"]
    assert device.claim().json() is None
    assert read(hub, pid)["status"] == "pipeline"
    # an adapter that did not run step a would be eligible: a second step planned later sees only that one
    manual = start(hub, template(step("a", prefer_adapters=["codex"]),
                                 step("b", after=["a"], must_differ_from=["a"]), pipeline_id="duo"), mode="manual")
    run_step_manual = child(hub, manual["task_id"], "a")
    url = f"/v1/tasks/{run_step_manual['task_id']}/assign"
    assert hub.owner.post(url, json={"digest": run_step_manual["digest"], "worker_id": "desktop-a",
                                     "adapter": "codex"}).status_code == 200
    lease = device.claim().json()
    assert lease["plan"]["adapter"] == "codex"
    assert device.send(lease, "result", result=RESULT, usage=USAGE).status_code == 200
    second = child(hub, manual["task_id"], "b")
    assert second["status"] == "queued"
    assert [p["adapter"] for p in hub.plan(second["task_id"])["eligible"]] == ["claude-code"]  # codex ran a
    refused = hub.owner.post(f"/v1/tasks/{second['task_id']}/assign", json={
        "digest": second["digest"], "worker_id": "desktop-a", "adapter": "codex"})
    assert refused.status_code == 409


def test_must_differ_from_counts_every_attempt_that_ran(hub, device):
    parent = start(hub)
    pid = parent["task_id"]
    run_step(hub, device, pid, "diagnose")
    run_step(hub, device, pid, "fix", log="[exit 0]")
    fix_id = steps_of(hub, pid)["fix"]["task_id"]
    with hub.app.state.hub.store._transaction() as db:
        ran = {r[0] for r in db.execute("SELECT adapter FROM usage WHERE task_id = ?", (fix_id,))}
    assert ran == {"codex"}
    assert child(hub, pid, "review")["plan"]["adapter"] != "codex"


# Gates

def test_tests_pass_gate_stops_the_pipeline_on_a_failing_log(hub, device):
    parent = start(hub)
    pid = parent["task_id"]
    run_step(hub, device, pid, "diagnose")
    _, fix = run_step(hub, device, pid, "fix", log="1 failed\n[exit 1]\n")
    assert fix["status"] == "failed"
    review = child(hub, pid, "review")
    assert review["status"] == "cancelled"  # the stopped pipeline does not leave steps waiting
    assert read(hub, pid)["status"] == "failed"
    assert device.claim().json() is None


def test_tests_pass_gate_needs_a_test_log_and_uses_the_latest(hub, device):
    parent = start(hub)
    pid = parent["task_id"]
    run_step(hub, device, pid, "diagnose")
    _, fix = run_step(hub, device, pid, "fix")  # no test_log at all
    assert fix["status"] == "failed" and read(hub, pid)["status"] == "failed"
    again = start(hub, body=dict(TEMPLATE, pipeline_id="second"))
    run_step(hub, device, again["task_id"], "diagnose")
    lease, _ = run_step(hub, device, again["task_id"], "fix", log="[exit 1]", send=False)
    assert device.upload(lease, "ok\n[exit 0]", kind="test_log").status_code == 200  # the latest wins
    assert device.send(lease, "result", result=RESULT, usage=USAGE).status_code == 200
    assert child(hub, again["task_id"], "fix")["status"] == "review"
    assert child(hub, again["task_id"], "review")["status"] == "awaiting_approval"


def test_tests_pass_log_must_end_with_exit_zero(hub, device):
    parent = start(hub)
    run_step(hub, device, parent["task_id"], "diagnose")
    _, fix = run_step(hub, device, parent["task_id"], "fix", log="[exit 0]\nmore output after\n")
    assert fix["status"] == "failed"


def test_owner_approval_gate_waits_for_the_owner_digest(hub, device):
    parent = start(hub)
    pid = parent["task_id"]
    run_step(hub, device, pid, "diagnose")
    run_step(hub, device, pid, "fix", log="[exit 0]")
    before = child(hub, pid, "review")
    lease, gated = run_step(hub, device, pid, "review")
    assert gated["status"] == "awaiting_approval" and gated["digest"] != before["digest"]
    assert device.claim().json() is None  # approval of the gate does not re-dispatch the step
    assert read(hub, pid)["status"] == "pipeline"
    stale = hub.owner.post(f"/v1/tasks/{gated['task_id']}/decisions",
                           json={"digest": before["digest"], "decision": "approve"})
    assert stale.status_code == 409
    approved = hub.approve(gated)
    assert approved.status_code == 200 and approved.json()["status"] == "review"
    assert device.claim().json() is None
    assert read(hub, pid)["status"] == "review"


def test_rejecting_the_owner_gate_cancels_the_pipeline(hub, device):
    parent = start(hub)
    pid = parent["task_id"]
    run_step(hub, device, pid, "diagnose")
    run_step(hub, device, pid, "fix", log="[exit 0]")
    _, gated = run_step(hub, device, pid, "review")
    rejected = hub.owner.post(f"/v1/tasks/{gated['task_id']}/decisions",
                              json={"digest": gated["digest"], "decision": "reject"})
    assert rejected.status_code == 200 and rejected.json()["status"] == "cancelled"
    assert read(hub, pid)["status"] == "cancelled"


def test_an_autonomous_policy_never_approves_an_owner_gate(hub, device):
    policy = {"project": "b09-demo", "allowed_adapters": ["claude-code", "codex"], "classifications": ["restricted"],
              "allowed_actions": ALL_ACTIONS, "max_cost_usd": 3, "expires_at": "2099-01-01T00:00:00Z"}
    created = hub.owner.post("/v1/policies", json=policy).json()
    hub.owner.post(f"/v1/policies/{created['policy_id']}/decisions",
                   json={"digest": created["digest"], "decision": "approve"})
    parent = start(hub, mode="autonomous")
    pid = parent["task_id"]
    for name, log in (("diagnose", None), ("fix", "[exit 0]"), ("review", None)):
        task = child(hub, pid, name)
        lease = device.claim().json()
        assert lease["task_id"] == task["task_id"]
        if log:
            device.upload(lease, log, kind="test_log")
        assert device.send(lease, "result", result=RESULT, usage=USAGE).status_code == 200
    assert child(hub, pid, "review")["status"] == "awaiting_approval"
    hub.app.state.hub.store.get(pid)
    assert child(hub, pid, "review")["status"] == "awaiting_approval" and device.claim().json() is None


def test_a_failed_step_fails_the_parent_and_stops_the_rest(hub, device):
    parent = start(hub)
    pid = parent["task_id"]
    task = child(hub, pid, "diagnose")
    hub.approve(task)
    lease = device.claim().json()
    failure = {"category": "agent_error", "retryable": False}
    r = device.send(lease, "failure", failure=failure); assert r.status_code == 200, r.text
    assert child(hub, pid, "diagnose")["status"] == "failed"
    assert read(hub, pid)["status"] == "failed"
    assert {s["status"] for n, s in steps_of(hub, pid).items() if n != "diagnose"} == {"cancelled"}


# Stop and cancel

def test_stopping_the_parent_stops_running_steps_and_cancels_the_rest(hub, device):
    parent = start(hub)
    pid = parent["task_id"]
    task = child(hub, pid, "diagnose")
    hub.approve(task)
    lease = device.claim().json()
    stopped = hub.owner.post(f"/v1/tasks/{pid}/stop", json={"digest": parent["digest"]})
    assert stopped.status_code == 200, stopped.text
    body = stopped.json()
    assert body["status"] == "pipeline" and body["stop"]["state"] == "pending" and body["stop_pending"]
    statuses = {s["step_id"]: s["status"] for s in body["steps"]}
    assert statuses == {"diagnose": "running", "fix": "cancelled", "review": "cancelled"}
    assert child(hub, pid, "diagnose")["stop"]["state"] == "pending"
    answer = device.send(lease, "renew")
    assert answer.json()["stop"] is True
    assert device.send(lease, "stopped").status_code == 200
    final = read(hub, pid)
    assert final["status"] == "cancelled" and final["stop"]["state"] == "confirmed" and final["stop_confirmed"]
    assert child(hub, pid, "diagnose")["status"] == "cancelled"


def test_stopping_an_idle_parent_cancels_everything_at_once(hub):
    parent = start(hub)
    stopped = hub.owner.post(f"/v1/tasks/{parent['task_id']}/stop", json={"digest": parent["digest"]}).json()
    assert stopped["status"] == "cancelled" and stopped["stop"]["state"] == "confirmed"
    assert {s["status"] for s in stopped["steps"]} == {"cancelled"}
    stale = hub.owner.post(f"/v1/tasks/{parent['task_id']}/stop", json={"digest": "sha256:old"})
    assert stale.status_code == 409


def test_cancelling_the_parent_cancels_its_children(hub, device):
    parent = start(hub)
    pid = parent["task_id"]
    cancelled = hub.owner.post(f"/v1/tasks/{pid}/decisions", json={"digest": parent["digest"], "decision": "cancel"})
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    assert {s["status"] for s in read(hub, pid)["steps"]} == {"cancelled"}
    assert device.claim().json() is None
    other = hub.owner.post(f"/v1/tasks/{pid}/decisions", json={"digest": parent["digest"], "decision": "approve"})
    assert other.status_code == 409


def test_approving_a_parent_is_not_allowed(hub):
    parent = start(hub)
    refused = hub.owner.post(f"/v1/tasks/{parent['task_id']}/decisions",
                             json={"digest": parent["digest"], "decision": "approve"})
    assert refused.status_code == 409


def test_cancelling_one_step_cancels_the_pipeline(hub):
    parent = start(hub)
    task = child(hub, parent["task_id"], "diagnose")
    hub.owner.post(f"/v1/tasks/{task['task_id']}/decisions", json={"digest": task["digest"], "decision": "cancel"})
    assert read(hub, parent["task_id"])["status"] == "cancelled"
    assert {s["status"] for s in read(hub, parent["task_id"])["steps"]} == {"cancelled"}


# Hub surface

def test_dashboard_listing_exposes_steps(hub):
    parent = start(hub)
    hub.owner.get("/v1/dashboard/tasks")
    listing = {t["task_id"]: t for t in hub.owner.get("/v1/dashboard/tasks").json()}
    assert [s["step_id"] for s in listing[parent["task_id"]]["steps"]] == ["diagnose", "fix", "review"]
    assert listing[steps_of(hub, parent["task_id"])["fix"]["task_id"]]["parent_task_id"] == parent["task_id"]
    app_js = (ROOT / "relay" / "dashboard" / "app.js").read_text()
    assert "t.steps" in app_js and "innerHTML" not in app_js


def test_pipeline_cli_commands_call_the_owner_routes(hub, tmp_path):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    pipelines.add_commands(commands)
    file = tmp_path / "pipeline.json"
    file.write_text(json.dumps(TEMPLATE))
    added = pipelines.request(hub.owner, parser.parse_args(["pipelines", "add", str(file)]))
    assert added.status_code == 200
    listed = pipelines.request(hub.owner, parser.parse_args(["pipelines", "list"]))
    assert listed.json() == [TEMPLATE]


def test_pipelines_survive_a_restart(tmp_path):
    first = Hub(tmp_path)
    parent = start(first)
    first.close()
    second = Hub(tmp_path)
    try:
        assert second.owner.get("/v1/pipelines").json() == [TEMPLATE]
        assert [s["step_id"] for s in read(second, parent["task_id"])["steps"]] == ["diagnose", "fix", "review"]
    finally:
        second.close()
