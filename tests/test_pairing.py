"""Phase 4 enrollment on the hub: pairing codes, owner checks, issuance, pickup and the CLI."""
import hashlib
import json
import os
import re
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import time
from datetime import timedelta

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID

from pairing_kit import Hub, csr_pem, key_pem, new_key
from relay import db as dbs
from relay.api import worker_token_for
from relay.ca import CA, spki_fingerprint
from relay.gateway import reloader, server_context


@pytest.fixture
def hub(tmp_path):
    hub = Hub(tmp_path)
    yield hub
    hub.close()


def enroll_request(hub, code, csr):
    with hub.tls_client() as client:
        return client.post("/v1/enroll", json={"code": code, "csr_pem": csr})


def test_pairing_code_shape_and_storage(hub, tmp_path):
    issued = hub.pair("desktop-a")
    assert set(issued) == {"code", "worker_id", "expires_at", "hub_fingerprint", "worker_url"}
    assert re.fullmatch(r"[A-Z2-7]{4}(-[A-Z2-7]{4}){4}", issued["code"])
    assert issued["worker_url"] == hub.url
    der = hub.ca.certificate.public_bytes(serialization.Encoding.DER)
    assert issued["hub_fingerprint"] == "sha256:" + hashlib.sha256(der).hexdigest()
    # Only the code's SHA-256 is stored.
    if dbs.url():
        with dbs.connect(tmp_path / "hub.sqlite.devices.sqlite") as db:
            raw = repr([tuple(r) for r in db.execute("SELECT * FROM pairing_codes")]).encode()
    else:
        raw = (tmp_path / "hub.sqlite.devices.sqlite").read_bytes()
    assert issued["code"].encode() not in raw and issued["code"].replace("-", "").encode() not in raw
    # The CA directory and keys are private to the owner.
    assert stat.S_IMODE(os.stat(tmp_path / "ca").st_mode) == 0o700
    for name in ("ca.key", "ca.pem", "server.key", "server.pem"):
        assert stat.S_IMODE(os.stat(tmp_path / "ca" / name).st_mode) == 0o600


def test_pairing_code_refusals(hub):
    for worker_id, status in (("local-mock", 422), ("Not A Slug", 422)):
        assert hub.owner.post("/v1/devices/pairing-codes", json={"worker_id": worker_id}).status_code == status
    hub.enroll("desktop-a")
    assert hub.owner.post("/v1/devices/pairing-codes", json={"worker_id": "desktop-a"}).status_code == 409
    # Owner authentication is required.
    assert hub.local_worker.post("/v1/devices/pairing-codes", json={"worker_id": "x"}).status_code == 403
    hub.ctx.worker_url = None
    assert hub.owner.post("/v1/devices/pairing-codes", json={"worker_id": "desktop-b"}).status_code == 409


