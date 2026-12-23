"""WebAuthn for the hub's members: ES256 passkeys, `none` attestation, user verification required.

Only what the hub needs is implemented: a small CBOR reader, COSE EC2 P-256 keys, registration and
assertion checks. Signatures use the `cryptography` package.
"""
import base64
import hashlib
import json
import secrets
import struct

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

FLAG_UP, FLAG_UV, FLAG_AT, FLAG_ED = 0x01, 0x04, 0x40, 0x80
CHALLENGE_SECONDS = 300


class PasskeyError(ValueError):
    """The request failed a WebAuthn check. The message names the check."""


def b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def b64d(text) -> bytes:
    if not isinstance(text, str) or not text or len(text) > 20000:
        raise PasskeyError("Expected a base64url string")
    try:
        return base64.b64decode(text.replace("-", "+").replace("_", "/") + "=" * (-len(text) % 4), validate=True)
    except ValueError:
        raise PasskeyError("Invalid base64url") from None


def cbor_decode(data: bytes, offset=0, depth=0):
    """Decode one CBOR item. Returns (value, next offset). Definite lengths only."""
    if depth > 8:
        raise PasskeyError("CBOR nested too deeply")
    try:
        head = data[offset]
    except IndexError:
        raise PasskeyError("Truncated CBOR") from None
    major, info = head >> 5, head & 31
    offset += 1
    if major == 7:
        if info in (20, 21, 22):
            return {20: False, 21: True, 22: None}[info], offset
        raise PasskeyError("Unsupported CBOR item")
    if info < 24:
        arg = info
    elif info in (24, 25, 26, 27):
        size = 1 << (info - 24)
        if offset + size > len(data):
            raise PasskeyError("Truncated CBOR")
        arg = int.from_bytes(data[offset:offset + size], "big")
        offset += size
    else:
        raise PasskeyError("Unsupported CBOR item")
    if major == 0:
        return arg, offset
    if major == 1:
        return -1 - arg, offset
    if major in (2, 3):
        if offset + arg > len(data):
            raise PasskeyError("Truncated CBOR")
        raw = data[offset:offset + arg]
        if major == 3:
            try:
                return raw.decode(), offset + arg
            except UnicodeDecodeError:
                raise PasskeyError("Invalid CBOR text") from None
        return bytes(raw), offset + arg
    if major in (4, 5):
        if arg > 1024:
            raise PasskeyError("CBOR collection too large")
        if major == 4:
            items = []
            for _ in range(arg):
                item, offset = cbor_decode(data, offset, depth + 1)
                items.append(item)
            return items, offset
        mapping = {}
        for _ in range(arg):
            key, offset = cbor_decode(data, offset, depth + 1)
            value, offset = cbor_decode(data, offset, depth + 1)
            if not isinstance(key, (int, str)) or key in mapping:
                raise PasskeyError("Invalid CBOR map key")
            mapping[key] = value
        return mapping, offset
    raise PasskeyError("Unsupported CBOR item")


def challenge_for(request_id: str, digest: str, nonce: str, decision: str) -> bytes:
    """SHA-256(request_id || digest || nonce || decision): what the passkey signs over for an approval."""
    return hashlib.sha256((request_id + digest + nonce + decision).encode()).digest()


def _public_key(x: bytes, y: bytes):
    try:
        return ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"),
                                             ec.SECP256R1()).public_key()
    except ValueError:
        raise PasskeyError("Public key is not on P-256") from None


