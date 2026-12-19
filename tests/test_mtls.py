import subprocess
import re
"""Phase 4 worker listener: TLS 1.3, certificate checks on every request, routes and device identity."""
import hashlib
import socket
import ssl
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient

from pairing_kit import B09, Device, Hub, csr_pem, key_pem, new_key
from relay.ca import load_csr
from relay.device_api import create_worker_app

USAGE = {"source": "client_estimate", "cost_usd": 0}
TLS_REFUSED = (httpx.TransportError, ssl.SSLError, ConnectionError)


@pytest.fixture
def hub(tmp_path):
    hub = Hub(tmp_path)
    yield hub
    hub.close()


def refused(call):
    """A connection the TLS layer refuses, or a request the registry answers with 403."""
    try:
        response = call()
    except TLS_REFUSED:
        return True
    return response.status_code == 403


def raw_tls(hub, context, server_hostname="relay-hub"):
    sock = socket.create_connection(("127.0.0.1", hub.gateway.port), timeout=5)
    return context.wrap_socket(sock, server_hostname=server_hostname)


def peer_chain_der(hub, tls):
    """The certificate chain the hub sent, as DER. Python 3.13 has get_unverified_chain; 3.12 asks openssl."""
    if hasattr(tls, "get_unverified_chain"):
        return tls.get_unverified_chain()
    out = subprocess.run(["openssl", "s_client", "-connect", f"127.0.0.1:{hub.gateway.port}", "-servername", "relay-hub",
                          "-tls1_3", "-showcerts"], input=b"", capture_output=True, timeout=20).stdout.decode()
    pems = re.findall(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", out, re.S)
    return [ssl.PEM_cert_to_DER_cert(pem + "\n") for pem in pems]


def test_tls_identity_the_worker_pins(hub):
    """What the Rust worker relies on: TLS 1.3, name relay-hub, the CA in the chain, ALPN http/1.1."""
    pinning = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    pinning.check_hostname, pinning.verify_mode = False, ssl.CERT_NONE
    pinning.set_alpn_protocols(["h2", "http/1.1"])
    with raw_tls(hub, pinning) as tls:
        assert tls.version() == "TLSv1.3"
        assert tls.selected_alpn_protocol() == "http/1.1"
        chain = peer_chain_der(hub, tls)
    assert len(chain) == 2
    assert "sha256:" + hashlib.sha256(chain[1]).hexdigest() == hub.ca.hub_fingerprint
    verifying = hub.client_context()
    with raw_tls(hub, verifying, "relay-hub") as tls:
        assert tls.getpeercert()["subject"] == ((("commonName", "relay-hub"),),)
    old = hub.client_context()
    old.minimum_version = ssl.TLSVersion.TLSv1_2
    old.maximum_version = ssl.TLSVersion.TLSv1_2
    with pytest.raises(ssl.SSLError):
        raw_tls(hub, old)


def test_requests_without_a_device_certificate(hub):
    device = hub.enroll("desktop-a")
    with hub.tls_client() as client:
        for path in ("/v1/workers/heartbeat", "/v1/leases/claim", "/v1/leases/x/events", "/v1/leases/x/artifacts",
                     "/v1/devices/renew", "/v1/memory/search"):
            assert client.post(path, json={}).status_code == 403, path
        # A client-supplied identity header is stripped and never trusted.
        forged = {"X-Relay-Device": "desktop-a", "X-Client-Cert": device.cert_pem.replace("\n", ""),
                  "X-Forwarded-Client-Cert": "desktop-a"}
        assert client.post("/v1/leases/claim", json={"worker_id": "desktop-a"}, headers=forged).status_code == 403


def test_identity_header_does_not_override_the_certificate(hub):
    a, b = hub.enroll("desktop-a"), hub.enroll("desktop-b")
    assert b.beat().status_code == 200
    with a.client() as client:
        body = {"worker_id": "desktop-b"}
        assert client.post("/v1/leases/claim", json=body, headers={"X-Relay-Device": "desktop-b"}).status_code == 403


def test_worker_app_refuses_scopes_not_built_by_the_gateway(hub):
    direct = TestClient(create_worker_app(hub.ctx), base_url="https://127.0.0.1")
    assert direct.post("/v1/enroll", json={"code": "x", "csr_pem": "x"}).status_code == 403
    assert direct.post("/v1/workers/heartbeat", json={}, headers={"X-Relay-Device": "desktop-a"}).status_code == 403


def test_unknown_certificates_are_rejected(hub, tmp_path):
    hub.enroll("desktop-a")
    key = new_key()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "desktop-a")])
    now = datetime.now(timezone.utc)
    self_signed = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                   .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
                   .not_valid_after(now + timedelta(days=1)).sign(key, hashes.SHA256()))
    pem = self_signed.public_bytes(serialization.Encoding.PEM).decode()
    assert refused(lambda: Device(hub, "desktop-a", key, pem).beat())

    # A certificate from another hub's CA with the same name.
    from relay.ca import CA
    other = CA(tmp_path / "other-ca")
    cert, _ = other.issue_device(load_csr(csr_pem(key, "desktop-a"))[0], "desktop-a", time.time())
    assert refused(lambda: Device(hub, "desktop-a", key, cert.public_bytes(serialization.Encoding.PEM).decode()
                                  ).beat())

    # Signed by this hub's CA but never recorded in the registry: refused by the serial lookup.
    cert, _ = hub.ca.issue_device(load_csr(csr_pem(key, "desktop-a"))[0], "desktop-a", time.time())
    stray = Device(hub, "desktop-a", key, cert.public_bytes(serialization.Encoding.PEM).decode())
    response = stray.beat()
    assert response.status_code == 403 and "Unknown device certificate" in response.text

    # The server certificate lacks clientAuth, so it cannot act as a device.
    server_cert, server_key = hub.ca.server_files
    context = hub.client_context()
    context.load_cert_chain(server_cert, server_key)
    with httpx.Client(base_url=hub.url, verify=context, trust_env=False) as client:
        assert refused(lambda: client.post("/v1/leases/claim", json={"worker_id": "relay-hub"}))


