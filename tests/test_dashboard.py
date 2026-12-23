import base64
import hashlib
import json
import re
import struct
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from relay.api import create_app
from relay.passkeys import PasskeyError, cbor_decode, challenge_for
from relay.sessions import Db, dashboard_db_path, issue_login_code

ROOT = Path(__file__).resolve().parents[1]
TASK = json.loads((ROOT / "examples" / "task.json").read_text())
RP_ID, ORIGIN = "localhost", "http://localhost:8765"
HOST = "http://127.0.0.1"


def b64e(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def b64d(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def cbor(value):
    def head(major, n):
        if n < 24:
            return bytes([major << 5 | n])
        for info, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
            if n < 1 << (8 * size):
                return bytes([major << 5 | info]) + n.to_bytes(size, "big")
    if isinstance(value, bool):
        return b"\xf5" if value else b"\xf4"
    if isinstance(value, int):
        return head(0, value) if value >= 0 else head(1, -1 - value)
    if isinstance(value, bytes):
        return head(2, len(value)) + value
    if isinstance(value, str):
        return head(3, len(value.encode())) + value.encode()
    if isinstance(value, list):
        return head(4, len(value)) + b"".join(cbor(v) for v in value)
    return head(5, len(value)) + b"".join(cbor(k) + cbor(v) for k, v in value.items())


class Authenticator:
    """A software passkey: ES256, user verifying, counting signatures."""

    def __init__(self, rp_id=RP_ID, origin=ORIGIN):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred_id = b"credential-id-0123456789abcdef"
        self.rp_id, self.origin, self.count = rp_id, origin, 0

    def _flags(self, uv=True, at=False):
        return 0x01 | (0x04 if uv else 0) | (0x40 if at else 0)

    def attest(self, challenge, fmt="none", alg=-7, uv=True, origin=None, rp_id=None, type_="webauthn.create"):
        numbers = self.key.public_key().public_numbers()
        cose = {1: 2, 3: alg, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")}
        auth = (hashlib.sha256((rp_id or self.rp_id).encode()).digest() + bytes([self._flags(uv, True)])
                + struct.pack(">I", self.count) + b"\0" * 16 + struct.pack(">H", len(self.cred_id))
                + self.cred_id + cbor(cose))
        client = json.dumps({"type": type_, "challenge": challenge, "origin": origin or self.origin}).encode()
        return {"credential_id": b64e(self.cred_id), "client_data_json": b64e(client),
                "attestation_object": b64e(cbor({"fmt": fmt, "attStmt": {}, "authData": auth}))}

    def assert_(self, challenge: bytes, uv=True, origin=None, rp_id=None, count=None, flip=False):
        self.count = self.count + 1 if count is None else count
        auth = (hashlib.sha256((rp_id or self.rp_id).encode()).digest() + bytes([self._flags(uv)])
                + struct.pack(">I", self.count))
        client = json.dumps({"type": "webauthn.get", "challenge": b64e(challenge),
                             "origin": origin or self.origin}).encode()
        sig = self.key.sign(auth + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        if flip:
            sig = sig[:-1] + bytes([sig[-1] ^ 1])
        return {"credential_id": b64e(self.cred_id), "authenticator_data": b64e(auth),
                "client_data_json": b64e(client), "signature": b64e(sig)}


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def hub(tmp_path):
    clock = Clock()
    app = create_app(tmp_path / "hub.sqlite", "owner", "worker", clock=clock, rp_id=RP_ID, origin=ORIGIN)
    app.state.clock = clock
    app.state.path = tmp_path / "hub.sqlite"
    return app


def bearer(app):
    return TestClient(app, base_url=HOST, headers={"Authorization": "Bearer owner"})


def login(app):
    """A browser-like client holding a session cookie. Returns (client, csrf token)."""
    code = issue_login_code(app.state.dashboard.db, app.state.clock())
    client = TestClient(app, base_url=HOST)
    response = client.get("/dashboard/login", params={"code": code})
    assert response.status_code == 200
    return client, response.json()["csrf_token"]


def submit(app, task=TASK, key="k1"):
    return bearer(app).post("/v1/tasks", json=task, headers={"Idempotency-Key": key}).json()


def same_origin(csrf):
    return {"X-CSRF-Token": csrf, "Origin": HOST}


# Sessions

def test_login_code_is_single_use_and_expires(hub):
    clock = hub.state.clock
    db = hub.state.dashboard.db
    code = issue_login_code(db, clock())
    client = TestClient(hub, base_url=HOST)
    assert client.get("/dashboard/login", params={"code": "wrong"}).status_code == 403
    first = client.get("/dashboard/login", params={"code": code})
    assert first.status_code == 200 and first.json()["csrf_token"]
    cookie = first.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/" in cookie
    assert TestClient(hub, base_url=HOST).get("/dashboard/login", params={"code": code}).status_code == 403
    late = issue_login_code(db, clock())
    clock.now += 301
    assert TestClient(hub, base_url=HOST).get("/dashboard/login", params={"code": late}).status_code == 403


def test_session_expires_after_twelve_hours(hub):
    client, _ = login(hub)
    assert client.get("/v1/devices").status_code == 200
    hub.state.clock.now += 12 * 3600 + 1
    assert client.get("/v1/devices").status_code == 403


def test_session_needs_csrf_and_same_origin(hub):
    client, csrf = login(hub)
    assert client.get("/v1/devices").status_code == 200  # reads need no CSRF token
    assert client.get("/v1/devices", headers={"Origin": "http://evil.example"}).status_code == 403
    body = {"worker_id": "desk-a"}
    assert client.post("/v1/devices/desk-a/revoke", headers={"Origin": HOST}).status_code == 403  # no CSRF
    assert client.post("/v1/devices/desk-a/revoke", headers={"X-CSRF-Token": "x", "Origin": HOST}).status_code == 403
    assert client.post("/v1/devices/desk-a/revoke",
                       headers={"X-CSRF-Token": csrf, "Origin": "http://evil.example"}).status_code == 403
    assert client.post("/v1/devices/desk-a/revoke", headers=same_origin(csrf)).status_code != 403
    assert client.get("/dashboard/session").json()["csrf_token"] == csrf
    assert body


def test_bearer_keeps_refusing_origin_and_cookie_cannot_mix(hub):
    owner = bearer(hub)
    assert owner.get("/v1/devices").status_code == 200
    assert owner.get("/v1/devices", headers={"Origin": HOST}).status_code == 403
    assert TestClient(hub, base_url=HOST, headers={"Authorization": "Bearer nope"}).get("/v1/devices").status_code == 403
    client, _ = login(hub)
    client.headers["Authorization"] = "Bearer nope"  # a bad bearer is never rescued by a cookie
    assert client.get("/v1/devices").status_code == 403
    assert TestClient(hub, base_url=HOST).get("/v1/devices").status_code == 403


def test_every_owner_router_accepts_a_session(hub):
    client, csrf = login(hub)
    for path in ("/v1/devices", "/v1/limits", "/v1/dashboard/tasks", "/v1/approvals", "/v1/passkeys"):
        assert client.get(path).status_code == 200, path
    task = submit(hub)
    assert client.get(f"/v1/tasks/{task['task_id']}/plan").status_code == 200
    assert client.get(f"/v1/tasks/{task['task_id']}/artifacts").status_code == 200
    assert client.delete("/v1/memory/parser-demo/none", headers=same_origin(csrf)).status_code != 403


def test_login_cli_prints_url(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    app = create_app(state / "hub.sqlite", "owner", "worker")
    out = subprocess.run([sys.executable, "-m", "relay", "--state", str(state), "dashboard"],
                         cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    assert re.fullmatch(r"http://127\.0\.0\.1:8765/dashboard/login\?code=[\w-]{20,}", out)
    code = out.split("code=")[1]
    app.state.dashboard.sessions.redeem(code)
    assert app.state.dashboard.sessions.redeem(code) is None


# Static files

def test_static_files_and_csp(hub):
    client = TestClient(hub, base_url=HOST)
    for path, kind in (("/dashboard/", "text/html"), ("/dashboard/app.js", "javascript"), ("/dashboard/style.css", "text/css"),
                       ("/dashboard/approve/" + "a" * 32, "text/html")):
        response = client.get(path)
        assert response.status_code == 200 and kind in response.headers["content-type"], path
        csp = response.headers["content-security-policy"]
        assert "script-src 'self'" in csp and "unsafe-inline" not in csp and "default-src 'none'" in csp
    assert client.get("/dashboard/../api.py").status_code == 404
    assert client.get("/dashboard/nothing.js").status_code == 404
    assert client.get("/dashboard/approve/not-an-id").status_code == 404
    for bare in ("/", "/dashboard"):
        response = client.get(bare, follow_redirects=False)
        assert response.status_code == 307 and response.headers["location"] == "/dashboard/", bare


def test_ui_never_uses_innerhtml_or_inline_script():
    for name in ("app.js", "approve.js", "team.js", "join.js"):
        source = (ROOT / "relay" / "dashboard" / name).read_text()
        assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(", source), name
    for name in ("index.html", "approve.html", "join.html"):
        html = (ROOT / "relay" / "dashboard" / name).read_text()
        assert not re.search(r"<script(?![^>]*\bsrc=)|\son\w+=|style=", html), name


# CBOR

def test_cbor_round_trip_and_rejects():
    value = {1: 2, -1: b"\x00" * 40, "k": [True, None, -300, "é"], 3: {-3: 2 ** 33}}
    value = {k: v for k, v in value.items() if k != "k"} | {"k": [True, -300, "é"]}
    assert cbor_decode(cbor(value))[0] == value
    for bad in (b"", b"\x5f", b"\xa1\x01", b"\x82\x01", b"\xa2\x01\x01\x01\x02", b"\xf9\x00\x00"):
        with pytest.raises(PasskeyError):
            cbor_decode(bad)


# Passkeys and approvals

def register(app, client, csrf, authenticator, **kwargs):
    options = client.post("/v1/passkeys/register/begin", headers=same_origin(csrf)).json()
    assert options["pubKeyCredParams"] == [{"type": "public-key", "alg": -7}]
    assert options["attestation"] == "none" and options["authenticatorSelection"]["userVerification"] == "required"
    assert options["rp"]["id"] == RP_ID
    return client.post("/v1/passkeys/register/finish", headers=same_origin(csrf),
                       json=authenticator.attest(options["challenge"], **kwargs)), options


def test_registration(hub):
    client, csrf = login(hub)
    authenticator = Authenticator()
    response, _ = register(hub, client, csrf, authenticator)
    assert response.status_code == 200, response.text
    assert client.get("/v1/passkeys").json()["credential_ids"] == [b64e(authenticator.cred_id)]
    again, _ = register(hub, client, csrf, authenticator)
    assert again.status_code == 403  # already registered


@pytest.mark.parametrize("kwargs", [
    {"fmt": "packed"}, {"alg": -257}, {"uv": False}, {"origin": "http://evil.example"},
    {"rp_id": "evil.example"}, {"type_": "webauthn.get"}])
def test_registration_refusals(hub, kwargs):
    client, csrf = login(hub)
    response, _ = register(hub, client, csrf, Authenticator(), **kwargs)
    assert response.status_code == 403, response.text
    assert client.get("/v1/passkeys").json()["credential_ids"] == []


def test_registration_challenge_is_single_use_and_session_only(hub):
    client, csrf = login(hub)
    options = client.post("/v1/passkeys/register/begin", headers=same_origin(csrf)).json()
    authenticator = Authenticator()
    body = authenticator.attest(options["challenge"])
    assert client.post("/v1/passkeys/register/finish", headers=same_origin(csrf), json=body).status_code == 200
    assert client.post("/v1/passkeys/register/finish", headers=same_origin(csrf), json=body).status_code == 403
    assert bearer(hub).post("/v1/passkeys/register/begin").status_code == 403
    wrong = client.post("/v1/passkeys/register/begin", headers=same_origin(csrf)).json()
    assert client.post("/v1/passkeys/register/finish", headers=same_origin(csrf),
                       json=Authenticator().attest(wrong["challenge"][::-1])).status_code == 403


def test_passkeys_need_configuration(tmp_path):
    app = create_app(tmp_path / "hub.sqlite", "owner", "worker")
    app.state.clock = lambda: 1_800_000_000.0
    client, csrf = login(app)
    assert client.post("/v1/passkeys/register/begin", headers=same_origin(csrf)).status_code == 409


class Phone:
    def __init__(self, hub):
        self.hub = hub
        self.http = TestClient(hub, base_url=HOST)  # no session, no bearer
        self.authenticator = Authenticator()
        client, csrf = login(hub)
        assert register(hub, client, csrf, self.authenticator)[0].status_code == 200
        self.client, self.csrf = client, csrf

    def request(self, task_id):
        pending = [a for a in bearer(self.hub).get("/v1/approvals").json() if a["task_id"] == task_id and a["state"] == "pending"]
        assert len(pending) == 1
        return pending[0]

    def decide(self, request_id, decision="approve", nonce=None, **kwargs):
        info = self.http.get(f"/v1/approvals/{request_id}")
        if info.status_code != 200:
            return info
        info = info.json()
        nonce = nonce or info["nonce"]
        challenge = challenge_for(request_id, info["digest"], info["nonce"], decision)
        body = self.authenticator.assert_(challenge, **kwargs)
        return self.http.post(f"/v1/approvals/{request_id}", json={"nonce": nonce, "decision": decision, **body})


def test_approval_request_created_with_pointer_only_notification(hub):
    sent = []

    class Recorder:
        name = "recorder"

        def send(self, message):
            sent.append(message)

    hub.state.dashboard.approvals.notifiers.append(Recorder())
    task = submit(hub)
    request = bearer(hub).get("/v1/approvals").json()[0]
    assert set(request) == {"request_id", "task_id", "digest", "state", "expires_at"}
    assert request["task_id"] == task["task_id"] and request["digest"] == task["digest"]
    assert request["expires_at"] == hub.state.clock() + 900 and request["state"] == "pending"
    assert len(bearer(hub).get("/v1/approvals").json()) == 1  # not duplicated
    import time
    for _ in range(50):
        if sent:
            break
        time.sleep(0.05)
    message = sent[0]
    assert set(message) == {"type", "request_id", "task_id", "title", "project", "assignment", "max_cost_usd", "url"}
    assert message["url"].endswith("/dashboard/approve/" + request["request_id"])
    blob = json.dumps(message)
    assert task["digest"] not in blob and "src/parser.py" not in blob and TASK["base_commit"] not in blob


def test_webhook_notifier_posts_pointer(tmp_path, monkeypatch):
    posts = []

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def post(self, url, json):
            posts.append((url, json))

            class Response:
                def raise_for_status(self):
                    pass
            return Response()

    monkeypatch.setattr("relay.approvals.httpx.Client", FakeClient)
    app = create_app(tmp_path / "hub.sqlite", "owner", "worker", rp_id=RP_ID, origin=ORIGIN,
                     webhook_url="https://hooks.example/relay")
    submit(app)
    import time
    for _ in range(50):
        if posts:
            break
        time.sleep(0.05)
    assert posts[0][0] == "https://hooks.example/relay" and posts[0][1]["type"] == "approval_request"


def test_passkey_approval_end_to_end(hub):
    phone = Phone(hub)
    task = submit(hub)
    request = phone.request(task["task_id"])
    page = phone.http.get(f"/v1/approvals/{request['request_id']}").json()
    assert page["digest"] == task["digest"] and page["credential_ids"] and page["rp_id"] == RP_ID
    response = phone.decide(request["request_id"])
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "queued"
    assert bearer(hub).get(f"/v1/tasks/{task['task_id']}/plan").json()["status"] == "queued"
    assert phone.decide(request["request_id"]).status_code == 409  # already decided


def test_passkey_reject(hub):
    phone = Phone(hub)
    task = submit(hub)
    request = phone.request(task["task_id"])
    assert phone.decide(request["request_id"], "reject").json()["status"] == "cancelled"


@pytest.mark.parametrize("kwargs", [
    {"uv": False}, {"origin": "http://evil.example"}, {"rp_id": "evil.example"}, {"flip": True}])
def test_assertion_refusals(hub, kwargs):
    phone = Phone(hub)
    task = submit(hub)
    request = phone.request(task["task_id"])
    assert phone.decide(request["request_id"], **kwargs).status_code == 403
    assert bearer(hub).get(f"/v1/tasks/{task['task_id']}/plan").json()["status"] == "awaiting_approval"


def test_assertion_signed_over_wrong_challenge_is_refused(hub):
    phone = Phone(hub)
    task = submit(hub)
    request = phone.request(task["task_id"])
    info = phone.http.get(f"/v1/approvals/{request['request_id']}").json()
    wrong = phone.authenticator.assert_(challenge_for(request["request_id"], "sha256:other", info["nonce"], "approve"))
    response = phone.http.post(f"/v1/approvals/{request['request_id']}", json={"nonce": info["nonce"], "decision": "approve", **wrong})
    assert response.status_code == 403 and "Challenge" in response.json()["detail"]


def test_nonce_is_single_use_and_unknown_nonce_refused(hub):
    phone = Phone(hub)
    task = submit(hub)
    request = phone.request(task["task_id"])
    info = phone.http.get(f"/v1/approvals/{request['request_id']}").json()
    challenge = challenge_for(request["request_id"], info["digest"], info["nonce"], "approve")
    body = {"nonce": info["nonce"], "decision": "approve", **phone.authenticator.assert_(challenge, flip=True)}
    assert phone.http.post(f"/v1/approvals/{request['request_id']}", json=body).status_code == 403
    good = {"nonce": info["nonce"], "decision": "approve", **phone.authenticator.assert_(challenge)}
    assert phone.http.post(f"/v1/approvals/{request['request_id']}", json=good).status_code == 403  # nonce spent
    assert phone.decide(request["request_id"], nonce="0" * 32).status_code == 403


def test_sign_count_must_increase(hub):
    phone = Phone(hub)
    first = submit(hub, key="a")
    assert phone.decide(phone.request(first["task_id"])["request_id"]).status_code == 200
    second = submit(hub, dict(TASK, objective="Another objective"), key="b")
    request = phone.request(second["task_id"])
    assert phone.decide(request["request_id"], count=1).status_code == 403  # replayed counter
    assert phone.decide(request["request_id"], count=5).status_code == 200


def test_changed_plan_invalidates_request(hub):
    phone = Phone(hub)
    task = submit(hub)
    request = phone.request(task["task_id"])
    info = phone.http.get(f"/v1/approvals/{request['request_id']}").json()
    store = hub.state.hub.store
    store.replan(task["task_id"], dict(task["plan"], reason="A different plan"))
    challenge = challenge_for(request["request_id"], info["digest"], info["nonce"], "approve")
    body = {"nonce": info["nonce"], "decision": "approve", **phone.authenticator.assert_(challenge)}
    response = phone.http.post(f"/v1/approvals/{request['request_id']}", json=body)
    assert response.status_code == 409 and "plan changed" in response.json()["detail"]
    assert store.get(task["task_id"])["status"] == "awaiting_approval"
    fresh = phone.request(task["task_id"])  # the new digest got its own request
    assert fresh["digest"] != request["digest"]
    assert phone.decide(fresh["request_id"]).status_code == 200


def test_expired_request_invalidates(hub):
    phone = Phone(hub)
    task = submit(hub)
    request = phone.request(task["task_id"])
    hub.state.clock.now += 901
    assert phone.decide(request["request_id"]).status_code == 409
    assert bearer(hub).get("/v1/approvals").json()[0]["state"] == "expired"
    renewed = bearer(hub).post(f"/v1/tasks/{task['task_id']}/approval-requests").json()
    assert phone.decide(renewed["request_id"]).status_code == 200


def test_unknown_or_malformed_request_ids(hub):
    http = TestClient(hub, base_url=HOST)
    assert http.get("/v1/approvals/" + "a" * 32).status_code == 404
    assert http.get("/v1/approvals/short").status_code == 404


def test_restricted_approval_needs_passkey_even_on_dashboard(hub):
    client, csrf = login(hub)
    restricted = submit(hub)
    assert restricted["task"]["classification"] == "restricted"
    decision = {"digest": restricted["digest"], "decision": "approve"}
    path = f"/v1/tasks/{restricted['task_id']}/decisions"
    assert client.post(path, json=decision, headers=same_origin(csrf)).status_code == 403
    assert client.post(path, json=dict(decision, decision="reject"), headers=same_origin(csrf)).status_code == 200
    standard = submit(hub, dict(TASK, classification="standard", objective="Plain task"), key="plain")
    path = f"/v1/tasks/{standard['task_id']}/decisions"
    assert client.post(path, json={"digest": standard["digest"], "decision": "approve"},
                       headers=same_origin(csrf)).json()["status"] == "queued"
    # The CLI (bearer) is unchanged.
    third = submit(hub, dict(TASK, objective="Third"), key="third")
    assert bearer(hub).post(f"/v1/tasks/{third['task_id']}/decisions",
                            json={"digest": third["digest"], "decision": "approve"}).json()["status"] == "queued"


def test_dashboard_decision_settles_the_pending_request(hub):
    client, csrf = login(hub)
    task = submit(hub, dict(TASK, classification="standard"), key="s")
    assert client.post(f"/v1/tasks/{task['task_id']}/decisions", headers=same_origin(csrf),
                       json={"digest": task["digest"], "decision": "approve"}).status_code == 200
    assert bearer(hub).get("/v1/approvals").json()[0]["state"] == "approved"


def test_dashboard_task_list(hub):
    task = submit(hub)
    rows = bearer(hub).get("/v1/dashboard/tasks").json()
    assert rows[0]["task_id"] == task["task_id"] and rows[0]["event_count"] == 0 and "events" not in rows[0]


def test_phone_signature_is_bound_to_decision(hub):
    phone = Phone(hub)
    task = submit(hub)
    request_id = phone.request(task["task_id"])["request_id"]
    path = f"/v1/approvals/{request_id}"
    info = phone.http.get(path).json()
    challenge = challenge_for(request_id, info["digest"], info["nonce"], "reject")
    body = {"nonce": info["nonce"], "decision": "approve", **phone.authenticator.assert_(challenge)}
    assert phone.http.post(path, json=body).status_code == 403
    assert hub.state.hub.store.get(task["task_id"])["status"] == "awaiting_approval"
