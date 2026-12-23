"""Standing policies for autonomous mode: dispatch without a per-task approval inside what the owner approved."""

import hashlib
import json

from . import routing, team


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def create(store, policy):
    from uuid import uuid4
    policy_id = uuid4().hex
    digest = "sha256:" + hashlib.sha256(_json([policy_id, policy]).encode()).hexdigest()
    with store._transaction() as db:
        db.execute("INSERT INTO policies VALUES (?, ?, ?, ?, 'pending')",
                   (policy_id, _json(policy), routing.epoch(policy["expires_at"]), digest))
    return {"policy_id": policy_id, "digest": digest}


def _view(row):
    return {"policy_id": row["policy_id"], "policy": json.loads(row["policy"]), "digest": row["digest"],
            "status": row["status"]}


def listing(store):
    with store._transaction() as db:
        return [_view(r) for r in db.execute("SELECT * FROM policies ORDER BY rowid")]


def decide(store, policy_id, digest, decision):
    with store._transaction() as db:
        row = db.execute("SELECT * FROM policies WHERE policy_id = ?", (policy_id,)).fetchone()
        if row is None:
            raise KeyError(policy_id)
        if row["digest"] != digest:
            raise ValueError("Stale policy digest")
        if decision == "approve":
            if row["status"] != "pending":
                raise ValueError(f"Policy is {row['status']} and cannot be approved")
            if row["expires"] <= store._now():
                raise ValueError("Policy has expired")
            status = "approved"
        else:
            if row["status"] == "revoked":
                raise ValueError("Policy is already revoked")
            status = "revoked"
        db.execute("UPDATE policies SET status = ? WHERE policy_id = ?", (status, policy_id))
        settle(store, db)
        return _view(db.execute("SELECT * FROM policies WHERE policy_id = ?", (policy_id,)).fetchone())


def covers(policy, task, plan):
    """Whether an approved policy's limits include this task and the plan's pair."""
    return (task["project"] == policy["project"]
            and plan["adapter"] in policy["allowed_adapters"]
            and task["classification"] in policy["classifications"]
            and set(task["allowed_actions"]) <= set(policy["allowed_actions"])
            and task["limits"]["max_cost_usd"] <= policy["max_cost_usd"])


def settle(store, db, task_id=None):
    """Queue autonomous tasks that an approved, unexpired policy covers, and return policy-approved
    tasks that no policy covers any more (revoked, expired or re-planned outside it) to approval."""
    clause, args = (" AND task_id = ?", (task_id,)) if task_id else ("", ())
    rows = db.execute("""
        SELECT task_id, task, plan, status, approved_by FROM tasks
        WHERE status IN ('awaiting_approval', 'queued') AND worker_id IS NOT NULL
          AND json_extract(task, '$.mode') = 'autonomous'""" + clause + " ORDER BY rowid", args).fetchall()
    if not rows:
        return
    now = store._now()
    active = [(r["policy_id"], json.loads(r["policy"])) for r in db.execute(
        "SELECT policy_id, policy FROM policies WHERE status = 'approved' AND expires > ? ORDER BY rowid", (now,))]
    for row in rows:
        task, plan = json.loads(row["task"]), json.loads(row["plan"])
        owner_trigger = task.get("trigger", {"kind": "owner"})["kind"] == "owner"
        found = next((pid for pid, policy in active if owner_trigger and covers(policy, task, plan)), None)
        if task["classification"] == "restricted" and (
                team.approvals_needed(db, task) > 1
                or not team.maintains(db, team.member(db, team.entry(db, row["task_id"])["claimed_by"]), task["project"])):
            found = None  # a standing policy never replaces a maintainer's or a second person's approval
        by = row["approved_by"]
        if found and row["status"] == "awaiting_approval":
            db.execute("UPDATE tasks SET status = 'queued', approved_by = ? WHERE task_id = ?",
                       (f"policy:{found}", row["task_id"]))
        elif row["status"] == "queued" and by and by.startswith("policy:"):
            if found is None:
                db.execute("UPDATE tasks SET status = 'awaiting_approval', approved_by = NULL WHERE task_id = ?",
                           (row["task_id"],))
            elif by != f"policy:{found}" and by[len("policy:"):] not in [pid for pid, _ in active]:
                db.execute("UPDATE tasks SET approved_by = ? WHERE task_id = ?", (f"policy:{found}", row["task_id"]))
