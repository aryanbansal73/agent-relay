"""The certificate signer: the hub CA in its own process (docs/backend-roadmap.md, step 3).

`python -m relay signer --state .relay` owns `ca/` and answers on a Unix socket. The hub, started
with `--signer`, talks to it through `RemoteCA` and never opens the CA key. Run the signer as a
different OS user to get the full benefit: a bug in the web-facing hub can then ask for a device
certificate (which the hub could do anyway, after an approved enrollment) but cannot steal the key,
sign anything else, or go past the signer's rate limit. Every certificate issued is logged.

Protocol: one JSON object per connection, one JSON answer, at most 64 KiB each way.
  {"op": "ca"}                                        -> {"ca_pem"}
  {"op": "device", "csr_pem", "worker_id"}           -> {"certificate_pem", "serial"}
  {"op": "server", "hosts": [...]}                   -> {"key_pem", "chain_pem"}
Errors come back as {"error": "..."}.
"""
import json
import logging
import os
import re
import socket
import socketserver
from collections import deque
from pathlib import Path
from threading import Lock
from time import time

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from . import ca as calib

MAX_BYTES = 64 * 1024
DEVICE_LIMIT = 60  # device certificates per hour; normal renewal is about 3 a day per machine
SERVER_LIMIT = 10  # server certificates per hour
SLUG = r"^[a-z0-9][a-z0-9-]{0,62}$"
log = logging.getLogger("relay.signer")


class SignerError(RuntimeError):
    pass


class _Limiter:
    def __init__(self, per_hour, clock):
        self.per_hour, self._now, self._seen = per_hour, clock, deque()

    def take(self):
        now = self._now()
        while self._seen and now - self._seen[0] > 3600:
            self._seen.popleft()
        if len(self._seen) >= self.per_hour:
            return False
        self._seen.append(now)
        return True


class Signer:
    """The signing logic, separate from the socket so it can be tested directly."""

    def __init__(self, state, *, clock=None):
        self.state = Path(state)
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._now = clock or time
        self.ca = calib.CA(self.state / "ca", clock=self._now)
        self.log_path = self.state / "signer.log"
        self._lock = Lock()
        self._devices = _Limiter(DEVICE_LIMIT, self._now)
        self._servers = _Limiter(SERVER_LIMIT, self._now)

    def _record(self, **entry):
        line = json.dumps({"at": self._now(), **entry}, separators=(",", ":")) + "\n"
        fd = os.open(self.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)

    def handle(self, request):
        if not isinstance(request, dict):
            return {"error": "Expected a JSON object"}
        op = request.get("op")
        try:
            if op == "ca":
                return {"ca_pem": self.ca.ca_pem}
            if op == "device":
                return self._device(request)
            if op == "server":
                return self._server(request)
        except calib.CSRRefused as exc:
            return {"error": str(exc)}
        return {"error": "Unknown op"}

    def _device(self, request):
        worker_id, csr_pem = request.get("worker_id"), request.get("csr_pem")
        if not isinstance(worker_id, str) or not re.fullmatch(SLUG, worker_id) or not isinstance(csr_pem, str):
            return {"error": "Expected worker_id and csr_pem"}
        csr, common_name = calib.load_csr(csr_pem)
        if common_name != worker_id:
            return {"error": "CSR common name does not match worker_id"}
        with self._lock:
            if not self._devices.take():
                self._record(op="device", worker_id=worker_id, refused="rate limit")
                return {"error": "Device certificate rate limit reached"}
            cert, serial = self.ca.issue_device(csr, worker_id, self._now())
            self._record(op="device", worker_id=worker_id, serial=serial,
                         key=calib.spki_fingerprint(csr.public_key()),
                         not_after=cert.not_valid_after_utc.timestamp())
        return {"certificate_pem": calib.pem(cert), "serial": serial}

    def _server(self, request):
        hosts = request.get("hosts", [])
        if not isinstance(hosts, list) or len(hosts) > 16 or not all(
                isinstance(h, str) and 0 < len(h) <= 253 and re.fullmatch(r"[A-Za-z0-9.:\-]+", h) for h in hosts):
            return {"error": "Expected hosts as a short list of host names or addresses"}
        with self._lock:
            if not self._servers.take():
                self._record(op="server", refused="rate limit")
                return {"error": "Server certificate rate limit reached"}
            # A throwaway CA view writing into a scratch directory, so the server key never lands in ca/.
            scratch = self.state / "signer-scratch"
            for name in ("server.pem", "server.key"):
                (scratch / name).unlink(missing_ok=True)
            scratch.mkdir(mode=0o700, exist_ok=True)
            view = calib.CA(self.state / "ca", clock=self._now)
            view._ensure_ca()
            view.dir = scratch
            view.ensure_server(hosts)
            chain_pem, key_pem = (scratch / "server.pem").read_text(), (scratch / "server.key").read_text()
            for name in ("server.pem", "server.key"):
                (scratch / name).unlink()
            self._record(op="server", hosts=sorted(hosts))
        return {"chain_pem": chain_pem, "key_pem": key_pem}


