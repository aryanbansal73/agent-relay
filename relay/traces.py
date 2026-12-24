"""Local task traces: a W3C trace id per task and the spans the hub observes.

Spans live in their own SQLite file next to the hub database, so this module adds no migration to
the hub schema. They leave the hub only if the owner names a collector (relay.otel). The store calls record() and claim() from
the places where it already commits state; each call is one line there.
"""
import json
import secrets
from datetime import datetime, timezone
from threading import Lock
from time import time

from . import db as dbs

SPAN_NAMES = ("submit", "plan", "decision", "claim", "event", "artifact", "escalate")


def _iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


class Traces:
    def __init__(self, path, *, clock=None):
        self._now = clock or time
        self._lock = Lock()
        self._db = dbs.connect(path)
        with self._lock, self._db as db:
            db.execute("CREATE TABLE IF NOT EXISTS traces (task_id TEXT PRIMARY KEY, trace_id TEXT NOT NULL)")
            db.execute("""
                CREATE TABLE IF NOT EXISTS spans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, span_id TEXT NOT NULL,
                    parent_span_id TEXT, name TEXT NOT NULL, start REAL NOT NULL, "end" REAL NOT NULL,
                    worker_id TEXT, attempt_id TEXT, attributes TEXT NOT NULL
                )
            """)
            db.execute("CREATE TABLE IF NOT EXISTS export_state (last_id INTEGER NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS spans_by_task ON spans (task_id, id)")

    def close(self):
        with self._lock:
            self._db.close()

    def trace_id(self, task_id):
        """The task's 32-hex trace id, assigned on first use (submission)."""
        with self._lock, self._db as db:
            db.execute("INSERT OR IGNORE INTO traces VALUES (?, ?)", (task_id, secrets.token_hex(16)))
            return db.execute("SELECT trace_id FROM traces WHERE task_id = ?", (task_id,)).fetchone()[0]

    def record(self, task_id, name, *, worker=None, attempt=None, start=None, end=None, **attributes):
        """Append one span. start defaults to now; a start after the end is clamped to it."""
        if name not in SPAN_NAMES:
            raise ValueError(f"Unknown span {name}")
        self.trace_id(task_id)
        end = self._now() if end is None else end
        if isinstance(start, str):  # a worker's sent_at; a value that does not parse is ignored
            try:
                start = datetime.fromisoformat(start.upper().replace("Z", "+00:00")).timestamp()
            except ValueError:
                start = None
        start = end if start is None else min(start, end)
        span_id = secrets.token_hex(8)
        with self._lock, self._db as db:
            parent = None
            if name != "submit":
                row = db.execute("""
                    SELECT span_id FROM spans WHERE task_id = ? AND name = 'claim' AND attempt_id = ?
                    ORDER BY id DESC LIMIT 1
                """, (task_id, attempt)).fetchone() if attempt else None
                row = row or db.execute("SELECT span_id FROM spans WHERE task_id = ? AND name = 'submit' "
                                        "ORDER BY id LIMIT 1", (task_id,)).fetchone()
                parent = row[0] if row else None
            db.execute("""
                INSERT INTO spans (task_id, span_id, parent_span_id, name, start, "end", worker_id, attempt_id, attributes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (task_id, span_id, parent, name, start, end, worker, attempt,
                  json.dumps(attributes, sort_keys=True, default=str)))
        return span_id

    def claim(self, task_id, attempt_id, worker_id):
        """Record the claim span and return the trace fields a lease carries."""
        span_id = self.record(task_id, "claim", worker=worker_id, attempt=attempt_id)
        trace_id = self.trace_id(task_id)
        return {"trace_id": trace_id, "traceparent": f"00-{trace_id}-{span_id}-01"}

    def start_export(self):
        """Export begins with the spans after the first time it is turned on, and then continues where it was."""
        with self._lock, self._db as db:
            if db.execute("SELECT 1 FROM export_state").fetchone() is None:
                db.execute("INSERT INTO export_state SELECT coalesce(max(id), 0) FROM spans")

    def unexported(self, limit):
        with self._lock, self._db as db:
            return db.execute("""
                SELECT s.*, t.trace_id FROM spans s JOIN traces t ON t.task_id = s.task_id
                WHERE s.id > (SELECT last_id FROM export_state) ORDER BY s.id LIMIT ?""", (limit,)).fetchall()

    def exported(self, last_id):
        with self._lock, self._db as db:
            db.execute("UPDATE export_state SET last_id = ?", (last_id,))

    def trace(self, task_id):
        with self._lock, self._db as db:
            row = db.execute("SELECT trace_id FROM traces WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(task_id)
            spans = db.execute("SELECT * FROM spans WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()
        return {"task_id": task_id, "trace_id": row["trace_id"], "spans": [{
            "span_id": s["span_id"], "parent_span_id": s["parent_span_id"], "name": s["name"],
            "start": _iso(s["start"]), "end": _iso(s["end"]), "worker_id": s["worker_id"],
            "attempt_id": s["attempt_id"], "attributes": json.loads(s["attributes"]),
        } for s in spans]}


def install_traces(app, store, traces, owner):
    """Attach the recorder to the store and add GET /v1/tasks/{id}/trace."""
    store.traces = traces

    @app.get("/v1/tasks/{task_id}/trace", dependencies=owner)
    def trace(task_id: str):
        store.get(task_id)  # KeyError -> 404 for an unknown task
        traces.trace_id(task_id)  # tasks from before traces existed get an id on first read
        return traces.trace(task_id)
