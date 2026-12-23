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
            CREATE TABLE IF NOT EXISTS signin_challenges (challenge TEXT PRIMARY KEY, expires REAL NOT NULL);
        """)
        # Rows from before the hub had members belong to its first owner.
        for table in ("login_codes", "sessions", "passkeys", "registrations"):
            self.add_member_column(table)

    def add_member_column(self, table):
        with self.tx() as c:
            if "member_id" not in {r[1] for r in c.execute(f"PRAGMA table_info({table})")}:
                c.execute(f"ALTER TABLE {table} ADD COLUMN member_id TEXT NOT NULL DEFAULT 'owner'")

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


def issue_login_code(db, now=None, member_id="owner"):
    """Create a member's one-time code, valid five minutes. The `dashboard` CLI command makes the owner's."""
    now = time() if now is None else now
    code = secrets.token_urlsafe(24)
    with db.tx() as c:
        c.execute("DELETE FROM login_codes WHERE expires < ?", (now,))
        c.execute("INSERT INTO login_codes (code_hash, expires, member_id) VALUES (?, ?, ?)",
                  (_hash(code), now + CODE_SECONDS, member_id))
    return code


class Sessions:
    def __init__(self, db, clock=None):
        self.db = db
        self._now = clock or time

    def redeem(self, code):
        """Spend a login code. Returns (session token, csrf token) or None."""
        now = self._now()
        with self.db.tx() as c:
            row = c.execute("SELECT used, expires, member_id FROM login_codes WHERE code_hash = ?", (_hash(code),)).fetchone()
            if row is None or row["used"] or row["expires"] < now:
                return None
            c.execute("UPDATE login_codes SET used = 1 WHERE code_hash = ?", (_hash(code),))
            return self._open(c, row["member_id"], now)

    @staticmethod
    def _open(c, member_id, now):
        c.execute("DELETE FROM sessions WHERE expires < ?", (now,))
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        c.execute("INSERT INTO sessions (token_hash, csrf, created, expires, member_id) VALUES (?, ?, ?, ?, ?)",
                  (_hash(token), csrf, now, now + SESSION_SECONDS, member_id))
        return token, csrf

    def open(self, member_id):
        """Start a session for a member who just proved who they are (an invite or a passkey)."""
        with self.db.tx() as c:
            return self._open(c, member_id, self._now())

    def lookup(self, token):
        """The live session for a cookie value, as {"csrf": ...}, or None."""
        if not token:
            return None
        with self.db.tx() as c:
            row = c.execute("SELECT csrf, expires, member_id FROM sessions WHERE token_hash = ?", (_hash(token),)).fetchone()
        if row is None or row["expires"] < self._now():
            return None
        return {"csrf": row["csrf"], "expires": row["expires"], "member_id": row["member_id"]}

    def end(self, token):
        with self.db.tx() as c:
            c.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash(token),))

    def forget_member(self, member_id):
        """Drop every credential a removed member held."""
        with self.db.tx() as c:
            for table in ("sessions", "login_codes", "passkeys", "registrations", "phones", "phone_codes"):
                c.execute(f"DELETE FROM {table} WHERE member_id = ?", (member_id,))
