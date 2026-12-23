"""Manual mode: the hub lists eligible pairs and the owner assigns one."""

import json

from . import pipelines, profiles, routing

MANUAL_WAIT = {
    "worker_id": None, "adapter": None,
    "reason": "Manual mode: the hub proposes nothing. Assign one of the eligible worker and adapter pairs.",
}


def eligible(store, db, task, task_id=None):
    """(eligible pairs as [{"worker_id", "adapter", "reason"}], why there are none or None)."""
    task, excluded = pipelines.narrow(db, task_id, task) if task_id else (task, None)
    if excluded:
        return [], excluded
    pairs, why = routing.evaluate(task, store._fleet(db), store._limits(db), store._now(), profiles.load(db))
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


def assign(store, task_id, digest, worker_id, adapter):
    """Pick an eligible pair. This is the owner's approval of the new plan digest."""
    from .store import _assignment
    with store._transaction() as db:
        current = store._read(db, task_id)
        if current["task"].get("mode") != "manual":
            raise ValueError("Assignment is only available for manual-mode tasks")
        if current["digest"] != digest:
            raise ValueError("Stale plan digest")
        if current["status"] not in ("awaiting_approval", "queued"):
            raise ValueError(f"Task is {current['status']} and cannot be assigned")
        pairs, why = eligible(store, db, current["task"], task_id)
        if not any((p["worker_id"], p["adapter"]) == (worker_id, adapter) for p in pairs):
            raise ValueError(f"{worker_id}/{adapter} is not eligible now: "
                             + (why or "it is not among the eligible pairs"))
        plan = {"worker_id": worker_id, "adapter": adapter,
                "reason": f"Assigned by the owner: {adapter} on {worker_id}.",
                "routing": routing.routing_note(current["task"], adapter, profiles.load(db))}
        if plan == current["plan"] and current["status"] == "queued":
            return current
        plan_json, version, new_digest, worker, _ = _assignment(task_id, current["task"], plan,
                                                                 current["version"] + 1)
        db.execute("""
            UPDATE tasks SET plan = ?, version = ?, digest = ?, worker_id = ?, status = 'queued',
                approved_by = 'owner', waiting = NULL WHERE task_id = ?
        """, (plan_json, version, new_digest, worker, task_id))
        return store._read(db, task_id)