class Passkeys:
    def __init__(self, db, rp_id=None, origin=None, clock=None):
        from time import time
        self.db, self.rp_id, self.origin = db, rp_id, origin
        self._now = clock or time

    @property
    def configured(self):
        return bool(self.rp_id and self.origin)

    def require_configured(self):
        if not self.configured:
            raise PasskeyError("Passkeys are not configured: start serve with --rp-id and --origin")

    def credential_ids(self, members=None):
        """Every credential, or those of the given member IDs."""
        with self.db.tx() as c:
            return [row["credential_id"] for row in c.execute("SELECT credential_id, member_id FROM passkeys ORDER BY created")
                    if members is None or row["member_id"] in members]

    def member_of(self, credential_id):
        with self.db.tx() as c:
            row = c.execute("SELECT member_id FROM passkeys WHERE credential_id = ?", (credential_id,)).fetchone()
        return row["member_id"] if row else None

    # Signing in: the passkey itself says who it is, so no name is asked for or revealed.

    def begin_signin(self):
        self.require_configured()
        challenge, now = b64e(secrets.token_bytes(32)), self._now()
        with self.db.tx() as c:
            c.execute("DELETE FROM signin_challenges WHERE expires < ?", (now,))
            c.execute("""DELETE FROM signin_challenges WHERE challenge IN (
                         SELECT challenge FROM signin_challenges ORDER BY rowid DESC LIMIT -1 OFFSET 999)""")
            c.execute("INSERT INTO signin_challenges VALUES (?, ?)", (challenge, now + CHALLENGE_SECONDS))
        return {"challenge": challenge, "rp_id": self.rp_id, "timeout": CHALLENGE_SECONDS * 1000}

    def finish_signin(self, challenge, **assertion):
        """Spend a challenge and return the member whose passkey signed it."""
        with self.db.tx() as c:
            row = c.execute("SELECT expires FROM signin_challenges WHERE challenge = ?", (challenge,)).fetchone()
            c.execute("DELETE FROM signin_challenges WHERE challenge = ?", (challenge,))
        if row is None or row["expires"] < self._now():
            raise PasskeyError("Unknown or expired sign-in challenge")
        return self.member_of(self.verify_assertion(b64d(challenge), **assertion))

    # Registration

    def begin_registration(self, member_id="owner", name="owner", display="Relay owner"):
        self.require_configured()
        challenge = b64e(secrets.token_bytes(32))
        now = self._now()
        with self.db.tx() as c:
            c.execute("DELETE FROM registrations WHERE expires < ?", (now,))
            c.execute("INSERT INTO registrations (challenge, expires, member_id) VALUES (?, ?, ?)",
                      (challenge, now + CHALLENGE_SECONDS, member_id))
        return {
            "challenge": challenge,
            "rp": {"id": self.rp_id, "name": "Agent Relay"},
            "user": {"id": b64e(b"relay-owner" if member_id == "owner" else member_id.encode()),
                     "name": name, "displayName": display},
            "pubKeyCredParams": [{"type": "public-key", "alg": -7}],
            "authenticatorSelection": {"userVerification": "required", "residentKey": "preferred"},
            "attestation": "none",
            "timeout": CHALLENGE_SECONDS * 1000,
            "excludeCredentials": [{"type": "public-key", "id": cid} for cid in self.credential_ids([member_id])],
        }

    def _client_data(self, raw, expected_type, challenge_b64):
        try:
            data = json.loads(raw)
        except ValueError:
            raise PasskeyError("clientDataJSON is not JSON") from None
        if not isinstance(data, dict):
            raise PasskeyError("clientDataJSON is not an object")
        if data.get("type") != expected_type:
            raise PasskeyError("Wrong WebAuthn ceremony type")
        if data.get("challenge") != challenge_b64:
            raise PasskeyError("Challenge mismatch")
        if data.get("origin") != self.origin:
            raise PasskeyError("Origin mismatch")
        if data.get("crossOrigin") is True:
            raise PasskeyError("Cross-origin ceremonies are refused")

    def _check_flags(self, auth_data):
        if len(auth_data) < 37:
            raise PasskeyError("Authenticator data too short")
        if auth_data[:32] != hashlib.sha256(self.rp_id.encode()).digest():
            raise PasskeyError("RP ID hash mismatch")
        flags = auth_data[32]
        if not flags & FLAG_UP:
            raise PasskeyError("User presence flag missing")
        if not flags & FLAG_UV:
            raise PasskeyError("User verification flag missing")
        return flags, struct.unpack(">I", auth_data[33:37])[0]

    def finish_registration(self, credential_id, client_data_json, attestation_object, member_id="owner"):
        self.require_configured()
        raw_client = b64d(client_data_json)
        try:
            challenge = json.loads(raw_client).get("challenge")
        except (ValueError, AttributeError):
            raise PasskeyError("clientDataJSON is not JSON") from None
        with self.db.tx() as c:
            row = c.execute("SELECT expires, member_id FROM registrations WHERE challenge = ?",
                            (challenge if isinstance(challenge, str) else "",)).fetchone()
            if row is None or row["expires"] < self._now() or row["member_id"] != member_id:
                raise PasskeyError("Unknown or expired registration challenge")
            c.execute("DELETE FROM registrations WHERE challenge = ?", (challenge,))  # single use
        self._client_data(raw_client, "webauthn.create", challenge)
        attestation, end = cbor_decode(b64d(attestation_object))
        if end != len(b64d(attestation_object)) or not isinstance(attestation, dict):
            raise PasskeyError("Malformed attestation object")
        if attestation.get("fmt") != "none":
            raise PasskeyError("Only none attestation is accepted")
        auth_data = attestation.get("authData")
        if not isinstance(auth_data, bytes):
            raise PasskeyError("Missing authenticator data")
        flags, count = self._check_flags(auth_data)
        if not flags & FLAG_AT:
            raise PasskeyError("No attested credential data")
        if len(auth_data) < 55:
            raise PasskeyError("Authenticator data too short")
        id_len = struct.unpack(">H", auth_data[53:55])[0]
        cred_id = auth_data[55:55 + id_len]
        if len(cred_id) != id_len or not 16 <= id_len <= 1023:
            raise PasskeyError("Bad credential ID length")
        if cred_id != b64d(credential_id):
            raise PasskeyError("Credential ID mismatch")
        key, _ = cbor_decode(auth_data, 55 + id_len)
        if (not isinstance(key, dict) or key.get(1) != 2 or key.get(3) != -7 or key.get(-1) != 1
                or not isinstance(key.get(-2), bytes) or not isinstance(key.get(-3), bytes)
                or len(key[-2]) != 32 or len(key[-3]) != 32):
            raise PasskeyError("Only ES256 (P-256) keys are accepted")
        _public_key(key[-2], key[-3])
        with self.db.tx() as c:
            if c.execute("SELECT 1 FROM passkeys WHERE credential_id = ?", (b64e(cred_id),)).fetchone():
                raise PasskeyError("Credential already registered")
            c.execute("INSERT INTO passkeys (credential_id, x, y, sign_count, created, member_id) VALUES (?, ?, ?, ?, ?, ?)",
                      (b64e(cred_id), key[-2], key[-3], count, self._now(), member_id))
        return {"credential_id": b64e(cred_id)}

    # Assertion

    def verify_assertion(self, challenge: bytes, credential_id, authenticator_data, client_data_json, signature):
        """Check an assertion over `challenge` and advance the stored sign count. Returns the credential ID."""
        self.require_configured()
        cid = b64e(b64d(credential_id))
        auth_data, raw_client, sig = b64d(authenticator_data), b64d(client_data_json), b64d(signature)
        flags, count = self._check_flags(auth_data)
        self._client_data(raw_client, "webauthn.get", b64e(challenge))
        with self.db.tx() as c:
            row = c.execute("SELECT x, y, sign_count FROM passkeys WHERE credential_id = ?", (cid,)).fetchone()
            if row is None:
                raise PasskeyError("Unknown passkey")
            signed = auth_data + hashlib.sha256(raw_client).digest()
            try:
                _public_key(row["x"], row["y"]).verify(sig, signed, ec.ECDSA(hashes.SHA256()))
            except InvalidSignature:
                raise PasskeyError("Signature verification failed") from None
            # Authenticators that never count (always 0) are accepted only while they stay at 0.
            if count <= row["sign_count"] and not (count == 0 and row["sign_count"] == 0):
                raise PasskeyError("Sign count did not increase: possible cloned authenticator")
            c.execute("UPDATE passkeys SET sign_count = ? WHERE credential_id = ?", (count, cid))
        return cid
