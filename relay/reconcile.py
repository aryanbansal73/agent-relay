"""Lease expiry, safe reassignment and owner reconciliation of uncertain tasks.

These functions run inside a Store transaction (db) and use the store's routing helpers.
"""

import hashlib
import json
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

from . import control, team

# Actions whose effects stay inside the discarded sandbox. propose_handoff writes project memory.
SAFE_ACTIONS = frozenset({"read_inputs", "edit_sandbox", "run_scoped_tests", "return_patch", "review_patch"})


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def safe(task):
    return set(task["allowed_actions"]) <= SAFE_ACTIONS


def attempts_left(row, task):
    return row["attempts"] < task["limits"]["max_attempts"]


def redispatch(store, db, row, task):
    """Re-plan with every policy check. An identical pair keeps its approval, any change needs a new one."""
    plan = json.loads(row["plan"])
    new = store._route(db, task, row["task_id"])
    if team.same_plan(new, plan):
        db.execute("UPDATE tasks SET status = 'queued' WHERE task_id = ?", (row["task_id"],))
    else:
        store._assign(db, row["task_id"], task, new, row["version"] + 1)


def sweep(store, db):
    """Turn expired running leases uncertain, then reassign the safe ones that have attempts left."""
    control.confirm_expired(db, store._now())  # an expired lease confirms a pending stop first
    rows = db.execute("""
        SELECT * FROM tasks WHERE status IN ('running', 'uncertain') AND expires <= ? ORDER BY rowid
    """, (store._now(),)).fetchall()
    for row in rows:
        if row["status"] == "running":
            db.execute("UPDATE tasks SET status = 'uncertain' WHERE task_id = ?", (row["task_id"],))
        task = json.loads(row["task"])
        if safe(task) and attempts_left(row, task):
            redispatch(store, db, row, task)


def expire_worker(store, worker_id):
    """Revocation: expire the device's running leases now, drop its heartbeat and re-plan its assignments."""
    with store._transaction() as db:
        now = store._now()
        running = [r["task_id"] for r in db.execute(
            "SELECT task_id FROM tasks WHERE status = 'running' AND worker_id = ? ORDER BY rowid", (worker_id,))]
        db.execute("UPDATE tasks SET expires = ? WHERE status = 'running' AND worker_id = ? AND expires > ?",
                   (now, worker_id, now))
        db.execute("DELETE FROM workers WHERE worker_id = ?", (worker_id,))
        assigned = db.execute("""
            SELECT * FROM tasks WHERE status IN ('queued', 'awaiting_approval') AND worker_id = ? ORDER BY rowid
        """, (worker_id,)).fetchall()
        for row in assigned:
            task = json.loads(row["task"])
            store._assign(db, row["task_id"], task, store._route(db, task, row["task_id"]), row["version"] + 1)
        # Mark the expired leases uncertain now rather than on the next read.
        sweep(store, db)
        return {"expired_leases": running, "replanned": [r["task_id"] for r in assigned]}


def lease_worker(store, lease_id):
    """The worker holding a task's current lease, or None."""
    with store._transaction() as db:
        row = db.execute("SELECT worker_id FROM tasks WHERE lease_id = ?", (lease_id,)).fetchone()
        return row["worker_id"] if row else None


# Owner reconciliation

class Resolution(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: str = Field(min_length=1)
    resolution: Literal["retry", "fail"]


def _view(store, memory, db, task_id):
    current = store._read(db, task_id)
    if current["status"] != "uncertain":
        raise ValueError(f"Task is {current['status']}, not uncertain")
    row = db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    task = current["task"]
    handoffs = memory.by_attempt(task["project"], row["attempt_id"])
    digest = "sha256:" + hashlib.sha256(_json(
        [task_id, row["attempt_id"], current["digest"], row["attempts"], handoffs]).encode()).hexdigest()
    return row, {
        "task_id": task_id, "status": "uncertain", "attempt_id": row["attempt_id"],
        "worker_id": row["worker_id"], "attempts": row["attempts"],
        "max_attempts": task["limits"]["max_attempts"], "allowed_actions": task["allowed_actions"],
        "plan_digest": current["digest"], "handoffs": handoffs, "digest": digest,
    }


def install_reconcile(app, store, memory, owner):
    @app.get("/v1/tasks/{task_id}/reconcile", dependencies=owner)
    def reconcile_view(task_id: str):
        with store._transaction() as db:
            store._refresh(db)
            return _view(store, memory, db, task_id)[1]

    @app.post("/v1/tasks/{task_id}/reconcile", dependencies=owner)
    def reconcile(task_id: str, body: Resolution):
        with store._transaction() as db:
            store._refresh(db)
            row, view = _view(store, memory, db, task_id)
            if view["digest"] != body.digest:
                raise ValueError("Stale reconciliation digest: read the reconciliation again")
            task = json.loads(row["task"])
            if body.resolution == "fail":
                db.execute("UPDATE tasks SET status = 'failed' WHERE task_id = ?", (task_id,))
            elif not attempts_left(row, task):
                raise HTTPException(409, "No attempts left: resolve with fail")
            else:
                redispatch(store, db, row, task)
            return store._read(db, task_id)
