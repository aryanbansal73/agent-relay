"""Device registry: pairing codes, enrollments, devices and issued certificate serials.

Kept in its own SQLite file next to hub.sqlite so the task queue's migrations stay untouched.
"""

import base64
import hashlib
import re
import secrets
from contextlib import contextmanager
from threading import Lock
from time import time

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import NameOID

from . import ca as calib, db as dbs
from .routing import MOCK_WORKER, iso

SLUG = r"^[a-z0-9][a-z0-9._-]{0,63}$"
CODE_SECONDS = 600
ENROLLMENT_SECONDS = 600
CODE_CHARS = 20
SCHEMA_VERSION = 1


class Refused(Exception):
    """A refusal with an HTTP status. The message never contains codes or keys."""

    def __init__(self, status, detail):
        super().__init__(detail)
        self.status, self.detail = status, detail


def new_code() -> str:
    """20 base32 characters (100 bits) in groups of 4."""
    raw = base64.b32encode(secrets.token_bytes(15)).decode()[:CODE_CHARS]
    return "-".join(raw[i:i + 4] for i in range(0, CODE_CHARS, 4))


def _code_hash(code: str) -> str:
    normalized = re.sub(r"[\s-]", "", code).upper()
    return hashlib.sha256(normalized.encode()).hexdigest()


def _create(db):
    db.executescript("""
        CREATE TABLE pairing_codes (
            code_sha256 TEXT PRIMARY KEY, worker_id TEXT NOT NULL,
            created REAL NOT NULL, expires REAL NOT NULL, used REAL
        );
        CREATE TABLE enrollments (
            enrollment_id TEXT PRIMARY KEY, worker_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
            csr_pem TEXT NOT NULL, status TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL,
            serial TEXT, certificate_pem TEXT
        );
        CREATE TABLE devices (
            worker_id TEXT PRIMARY KEY, state TEXT NOT NULL, fingerprint TEXT NOT NULL,
            enrolled REAL NOT NULL, revoked REAL, last_seen REAL, cert_not_after REAL
        );
        CREATE TABLE certs (
            serial TEXT PRIMARY KEY, worker_id TEXT NOT NULL, key_fingerprint TEXT NOT NULL,
            cert_sha256 TEXT NOT NULL, issued REAL NOT NULL, not_after REAL NOT NULL, state TEXT NOT NULL
        );
        CREATE INDEX certs_worker ON certs(worker_id);
        CREATE TABLE device_leases (lease_id TEXT PRIMARY KEY, worker_id TEXT NOT NULL);
    """)
    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


