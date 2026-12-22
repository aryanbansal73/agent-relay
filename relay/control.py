"""Global pause and per-task stop with separate pending and confirmed states."""

from .routing import iso

PAUSED_REASON = "Dispatch is paused by the owner."


def paused(db):
    return bool(db.execute("SELECT paused FROM control").fetchone()[0])


def state(db):
    row = db.execute("SELECT paused, changed FROM control").fetchone()
    return {"paused": bool(row["paused"]), "changed_at": iso(row["changed"]) if row["changed"] else None}


def set_paused(db, value, now):
    db.execute("UPDATE control SET paused = ?, changed = ?", (int(value), now))
    return state(db)


def read_fields(db, row, status):
    """The operator fields of a task read."""
    stop = None
    if row["stop_state"]:
        stop = {"requested_at": iso(row["stop_requested_at"]), "state": row["stop_state"]}
        if row["stop_confirmed_at"] is not None:
            stop["confirmed_at"] = iso(row["stop_confirmed_at"])
    waiting = None
    if status == "queued" and row["worker_id"] is not None:
        waiting = row["waiting"] or (PAUSED_REASON if paused(db) else None)
    return {
        "approved_by": row["approved_by"], "waiting": waiting, "stop": stop,
        "stop_pending": row["stop_state"] == "pending", "stop_confirmed": row["stop_state"] == "confirmed",
    }


def stop_task(store, task_id, digest):
    """Owner stop. A running task records a pending stop; any other live task is cancelled at once."""
    with store._transaction() as db:
        return stop_in(store, db, task_id, digest)


def stop_in(store, db, task_id, digest=None):
    """stop_task inside a transaction. A digest of None skips the stale check (pipeline cascades)."""
    from . import pipelines
    current = store._read(db, task_id)
    if digest is not None and current["digest"] != digest:
        raise ValueError("Stale plan digest")
    if current["stop"] is not None:
        return current  # already requested or confirmed
    status, now = current["status"], store._now()
    if status == "pipeline":
        pipelines.stop_parent(store, db, task_id)  # stops every live step, then the parent
    elif status == "running":
        db.execute("UPDATE tasks SET stop_requested_at = ?, stop_state = 'pending' WHERE task_id = ?",
                   (now, task_id))
    elif status in ("blocked", "awaiting_approval", "queued", "uncertain"):
        db.execute("""UPDATE tasks SET status = 'cancelled', stop_requested_at = ?, stop_state = 'confirmed',
                      stop_confirmed_at = ? WHERE task_id = ?""", (now, now, task_id))
    else:
        raise ValueError(f"Task is {status} and cannot be stopped")
    return store._read(db, task_id)


def annotate(db, lease_id, result):
    """Add "stop": true to a renew or event response while a stop is pending on the current lease."""
    row = db.execute("SELECT stop_state FROM tasks WHERE lease_id = ?", (lease_id,)).fetchone()
    if row is not None and row["stop_state"] == "pending":
        db.execute("UPDATE tasks SET stop_delivered = 1 WHERE lease_id = ?", (lease_id,))
        return dict(result, stop=True)
    return result


def confirm(db, task_id, now):
    db.execute("UPDATE tasks SET stop_state = 'confirmed', stop_confirmed_at = ? "
               "WHERE task_id = ? AND stop_state = 'pending'", (now, task_id))


def confirm_cancelled(db, row, failure, now):
    """A cancelled failure acknowledges a pending stop. Returns whether it did."""
    if row["stop_state"] != "pending" or failure["category"] != "cancelled":
        return False
    db.execute("UPDATE tasks SET status = 'cancelled' WHERE task_id = ?", (row["task_id"],))
    confirm(db, row["task_id"], now)
    return True


def confirm_expired(db, now, task_id=None):
    """A pending stop whose lease expired is confirmed: the worker can no longer be running it."""
    clause, args = (" AND task_id = ?", (task_id,)) if task_id else ("", ())
    cursor = db.execute("""
        UPDATE tasks SET status = 'cancelled', stop_state = 'confirmed', stop_confirmed_at = ?
        WHERE stop_state = 'pending' AND status IN ('running', 'uncertain') AND expires <= ?""" + clause,
                        (now, now, *args))
    return cursor.rowcount > 0
