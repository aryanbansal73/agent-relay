"""Steering: short owner messages to a running job, delivered through renew and progress responses.

A steering message is untrusted text for the agent. It never changes the task envelope: no permissions,
budgets or destinations are read from it. States:

- ``awaiting_approval``: an autonomous task requires owner approval of steering messages (``requires_approval``
  includes ``steering_message``); nothing is delivered until the owner approves.
- ``pending``: approved and not yet acknowledged; every renew and progress response carries it.
- ``delivered`` / ``unsupported``: the worker's ``steering_ack`` event said so.
- ``rejected``: the owner rejected it while it awaited approval.

The table is created on demand (``ensure``), so it needs no schema version of its own.
"""

from typing import Literal
from uuid import uuid4

from fastapi import Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_UNDELIVERED = 20
DELIVERY_EVENTS = ("renew", "progress")


def ensure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS steering (
            message_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(task_id),
            message TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL, changed REAL NOT NULL,
            attempt_id TEXT
        )
    """)


def _view(row):
    return {"steering_message_id": row["message_id"], "message": row["message"], "state": row["state"]}


def read_fields(db, task_id):
    """The steering list of a task read, oldest first."""
    rows = db.execute("SELECT * FROM steering WHERE task_id = ? ORDER BY rowid", (task_id,))
    return {"steering": [_view(row) for row in rows]}


def needs_approval(task):
    return task.get("mode") == "autonomous" and "steering_message" in task.get("requires_approval", [])


def steer(store, task_id, message):
    with store._transaction() as db:
        current = store._read(db, task_id)
        if current["status"] != "running":
            raise ValueError(f"Task is {current['status']}; only a running task can be steered")
        if current["stop"] is not None:
            raise ValueError("A stop was requested for this task")
        undelivered = db.execute("SELECT count(*) FROM steering WHERE task_id = ? AND state IN ('pending', 'awaiting_approval')",
                                 (task_id,)).fetchone()[0]
        if undelivered >= MAX_UNDELIVERED:
            raise ValueError("Too many steering messages are waiting; let the job take them first")
        state = "awaiting_approval" if needs_approval(current["task"]) else "pending"
        message_id, now = uuid4().hex, store._now()
        db.execute("INSERT INTO steering VALUES (?, ?, ?, ?, ?, ?, NULL)", (message_id, task_id, message, state, now, now))
        return {"steering_message_id": message_id, "state": state}


def decide(store, task_id, message_id, decision):
    with store._transaction() as db:
        current = store._read(db, task_id)  # KeyError: unknown task
        row = db.execute("SELECT * FROM steering WHERE message_id = ? AND task_id = ?", (message_id, task_id)).fetchone()
        if row is None:
            raise KeyError(message_id)
        if row["state"] != "awaiting_approval":
            raise ValueError(f"Steering message is {row['state']}, not awaiting approval")
        if decision == "approve" and current["status"] != "running":
            raise ValueError(f"Task is {current['status']}; only a running task can be steered")
        state = "pending" if decision == "approve" else "rejected"
        db.execute("UPDATE steering SET state = ?, changed = ? WHERE message_id = ?", (state, store._now(), message_id))
        return {"steering_message_id": message_id, "state": state}


def annotate(db, lease_id, event, result):
    """Add "steering" (every approved, undelivered message) to a renew or progress response."""
    if event["type"] not in DELIVERY_EVENTS:
        return result
    row = db.execute("SELECT task_id FROM tasks WHERE lease_id = ? AND status = 'running'", (lease_id,)).fetchone()
    if row is None:
        return result
    rows = db.execute("SELECT message_id, message FROM steering WHERE task_id = ? AND state = 'pending' ORDER BY rowid",
                      (row["task_id"],))
    return dict(result, steering=[{"steering_message_id": r["message_id"], "message": r["message"]} for r in rows])


def acknowledge(db, row, event, now):
    """Record a worker's steering_ack. Repeats are harmless; an id the task does not own is refused."""
    found = db.execute("SELECT state FROM steering WHERE message_id = ? AND task_id = ?",
                       (event["steering_message_id"], row["task_id"])).fetchone()
    if found is None or found["state"] in ("awaiting_approval", "rejected"):
        raise ValueError("Unknown steering message")
    if found["state"] == "pending":
        db.execute("UPDATE steering SET state = ?, changed = ?, attempt_id = ? WHERE message_id = ?",
                   (event["steering_status"], now, row["attempt_id"], event["steering_message_id"]))


class Steer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=500)

    @field_validator("message")
    @classmethod
    def not_blank(cls, value):
        if not value.strip():
            raise ValueError("message must not be blank")
        return value


class SteeringDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject"]


def install_steering(app, store, owner):
    @app.post("/v1/tasks/{task_id}/steer", dependencies=owner)
    def post_steer(task_id: str, body: Steer):
        return steer(store, task_id, body.message)

    @app.post("/v1/tasks/{task_id}/steering/{message_id}/decisions", dependencies=owner)
    def post_decision(task_id: str, message_id: str, body: SteeringDecision):
        return decide(store, task_id, message_id, body.decision)