def _read(conn):
    chunks, size = [], 0
    while True:
        chunk = conn.recv(8192)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
        if size > MAX_BYTES:
            raise SignerError("Message too large")
        if chunk.endswith(b"\n"):
            break
    return b"".join(chunks)


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.settimeout(10)
        try:
            request = json.loads(_read(self.request) or b"null")
            answer = self.server.signer.handle(request)
        except (ValueError, SignerError, OSError) as exc:
            answer = {"error": f"Bad request: {type(exc).__name__}"}
        self.request.sendall(json.dumps(answer).encode() + b"\n")


class SignerServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path, signer, *, mode=0o600):
        path = Path(path)
        path.unlink(missing_ok=True)
        old = os.umask(0o177)
        try:
            super().__init__(str(path), _Handler)
        finally:
            os.umask(old)
        os.chmod(path, mode)
        self.signer = signer


def call(path, request, timeout=10):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(timeout)
        conn.connect(str(path))
        conn.sendall(json.dumps(request).encode() + b"\n")
        answer = json.loads(_read(conn) or b"null")
    if not isinstance(answer, dict):
        raise SignerError("Signer gave no answer")
    if "error" in answer:
        raise SignerError(answer["error"])
    return answer


class RemoteCA:
    """The part of relay.ca.CA the hub uses, backed by the signer. The server identity lives in tls_dir."""

    def __init__(self, socket_path, tls_dir, *, clock=None):
        self.socket_path = Path(socket_path)
        self.dir = Path(tls_dir)
        self._now = clock or time
        self._lock = Lock()
        self._ca_pem = None

    @property
    def ca_pem(self) -> str:
        if self._ca_pem is None:
            self._ca_pem = call(self.socket_path, {"op": "ca"})["ca_pem"]
        return self._ca_pem

    @property
    def certificate(self):
        return x509.load_pem_x509_certificate(self.ca_pem.encode())

    @property
    def hub_fingerprint(self) -> str:
        return calib.fingerprint(self.certificate.public_bytes(serialization.Encoding.DER))

    @property
    def server_files(self):
        return self.dir / "server.pem", self.dir / "server.key"

    def ensure_server(self, hosts=()) -> bool:
        wanted = {h.lower() for h in hosts} | {calib.SERVER_NAME}
        with self._lock:
            cert_path, key_path = self.server_files
            if cert_path.exists() and key_path.exists():
                current = x509.load_pem_x509_certificate(cert_path.read_bytes())
                remaining = current.not_valid_after_utc.timestamp() - self._now()
                san = current.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
                have = set(san.get_values_for_type(x509.DNSName)) | {str(a) for a in san.get_values_for_type(x509.IPAddress)}
                if remaining > calib.SERVER_REISSUE_DAYS * 86400 and wanted <= have | {"0.0.0.0", "::"}:
                    return False
            answer = call(self.socket_path, {"op": "server", "hosts": sorted(set(hosts))})
            self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            calib._write_private(key_path, answer["key_pem"].encode())
            calib._write_private(cert_path, answer["chain_pem"].encode())
            return True

    def issue_device(self, csr, worker_id: str, now: float):
        csr_pem = csr.public_bytes(serialization.Encoding.PEM).decode()
        answer = call(self.socket_path, {"op": "device", "worker_id": worker_id, "csr_pem": csr_pem})
        cert = x509.load_pem_x509_certificate(answer["certificate_pem"].encode())
        if not isinstance(cert.public_key(), ec.EllipticCurvePublicKey) or \
                calib.spki_fingerprint(cert.public_key()) != calib.spki_fingerprint(csr.public_key()):
            raise SignerError("Signer returned a certificate for another key")
        return cert, answer["serial"]


def run(state, socket_path=None, *, group_access=False):
    state = Path(state)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = Path(socket_path or state / "signer.sock")
    server = SignerServer(path, Signer(state), mode=0o660 if group_access else 0o600)
    print(f"Signer listening on {path}. CA fingerprint {server.signer.ca.hub_fingerprint}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        path.unlink(missing_ok=True)
