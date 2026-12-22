"""Hub certificate authority: CA, server identity and device certificates.

Only this module reads the CA key. It is never logged, sent or exposed to workers.
"""

import hashlib
import ipaddress
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from time import time

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

SERVER_NAME = "relay-hub"
CA_DAYS = 3650
SERVER_DAYS = 90
SERVER_REISSUE_DAYS = 30
DEVICE_SECONDS = 24 * 3600
BACKDATE_SECONDS = 300


class CSRRefused(ValueError):
    """A CSR that is malformed or does not meet the device certificate policy."""


def fingerprint(der: bytes) -> str:
    return "sha256:" + hashlib.sha256(der).hexdigest()


def spki_fingerprint(public_key) -> str:
    return fingerprint(public_key.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo))


def device_uri(worker_id: str) -> str:
    return f"relay://worker/{worker_id}"


def _when(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc)


def _write_private(path: Path, data: bytes):
    """Write a file readable only by the owner, replacing any previous version atomically."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _pem_key(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def load_csr(csr_pem: str):
    """Parse and check a device CSR: valid signature, EC P-256 key, exactly one CN."""
    try:
        csr = x509.load_pem_x509_csr(csr_pem.encode())
    except (ValueError, TypeError, UnicodeEncodeError):
        raise CSRRefused("csr_pem is not a PEM certificate signing request") from None
    if not csr.is_signature_valid:
        raise CSRRefused("CSR signature is invalid")
    key = csr.public_key()
    if not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1):
        raise CSRRefused("Device keys must be EC P-256")
    names = csr.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    if len(names) != 1:
        raise CSRRefused("CSR subject must have exactly one common name")
    return csr, names[0].value


class CA:
    """Files in ca_dir (mode 0700): ca.key, ca.pem, server.key, server.pem (server then CA)."""

    def __init__(self, ca_dir, *, clock=None):
        self.dir = Path(ca_dir)
        self._now = clock or time
        self._lock = Lock()
        self._key = None
        self._cert = None

    # CA

    def _ensure_ca(self):
        if self._cert is not None:
            return
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        key_path, cert_path = self.dir / "ca.key", self.dir / "ca.pem"
        if not key_path.exists():
            key = ec.generate_private_key(ec.SECP256R1())
            name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Agent Relay hub CA")])
            now = self._now()
            ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
            cert = (x509.CertificateBuilder()
                    .subject_name(name).issuer_name(name).public_key(key.public_key())
                    .serial_number(x509.random_serial_number())
                    .not_valid_before(_when(now - BACKDATE_SECONDS))
                    .not_valid_after(_when(now + CA_DAYS * 86400))
                    .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
                    .add_extension(x509.KeyUsage(
                        digital_signature=False, content_commitment=False, key_encipherment=False,
                        data_encipherment=False, key_agreement=False, key_cert_sign=True, crl_sign=True,
                        encipher_only=False, decipher_only=False), critical=True)
                    .add_extension(ski, critical=False)
                    .sign(key, hashes.SHA256()))
            _write_private(cert_path, cert.public_bytes(serialization.Encoding.PEM))
            _write_private(key_path, _pem_key(key))
        self._key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        self._cert = x509.load_pem_x509_certificate(cert_path.read_bytes())

    @property
    def certificate(self):
        with self._lock:
            self._ensure_ca()
            return self._cert

    @property
    def ca_pem(self) -> str:
        return self.certificate.public_bytes(serialization.Encoding.PEM).decode()

    @property
    def hub_fingerprint(self) -> str:
        """sha256: plus the hex SHA-256 of the CA certificate DER, pinned by workers."""
        return fingerprint(self.certificate.public_bytes(serialization.Encoding.DER))

    def _sign(self, builder):
        aki = x509.AuthorityKeyIdentifier.from_issuer_public_key(self._cert.public_key())
        return (builder.issuer_name(self._cert.subject)
                .add_extension(aki, critical=False)
                .sign(self._key, hashes.SHA256()))

    # Server identity

    @property
    def server_files(self):
        return self.dir / "server.pem", self.dir / "server.key"

    def ensure_server(self, hosts=()) -> bool:
        """Issue the server certificate when missing, within 30 days of expiry or missing a host.

        Returns True when a new certificate was written.
        """
        wanted = {("dns", SERVER_NAME)}
        for host in hosts:
            try:
                address = ipaddress.ip_address(host)
            except ValueError:
                wanted.add(("dns", host.lower()))
            else:
                if not address.is_unspecified:
                    wanted.add(("ip", str(address)))
        with self._lock:
            self._ensure_ca()
            cert_path, key_path = self.server_files
            if cert_path.exists() and key_path.exists():
                current = x509.load_pem_x509_certificate(cert_path.read_bytes())
                remaining = current.not_valid_after_utc.timestamp() - self._now()
                san = current.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
                have = {("dns", n) for n in san.get_values_for_type(x509.DNSName)}
                have |= {("ip", str(a)) for a in san.get_values_for_type(x509.IPAddress)}
                if remaining > SERVER_REISSUE_DAYS * 86400 and wanted <= have:
                    return False
            key = ec.generate_private_key(ec.SECP256R1())
            names = [x509.DNSName(v) if kind == "dns" else x509.IPAddress(ipaddress.ip_address(v))
                     for kind, v in sorted(wanted)]
            now = self._now()
            cert = self._sign(
                x509.CertificateBuilder()
                .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, SERVER_NAME)]))
                .public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(_when(now - BACKDATE_SECONDS))
                .not_valid_after(_when(now + SERVER_DAYS * 86400))
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(x509.KeyUsage(
                    digital_signature=True, content_commitment=False, key_encipherment=False,
                    data_encipherment=False, key_agreement=False, key_cert_sign=False, crl_sign=False,
                    encipher_only=False, decipher_only=False), critical=True)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                .add_extension(x509.SubjectAlternativeName(names), critical=False)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False))
            # The chain file carries the CA too, so a worker can find the pinned CA during enrollment.
            chain = cert.public_bytes(serialization.Encoding.PEM) + self._cert.public_bytes(
                serialization.Encoding.PEM)
            _write_private(key_path, _pem_key(key))
            _write_private(cert_path, chain)
            return True

    # Device certificates

    def issue_device(self, csr, worker_id: str, now: float):
        """Sign a 24-hour clientAuth certificate. Returns (certificate, serial hex)."""
        with self._lock:
            self._ensure_ca()
            serial = 0
            while serial == 0:
                serial = secrets.randbits(128)
            cert = self._sign(
                x509.CertificateBuilder()
                .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, worker_id)]))
                .public_key(csr.public_key())
                .serial_number(serial)
                .not_valid_before(_when(now - BACKDATE_SECONDS))
                .not_valid_after(_when(now + DEVICE_SECONDS))
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(x509.KeyUsage(
                    digital_signature=True, content_commitment=False, key_encipherment=False,
                    data_encipherment=False, key_agreement=False, key_cert_sign=False, crl_sign=False,
                    encipher_only=False, decipher_only=False), critical=True)
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
                .add_extension(x509.SubjectAlternativeName(
                    [x509.UniformResourceIdentifier(device_uri(worker_id))]), critical=False)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(csr.public_key()), critical=False))
            return cert, format(serial, "032x")


def pem(cert) -> str:
    return cert.public_bytes(serialization.Encoding.PEM).decode()