def test_expired_certificates_are_rejected(hub):
    device = hub.enroll("desktop-a")
    assert device.beat().status_code == 200
    # The registry checks not_after with the hub clock on every request, even on an open connection.
    with device.client() as client:
        assert client.post("/v1/leases/claim", json={"worker_id": "desktop-a"}).status_code == 200
        hub.clock.now += 24 * 3600 + 1
        response = client.post("/v1/leases/claim", json={"worker_id": "desktop-a"})
        assert response.status_code == 403 and "expired" in response.text
    # A certificate that has expired in real time fails the TLS handshake itself.
    key = new_key()
    cert, _ = hub.ca.issue_device(load_csr(csr_pem(key, "desktop-a"))[0], "desktop-a", time.time() - 2 * 86400)
    old = Device(hub, "desktop-a", key, cert.public_bytes(serialization.Encoding.PEM).decode())
    with pytest.raises(TLS_REFUSED):
        old.beat().raise_for_status()


def test_revoked_device_is_rejected_everywhere(hub):
    device = hub.enroll("desktop-a")
    device.beat()
    task = hub.submit(B09, "revoked")
    hub.approve(task)
    lease = device.claim().json()
    assert device.upload(lease).status_code == 200
    assert hub.revoke("desktop-a").status_code == 200
    with device.client() as client:
        assert client.post("/v1/memory/search", json={"query": "parser"},
                           headers={"Authorization": "Bearer x.y"}).status_code == 403
    for response in (device.beat(), device.claim(), device.send(lease, "renew"), device.upload(lease),
                     device.renew_cert()[0]):
        assert response.status_code == 403, response.text
        assert "revoked" in response.json()["detail"]


def test_owner_routes_are_not_served_on_the_worker_listener(hub):
    device = hub.enroll("desktop-a")
    task = hub.submit(B09, "owner-routes")
    with device.client() as client:
        for method, path in (("POST", "/v1/tasks"), ("GET", f"/v1/tasks/{task['task_id']}/plan"),
                             ("POST", f"/v1/tasks/{task['task_id']}/decisions"),
                             ("GET", f"/v1/tasks/{task['task_id']}/artifacts"),
                             ("GET", f"/v1/tasks/{task['task_id']}/reconcile"),
                             ("GET", "/v1/devices"), ("POST", "/v1/devices/pairing-codes"),
                             ("POST", "/v1/devices/desktop-a/revoke"), ("DELETE", "/v1/memory/parser-demo/x"),
                             ("GET", "/v1/devices/enrollments/x/decision"), ("GET", "/docs"),
                             ("GET", "/openapi.json")):
            response = client.request(method, path, json={}, headers={"Authorization": "Bearer owner"})
            assert response.status_code == 404, (method, path, response.status_code)


def test_worker_listener_routes_are_not_served_on_the_owner_listener(hub):
    device = hub.enroll("desktop-a")
    for path in ("/v1/enroll", "/v1/devices/renew"):
        assert hub.owner.post(path, json={"csr_pem": csr_pem(new_key(), "desktop-a")}).status_code == 404
    assert hub.owner.get(f"/v1/enroll/{'0' * 32}").status_code == 404
    # Identity headers mean nothing on the owner listener either.
    headers = {"X-Relay-Device": "desktop-a", "X-Client-Cert": device.cert_pem.replace("\n", "")}
    with TestClient(hub.app, base_url="http://127.0.0.1", headers=headers) as anonymous:
        assert anonymous.post("/v1/leases/claim", json={"worker_id": "desktop-a"}).status_code == 403


def test_body_worker_id_must_match_the_certificate(hub):
    a, b = hub.enroll("desktop-a"), hub.enroll("desktop-b")
    assert b.beat().status_code == 200
    spoof = a.beat(worker_id="desktop-b")
    assert spoof.status_code == 403 and "does not match" in spoof.text
    assert a.claim(worker_id="desktop-b").status_code == 403
    assert a.claim(worker_id="local-mock").status_code == 403


