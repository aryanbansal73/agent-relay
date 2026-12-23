"""Instant phone push through UnifiedPush (relay.push, docs/backend-roadmap.md step 2)."""
import socket
import time

import pytest

from relay.push import endpoint_problem
from test_dashboard import TASK, bearer, hub, login, same_origin, submit  # noqa: F401  (fixture)
from test_phones import pair, phone

ENDPOINT = "https://ntfy.example.net/upAbC123?up=1"


def resolver(address):
    def resolve(host, port, type=0):
        return [(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]
    return resolve


@pytest.mark.parametrize("url, address, problem", [
    (ENDPOINT, "93.184.216.34", None),
    ("https://push.tail1234.ts.net/up", "100.101.102.103", None),
    ("http://ntfy.example.net/up", "93.184.216.34", "https"),
    ("https://user:pw@ntfy.example.net/up", "93.184.216.34", "credentials"),
    ("https://93.184.216.34/up", "93.184.216.34", "host name"),
    ("https://[::1]/up", "::1", "host name"),
    ("https://ntfy.example.net/up", "127.0.0.1", "public or tailnet"),
    ("https://ntfy.example.net/up", "192.168.1.1", "public or tailnet"),
    ("https://ntfy.example.net/up", "169.254.169.254", "public or tailnet"),
    ("https://ntfy.example.net/up", "::ffff:10.0.0.1", "public or tailnet"),
])
def test_endpoint_rules(url, address, problem):
    found = endpoint_problem(url, resolver(address))
    assert (found is None) if problem is None else (problem in found)


def setup_push(app, address="93.184.216.34"):
    dash = app.state.dashboard
    dash.resolve = resolver(address)
    posted = []
    dash.push._post = lambda url, body: posted.append((url, body))
    return posted


def wait_for(posted, n=1):
    for _ in range(100):
        if len(posted) >= n:
            return posted
        time.sleep(0.02)
    return posted


def test_only_a_phone_can_register_and_unregister(hub):
    setup_push(hub)
    assert bearer(hub).put("/v1/mobile/push", json={"endpoint": ENDPOINT}).status_code == 403
    client, csrf = login(hub)
    assert client.put("/v1/mobile/push", json={"endpoint": ENDPOINT}, headers=same_origin(csrf)).status_code == 403
    paired = pair(hub)
    app = phone(hub, paired["token"])
    assert app.put("/v1/mobile/push", json={"endpoint": ENDPOINT}).json() == {"phone_id": paired["phone_id"], "push": True}
    assert bearer(hub).get("/v1/phones").json()[0]["push"] is True
    assert app.delete("/v1/mobile/push").json()["push"] is False
    assert bearer(hub).get("/v1/phones").json()[0]["push"] is False


def test_bad_endpoints_are_refused(hub):
    setup_push(hub, address="10.0.0.5")
    response = phone(hub, pair(hub)["token"]).put("/v1/mobile/push", json={"endpoint": ENDPOINT})
    assert response.status_code == 422 and "public or tailnet" in response.json()["detail"]


def test_approval_request_pushes_a_pointer_only(hub):
    posted = setup_push(hub)
    phone(hub, pair(hub)["token"]).put("/v1/mobile/push", json={"endpoint": ENDPOINT})
    created = submit(hub)
    hub.state.dashboard.sync()
    [(url, body)] = wait_for(posted)
    assert url == ENDPOINT
    assert body["type"] == "approval_request" and body["task_id"] == created["task_id"]
    assert set(body) == {"type", "task_id", "request_id"}  # no title, project, plan or cost


def test_endpoint_rechecked_before_each_send(hub):
    posted = setup_push(hub)
    phone(hub, pair(hub)["token"]).put("/v1/mobile/push", json={"endpoint": ENDPOINT})
    hub.state.dashboard.resolve = resolver("127.0.0.1")  # DNS now points home
    submit(hub)
    hub.state.dashboard.sync()
    time.sleep(0.3)
    assert posted == []


def test_revoked_phone_gets_no_push(hub):
    posted = setup_push(hub)
    paired = pair(hub)
    phone(hub, paired["token"]).put("/v1/mobile/push", json={"endpoint": ENDPOINT})
    bearer(hub).delete(f"/v1/phones/{paired['phone_id']}")
    submit(hub)
    hub.state.dashboard.sync()
    time.sleep(0.3)
    assert posted == []


def test_review_pushes_once_and_existing_reviews_are_not_announced(hub):
    posted = setup_push(hub)
    dash = hub.state.dashboard
    ids = ["t-old"]
    dash.approvals._review_ids = lambda: list(ids)
    phone(hub, pair(hub)["token"]).put("/v1/mobile/push", json={"endpoint": ENDPOINT})
    dash.sync()  # first sync on this database: t-old is already in review, so it is not announced
    ids.append("t-new")
    dash.sync()
    dash.sync()
    time.sleep(0.3)
    assert [body for _, body in posted] == [{"type": "review", "task_id": "t-new"}]
