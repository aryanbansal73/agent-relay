"""Pairing the Android app by QR code, phone tokens and the mobile feed (docs/android-app.md)."""
import json
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from relay.api import worker_token_for
from relay.routing import iso

from test_dashboard import HOST, TASK, bearer, hub, login, same_origin, submit  # noqa: F401  (fixture)


def pair(app, name="Pixel"):
    code = bearer(app).post("/v1/phones/pairing").json()["code"]
    response = TestClient(app, base_url=HOST).post("/v1/phones/redeem", json={"code": code, "name": name})
    assert response.status_code == 200
    return response.json()


def phone(app, token):
    return TestClient(app, base_url=HOST, headers={"Authorization": f"Bearer {token}"})


def test_pairing_gives_a_qr_payload_and_a_single_use_code(hub):
    client, csrf = login(hub)
    created = client.post("/v1/phones/pairing", headers=same_origin(csrf)).json()
    query = parse_qs(urlparse(created["payload"]).query)
    assert created["payload"].startswith("relay://pair?") and query["code"] == [created["code"]]
    assert query["hub"] == ["http://localhost:8765"]
    assert created["qr"] and set("".join(created["qr"])) <= {"0", "1"} and len(created["qr"]) == len(created["qr"][0])
    anon = TestClient(hub, base_url=HOST)
    first = anon.post("/v1/phones/redeem", json={"code": created["code"], "name": "Pixel"})
    assert first.status_code == 200 and first.json()["token"].startswith("rphone_")
    assert anon.post("/v1/phones/redeem", json={"code": created["code"]}).status_code == 403


def test_pairing_code_expires(hub):
    code = bearer(hub).post("/v1/phones/pairing").json()["code"]
    hub.state.clock.now += 301
    assert TestClient(hub, base_url=HOST).post("/v1/phones/redeem", json={"code": code}).status_code == 403


def test_phone_reads_the_feed_and_approves_standard_tasks(hub):
    token = pair(hub)["token"]
    created = submit(hub, dict(TASK, classification="standard"), key="s1")
    feed = phone(hub, token).get("/v1/mobile/feed").json()
    item = next(i for i in feed["needs_you"] if i["task_id"] == created["task_id"])
    assert item["objective"] == TASK["objective"] and item["digest"] == created["digest"]
    assert feed["paused"] is False and feed["machines_live"] >= 1
    decided = phone(hub, token).post(f"/v1/tasks/{created['task_id']}/decisions",
                                     json={"digest": created["digest"], "decision": "approve"})
    assert decided.status_code == 200


def test_phone_cannot_approve_restricted_or_add_trust(hub):
    token = pair(hub)["token"]
    restricted = submit(hub)  # the example task is restricted
    client = phone(hub, token)
    refused = client.post(f"/v1/tasks/{restricted['task_id']}/decisions",
                          json={"digest": restricted["digest"], "decision": "approve"})
    assert refused.status_code == 403 and "passkey" in refused.json()["detail"]
    assert client.post("/v1/phones/pairing").status_code == 403
    assert client.post("/v1/devices/pairing-codes", json={"worker_id": "w1"}).status_code == 403
    assert client.put("/v1/routing/profiles/docs", json={}).status_code == 403
    assert client.post("/v1/control/pause", json={"paused": True}).status_code == 200


def test_revoked_or_browser_phone_tokens_are_refused(hub):
    paired = pair(hub)
    client = phone(hub, paired["token"])
    assert client.get("/v1/mobile/feed", headers={"Origin": "https://evil.example"}).status_code == 403
    assert [p["name"] for p in bearer(hub).get("/v1/phones").json()] == ["Pixel"]
    assert bearer(hub).delete(f"/v1/phones/{paired['phone_id']}").status_code == 200
    assert client.get("/v1/mobile/feed").status_code == 403
    assert phone(hub, "rphone_forged").get("/v1/mobile/feed").status_code == 403


def test_the_feed_names_your_own_signed_out_machines(hub):
    token = pair(hub)["token"]
    beat = {"schema_version": 1, "worker_id": "laptop-b", "os": "linux", "sandbox": "container",
            "sent_at": iso(hub.state.clock.now), "slots": {"total": 1, "busy": 0}, "tools": ["git"], "projects": [],
            "adapters": [{"adapter": "codex", "version": "1", "account_alias": "chatgpt-plan", "state": "auth_failed",
                          "egress": "provider_only", "login": "subscription"}]}
    worker = TestClient(hub, base_url=HOST, headers={"Authorization": f"Bearer {worker_token_for('worker', 'laptop-b')}"})
    assert worker.post("/v1/workers/heartbeat", json=beat).status_code == 200
    feed = phone(hub, token).get("/v1/mobile/feed").json()
    assert feed["signed_out"] == [{"worker_id": "laptop-b", "adapter": "codex"}] and feed["machines_live"] == 2
