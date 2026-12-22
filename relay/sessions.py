"""Dashboard login codes and sessions, kept in their own SQLite file next to the hub database.

Only SHA-256 hashes of codes and session tokens are stored, so reading the file does not let anyone
sign in. The `dashboard` CLI command writes a login code into the same file the running hub reads.
"""
from contextlib import contextmanager
import hashlib
import secrets
import sqlite3
from threading import RLock
from time import time

CODE_SECONDS = 300
SESSION_SECONDS = 12 * 3600
COOKIE = "relay_session"


def dashboard_db_path(hub_path):
    return str(hub_path) + ".dashboard.sqlite"


class Db:
    """A thread-safe SQLite connection shared by sessions, passkeys and approvals."""

    def __init__(self, path):
        self._lock = RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self._db.row_factory = sqlite3.Row
        self.exec_script("""
            CREATE TABLE IF NOT EXISTS login_codes (
                code_hash TEXT PRIMARY KEY, expires REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY, csrf TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS passkeys (
                credential_id TEXT PRIMARY KEY, x BLOB NOT NULL, y BLOB NOT NULL,
                sign_count INTEGER NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS registrations (
                challenge TEXT PRIMARY KEY, expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS approval_requests (
                request_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, digest TEXT NOT NULL,
                created REAL NOT NULL, expires REAL NOT NULL, state TEXT NOT NULL, decided_by TEXT);
            CREATE TABLE IF NOT EXISTS approval_nonces (
                nonce TEXT PRIMARY KEY, request_id TEXT NOT NULL, expires REAL NOT NULL);
        """)

    def exec_script(self, sql):
        with self._lock, self._db as db:
            db.executescript(sql)

    @contextmanager
    def tx(self):
        with self._lock, self._db as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def close(self):
        with self._lock:
            self._db.close()


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def issue_login_code(db, now=None):
    """Create a one-time code, valid five minutes. Used by the `dashboard` CLI command."""
    now = time() if now is None else now
    code = secrets.token_urlsafe(24)
    with db.tx() as c:
        c.execute("DELETE FROM login_codes WHERE expires < ?", (now,))
        c.execute("INSERT INTO login_codes (code_hash, expires) VALUES (?, ?)", (_hash(code), now + CODE_SECONDS))
    return code


class Sessions:
    def __init__(self, db, clock=None):
        self.db = db
        self._now = clock or time

    def redeem(self, code):
        """Spend a login code. Returns (session token, csrf token) or None."""
        now = self._now()
        with self.db.tx() as c:
            row = c.execute("SELECT used, expires FROM login_codes WHERE code_hash = ?", (_hash(code),)).fetchone()
            if row is None or row["used"] or row["expires"] < now:
                return None
            c.execute("UPDATE login_codes SET used = 1 WHERE code_hash = ?", (_hash(code),))
            c.execute("DELETE FROM sessions WHERE expires < ?", (now,))
            token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            c.execute("INSERT INTO sessions VALUES (?, ?, ?, ?)", (_hash(token), csrf, now, now + SESSION_SECONDS))
            return token, csrf

    def lookup(self, token):
        """The live session for a cookie value, as {"csrf": ...}, or None."""
        if not token:
            return None
        with self.db.tx() as c:
            row = c.execute("SELECT csrf, expires FROM sessions WHERE token_hash = ?", (_hash(token),)).fetchone()
        if row is None or row["expires"] < self._now():
            return None
        return {"csrf": row["csrf"], "expires": row["expires"]}

    def end(self, token):
        with self.db.tx() as c:
            c.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash(token),))
