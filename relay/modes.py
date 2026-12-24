"""Manual mode: the hub lists eligible pairs and the owner assigns one."""

import json

from . import accounts, pipelines, profiles, routing, team

MANUAL_WAIT = {
    "worker_id": None, "adapter": None,
    "reason": "Manual mode: the hub proposes nothing. Assign one of the eligible worker and adapter pairs.",
}


def eligible(store, db, task, task_id=None):
    """(eligible pairs as [{"worker_id", "adapter", "reason"}], why there are none or None)."""
    claimant = team.entry(db, task_id)["claimed_by"]
    if claimant is None:
        return [], team.INBOX["reason"]
    task, excluded = pipelines.narrow(db, task_id, task) if task_id else (task, None)
    if excluded:
        return [], excluded
    fleet, notes = store._fleet_for(db, task, claimant)
    pairs, why = routing.evaluate(task, fleet, store._limits(db), store._now(), profiles.load(db),
                                  accounts.load(db, store._now(), task_id))
    if why and notes:
        why += " In the pool: " + "; ".join(notes) + "."
    allowed = task["allowed_adapters"]
    return [{
        "worker_id": worker["worker_id"], "adapter": entry["adapter"],
        "reason": (f"{entry['adapter']} on {worker['worker_id']}: allowlist position "
                   f"{allowed.index(entry['adapter']) + 1}, sandbox {routing.sandbox_label(worker)}, "
                   f"egress {entry.get('egress')}."),
    } for worker, entry in pairs], why


def with_eligible(store, view):
    """Add `eligible` to the plan view of a manual task that has not started."""
    if view["task"].get("mode") != "manual" or view["status"] not in ("awaiting_approval", "queued"):
        return view
    with store._transaction() as db:
        pairs, why = eligible(store, db, view["task"], view["task_id"])
    return dict(view, eligible=pairs, **({} if pairs else {"eligible_reason": why}))


def assign(store, task_id, digest, worker_id, adapter, member=team.OWNER):
    """Pick an eligible pair for a manual task. This is also the member's approval of the new plan."""
    with store._transaction() as db:
        current = store._read(db, task_id)
        if current["task"].get("mode") != "manual":
            raise ValueError("Assignment is only available for manual-mode tasks")
        return pick(store, db, current, digest, worker_id, adapter, member, approve=True)


def choose(store, task_id, digest, worker_id, adapter, member=team.OWNER):
    """Change the router's suggestion to another eligible pair. The new plan still needs its approval."""
    with store._transaction() as db:
        current = store._read(db, task_id)
        if current["task"].get("mode") == "manual":
            raise ValueError("Assign manual tasks instead: that also approves them")
        return pick(store, db, current, digest, worker_id, adapter, member, approve=False)


def pick(store, db, current, digest, worker_id, adapter, member, *, approve):
    from .store import _assignment
    task_id = current["task_id"]
    if current["digest"] != digest:
        raise ValueError("Stale plan digest")
    if current["status"] not in ("awaiting_approval", "queued"):
        raise ValueError(f"Task is {current['status']} and cannot be assigned")
    if db.execute("SELECT 1 FROM pipeline_steps WHERE task_id = ? AND phase = 'gated'", (task_id,)).fetchone():
        raise ValueError("This step already ran: approve or reject its result")
    pairs, why = eligible(store, db, current["task"], task_id)
    if not any((p["worker_id"], p["adapter"]) == (worker_id, adapter) for p in pairs):
        raise ValueError(f"{worker_id}/{adapter} is not eligible now: "
                         + (why or "it is not among the eligible pairs"))
    plan = {"worker_id": worker_id, "adapter": adapter,
            "reason": (f"Assigned by the owner: {adapter} on {worker_id}." if member == team.OWNER
                       else f"Chosen by @{team._handle(db, member)}: {adapter} on {worker_id}."),
            "routing": routing.routing_note(current["task"], adapter, profiles.load(db))}
    plan = store._with_context(db, plan, current["task"], task_id)
    if approve and plan == current["plan"] and current["status"] == "queued":
        return current
    plan_json, version, new_digest, worker, _ = _assignment(task_id, current["task"], plan,
                                                             current["version"] + 1)
    db.execute("""
        UPDATE tasks SET plan = ?, version = ?, digest = ?, worker_id = ?, status = 'awaiting_approval',
            approved_by = NULL, waiting = NULL WHERE task_id = ?
    """, (plan_json, version, new_digest, worker, task_id))
    team.audit(db, store._now(), member, "task.assign", task_id, worker=worker_id, adapter=adapter)
    approvers = team.record_approval(db, store._now(), task_id, new_digest, current["task"], member) if approve else None
    if approvers:
        db.execute("UPDATE tasks SET status = 'queued', approved_by = ? WHERE task_id = ?",
                   (",".join(approvers), task_id))
    return store._read(db, task_id)
