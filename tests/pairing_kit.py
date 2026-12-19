"""Shared helpers for the phase 4 tests: a hub with a real TLS worker listener and synthetic devices."""
import json
import ssl
import time
from pathlib import Path

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient

from relay.api import create_app
from relay.device_api import create_worker_app
from relay.gateway import ThreadedGateway, server_context
from relay.routing import iso

ROOT = Path(__file__).resolve().parents[1]
TASK = json.loads((ROOT / "examples" / "task.json").read_text())
B09 = dict(TASK, project="b09-demo")
DIAGNOSE = json.loads((ROOT / "examples" / "diagnose.json").read_text())


class Clock:
    """Starts at real time, so certificates the hub issues also pass OpenSSL's own time checks."""

    def __init__(self):
        self.now = time.time()

    def __call__(self):
        return self.now


def new_key():
    return ec.generate_private_key(ec.SECP256R1())


def csr_pem(key, cn):
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
           .sign(key, hashes.SHA256()))
    return csr.public_bytes(serialization.Encoding.PEM).decode()


def key_pem(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


class Device:
    def __init__(self, hub, worker_id, key, cert_pem):
        self.hub, self.worker_id, self.key, self.cert_pem = hub, worker_id, key, cert_pem
        self.seq = 0

    @property
    def serial(self):
        return format(x509.load_pem_x509_certificate(self.cert_pem.encode()).serial_number, "032x")

    def client(self):
        return self.hub.tls_client(self.cert_pem, self.key)

    def beat(self, projects=("b09-demo", "parser-demo"), alias="test", adapters=("claude-code", "codex"),
             worker_id=None):
        body = {
            "schema_version": 1, "worker_id": worker_id or self.worker_id, "sent_at": iso(self.hub.clock()),
            "os": "linux", "sandbox": "os_native", "slots": {"total": 2, "busy": 0},
            "tools": ["git", "python"], "projects": list(projects),
            "adapters": [{"adapter": a, "version": "0.0.0-synthetic", "account_alias": alias,
                          "egress": "none" if a == "codex" else "provider_only", "state": "ready"} for a in adapters],
        }
        with self.client() as client:
            return client.post("/v1/workers/heartbeat", json=body)

    def claim(self, worker_id=None):
        with self.client() as client:
            return client.post("/v1/leases/claim", json={"worker_id": worker_id or self.worker_id})

    def send(self, lease, kind, **fields):
        self.seq += 1
        body = {"schema_version": 1, "lease_id": lease["lease_id"], "attempt_id": lease["attempt_id"],
                "seq": self.seq, "sent_at": iso(self.hub.clock()), "type": kind, **fields}
        with self.client() as client:
            return client.post(f"/v1/leases/{lease['lease_id']}/events", json=body)

    def upload(self, lease, content="diff --git a/x b/x\n", kind="patch"):
        with self.client() as client:
            return client.post(f"/v1/leases/{lease['lease_id']}/artifacts", json={"kind": kind, "content": content})

    def renew_cert(self, key=None):
        key = key or new_key()
        with self.client() as client:
            response = client.post("/v1/devices/renew", json={"csr_pem": csr_pem(key, self.worker_id)})
        return response, key


class Hub:
    def __init__(self, tmp_path, **app_kwargs):
        self.tmp = tmp_path
        self.clock = Clock()
        self.app = create_app(tmp_path / "hub.sqlite", "owner", "worker", clock=self.clock, **app_kwargs)
        self.ctx = self.app.state.hub
        self.ca = self.ctx.devices.ca
        self.owner = TestClient(self.app, base_url="http://127.0.0.1", headers={"Authorization": "Bearer owner"})
        self.local_worker = TestClient(self.app, base_url="http://127.0.0.1",
                                       headers={"Authorization": "Bearer worker"})
        self.gateway = ThreadedGateway(create_worker_app(self.ctx), server_context(self.ca, ["127.0.0.1"]))
        self.gateway.__enter__()
        self.url = f"https://127.0.0.1:{self.gateway.port}"
        self.ctx.worker_url = self.url
        self._files = 0

    def close(self):
        self.gateway.__exit__(None, None, None)

    def client_context(self, cert_pem=None, key=None, ca_pem=None):
        context = ssl.create_default_context(cadata=ca_pem or self.ca.ca_pem)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        if cert_pem:
            self._files += 1
            cert_file, key_file = self.tmp / f"c{self._files}.pem", self.tmp / f"k{self._files}.pem"
            cert_file.write_text(cert_pem)
            key_file.write_text(key_pem(key))
            context.load_cert_chain(cert_file, key_file)
        return context

    def tls_client(self, cert_pem=None, key=None, **kwargs):
        return httpx.Client(base_url=self.url, verify=self.client_context(cert_pem, key), trust_env=False,
                            timeout=10, **kwargs)

    # Owner side

    def pair(self, worker_id):
        response = self.owner.post("/v1/devices/pairing-codes", json={"worker_id": worker_id})
        assert response.status_code == 200, response.text
        return response.json()

    def decide(self, enrollment_id, decision="approve", fingerprint=None):
        body = {"decision": decision}
        if fingerprint:
            body["device_fingerprint"] = fingerprint
        return self.owner.post(f"/v1/devices/enrollments/{enrollment_id}/decision", json=body)

    def enroll(self, worker_id):
        """The full pairing flow over the real listener. Returns an enrolled Device."""
        code = self.pair(worker_id)["code"]
        key = new_key()
        with self.tls_client() as client:
            request = client.post("/v1/enroll", json={"code": code, "csr_pem": csr_pem(key, worker_id)})
            assert request.status_code == 200, request.text
            enrollment = request.json()
            assert self.decide(enrollment["enrollment_id"], fingerprint=enrollment["device_fingerprint"]
                               ).status_code == 200
            issued = client.get(f"/v1/enroll/{enrollment['enrollment_id']}").json()
        assert issued["status"] == "issued"
        return Device(self, worker_id, key, issued["certificate_pem"])

    def revoke(self, worker_id):
        return self.owner.post(f"/v1/devices/{worker_id}/revoke")

    def submit(self, task, key):
        response = self.owner.post("/v1/tasks", json=task, headers={"Idempotency-Key": key})
        assert response.status_code == 200, response.text
        return response.json()

    def approve(self, task):
        return self.owner.post(f"/v1/tasks/{task['task_id']}/decisions",
                               json={"digest": task["digest"], "decision": "approve"})

    def plan(self, task_id):
        return self.owner.get(f"/v1/tasks/{task_id}/plan").json()
