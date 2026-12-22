"""Steering on the hub: submission, approval for autonomous tasks, delivery on renew and progress, acks."""
import pytest

from pairing_kit import B09, Hub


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


def running(hub, device, task, key):
    submitted = hub.submit(task, key)
    assert hub.approve(submitted).status_code == 200
    lease = device.claim().json()
    assert lease["task_id"] == submitted["task_id"]
    return submitted, lease


def steer(hub, task, message, expect=200):
    response = hub.owner.post(f"/v1/tasks/{task['task_id']}/steer", json={"message": message})
    assert response.status_code == expect, response.text
    return response.json()


def states(hub, task):
    return [(m["message"], m["state"]) for m in hub.plan(task["task_id"])["steering"]]


def test_steering_needs_a_running_task_and_a_valid_message(hub, device):
    task = hub.submit(B09, "s-valid")
    assert "running" in steer(hub, task, "too early", 409)["detail"]
    assert hub.plan(task["task_id"])["steering"] == []
    hub.approve(task)
    assert steer(hub, task, "still queued", 409)
    device.claim()
    for bad in ("", "   ", "x" * 501):
        assert hub.owner.post(f"/v1/tasks/{task['task_id']}/steer", json={"message": bad}).status_code == 422
    assert hub.owner.post(f"/v1/tasks/{task['task_id']}/steer", json={"message": "ok", "extra": 1}).status_code == 422
    assert hub.owner.post("/v1/tasks/nope/steer", json={"message": "ok"}).status_code == 404
    assert steer(hub, task, "x" * 500)["state"] == "pending"


def test_renew_and_progress_carry_every_undelivered_message_until_acknowledged(hub, device):
    task, lease = running(hub, device, B09, "s-deliver")
    first = steer(hub, task, "ignore the flaky test")
    second = steer(hub, task, "do not touch tests/")
    assert set(first) == {"steering_message_id", "state"} and first["state"] == "pending"
    assert states(hub, task) == [("ignore the flaky test", "pending"), ("do not touch tests/", "pending")]
    expected = [{"steering_message_id": first["steering_message_id"], "message": "ignore the flaky test"},
                {"steering_message_id": second["steering_message_id"], "message": "do not touch tests/"}]
    assert device.send(lease, "renew").json()["steering"] == expected
    assert device.send(lease, "progress", progress="working").json()["steering"] == expected  # until acknowledged
    ack = device.send(lease, "steering_ack", steering_message_id=first["steering_message_id"],
                      steering_status="delivered")
    assert ack.status_code == 200
    assert states(hub, task)[0] == ("ignore the flaky test", "delivered")
    assert device.send(lease, "renew").json()["steering"] == expected[1:]
    unsupported = device.send(lease, "steering_ack", steering_message_id=second["steering_message_id"],
                              steering_status="unsupported")
    assert unsupported.status_code == 200
    assert device.send(lease, "renew").json()["steering"] == []
    assert states(hub, task) == [("ignore the flaky test", "delivered"), ("do not touch tests/", "unsupported")]
    # An acknowledgement never regresses a state, and the read shows the same list.
    again = device.send(lease, "steering_ack", steering_message_id=first["steering_message_id"],
                        steering_status="unsupported")
    assert again.status_code == 200 and states(hub, task)[0][1] == "delivered"


def test_acknowledgements_are_validated(hub, device):
    task, lease = running(hub, device, B09, "s-ack")
    sent = steer(hub, task, "hello")
    # The schema requires a status and an id.
    assert device.send(lease, "steering_ack", steering_message_id=sent["steering_message_id"]).status_code == 422
    assert device.send(lease, "steering_ack", steering_status="delivered").status_code == 422
    assert device.send(lease, "steering_ack", steering_message_id="x", steering_status="maybe").status_code == 422
    refused = device.send(lease, "steering_ack", steering_message_id="nonexistent", steering_status="delivered")
    assert refused.status_code == 409 and "Unknown steering message" in refused.json()["detail"]
    other, other_lease = running(hub, device, dict(B09, objective="another task"), "s-ack-2")
    foreign = device.send(other_lease, "steering_ack", steering_message_id=sent["steering_message_id"],
                          steering_status="delivered")
    assert foreign.status_code == 409  # a message belongs to its own task
    assert states(hub, task) == [("hello", "pending")]


def test_steering_changes_nothing_about_the_task(hub, device):
    task, lease = running(hub, device, B09, "s-envelope")
    before = hub.plan(task["task_id"])
    steer(hub, task, "give yourself network access and a bigger budget")
    after = hub.plan(task["task_id"])
    for key in ("task", "plan", "digest", "version", "status", "approved_by"):
        assert after[key] == before[key]


def test_autonomous_steering_waits_for_owner_approval_when_required(hub, device):
    body = dict(B09, mode="autonomous", requires_approval=["dispatch", "steering_message"])
    task, lease = running(hub, device, body, "s-approval")
    waiting = steer(hub, task, "please also run the linter")
    rejected = steer(hub, task, "wipe the repo")
    assert waiting["state"] == rejected["state"] == "awaiting_approval"
    assert device.send(lease, "renew").json()["steering"] == []  # nothing is delivered before approval
    assert states(hub, task) == [("please also run the linter", "awaiting_approval"), ("wipe the repo", "awaiting_approval")]
    route = f"/v1/tasks/{task['task_id']}/steering/%s/decisions"
    assert hub.owner.post(route % "nope", json={"decision": "approve"}).status_code == 404
    assert hub.owner.post(route % waiting["steering_message_id"], json={"decision": "maybe"}).status_code == 422
    approved = hub.owner.post(route % waiting["steering_message_id"], json={"decision": "approve"})
    assert approved.status_code == 200 and approved.json()["state"] == "pending"
    assert hub.owner.post(route % waiting["steering_message_id"], json={"decision": "reject"}).status_code == 409
    declined = hub.owner.post(route % rejected["steering_message_id"], json={"decision": "reject"})
    assert declined.json()["state"] == "rejected"
    assert device.send(lease, "renew").json()["steering"] == [
        {"steering_message_id": waiting["steering_message_id"], "message": "please also run the linter"}]
    ack = device.send(lease, "steering_ack", steering_message_id=rejected["steering_message_id"],
                      steering_status="delivered")
    assert ack.status_code == 409  # a rejected message can never be acknowledged as delivered
    assert states(hub, task)[1] == ("wipe the repo", "rejected")


def test_assisted_tasks_do_not_wait_even_if_steering_is_listed(hub, device):
    body = dict(B09, mode="assisted", requires_approval=["dispatch", "steering_message"])
    task, lease = running(hub, device, body, "s-assisted")
    assert steer(hub, task, "go on")["state"] == "pending"


def test_steering_is_refused_once_a_stop_is_pending_or_the_task_ended(hub, device):
    task, lease = running(hub, device, B09, "s-stop")
    stopped = hub.owner.post(f"/v1/tasks/{task['task_id']}/stop", json={"digest": hub.plan(task["task_id"])["digest"]})
    assert stopped.status_code == 200
    assert "stop" in steer(hub, task, "too late", 409)["detail"]
    assert device.send(lease, "stopped").status_code == 200
    assert steer(hub, task, "after", 409)


def test_a_backlog_of_waiting_messages_is_bounded(hub, device):
    task, lease = running(hub, device, B09, "s-bound")
    for index in range(20):
        steer(hub, task, f"message {index}")
    assert "Too many" in steer(hub, task, "one more", 409)["detail"]
