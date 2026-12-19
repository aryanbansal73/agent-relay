"""Transactional SQLite queue for the single-owner mock worker loop."""

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Lock
from time import time
from uuid import uuid4

LEASE_SECONDS = 60


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _assignment(task_id, task, plan, version):
    digest = hashlib.sha256(_json([task_id, version, task, plan]).encode()).hexdigest()
    worker = plan["worker_id"]
    status = "awaiting_approval" if worker is not None else "queued"
    return _json(plan), version, "sha256:" + digest, worker, status


class Store:
    def __init__(self, path):
        self._lock = Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        with self._transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > 1:
                raise ValueError("Unsupported database version")
            if version == 0:
                db.execute("""
                    CREATE TABLE tasks (
                        task_id TEXT PRIMARY KEY, submission_key TEXT UNIQUE NOT NULL,
                        task TEXT NOT NULL, plan TEXT NOT NULL, version INTEGER NOT NULL,
                        digest TEXT NOT NULL, worker_id TEXT, status TEXT NOT NULL,
                        lease_id TEXT UNIQUE, attempt_id TEXT UNIQUE, expires REAL, deadline REAL
                    )
                """)
                db.execute("""
                    CREATE TABLE events (
                        lease_id TEXT REFERENCES tasks(lease_id), seq INTEGER NOT NULL,
                        body TEXT NOT NULL, PRIMARY KEY (lease_id, seq)
                    )
                """)
                db.execute("PRAGMA user_version = 1")

    def close(self):
        with self._lock:
            self._db.close()

    @contextmanager
    def _transaction(self):
        # Serialize threads sharing a connection and reserve the write lock
        # before reading queue state, including across independent hub processes.
        with self._lock, self._db as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _read(db, task_id):
        row = db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(task_id)
        status = row["status"]
        if status == "running" and row["expires"] <= time():
            status = "uncertain"
            db.execute("UPDATE tasks SET status = ? WHERE task_id = ?", (status, task_id))
        events = db.execute(
            "SELECT body FROM events WHERE lease_id = ? ORDER BY seq", (row["lease_id"],)
        )
        return {
            "task_id": task_id,
            "task": json.loads(row["task"]),
            "plan": json.loads(row["plan"]),
            "digest": row["digest"],
            "version": row["version"],
            "status": status,
            "events": [json.loads(event["body"]) for event in events],
        }

    def get(self, task_id):
        with self._transaction() as db:
            return self._read(db, task_id)

    def submit(self, key, task, plan):
        with self._transaction() as db:
            row = db.execute("SELECT task_id, task FROM tasks WHERE submission_key = ?", (key,)).fetchone()
            if row:
                if row["task"] != _json(task):
                    raise ValueError("Idempotency key already used for a different task")
                return self._read(db, row["task_id"])
            task_id = uuid4().hex
            db.execute("""
                INSERT INTO tasks (task_id, submission_key, task, plan, version, digest, worker_id, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (task_id, key, _json(task), *_assignment(task_id, task, plan, 1)))
            return self._read(db, task_id)

    def replan(self, task_id, plan):
        with self._transaction() as db:
            current = self._read(db, task_id)
            if current["status"] not in ("awaiting_approval", "queued"):
                raise ValueError("Task cannot be replanned after dispatch or cancellation")
            if current["plan"] == plan:
                return current
            assignment = _assignment(task_id, current["task"], plan, current["version"] + 1)
            db.execute("""
                UPDATE tasks SET plan = ?, version = ?, digest = ?, worker_id = ?, status = ?
                WHERE task_id = ?
            """, (*assignment, task_id))
            return self._read(db, task_id)

    def decide(self, task_id, digest, decision):
        with self._transaction() as db:
            current = self._read(db, task_id)
            if current["digest"] != digest:
                raise ValueError("Stale plan digest")
            status = current["status"]
            if decision == "cancel" and status in ("awaiting_approval", "queued", "running"):
                status = "cancelled"
            elif status == "awaiting_approval" and decision in ("approve", "reject"):
                status = "queued" if decision == "approve" else "cancelled"
            else:
                raise ValueError("Decision not allowed in current state")
            db.execute("UPDATE tasks SET status = ? WHERE task_id = ?", (status, task_id))
            return self._read(db, task_id)

    def claim(self, worker_id):
        with self._transaction() as db:
            row = db.execute("""
                SELECT task_id, task, plan FROM tasks
                WHERE status = 'queued' AND worker_id = ? ORDER BY rowid LIMIT 1
            """, (worker_id,)).fetchone()
            if row is None:
                return None
            task = json.loads(row["task"])
            now = time()
            deadline = now + task["limits"]["wall_seconds"]
            expires = min(now + LEASE_SECONDS, deadline)
            lease_id, attempt_id = uuid4().hex, uuid4().hex
            db.execute("""
                UPDATE tasks SET status = 'running', lease_id = ?, attempt_id = ?, expires = ?, deadline = ?
                WHERE task_id = ?
            """, (lease_id, attempt_id, expires, deadline, row["task_id"]))
            return {
                "lease_id": lease_id,
                "attempt_id": attempt_id,
                "task": task,
                "plan": json.loads(row["plan"]),
                "task_id": row["task_id"],
                "expires_at": datetime.fromtimestamp(expires, timezone.utc).isoformat(),
            }

    def event(self, lease_id, event):
        with self._transaction() as db:
            row = db.execute("SELECT * FROM tasks WHERE lease_id = ?", (lease_id,)).fetchone()
            if row is None:
                raise KeyError(lease_id)
            if event["lease_id"] != lease_id or event["attempt_id"] != row["attempt_id"]:
                raise ValueError("Lease or attempt mismatch")
            now = time()
            if row["expires"] <= now:
                raise ValueError("Lease expired")
            seq, body = event["seq"], _json(event)
            if seq > 2**63 - 1:
                raise ValueError("Sequence number too large")
            previous = db.execute(
                "SELECT seq, body FROM events WHERE lease_id = ? AND seq >= ? ORDER BY seq LIMIT 1",
                (lease_id, seq),
            ).fetchone()
            if previous:
                if previous["seq"] == seq and previous["body"] == body:
                    return self._read(db, row["task_id"])
                raise ValueError("Event sequence must increase")
            if row["status"] != "running":
                raise ValueError("Lease no longer active")
            db.execute("INSERT INTO events VALUES (?, ?, ?)", (lease_id, seq, body))
            kind = event["type"]
            if kind == "renew":
                expires = min(now + LEASE_SECONDS, row["deadline"])
                db.execute("UPDATE tasks SET expires = ? WHERE lease_id = ?", (expires, lease_id))
            terminal = {"result": "review", "failure": "failed", "stopped": "cancelled"}
            if kind in terminal:
                db.execute("UPDATE tasks SET status = ? WHERE lease_id = ?", (terminal[kind], lease_id))
            return self._read(db, row["task_id"])

    @contextmanager
    def memory_scope(self, lease_id):
        """Serialize access with cancellation and terminal events."""
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM tasks WHERE lease_id = ? AND status = 'running'",
                (lease_id,),
            ).fetchone()
            if row is None or row["expires"] <= time():
                raise PermissionError
            yield {
                "task_id": row["task_id"], "attempt_id": row["attempt_id"],
                "task": json.loads(row["task"]), "plan": json.loads(row["plan"]),
            }