class Devices:
    def __init__(self, path, ca, *, clock=None):
        self.ca = ca
        self._now = clock or time
        self._lock = Lock()
        self._db = dbs.connect(path)
        with self._transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise ValueError("Unsupported devices database version")
            if version == 0:
                _create(db)

    def close(self):
        with self._lock:
            self._db.close()

    @contextmanager
    def _transaction(self):
        with self._lock, self._db as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _sweep(self, db, now):
        """Expire pending enrollments, and revoke certificates nobody picked up in time."""
        db.execute("UPDATE enrollments SET status = 'expired', csr_pem = '' "
                   "WHERE status = 'pending' AND expires <= ?", (now,))
        lapsed = db.execute("SELECT * FROM enrollments WHERE status = 'issued' AND expires <= ?",
                            (now,)).fetchall()
        for row in lapsed:
            db.execute("UPDATE certs SET state = 'revoked' WHERE serial = ?", (row["serial"],))
            db.execute("UPDATE devices SET state = 'revoked', revoked = ? WHERE worker_id = ? AND state = 'active'",
                       (now, row["worker_id"]))
            db.execute("UPDATE enrollments SET status = 'expired', certificate_pem = NULL, csr_pem = '' "
                       "WHERE enrollment_id = ?", (row["enrollment_id"],))

    def _active(self, db, worker_id):
        return db.execute("SELECT 1 FROM devices WHERE worker_id = ? AND state = 'active'",
                          (worker_id,)).fetchone() is not None

    def known(self, worker_id) -> bool:
        """Whether this worker ID belongs to an enrolled device, active or revoked."""
        with self._transaction() as db:
            return db.execute("SELECT 1 FROM devices WHERE worker_id = ?", (worker_id,)).fetchone() is not None

    # Owner side

    def pairing_code(self, worker_id):
        if not re.fullmatch(SLUG, worker_id or ""):
            raise Refused(422, "worker_id must be a slug")
        if worker_id.startswith("mac-cli-"):
            raise Refused(422, "Reserved local subscription worker")
        if worker_id == MOCK_WORKER["worker_id"]:
            raise Refused(422, "local-mock is reserved for the built-in mock worker")
        code = new_code()
        now = self._now()
        with self._transaction() as db:
            self._sweep(db, now)
            if self._active(db, worker_id):
                raise Refused(409, f"{worker_id} belongs to an active device: revoke it first")
            db.execute("INSERT INTO pairing_codes VALUES (?, ?, ?, ?, NULL)",
                       (_code_hash(code), worker_id, now, now + CODE_SECONDS))
        return {"code": code, "worker_id": worker_id, "expires_at": iso(now + CODE_SECONDS),
                "hub_fingerprint": self.ca.hub_fingerprint}

    def listing(self):
        now = self._now()
        with self._transaction() as db:
            self._sweep(db, now)
            devices = []
            for row in db.execute("SELECT * FROM devices ORDER BY worker_id").fetchall():
                certs = db.execute("""
                    SELECT serial, not_after FROM certs
                    WHERE worker_id = ? AND state = 'active' AND not_after > ? ORDER BY not_after
                """, (row["worker_id"], now)).fetchall()
                devices.append({
                    "worker_id": row["worker_id"], "state": row["state"],
                    "device_fingerprint": row["fingerprint"], "enrolled_at": iso(row["enrolled"]),
                    "revoked_at": iso(row["revoked"]) if row["revoked"] else None,
                    "last_seen": iso(row["last_seen"]) if row["last_seen"] else None,
                    "cert_expires_at": iso(row["cert_not_after"]) if row["cert_not_after"] else None,
                    "active_certificates": [{"serial": c["serial"], "not_after": iso(c["not_after"])}
                                            for c in certs],
                })
            enrollments = [{
                "enrollment_id": row["enrollment_id"], "worker_id": row["worker_id"],
                "device_fingerprint": row["fingerprint"], "status": row["status"],
                "expires_at": iso(row["expires"]),
            } for row in db.execute("SELECT * FROM enrollments WHERE status = 'pending' ORDER BY created")]
            return {"devices": devices, "enrollments": enrollments}

    def decide(self, enrollment_id, decision, device_fingerprint=None):
        now = self._now()
        with self._transaction() as db:
            self._sweep(db, now)
            row = db.execute("SELECT * FROM enrollments WHERE enrollment_id = ?", (enrollment_id,)).fetchone()
            if row is None:
                raise Refused(404, "Unknown enrollment")
            if row["status"] != "pending":
                raise Refused(409, f"Enrollment is {row['status']}, not pending")
            if decision == "reject":
                if device_fingerprint is not None and device_fingerprint != row["fingerprint"]:
                    raise Refused(409, "Device fingerprint does not match this enrollment")
                db.execute("UPDATE enrollments SET status = 'rejected', csr_pem = '' WHERE enrollment_id = ?",
                           (enrollment_id,))
                return {"enrollment_id": enrollment_id, "worker_id": row["worker_id"], "status": "rejected"}
            if not device_fingerprint or not secrets.compare_digest(device_fingerprint, row["fingerprint"]):
                raise Refused(409, "Device fingerprint does not match this enrollment: compare it with "
                                   "the fingerprint the worker printed")
            worker_id = row["worker_id"]
            if self._active(db, worker_id):
                raise Refused(409, f"{worker_id} already belongs to an active device")
            csr, _ = calib.load_csr(row["csr_pem"])
            cert, serial = self._issue(db, csr, worker_id, now)
            db.execute("""
                INSERT INTO devices (worker_id, state, fingerprint, enrolled) VALUES (?, 'active', ?, ?)
                ON CONFLICT (worker_id) DO UPDATE SET state = 'active', fingerprint = excluded.fingerprint,
                    enrolled = excluded.enrolled, revoked = NULL, last_seen = NULL, cert_not_after = NULL
            """, (worker_id, row["fingerprint"], now))
            db.execute("""
                UPDATE enrollments SET status = 'issued', serial = ?, certificate_pem = ?, csr_pem = ''
                WHERE enrollment_id = ?
            """, (serial, calib.pem(cert), enrollment_id))
            return {"enrollment_id": enrollment_id, "worker_id": worker_id, "status": "issued",
                    "serial": serial, "not_after": iso(cert.not_valid_after_utc.timestamp())}

    def revoke(self, worker_id):
        now = self._now()
        with self._transaction() as db:
            row = db.execute("SELECT state FROM devices WHERE worker_id = ?", (worker_id,)).fetchone()
            if row is None:
                raise Refused(404, "Unknown device")
            db.execute("UPDATE devices SET state = 'revoked', revoked = coalesce(revoked, ?) WHERE worker_id = ?",
                       (now, worker_id))
            serials = db.execute("UPDATE certs SET state = 'revoked' WHERE worker_id = ? AND state = 'active' "
                                 "RETURNING serial", (worker_id,)).fetchall()
            db.execute("UPDATE enrollments SET status = 'expired', certificate_pem = NULL "
                       "WHERE worker_id = ? AND status = 'issued'", (worker_id,))
            return {"worker_id": worker_id, "state": "revoked", "revoked_serials": [s[0] for s in serials]}

    def _issue(self, db, csr, worker_id, now):
        cert, serial = self.ca.issue_device(csr, worker_id, now)
        der = cert.public_bytes(serialization.Encoding.DER)
        db.execute("INSERT INTO certs VALUES (?, ?, ?, ?, ?, ?, 'active')", (
            serial, worker_id, calib.spki_fingerprint(csr.public_key()),
            hashlib.sha256(der).hexdigest(), now, cert.not_valid_after_utc.timestamp()))
        return cert, serial

    # Worker side, before a device certificate exists

    def enroll(self, code, csr_pem):
        """Burn the code on first use, success or not, then check the CSR."""
        now = self._now()
        refusal = None
        with self._transaction() as db:
            self._sweep(db, now)
            row = db.execute("SELECT * FROM pairing_codes WHERE code_sha256 = ?",
                             (_code_hash(code),)).fetchone()
            if row is None:
                raise Refused(403, "Unknown pairing code")
            db.execute("UPDATE pairing_codes SET used = coalesce(used, ?) WHERE code_sha256 = ?",
                       (now, row["code_sha256"]))
            worker_id = row["worker_id"]
            if row["used"] is not None:
                refusal = Refused(403, "Pairing code already used")
            elif row["expires"] <= now:
                refusal = Refused(403, "Pairing code expired")
            elif self._active(db, worker_id):
                refusal = Refused(403, f"{worker_id} already belongs to an active device")
            else:
                try:
                    csr, cn = calib.load_csr(csr_pem)
                except calib.CSRRefused as exc:
                    refusal = Refused(422, str(exc))
                else:
                    device_fp = calib.spki_fingerprint(csr.public_key())
                    if cn != worker_id:
                        refusal = Refused(403, "CSR common name does not match the pairing code's worker_id")
                    elif db.execute("SELECT 1 FROM certs WHERE worker_id = ? AND key_fingerprint = ?",
                                    (worker_id, device_fp)).fetchone():
                        refusal = Refused(403, "Enrollment needs a new key: this key was issued before")
                    else:
                        enrollment_id = secrets.token_hex(16)
                        db.execute("INSERT INTO enrollments VALUES (?, ?, ?, ?, 'pending', ?, ?, NULL, NULL)",
                                   (enrollment_id, worker_id, device_fp, csr_pem, now, now + ENROLLMENT_SECONDS))
                        return {"enrollment_id": enrollment_id, "worker_id": worker_id,
                                "device_fingerprint": device_fp, "expires_at": iso(now + ENROLLMENT_SECONDS)}
        # Raised after commit so the burned code stays burned.
        raise refusal

    def pickup(self, enrollment_id):
        now = self._now()
        with self._transaction() as db:
            self._sweep(db, now)
            row = db.execute("SELECT * FROM enrollments WHERE enrollment_id = ?", (enrollment_id,)).fetchone()
            if row is None or row["status"] == "collected":
                raise Refused(404, "Unknown enrollment")
            if row["status"] == "pending":
                return {"status": "pending", "expires_at": iso(row["expires"])}
            if row["status"] != "issued":
                return {"status": row["status"]}
            db.execute("UPDATE enrollments SET status = 'collected', certificate_pem = NULL WHERE enrollment_id = ?",
                       (enrollment_id,))
            return {"status": "issued", "certificate_pem": row["certificate_pem"], "ca_pem": self.ca.ca_pem}

    # Worker side, over mutual TLS

    def authenticate(self, der):
        """Map a verified peer certificate to its device, or raise Refused(403). Checked per request."""
        if not der:
            raise Refused(403, "A device certificate is required on this route")
        try:
            cert = x509.load_der_x509_certificate(der)
        except ValueError:
            raise Refused(403, "Unreadable device certificate") from None
        serial = format(cert.serial_number, "032x")
        digest = hashlib.sha256(der).hexdigest()
        now = self._now()
        with self._transaction() as db:
            row = db.execute("""
                SELECT c.*, d.state AS device_state FROM certs c JOIN devices d USING (worker_id)
                WHERE c.serial = ?
            """, (serial,)).fetchone()
            if row is None or not secrets.compare_digest(row["cert_sha256"], digest):
                raise Refused(403, "Unknown device certificate")
            if row["state"] != "active" or row["device_state"] != "active":
                raise Refused(403, "Device certificate revoked")
            if row["not_after"] <= now:
                raise Refused(403, "Device certificate expired")
            names = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
            if [n.value for n in names] != [row["worker_id"]]:
                raise Refused(403, "Device certificate name mismatch")
            db.execute("UPDATE devices SET last_seen = ? WHERE worker_id = ?", (now, row["worker_id"]))
            return {"worker_id": row["worker_id"], "serial": serial, "not_after": row["not_after"]}

    def record_heartbeat(self, worker_id, cert_not_after):
        with self._transaction() as db:
            db.execute("UPDATE devices SET cert_not_after = ? WHERE worker_id = ?", (cert_not_after, worker_id))

    def renew(self, worker_id, csr_pem):
        now = self._now()
        try:
            csr, cn = calib.load_csr(csr_pem)
        except calib.CSRRefused as exc:
            raise Refused(422, str(exc)) from None
        if cn != worker_id:
            raise Refused(403, "CSR common name does not match the device")
        with self._transaction() as db:
            if not self._active(db, worker_id):
                raise Refused(403, "Device revoked")
            cert, _ = self._issue(db, csr, worker_id, now)
            return {"certificate_pem": calib.pem(cert), "ca_pem": self.ca.ca_pem}

    def record_lease(self, lease_id, worker_id):
        with self._transaction() as db:
            db.execute("INSERT INTO device_leases VALUES (?, ?) "
                       "ON CONFLICT (lease_id) DO UPDATE SET worker_id = excluded.worker_id", (lease_id, worker_id))

    def lease_owner(self, lease_id):
        with self._transaction() as db:
            row = db.execute("SELECT worker_id FROM device_leases WHERE lease_id = ?", (lease_id,)).fetchone()
            return row["worker_id"] if row else None