def test_heartbeat_records_the_presented_certificate_expiry(hub):
    device = hub.enroll("desktop-a")
    assert device.beat().status_code == 200
    expiry = x509.load_pem_x509_certificate(device.cert_pem.encode()).not_valid_after_utc
    listed = hub.owner.get("/v1/devices").json()["devices"][0]
    assert listed["cert_expires_at"] == expiry.isoformat()
    assert listed["last_seen"] is not None


def test_renewal_keeps_the_old_certificate_until_it_expires(hub):
    hub.clock.now -= 3600  # The first certificate was issued an hour ago.
    device = hub.enroll("desktop-a")
    hub.clock.now += 3600
    response, key = device.renew_cert()
    assert response.status_code == 200, response.text
    renewed = Device(hub, "desktop-a", key, response.json()["certificate_pem"])
    assert response.json()["ca_pem"] == hub.ca.ca_pem
    cert = x509.load_pem_x509_certificate(renewed.cert_pem.encode())
    assert cert.subject.rfc4514_string() == "CN=desktop-a" and renewed.serial != device.serial
    assert device.beat().status_code == 200 and renewed.beat().status_code == 200
    assert len(hub.owner.get("/v1/devices").json()["devices"][0]["active_certificates"]) == 2

    hub.clock.now += 23 * 3600 + 60
    assert device.beat().status_code == 403
    assert renewed.beat().status_code == 200

    with renewed.client() as client:
        wrong = client.post("/v1/devices/renew", json={"csr_pem": csr_pem(new_key(), "desktop-b")})
        assert wrong.status_code == 403
        assert client.post("/v1/devices/renew", json={"csr_pem": "junk"}).status_code == 422


def test_leases_and_memory_belong_to_the_device_that_claimed_them(hub):
    a, b = hub.enroll("desktop-a"), hub.enroll("desktop-b")
    a.beat(projects=["b09-demo"])
    b.beat(projects=["parser-demo"])
    hub.approve(hub.submit(B09, "a-task"))
    lease = a.claim().json()
    assert b.send(lease, "renew").status_code == 403
    assert b.upload(lease).status_code == 403
    # Local leases (shared worker token) are not usable on the worker listener.
    assert a.send({"lease_id": "f" * 32, "attempt_id": "f" * 32}, "renew").status_code == 403
    with b.client() as client:
        token = f"{lease['lease_id']}.{'0' * 64}"
        assert client.post("/v1/memory/search", json={"query": "parser"},
                           headers={"Authorization": f"Bearer {token}"}).status_code == 403
    assert a.send(lease, "renew").status_code == 200


def test_two_workers_with_different_account_aliases_claim_only_their_own(hub):
    a, b = hub.enroll("desktop-a"), hub.enroll("laptop-b")
    assert a.beat(projects=["b09-demo"], alias="personal-claude").status_code == 200
    assert b.beat(projects=["parser-demo"], alias="work-codex", adapters=("codex", "claude-code")).status_code == 200
    first = hub.submit(B09, "for-a")
    second = hub.submit(dict(B09, project="parser-demo", allowed_adapters=["codex"]), "for-b")
    assert (first["plan"]["worker_id"], second["plan"]["worker_id"]) == ("desktop-a", "laptop-b")
    hub.approve(first)
    hub.approve(second)
    assert a.claim(worker_id="laptop-b").status_code == 403
    lease_b = b.claim().json()
    assert lease_b["task_id"] == second["task_id"] and lease_b["plan"]["adapter"] == "codex"
    assert b.claim().json() is None
    lease_a = a.claim().json()
    assert lease_a["task_id"] == first["task_id"]
    assert a.send(lease_a, "result", result={"outcome": "no_change", "handoff_id": "ho_a"}, usage=USAGE).status_code == 200
    assert b.send(lease_b, "result", result={"outcome": "no_change", "handoff_id": "ho_b"}, usage=USAGE).status_code == 200
    assert hub.plan(first["task_id"])["status"] == hub.plan(second["task_id"])["status"] == "review"


def test_malformed_http_is_answered_and_closed(hub):
    with raw_tls(hub, hub.client_context(), "relay-hub") as tls:
        tls.sendall(b"NONSENSE\r\n\r\n")
        assert tls.recv(100).startswith(b"HTTP/1.1 400")
    with hub.tls_client() as client:
        response = client.post("/v1/enroll", content=b"x" * (9 * 1024 * 1024),
                               headers={"content-type": "application/json"})
        assert response.status_code == 413
    with raw_tls(hub, hub.client_context(), "relay-hub") as tls:
        body = b'{"code": "x", "csr_pem": "y"}'
        tls.sendall(b"POST /v1/enroll HTTP/1.1\r\nHost: relay-hub\r\nContent-Type: application/json\r\n"
                    b"Expect: 100-continue\r\nContent-Length: %d\r\n\r\n" % len(body))
        assert tls.recv(100).startswith(b"HTTP/1.1 100")
        tls.sendall(body)
        assert b"403 Forbidden" in tls.recv(1000)
