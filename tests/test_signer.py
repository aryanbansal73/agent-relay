"""The certificate signer in its own process (relay.signer, docs/backend-roadmap.md step 3)."""
import json
import os
import shutil
import stat
import tempfile
import threading
from pathlib import Path

import pytest
from cryptography import x509

from pairing_kit import Hub, csr_pem, new_key
from relay import signer as signer_mod
from relay.signer import RemoteCA, Signer, SignerError, SignerServer, call


@pytest.fixture
def running(tmp_path):
    short = Path(tempfile.mkdtemp(prefix="rs", dir="/tmp"))  # Unix socket paths must stay short
    state = tmp_path / "signer-state"
    server = SignerServer(short / "s.sock", Signer(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server, short / "s.sock", state
    server.shutdown()
    server.server_close()
    shutil.rmtree(short, ignore_errors=True)


def test_socket_is_owner_only_and_answers_the_ca(running):
    server, sock, state = running
    assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600
    assert call(sock, {"op": "ca"})["ca_pem"] == server.signer.ca.ca_pem
    assert (state / "ca" / "ca.key").exists()


def test_signer_refuses_bad_requests(running):
    _, sock, _ = running
    with pytest.raises(SignerError, match="Unknown op"):
        call(sock, {"op": "key"})
    with pytest.raises(SignerError, match="does not match"):
        call(sock, {"op": "device", "worker_id": "desktop-a", "csr_pem": csr_pem(new_key(), "desktop-b")})
    with pytest.raises(SignerError, match="worker_id"):
        call(sock, {"op": "device", "worker_id": "Desktop A", "csr_pem": csr_pem(new_key(), "Desktop A")})
    with pytest.raises(SignerError, match="hosts"):
        call(sock, {"op": "server", "hosts": ["bad host/"]})


def test_device_issuance_is_logged_and_rate_limited(running, monkeypatch):
    server, sock, state = running
    monkeypatch.setattr(server.signer._devices, "per_hour", 2)
    for _ in range(2):
        call(sock, {"op": "device", "worker_id": "desktop-a", "csr_pem": csr_pem(new_key(), "desktop-a")})
    with pytest.raises(SignerError, match="rate limit"):
        call(sock, {"op": "device", "worker_id": "desktop-a", "csr_pem": csr_pem(new_key(), "desktop-a")})
    lines = [json.loads(line) for line in (state / "signer.log").read_text().splitlines()]
    assert [line.get("refused") for line in lines] == [None, None, "rate limit"]
    assert all(line["worker_id"] == "desktop-a" for line in lines)
    assert stat.S_IMODE(os.stat(state / "signer.log").st_mode) == 0o600


def test_server_identity_comes_from_the_signer_and_its_key_stays_out_of_ca_dir(running, tmp_path):
    _, sock, state = running
    remote = RemoteCA(sock, tmp_path / "tls")
    assert remote.ensure_server(["127.0.0.1", "hub.example.ts.net"]) is True
    assert remote.ensure_server(["127.0.0.1"]) is False  # still valid and covers the host
    cert = x509.load_pem_x509_certificate((tmp_path / "tls" / "server.pem").read_bytes())
    cert.verify_directly_issued_by(remote.certificate)
    names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert "hub.example.ts.net" in names.get_values_for_type(x509.DNSName)
    assert sorted(p.name for p in (state / "ca").iterdir()) == ["ca.key", "ca.pem"]
    assert not any((state / "signer-scratch").iterdir())


def test_hub_with_signer_enrolls_a_device_without_a_ca_key(running, tmp_path):
    _, sock, _ = running
    (tmp_path / "hub").mkdir()
    hub = Hub(tmp_path / "hub", signer=sock)
    try:
        assert isinstance(hub.ca, RemoteCA)
        assert not (tmp_path / "hub" / "ca").exists()  # the hub never created or opened a CA key
        code = hub.pair("desktop-a")["code"]
        key = new_key()
        with hub.tls_client() as client:
            enrollment = client.post("/v1/enroll", json={"code": code, "csr_pem": csr_pem(key, "desktop-a")}).json()
            assert hub.decide(enrollment["enrollment_id"], fingerprint=enrollment["device_fingerprint"]).status_code == 200
            issued = client.get(f"/v1/enroll/{enrollment['enrollment_id']}").json()
        cert = x509.load_pem_x509_certificate(issued["certificate_pem"].encode())
        cert.verify_directly_issued_by(hub.ca.certificate)
        assert cert.public_key().public_numbers() == key.public_key().public_numbers()
        assert hub.owner.get("/v1/devices").json()["devices"][0]["state"] == "active"
    finally:
        hub.close()


def test_remote_ca_rejects_a_certificate_for_another_key(running, tmp_path, monkeypatch):
    _, sock, _ = running
    remote = RemoteCA(sock, tmp_path / "tls")
    other = csr_pem(new_key(), "desktop-a")
    real_call = signer_mod.call
    monkeypatch.setattr(signer_mod, "call", lambda path, req, timeout=10: real_call(path, dict(req, csr_pem=other)))
    csr = x509.load_pem_x509_csr(csr_pem(new_key(), "desktop-a").encode())
    with pytest.raises(SignerError, match="another key"):
        remote.issue_device(csr, "desktop-a", 0)
