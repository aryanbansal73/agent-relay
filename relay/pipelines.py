"""Pipelines: reusable step graphs expanded into a parent task and one child task per step.

Everything here runs inside a Store transaction (db) unless noted. The tables are created with
IF NOT EXISTS, so they need no schema-version bump. A step can only narrow its parent's envelope.
"""

import hashlib
import json
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
from jsonschema import Draft202012Validator, FormatChecker

from . import control, team

RESERVED = "parser-handoff"  # the phase 2 handoff demo's pipeline value
SCHEMA = Draft202012Validator(
    json.loads((Path(__file__).resolve().parents[1] / "schemas" / "pipeline.schema.json").read_text()),
    format_checker=FormatChecker())
LIVE = ("blocked", "queued", "awaiting_approval", "running", "uncertain")


class Widening(ValueError):
    """A step would widen the parent's envelope."""


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def ensure(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS pipelines (
            pipeline_id TEXT PRIMARY KEY, template TEXT NOT NULL, created REAL NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS pipeline_steps (
            task_id TEXT PRIMARY KEY REFERENCES tasks(task_id), parent_task_id TEXT NOT NULL,
            step_id TEXT NOT NULL, position INTEGER NOT NULL, phase TEXT NOT NULL DEFAULT 'pending',
            step TEXT NOT NULL, UNIQUE (parent_task_id, step_id)
        )
    """)


# Templates

def check_template(template):
    """Schema plus graph rules: unique ids, known references, no cycles. Raises ValueError."""
    error = next(SCHEMA.iter_errors(template), None)
    if error:
        raise ValueError(f"{error.json_path}: {error.validator} failed")
    if template["pipeline_id"] == RESERVED:
        raise ValueError(f"The pipeline id {RESERVED} is reserved for the handoff demo")
    ids = [step["id"] for step in template["steps"]]
    if len(set(ids)) != len(ids):
        raise ValueError("Step ids must be unique")
    for step in template["steps"]:
        for field in ("after", "must_differ_from"):
            unknown = [name for name in step.get(field, []) if name not in ids]
            if unknown:
                raise ValueError(f"Step {step['id']} {field} names unknown steps: {', '.join(unknown)}")
        if step["id"] in step.get("after", []) or step["id"] in step.get("must_differ_from", []):
            raise ValueError(f"Step {step['id']} cannot refer to itself")
    remaining = {step["id"]: set(step.get("after", [])) for step in template["steps"]}
    while remaining:
        ready = [name for name, deps in remaining.items() if not deps]
        if not ready:
            raise ValueError("Step dependencies contain a cycle")
        for name in ready:
            del remaining[name]
        for deps in remaining.values():
            deps.difference_update(ready)


def register(store, template):
    check_template(template)
    with store._transaction() as db:
        if db.execute("SELECT 1 FROM pipelines WHERE pipeline_id = ?", (template["pipeline_id"],)).fetchone():
            raise FileExistsError(template["pipeline_id"])
        db.execute("INSERT INTO pipelines VALUES (?, ?, ?)", (template["pipeline_id"], _json(template), store._now()))
    return template


def listing(store):
    with store._transaction() as db:
        return [json.loads(r["template"]) for r in db.execute("SELECT template FROM pipelines ORDER BY rowid")]


def lookup(db, pipeline_id):
    if not pipeline_id:
        return None
    row = db.execute("SELECT template FROM pipelines WHERE pipeline_id = ?", (pipeline_id,)).fetchone()
    return json.loads(row["template"]) if row else None


def exists(store, pipeline_id):
    with store._transaction() as db:
        return lookup(db, pipeline_id) is not None


# Expansion

def child_envelope(parent, step):
    """The parent's envelope narrowed by one step. Raises Widening if the step asks for more."""
    extra = [a for a in step["actions"] if a not in parent["allowed_actions"]]
    if extra:
        raise Widening(f"Step {step['id']} would widen the task: actions {', '.join(extra)} are not allowed by the task")
    adapters = step.get("prefer_adapters") or parent["allowed_adapters"]
    extra = [a for a in adapters if a not in parent["allowed_adapters"]]
    if extra:
        raise Widening(f"Step {step['id']} would widen the task: adapters {', '.join(extra)} are not allowed by the task")
    child = {key: value for key, value in parent.items() if key != "pipeline"}
    child["allowed_actions"] = [a for a in parent["allowed_actions"] if a in step["actions"]]
    child["allowed_adapters"] = [a for a in adapters if a in parent["allowed_adapters"]]
    child["limits"] = dict(parent["limits"])  # steps carry no limits of their own: the parent's are the ceiling
    return child


def create(store, db, parent_id, key, task, template):
    """Insert the parent (status pipeline) and its blocked children, then dispatch the ready steps."""
    from .store import _assignment
    children = [(step, child_envelope(task, step)) for step in template["steps"]]  # all checked before any insert
    plan = {"worker_id": None, "adapter": None,
            "reason": f"Pipeline {template['pipeline_id']}: each step is planned and approved on its own."}
    assignment = _assignment(parent_id, task, plan, 1)
    db.execute("""
        INSERT INTO tasks (task_id, submission_key, task, plan, version, digest, worker_id, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'pipeline')
    """, (parent_id, key, _json(task), *assignment[:4]))
    store._span(parent_id, "submit", key=key, pipeline=template["pipeline_id"])
    for position, (step, envelope) in enumerate(children):
        child_id = uuid4().hex
        blocked = {"worker_id": None, "adapter": None, "reason": _blocked_reason(step.get("after", []))}
        assignment = _assignment(child_id, envelope, blocked, 1)
        db.execute("""
            INSERT INTO tasks (task_id, submission_key, task, plan, version, digest, worker_id, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'blocked')
        """, (child_id, f"pipeline:{parent_id}:{step['id']}", _json(envelope), *assignment[:4]))
        db.execute("INSERT INTO pipeline_steps (task_id, parent_task_id, step_id, position, step) VALUES (?, ?, ?, ?, ?)",
                   (child_id, parent_id, step["id"], position, _json(step)))
        parent = team.entry(db, parent_id)
        team.add_task(db, store._now(), child_id, parent["created_by"], parent["claimed_by"])
        store._span(child_id, "submit", key=f"pipeline:{parent_id}:{step['id']}")
    advance(store, db)


def _blocked_reason(names):
    return "Waiting for steps: " + ", ".join(names) if names else "Waiting for earlier steps"


# Reads

def read_fields(db, task_id, status):
    """Pipeline fields of a task read: steps on a parent, parent_task_id and step_id on a child."""
    step = db.execute("SELECT * FROM pipeline_steps WHERE task_id = ?", (task_id,)).fetchone()
    if step is not None:
        out = {"parent_task_id": step["parent_task_id"], "step_id": step["step_id"]}
        if status == "blocked":
            pending = _incomplete(db, step)
            out["waiting"] = _blocked_reason(pending)
        return out
    kids = db.execute("""
        SELECT s.step_id, s.task_id, t.status FROM pipeline_steps s JOIN tasks t USING (task_id)
        WHERE s.parent_task_id = ? ORDER BY s.position
    """, (task_id,)).fetchall()
    if kids:
        return {"steps": [{"step_id": k["step_id"], "task_id": k["task_id"], "status": k["status"]} for k in kids]}
    return {}


def _incomplete(db, step):
    after = json.loads(step["step"]).get("after", [])
    done = {r["step_id"] for r in db.execute(
        "SELECT step_id FROM pipeline_steps WHERE parent_task_id = ? AND phase = 'done'", (step["parent_task_id"],))}
    return [name for name in after if name not in done]


# must_differ_from

def narrow(db, task_id, task):
    """(task with adapters that ran a must_differ_from step removed, reason when none remain)."""
    step = db.execute("SELECT * FROM pipeline_steps WHERE task_id = ?", (task_id,)).fetchone()
    names = json.loads(step["step"]).get("must_differ_from", []) if step else []
    if not names:
        return task, None
    marks = ",".join("?" * len(names))
    ran = {r["adapter"] for r in db.execute(f"""
        SELECT DISTINCT u.adapter FROM usage u JOIN pipeline_steps s ON s.task_id = u.task_id
        WHERE s.parent_task_id = ? AND s.step_id IN ({marks})
    """, (step["parent_task_id"], *names))}
    if not ran:
        return task, None
    allowed = [a for a in task["allowed_adapters"] if a not in ran]
    why = None
    if not allowed:
        why = (f"Every allowed adapter ({', '.join(task['allowed_adapters'])}) already ran "
               f"{', '.join(names)}: must_differ_from leaves nothing eligible.")
    return dict(task, allowed_adapters=allowed), why


# Gates and progress

def _latest_test_log(db, task_id):
    row = db.execute("SELECT body FROM artifacts WHERE task_id = ? AND kind = 'test_log' ORDER BY rowid DESC LIMIT 1",
                     (task_id,)).fetchone()
    return row["body"] if row else None


def _kids(db, parent_id):
    return db.execute("""
        SELECT t.task_id, t.status, t.stop_state, t.version, t.task, s.step_id, s.phase, s.step, s.parent_task_id
        FROM pipeline_steps s JOIN tasks t USING (task_id) WHERE s.parent_task_id = ? ORDER BY s.position
    """, (parent_id,)).fetchall()


def _gate(store, db, kid):
    gate = json.loads(kid["step"]).get("gate", "none")
    task_id = kid["task_id"]
    if gate == "tests_pass":
        log = _latest_test_log(db, task_id)
        if log is None or not log.rstrip().endswith("[exit 0]"):
            db.execute("UPDATE tasks SET status = 'failed' WHERE task_id = ?", (task_id,))
            store._span(task_id, "decision", decision=f"gate:{gate}", status="failed")
            return
        store._span(task_id, "decision", decision=f"gate:{gate}", status="passed")
    elif gate == "owner_approval":
        digests = [r["digest"] for r in db.execute("SELECT digest FROM artifacts WHERE task_id = ? ORDER BY rowid", (task_id,))]
        digest = "sha256:" + hashlib.sha256(_json([task_id, kid["version"], "owner_approval", digests]).encode()).hexdigest()
        # worker_id NULL keeps autonomous policies from approving a gate: only the owner can.
        db.execute("""UPDATE tasks SET status = 'awaiting_approval', worker_id = NULL, digest = ?, approved_by = NULL
                      WHERE task_id = ?""", (digest, task_id))
        db.execute("UPDATE pipeline_steps SET phase = 'gated' WHERE task_id = ?", (task_id,))
        store._span(task_id, "decision", decision=f"gate:{gate}", status="awaiting_approval")
        return
    db.execute("UPDATE pipeline_steps SET phase = 'done' WHERE task_id = ?", (task_id,))


def gate_decision(db, task_id, decision):
    """Owner decision on a step waiting at its owner_approval gate: the status it moves to, or None
    when the task is not at a gate (the ordinary dispatch approval applies)."""
    row = db.execute("SELECT 1 FROM pipeline_steps WHERE task_id = ? AND phase = 'gated'", (task_id,)).fetchone()
    if row is None or decision != "approve":
        return None  # a rejected gate is a cancelled step, as for any task
    db.execute("UPDATE pipeline_steps SET phase = 'done' WHERE task_id = ?", (task_id,))
    return "review"


def _halt(store, db, kids):
    for kid in kids:
        if kid["status"] in LIVE and kid["stop_state"] is None:
            control.stop_in(store, db, kid["task_id"])


def _settle_stop(store, db, parent_id, kids):
    if not any(k["stop_state"] == "pending" for k in _kids(db, parent_id)):
        db.execute("""UPDATE tasks SET status = 'cancelled', stop_state = 'confirmed', stop_confirmed_at = ?
                      WHERE task_id = ?""", (store._now(), parent_id))


def stop_parent(store, db, parent_id):
    """Owner stop or cancel of a pipeline: stop every live step (control.stop_in), then the parent."""
    db.execute("UPDATE tasks SET stop_requested_at = ?, stop_state = 'pending' WHERE task_id = ?",
               (store._now(), parent_id))
    _halt(store, db, _kids(db, parent_id))
    _settle_stop(store, db, parent_id, None)


def advance(store, db):
    """Evaluate gates, finish or stop pipelines and dispatch the steps whose dependencies are complete."""
    for parent in db.execute("SELECT task_id, stop_state FROM tasks WHERE status = 'pipeline' ORDER BY rowid").fetchall():
        parent_id = parent["task_id"]
        if parent["stop_state"]:
            _settle_stop(store, db, parent_id, None)
            continue
        for kid in _kids(db, parent_id):
            if kid["status"] == "review" and kid["phase"] == "pending":
                _gate(store, db, kid)
        kids = _kids(db, parent_id)
        failed = [k for k in kids if k["status"] == "failed"]
        if failed or any(k["status"] == "cancelled" for k in kids):
            final = "failed" if failed else "cancelled"
            _halt(store, db, kids)
            db.execute("UPDATE tasks SET status = ? WHERE task_id = ?", (final, parent_id))
            store._span(parent_id, "decision", decision="pipeline", status=final)
            continue
        if all(k["phase"] == "done" for k in kids):
            db.execute("UPDATE tasks SET status = 'review' WHERE task_id = ?", (parent_id,))
            store._span(parent_id, "decision", decision="pipeline", status="review")
            continue
        done = {k["step_id"] for k in kids if k["phase"] == "done"}
        for kid in kids:
            if kid["status"] == "blocked" and set(json.loads(kid["step"]).get("after", [])) <= done:
                task = json.loads(kid["task"])
                store._assign(db, kid["task_id"], task, store._route(db, task, kid["task_id"]), kid["version"] + 1)


# Owner routes and CLI

def install_pipelines(app, store, owner):
    @app.post("/v1/pipelines", dependencies=owner)
    def create_pipeline(template: dict):
        try:
            return register(store, template)
        except FileExistsError:
            raise HTTPException(409, f"Pipeline {template['pipeline_id']} is already registered") from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/v1/pipelines", dependencies=owner)
    def list_pipelines():
        return listing(store)


def add_commands(commands):
    pipelines = commands.add_parser("pipelines", help="reusable step graphs: register and list templates")
    actions = pipelines.add_subparsers(dest="pipeline_command", required=True)
    actions.add_parser("list")
    actions.add_parser("add").add_argument("file", type=Path, help="JSON template, see schemas/pipeline.schema.json")


def request(client, args):
    if args.pipeline_command == "list":
        return client.get("/v1/pipelines")
    return client.post("/v1/pipelines", json=json.loads(args.file.read_text()))