def test_full_enrollment_issues_a_pinned_device_certificate(hub):
    code = hub.pair("desktop-a")["code"]
    key = new_key()
    # Codes are accepted without the display dashes and in lower case.
    response = enroll_request(hub, code.replace("-", "").lower(), csr_pem(key, "desktop-a"))
    assert response.status_code == 200, response.text
    enrollment = response.json()
    assert re.fullmatch(r"[0-9a-f]{32}", enrollment["enrollment_id"])
    assert enrollment["device_fingerprint"] == spki_fingerprint(key.public_key())

    listing = hub.owner.get("/v1/devices").json()
    assert listing["enrollments"] == [{
        "enrollment_id": enrollment["enrollment_id"], "worker_id": "desktop-a",
        "device_fingerprint": enrollment["device_fingerprint"], "status": "pending",
        "expires_at": enrollment["expires_at"]}]
    with hub.tls_client() as client:
        assert client.get(f"/v1/enroll/{enrollment['enrollment_id']}").json()["status"] == "pending"
        decided = hub.decide(enrollment["enrollment_id"], fingerprint=enrollment["device_fingerprint"])
        assert decided.status_code == 200 and decided.json()["status"] == "issued"
        issued = client.get(f"/v1/enroll/{enrollment['enrollment_id']}").json()
        # After pickup the enrollment ID stops working.
        assert client.get(f"/v1/enroll/{enrollment['enrollment_id']}").status_code == 404
    assert issued["status"] == "issued" and issued["ca_pem"] == hub.ca.ca_pem

    cert = x509.load_pem_x509_certificate(issued["certificate_pem"].encode())
    assert cert.subject.rfc4514_string() == "CN=desktop-a"
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.UniformResourceIdentifier) == ["relay://worker/desktop-a"]
    assert list(cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [
        ExtendedKeyUsageOID.CLIENT_AUTH]
    assert not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert 0 < cert.serial_number < 2**128
    assert cert.not_valid_after_utc - cert.not_valid_before_utc == timedelta(hours=24, minutes=5)
    assert cert.public_key().public_numbers() == key.public_key().public_numbers()
    cert.verify_directly_issued_by(hub.ca.certificate)
    device = hub.owner.get("/v1/devices").json()["devices"][0]
    assert device["state"] == "active" and device["device_fingerprint"] == enrollment["device_fingerprint"]


def test_reused_code_is_rejected_and_burned_even_on_failure(hub):
    code = hub.pair("desktop-a")["code"]
    assert enroll_request(hub, code, csr_pem(new_key(), "desktop-a")).status_code == 200
    assert enroll_request(hub, code, csr_pem(new_key(), "desktop-a")).status_code == 403

    code = hub.pair("desktop-b")["code"]
    # A CN mismatch is refused and still burns the code.
    assert enroll_request(hub, code, csr_pem(new_key(), "desktop-x")).status_code == 403
    response = enroll_request(hub, code, csr_pem(new_key(), "desktop-b"))
    assert response.status_code == 403 and "already used" in response.json()["detail"]

    code = hub.pair("desktop-c")["code"]
    assert enroll_request(hub, code, "not a csr").status_code == 422
    assert enroll_request(hub, code, csr_pem(new_key(), "desktop-c")).status_code == 403


def test_expired_and_unknown_codes_are_rejected(hub):
    code = hub.pair("desktop-a")["code"]
    hub.clock.now += 601
    response = enroll_request(hub, code, csr_pem(new_key(), "desktop-a"))
    assert response.status_code == 403 and "expired" in response.json()["detail"]
    assert enroll_request(hub, "AAAA-BBBB-CCCC-DDDD-EEEE", csr_pem(new_key(), "desktop-a")).status_code == 403


def test_csr_policy(hub):
    code = hub.pair("desktop-a")["code"]
    response = enroll_request(hub, code, csr_pem(ec.generate_private_key(ec.SECP384R1()), "desktop-a"))
    assert response.status_code == 422 and "P-256" in response.json()["detail"]


def test_fingerprint_mismatch_on_approve_is_refused(hub):
    code = hub.pair("desktop-a")["code"]
    enrollment = enroll_request(hub, code, csr_pem(new_key(), "desktop-a")).json()
    other = spki_fingerprint(new_key().public_key())
    assert hub.decide(enrollment["enrollment_id"], fingerprint=other).status_code == 409
    assert hub.decide(enrollment["enrollment_id"]).status_code == 409
    assert hub.owner.get("/v1/devices").json()["devices"] == []
    assert hub.decide(enrollment["enrollment_id"], fingerprint=enrollment["device_fingerprint"]).status_code == 200
    assert hub.decide("0" * 32, fingerprint=other).status_code == 404


def test_rejected_and_expired_enrollments(hub):
    first = enroll_request(hub, hub.pair("desktop-a")["code"], csr_pem(new_key(), "desktop-a")).json()
    assert hub.decide(first["enrollment_id"], "reject").json()["status"] == "rejected"
    second = enroll_request(hub, hub.pair("desktop-a")["code"], csr_pem(new_key(), "desktop-a")).json()
    hub.clock.now += 601
    assert hub.decide(second["enrollment_id"], fingerprint=second["device_fingerprint"]).status_code == 409
    with hub.tls_client() as client:
        assert client.get(f"/v1/enroll/{first['enrollment_id']}").json() == {"status": "rejected"}
        assert client.get(f"/v1/enroll/{second['enrollment_id']}").json() == {"status": "expired"}
    assert hub.owner.get("/v1/devices").json() == {"devices": [], "enrollments": []}


def test_uncollected_certificate_lapses_with_its_enrollment(hub):
    key = new_key()
    enrollment = enroll_request(hub, hub.pair("desktop-a")["code"], csr_pem(key, "desktop-a")).json()
    hub.decide(enrollment["enrollment_id"], fingerprint=enrollment["device_fingerprint"])
    hub.clock.now += 601
    with hub.tls_client() as client:
        assert client.get(f"/v1/enroll/{enrollment['enrollment_id']}").json() == {"status": "expired"}
    assert hub.owner.get("/v1/devices").json()["devices"][0]["state"] == "revoked"


def test_revoked_device_needs_a_new_code_and_a_new_key(hub):
    device = hub.enroll("desktop-a")
    assert hub.revoke("desktop-a").json()["revoked_serials"] == [device.serial]
    listed = hub.owner.get("/v1/devices").json()["devices"][0]
    assert listed["state"] == "revoked" and listed["active_certificates"] == []
    code = hub.pair("desktop-a")["code"]
    response = enroll_request(hub, code, csr_pem(device.key, "desktop-a"))
    assert response.status_code == 403 and "new key" in response.json()["detail"]
    again = hub.enroll("desktop-a")
    assert again.beat().status_code == 200
    assert device.beat().status_code == 403
    assert hub.revoke("nobody").status_code == 404


def test_shared_worker_token_cannot_speak_for_an_enrolled_device(hub):
    hub.enroll("desktop-a")
    body = {"schema_version": 1, "worker_id": "desktop-a", "sent_at": "2026-12-19T05:41:10Z", "os": "linux",
            "sandbox": "os_native", "slots": {"total": 1, "busy": 0}, "tools": [], "projects": [], "adapters": []}
    assert hub.local_worker.post("/v1/workers/heartbeat", json=body).status_code == 403
    assert hub.local_worker.post("/v1/leases/claim", json={"worker_id": "desktop-a"}).status_code == 403
    # The master secret only speaks for the built-in mock worker; a per-worker credential speaks
    # for its own worker alone, so it cannot impersonate an enrolled device either.
    assert hub.local_worker.post("/v1/workers/heartbeat", json=dict(body, worker_id="desktop-z")).status_code == 403
    zed = {"Authorization": "Bearer " + worker_token_for("worker", "desktop-z")}
    assert hub.local_worker.post("/v1/workers/heartbeat", json=dict(body, worker_id="desktop-z"), headers=zed).status_code == 200
    assert hub.local_worker.post("/v1/workers/heartbeat", json=body, headers=zed).status_code == 403
    assert hub.local_worker.post("/v1/leases/claim", json={"worker_id": "desktop-a"}, headers=zed).status_code == 403


def test_server_certificate_identity_and_reissue(tmp_path):
    ca = CA(tmp_path / "ca")
    assert ca.ensure_server(["127.0.0.1", "hub.tailnet.test", "0.0.0.0"])
    assert not ca.ensure_server(["127.0.0.1"])
    chain = x509.load_pem_x509_certificates((tmp_path / "ca" / "server.pem").read_bytes())
    server, root = chain
    assert root == ca.certificate
    san = server.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert sorted(san.get_values_for_type(x509.DNSName)) == ["hub.tailnet.test", "relay-hub"]
    assert [str(a) for a in san.get_values_for_type(x509.IPAddress)] == ["127.0.0.1"]
    assert list(server.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [
        ExtendedKeyUsageOID.SERVER_AUTH]
    assert server.not_valid_after_utc - server.not_valid_before_utc == timedelta(days=90, minutes=5)
    root_constraints = root.extensions.get_extension_for_class(x509.BasicConstraints).value
    assert root_constraints.ca and root.not_valid_after_utc - root.not_valid_before_utc >= timedelta(days=3650)
    # A new listen host or fewer than 30 days left reissues it, keeping the same CA.
    assert ca.ensure_server(["10.0.0.7"])
    later = CA(tmp_path / "ca", clock=lambda: time.time() + 61 * 86400)
    context = server_context(ca, ["10.0.0.7"])
    reload = reloader(later, context, ["10.0.0.7"])
    assert reload() and not reload()  # The running listener picks up the reissued certificate.
    assert later.hub_fingerprint == ca.hub_fingerprint


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_cli_pairing(tmp_path):
    port, worker_port = free_port(), free_port()
    cli = [sys.executable, "-m", "relay", "--state", str(tmp_path), "--port", str(port)]

    def run(*args):
        return json.loads(subprocess.check_output([*cli, *args], timeout=15, stderr=subprocess.DEVNULL))

    log = (tmp_path / "serve.log").open("w")
    server = subprocess.Popen([*cli, "serve", "--worker-listen", f"127.0.0.1:{worker_port}"],
                              stdout=log, stderr=subprocess.STDOUT)
    try:
        with httpx.Client(trust_env=False, timeout=1) as client:
            for _ in range(100):
                assert server.poll() is None
                try:
                    client.get(f"http://127.0.0.1:{port}/v1/devices")
                    socket.create_connection(("127.0.0.1", worker_port)).close()
                    break
                except (httpx.ConnectError, ConnectionRefusedError):
                    time.sleep(0.1)
            else:
                raise AssertionError("Hub did not start")
        assert stat.S_IMODE(os.stat(tmp_path / "ca").st_mode) == 0o700
        pairing = subprocess.run([*cli, "pair", "desktop-a"], capture_output=True, text=True, timeout=15,
                                 check=True)
        issued = json.loads(pairing.stdout)
        assert f"--code {issued['code']} --hub-fingerprint {issued['hub_fingerprint']}" in pairing.stderr
        assert issued["worker_url"] == f"https://127.0.0.1:{worker_port}"

        key = new_key()
        context = ssl.create_default_context(cadata=(tmp_path / "ca" / "ca.pem").read_text())
        with httpx.Client(base_url=issued["worker_url"], verify=context, trust_env=False) as client:
            enrollment = client.post("/v1/enroll", json={"code": issued["code"],
                                                         "csr_pem": csr_pem(key, "desktop-a")}).json()
            assert run("devices")["enrollments"][0]["enrollment_id"] == enrollment["enrollment_id"]
            run("devices", "approve", enrollment["enrollment_id"], enrollment["device_fingerprint"])
            issued_cert = client.get(f"/v1/enroll/{enrollment['enrollment_id']}").json()["certificate_pem"]
        (tmp_path / "d.pem").write_text(issued_cert)
        (tmp_path / "d.key").write_text(key_pem(key))
        context.load_cert_chain(tmp_path / "d.pem", tmp_path / "d.key")
        with httpx.Client(base_url=issued["worker_url"], verify=context, trust_env=False) as client:
            assert client.post("/v1/leases/claim", json={"worker_id": "desktop-a"}).status_code == 403  # no heartbeat
            # Owner routes are not served on the worker listener.
            assert client.get("/v1/devices").status_code == 404
        # The owner listener speaks plain HTTP only, so a device certificate cannot even be presented.
        with pytest.raises(ssl.SSLError):
            with socket.create_connection(("127.0.0.1", port)) as raw:
                context.wrap_socket(raw, server_hostname="relay-hub")
        assert run("devices", "revoke", "desktop-a")["state"] == "revoked"
        rejected = subprocess.run([*cli, "devices", "reject", "0" * 32], capture_output=True, timeout=15)
        assert rejected.returncode != 0 and b"404" in rejected.stderr
    finally:
        server.terminate()
        server.wait(timeout=10)
        log.close()
    output = (tmp_path / "serve.log").read_text()
    assert "Hub fingerprint sha256:" in output
    for secret in (issued["code"], enrollment["enrollment_id"], key_pem(key).splitlines()[1]):
        assert secret not in output
    ca_key = (tmp_path / "ca" / "ca.key").read_text().splitlines()[1]
    assert ca_key not in output
    with dbs.connect(tmp_path / "hub.sqlite.devices.sqlite") as db:
        assert db.execute("SELECT count(*) FROM certs WHERE state = 'revoked'").fetchone()[0] == 1
