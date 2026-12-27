"""Transactional SQLite queue for the single-owner mock worker loop."""

import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Lock
from time import time
from uuid import uuid4

from . import accounts, budgets, control, db as dbs, effort, modes, pipelines, policies, profiles, reconcile, routing, steering, team, team_sessions

LEASE_SECONDS = 60
SCHEMA_VERSION = 4
RATE_LIMIT_BACKOFF = 300
AUTH_FAILED_BACKOFF = 3600
MAX_LIMIT_SECONDS = 24 * 3600  # an agent-supplied reset time never disables an adapter for longer
READ_ONLY = frozenset({"read_inputs", "run_scoped_tests", "review_patch"})
LADDER_SAFE = READ_ONLY | {"edit_sandbox", "return_patch"}  # nothing leaves the sandbox before review
ARTIFACT_KINDS = ("patch", "test_log", "report")


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _assignment(task_id, task, plan, version):
    digest = hashlib.sha256(_json([task_id, version, task, plan]).encode()).hexdigest()
    worker = plan["worker_id"]
    status = "awaiting_approval" if worker is not None else "queued"
    return _json(plan), version, "sha256:" + digest, worker, status


def _create_v1(db):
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


def _migrate_v2(db):
    # Version 1 kept one attempt per task row, so a claimed row has used exactly one.
    db.execute("ALTER TABLE tasks ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
    db.execute("UPDATE tasks SET attempts = 1 WHERE attempt_id IS NOT NULL")
    # Re-dispatch gives a task several leases, so events now reference a lease table.
    db.execute("""
        CREATE TABLE leases (
            lease_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(task_id),
            attempt_id TEXT UNIQUE NOT NULL
        )
    """)
    db.execute("INSERT INTO leases SELECT lease_id, task_id, attempt_id FROM tasks WHERE lease_id IS NOT NULL")
    db.execute("ALTER TABLE events RENAME TO events_v1")
    db.execute("""
        CREATE TABLE events (
            lease_id TEXT REFERENCES leases(lease_id), seq INTEGER NOT NULL,
            body TEXT NOT NULL, PRIMARY KEY (lease_id, seq)
        )
    """)
    db.execute("INSERT INTO events SELECT * FROM events_v1")
    db.execute("DROP TABLE events_v1")
    db.execute("CREATE TABLE workers (worker_id TEXT PRIMARY KEY, heartbeat TEXT NOT NULL, received REAL NOT NULL)")
    db.execute("""
        CREATE TABLE adapter_limits (
            worker_id TEXT NOT NULL, adapter TEXT NOT NULL, until REAL NOT NULL,
            reason TEXT NOT NULL, PRIMARY KEY (worker_id, adapter)
        )
    """)
    db.execute("""
        CREATE TABLE artifacts (
            task_id TEXT NOT NULL REFERENCES tasks(task_id), attempt_id TEXT NOT NULL,
            digest TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL,
            PRIMARY KEY (attempt_id, digest)
        )
    """)
    db.execute("PRAGMA user_version = 2")


def _migrate_v3(db):
    # A lease belongs to the worker that claimed it, so a worker credential can be bound to it.
    db.execute("ALTER TABLE leases ADD COLUMN worker_id TEXT")
    db.execute("UPDATE leases SET worker_id = (SELECT worker_id FROM tasks WHERE tasks.task_id = leases.task_id)")
    db.execute("PRAGMA user_version = 3")


def _migrate_v4(db):
    # Phase 5 operator controls: who approved, stop requests, claim waits, policies, usage and pause.
    for column in ("approved_by TEXT", "stop_requested_at REAL", "stop_state TEXT", "stop_confirmed_at REAL",
                   "stop_delivered INTEGER NOT NULL DEFAULT 0", "waiting TEXT"):
        db.execute(f"ALTER TABLE tasks ADD COLUMN {column}")
    db.execute("""
        CREATE TABLE policies (
            policy_id TEXT PRIMARY KEY, policy TEXT NOT NULL, expires REAL NOT NULL,
            digest TEXT NOT NULL, status TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE usage (
            attempt_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(task_id),
            project TEXT NOT NULL, adapter TEXT NOT NULL, worker_id TEXT NOT NULL,
            account_alias TEXT NOT NULL, day TEXT NOT NULL, started REAL NOT NULL, reserved_usd REAL NOT NULL,
            source TEXT, input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL, reported REAL
        )
    """)
    db.execute("CREATE TABLE control (id INTEGER PRIMARY KEY CHECK (id = 1), paused INTEGER NOT NULL, changed REAL)")
    db.execute("INSERT INTO control VALUES (1, 0, NULL)")
    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


class WorkerRefused(Exception):
    def __init__(self, status, detail):
        super().__init__(detail)
        self.status, self.detail = status, detail


def _measured(event):
    """What a trace says about how a run ended: numbers and categories, never its text."""
    usage, out = event.get("usage") or {}, {}
    for key in ("input_tokens", "output_tokens", "cost_usd"):
        if usage.get(key) is not None:
            out[key] = usage[key]
    if outcome := (event.get("result") or {}).get("outcome"):
        out["outcome"] = outcome
    if category := (event.get("failure") or {}).get("category"):
        out["category"] = category
    return out


class Store:
    """With routed=True the store plans with the fleet and limits it holds; otherwise callers supply plans."""

    def __init__(self, path, *, clock=None, routed=False,
                 max_project_usd_per_day=budgets.DEFAULT_MAX_PROJECT_USD_PER_DAY):
        self._now = clock or (lambda: time())
        self._routed = routed
        self.traces = None  # relay.traces.Traces, attached by install_traces
        self.max_project_usd_per_day = max_project_usd_per_day
        self._lock = Lock()
        self.on_commit = []  # callables run after each transaction commits (relay.live)
        self._db = dbs.connect(path)
        self._db.execute("PRAGMA foreign_keys = ON")
        with self._transaction() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise ValueError("Unsupported database version")
            if version == 0:
                _create_v1(db)
                version = 1
            if version == 1:
                _migrate_v2(db)
                version = 2
            if version == 2:
                _migrate_v3(db)
                version = 3
            if version == 3:
                _migrate_v4(db)
            steering.ensure(db)
            pipelines.ensure(db)  # IF NOT EXISTS tables: no schema-version bump
            profiles.ensure(db)
            team.ensure(db, self._now())
            accounts.ensure(db)
            team_sessions.ensure(db)
            db.execute("CREATE TABLE IF NOT EXISTS effort_rungs (task_id TEXT PRIMARY KEY, rung INTEGER NOT NULL)")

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
        for listener in self.on_commit:
            listener()

    def _read(self, db, task_id):
        row = db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(task_id)
        if row["stop_state"] == "pending" and control.confirm_expired(db, self._now(), task_id):
            row = db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        status = row["status"]
        if status == "running" and row["expires"] <= self._now():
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
            "attempts": row["attempts"],
            "events": [json.loads(event["body"]) for event in events],
            **control.read_fields(db, row, status),
            **steering.read_fields(db, task_id),
            **pipelines.read_fields(db, task_id, status),
            **team.read_fields(db, task_id, status, json.loads(row["plan"]), row["digest"]),
        }

    # Routing state: latest heartbeats, hub-side adapter limits and re-planning.

    def _fleet(self, db):
        return [(json.loads(row["heartbeat"]), row["received"])
                for row in db.execute("SELECT heartbeat, received FROM workers")]

    def _fleet_for(self, db, task, claimant):
        """(the heartbeats this member's task may use, why pool devices are left out): see relay.team."""
        return team.usable_fleet(db, self._fleet(db), task, claimant, self._now())

    def still_eligible(self, db, task_id, task, plan):
        """Whether people, consent and access still allow a planned pair. Load and limits are not considered."""
        claimant = team.entry(db, task_id)["claimed_by"]
        if claimant is None:
            return False
        if plan["worker_id"] == routing.MOCK_WORKER["worker_id"]:
            return True
        return any(hb["worker_id"] == plan["worker_id"] and any(a["adapter"] == plan["adapter"] for a in hb["adapters"])
                   for hb, _ in self._fleet_for(db, task, claimant)[0])

    def _limits(self, db):
        rows = [dict(row) for row in db.execute("SELECT * FROM adapter_limits")]
        return accounts.shared_limits(db, rows, self._now())

    def _route(self, db, task, task_id=None):
        claimant = team.entry(db, task_id)["claimed_by"]
        if claimant is None:
            return dict(team.INBOX)
        if task.get("mode") == "manual":
            # The owner assigns a pair; the hub proposes nothing but still records the classification.
            return dict(modes.MANUAL_WAIT, routing=routing.routing_note(task, None, profiles.load(db)))
        if task_id:  # a pipeline step's must_differ_from removes adapters
            task, why = pipelines.narrow(db, task_id, task)
            if why:
                return {"worker_id": None, "adapter": None, "reason": why}
        fleet, notes = self._fleet_for(db, task, claimant)
        limits = accounts.task_limits(db, task_id, self._limits(db), self._now())
        plan = routing.plan(task, fleet, limits, self._now(), profiles.load(db),
                            accounts.load(db, self._now(), task_id))
        if plan["worker_id"] is None:
            return dict(plan, reason=plan["reason"] + " In the pool: " + "; ".join(notes) + ".") if notes else plan
        return self._with_context(db, plan, task, task_id)

    def _with_context(self, db, plan, task, task_id):
        """Shared notes go into the plan, so the digest a person approves covers what the agent is told."""
        notes = team.plan_context(db, task, task_id)
        return dict(plan, context=notes) if notes else plan

    def _limit(self, db, worker_id, adapter, until, reason):
        until = min(until, self._now() + MAX_LIMIT_SECONDS)
        db.execute("""
            INSERT INTO adapter_limits VALUES (?, ?, ?, ?)
            ON CONFLICT (worker_id, adapter) DO UPDATE SET
                until = CASE WHEN adapter_limits.until > excluded.until THEN adapter_limits.until ELSE excluded.until END,
                reason = CASE WHEN excluded.until >= adapter_limits.until THEN excluded.reason ELSE adapter_limits.reason END
        """, (worker_id, adapter, until, reason))

    def limits(self):
        """Every active adapter limit, for the owner to inspect."""
        with self._transaction() as db:
            rows = db.execute("SELECT worker_id, adapter, until, reason FROM adapter_limits WHERE until > ? ORDER BY worker_id, adapter",
                              (self._now(),))
            return [{"worker_id": r["worker_id"], "adapter": r["adapter"], "until": routing.iso(r["until"]),
                     "reason": r["reason"]} for r in rows]

    def clear_limits(self, worker_id=None, adapter=None):
        """Owner command: lift adapter limits (all, or one worker and/or adapter). Returns how many."""
        clauses, args = [], []
        for column, value in (("worker_id", worker_id), ("adapter", adapter)):
            if value is not None:
                clauses.append(f"{column} = ?")
                args.append(value)
        with self._transaction() as db:
            cursor = db.execute("DELETE FROM adapter_limits" + (" WHERE " + " AND ".join(clauses) if clauses else ""), args)
            self._refresh(db)
            return cursor.rowcount

    def _span(self, task_id, name, **fields):
        if self.traces is not None:
            self.traces.record(task_id, name, **fields)

    def _assign(self, db, task_id, task, plan, version):
        db.execute("""
            UPDATE tasks SET plan = ?, version = ?, digest = ?, worker_id = ?, status = ?, approved_by = NULL
            WHERE task_id = ?
        """, (*_assignment(task_id, task, plan, version), task_id))
        self._span(task_id, "plan", version=version, worker=plan.get("worker_id"), adapter=plan.get("adapter"))
        policies.settle(self, db, task_id)

    def _refresh(self, db):
        """Re-plan every task that waits in queued with no worker. An identical plan is kept."""
        control.confirm_expired(db, self._now())
        policies.settle(self, db)
        pipelines.advance(self, db)
        if not self._routed:
            return
        # Expired leases turn uncertain; safe tasks with attempts left are re-planned (phase 4).
        reconcile.sweep(self, db)
        accounts.move_waiting(self, db)
        rows = db.execute("""
            SELECT task_id, task, plan, version FROM tasks
            WHERE status = 'queued' AND worker_id IS NULL ORDER BY rowid
        """).fetchall()
        for row in rows:
            task = json.loads(row["task"])
            plan = self._route(db, task, row["task_id"])
            if plan != json.loads(row["plan"]):
                self._assign(db, row["task_id"], task, plan, row["version"] + 1)

    def _active_limits(self, db, worker_id):
        rows = db.execute("""
            SELECT adapter, until, reason FROM adapter_limits
            WHERE worker_id = ? AND until > ? ORDER BY adapter
        """, (worker_id, self._now()))
        return [{"adapter": r["adapter"], "until": routing.iso(r["until"]), "reason": r["reason"]} for r in rows]

    def heartbeat(self, heartbeat):
        worker_id = heartbeat["worker_id"]
        with self._transaction() as db:
            db.execute("""
                INSERT INTO workers VALUES (?, ?, ?) ON CONFLICT (worker_id)
                DO UPDATE SET heartbeat = excluded.heartbeat, received = excluded.received
            """, (worker_id, _json(heartbeat), self._now()))
            held = {item["adapter"] for item in self._active_limits(db, worker_id)}
            for entry in heartbeat["adapters"]:
                resets = entry.get("quota", {}).get("resets_at")
                if entry["state"] == "ready":
                    # A heartbeat sent after an auth failure that reports the adapter ready again
                    # (the worker's credentials were fixed): lift the limit. The limit began
                    # AUTH_FAILED_BACKOFF before it ends, so compare against that.
                    db.execute("""DELETE FROM adapter_limits WHERE worker_id = ? AND adapter = ?
                                  AND reason LIKE 'auth_failed%' AND until - ? < ?""",
                               (worker_id, entry["adapter"], AUTH_FAILED_BACKOFF, routing.epoch(heartbeat["sent_at"])))
                if entry["state"] == "rate_limited" and resets:
                    self._limit(db, worker_id, entry["adapter"], routing.epoch(resets),
                                f"heartbeat reported rate_limited ({entry['quota']['source']})")
                    if entry["adapter"] not in held:  # the first report of this limit, not every heartbeat
                        accounts.hit(db, worker_id, entry["adapter"], self._now())
            self._refresh(db)
            return self._active_limits(db, worker_id)

    def get(self, task_id):
        return self.get_many([task_id])[0]

    def get_many(self, task_ids):
        """Several tasks as one moment: planning what waits runs once, not once per task."""
        with self._transaction() as db:
            self._refresh(db)
            return [self._read(db, task_id) for task_id in task_ids]

    def awaiting(self):
        """{task_id: digest} of every task that waits for approval, without reading the tasks."""
        with self._transaction() as db:
            self._refresh(db)
            return {row["task_id"]: row["digest"] for row in
                    db.execute("SELECT task_id, digest FROM tasks WHERE status = 'awaiting_approval'")}

    def submit(self, key, task, plan=None, *, member=team.OWNER, inbox=False):
        """Queue a task. Its creator claims it at once, unless it goes to the inbox for anyone to take."""
        if member != team.OWNER:
            key = f"member:{member}:{key}"  # one member's keys never collide with another's
        with self._transaction() as db:
            row = db.execute("SELECT task_id, task FROM tasks WHERE submission_key = ?", (key,)).fetchone()
            if row:
                if row["task"] != _json(task):
                    raise ValueError("Idempotency key already used for a different task")
                return self._read(db, row["task_id"])
            task_id = uuid4().hex
            team.add_task(db, self._now(), task_id, member, None if inbox else member)
            template = pipelines.lookup(db, task.get("pipeline"))
            if template is not None:
                pipelines.create(self, db, task_id, key, task, template)
                return self._read(db, task_id)
            if plan is None:
                plan = self._route(db, task, task_id)
            db.execute("""
                INSERT INTO tasks (task_id, submission_key, task, plan, version, digest, worker_id, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (task_id, key, _json(task), *_assignment(task_id, task, plan, 1)))
            self._span(task_id, "submit", key=key)
            self._span(task_id, "plan", version=1, worker=plan.get("worker_id"), adapter=plan.get("adapter"))
            policies.settle(self, db, task_id)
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
                UPDATE tasks SET plan = ?, version = ?, digest = ?, worker_id = ?, status = ?, approved_by = NULL
                WHERE task_id = ?
            """, (*assignment, task_id))
            self._span(task_id, "plan", version=current["version"] + 1, worker=plan.get("worker_id"),
                       adapter=plan.get("adapter"))
            policies.settle(self, db, task_id)
            return self._read(db, task_id)

    def decide(self, task_id, digest, decision, member=team.OWNER):
        """Record one member's decision. An approval that needs a second person leaves the task waiting."""
        with self._transaction() as db:
            current = self._read(db, task_id)
            if current["digest"] != digest:
                raise ValueError("Stale plan digest")
            status = current["status"]
            if status == "pipeline" and decision == "cancel":
                pipelines.stop_parent(self, db, task_id)  # cancels or stops every step
                self._span(task_id, "decision", decision=decision, status="cancelled")
                return self._read(db, task_id)
            if decision == "cancel" and status in ("blocked", "awaiting_approval", "queued", "running"):
                status = "cancelled"
            elif status == "awaiting_approval" and decision in ("approve", "reject"):
                if decision == "approve":
                    approvers = team.record_approval(db, self._now(), task_id, digest, current["task"], member)
                    if approvers is None:
                        team.audit(db, self._now(), member, "task.approve", task_id, digest=digest, final=False)
                        return self._read(db, task_id)
                status = pipelines.gate_decision(db, task_id, decision) or ("queued" if decision == "approve" else "cancelled")
            else:
                raise ValueError("Decision not allowed in current state")
            db.execute("UPDATE tasks SET status = ? WHERE task_id = ?", (status, task_id))
            self._span(task_id, "decision", decision=decision, status=status)
            team.audit(db, self._now(), member, "task." + decision, task_id, digest=digest)
            if decision == "approve":
                db.execute("UPDATE tasks SET approved_by = ? WHERE task_id = ?", (",".join(approvers), task_id))
            pipelines.advance(self, db)
            return self._read(db, task_id)

    def _claimable(self, db, worker_id, task_id=None):
        if control.paused(db):
            return None
        rows = db.execute("""
            SELECT task_id, task, plan, attempts FROM tasks
            WHERE status = 'queued' AND worker_id = ? ORDER BY rowid
        """, (worker_id,)).fetchall()
        everyone, limits, now = self._fleet(db), self._limits(db), self._now()
        for row in rows:
            if task_id is not None and task_id != row["task_id"]:
                continue
            task, plan = json.loads(row["task"]), json.loads(row["plan"])
            # The approved pair must still pass every check, so a limited adapter receives no lease.
            narrowed, _ = pipelines.narrow(db, row["task_id"], task)
            fleet = everyone
            if self._routed:
                # Consent, access and account ownership are checked again at the moment work is handed out.
                if not self.still_eligible(db, row["task_id"], task, plan):
                    db.execute("UPDATE tasks SET waiting = ? WHERE task_id = ?", (
                        f"{worker_id} may not take this task now: its owner's sharing settings or daily limit say no.",
                        row["task_id"]))
                    continue
                fleet, _ = self._fleet_for(db, task, team.entry(db, row["task_id"])["claimed_by"])
            if self._routed and not routing.eligible_pair(narrowed, (worker_id, plan["adapter"]), fleet, limits, now):
                continue
            waiting = budgets.claim_refusal(db, team.project_cap(db, self.max_project_usd_per_day, task["project"]),
                                            task, everyone, worker_id, plan["adapter"], now)
            waiting = waiting or accounts.busy(db, worker_id, plan["adapter"], now)
            waiting = waiting or team.budget_refusal(db, task, row["task_id"], everyone, worker_id, plan["adapter"], now)
            db.execute("UPDATE tasks SET waiting = ? WHERE task_id = ?", (waiting, row["task_id"]))
            if waiting is None:
                return row
        return None

    def claim(self, worker_id, *, task_id=None):
        with self._transaction() as db:
            now = self._now()
            if self._routed and worker_id != routing.MOCK_WORKER["worker_id"]:
                seen = db.execute("SELECT received FROM workers WHERE worker_id = ?", (worker_id,)).fetchone()
                if seen is None:
                    raise WorkerRefused(403, f"Unknown worker {worker_id}: send a heartbeat before claiming")
                if now - seen["received"] >= routing.HEARTBEAT_TTL:
                    raise WorkerRefused(409, f"Worker {worker_id} has no heartbeat in the last "
                                             f"{routing.HEARTBEAT_TTL} seconds: send one before claiming")
            self._refresh(db)
            row = self._claimable(db, worker_id, task_id)
            if row is None:
                return None
            task = json.loads(row["task"])
            deadline = now + task["limits"]["wall_seconds"]
            expires = min(now + LEASE_SECONDS, deadline)
            lease_id, attempt_id = uuid4().hex, uuid4().hex
            db.execute("""
                UPDATE tasks SET status = 'running', lease_id = ?, attempt_id = ?, expires = ?, deadline = ?,
                    attempts = attempts + 1, waiting = NULL
                WHERE task_id = ?
            """, (lease_id, attempt_id, expires, deadline, row["task_id"]))
            db.execute("INSERT INTO leases VALUES (?, ?, ?, ?)", (lease_id, row["task_id"], attempt_id, worker_id))
            plan = json.loads(row["plan"])
            budgets.start_attempt(db, self._fleet(db), row["task_id"], attempt_id, worker_id, task, plan, now)
            team.start_attempt(db, attempt_id, row["task_id"])
            lease = {
                "lease_id": lease_id,
                "attempt_id": attempt_id,
                "task": task,
                "plan": json.loads(row["plan"]),
                "task_id": row["task_id"],
                "expires_at": datetime.fromtimestamp(expires, timezone.utc).isoformat(),
            }
            # The effort ladder is part of the approved plan: retries climb it after a failure.
            step = db.execute("SELECT rung FROM effort_rungs WHERE task_id = ?", (row["task_id"],)).fetchone()
            rung = effort.effort_for_attempt(plan.get("routing"), step[0] if step else 0)
            if rung:
                lease["effort"] = rung
            if (plan.get("routing") or {}).get("model"):
                lease["model"] = plan["routing"]["model"]
            if self.traces is not None:  # adds trace_id and traceparent
                lease.update(self.traces.claim(row["task_id"], attempt_id, worker_id))
            return lease

    def _lease(self, db, lease_id, event=None):
        """The task row holding a current lease. A superseded lease only replays its own events."""
        row = db.execute("SELECT * FROM tasks WHERE lease_id = ?", (lease_id,)).fetchone()
        if row is not None:
            return row
        old = db.execute("SELECT task_id FROM leases WHERE lease_id = ?", (lease_id,)).fetchone()
        if old is None:
            raise KeyError(lease_id)
        if event is not None and db.execute(
            "SELECT 1 FROM events WHERE lease_id = ? AND seq = ? AND body = ?",
            (lease_id, event["seq"], _json(event)),
        ).fetchone():
            return old["task_id"]
        raise ValueError("Lease no longer active: the task was dispatched again")

    def lease_worker(self, lease_id):
        """The worker that claimed a lease (KeyError for an unknown lease)."""
        with self._transaction() as db:
            row = db.execute("SELECT worker_id FROM leases WHERE lease_id = ?", (lease_id,)).fetchone()
            if row is None:
                raise KeyError(lease_id)
            return row["worker_id"]

    def event(self, lease_id, event):
        with self._transaction() as db:
            result = steering.annotate(db, lease_id, event, self._event(db, lease_id, event))
            return control.annotate(db, lease_id, result)

    def _event(self, db, lease_id, event):
        row = self._lease(db, lease_id, event)
        if isinstance(row, str):
            return self._read(db, row)
        if event["lease_id"] != lease_id or event["attempt_id"] != row["attempt_id"]:
            raise ValueError("Lease or attempt mismatch")
        now = self._now()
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
        kind = event["type"]
        if kind == "renew" and row["stop_delivered"]:
            raise ValueError("Lease no longer active")  # a stop was delivered: refuse further renewals
        patch = event.get("result", {}).get("patch_digest")
        if patch and db.execute("""
            SELECT 1 FROM artifacts WHERE attempt_id = ? AND digest = ? AND kind = 'patch'
        """, (row["attempt_id"], patch)).fetchone() is None:
            raise ValueError("patch_digest was not uploaded as a patch artifact on this attempt")
        db.execute("INSERT INTO events VALUES (?, ?, ?)", (lease_id, seq, body))
        self._span(row["task_id"], "event", worker=row["worker_id"], attempt=row["attempt_id"],
                   start=event["sent_at"], type=kind, seq=seq, **_measured(event))
        if kind == "renew":
            expires = min(now + LEASE_SECONDS, row["deadline"])
            db.execute("UPDATE tasks SET expires = ? WHERE lease_id = ?", (expires, lease_id))
        if kind in ("result", "failure", "stopped"):
            budgets.record_usage(db, row["attempt_id"], event.get("usage"), now)
        if kind == "failure" and not control.confirm_cancelled(db, row, event["failure"], now):
            self._fail(db, row, event["failure"], now)
        terminal = {"result": "review", "stopped": "cancelled"}
        if kind == "steering_ack":
            steering.acknowledge(db, row, event, now)
        if kind in terminal:
            db.execute("UPDATE tasks SET status = ? WHERE lease_id = ?", (terminal[kind], lease_id))
            if kind == "stopped":
                control.confirm(db, row["task_id"], now)
        pipelines.advance(self, db)
        return self._read(db, row["task_id"])

    def _fail(self, db, row, failure, now):
        """Record provider limits, then re-enter dispatch through planning or fail the task."""
        task, plan = json.loads(row["task"]), json.loads(row["plan"])
        category, worker_id = failure["category"], row["worker_id"]
        if category == "rate_limited":
            until = routing.epoch(failure["resets_at"]) if "resets_at" in failure else now + RATE_LIMIT_BACKOFF
            self._limit(db, worker_id, plan["adapter"], until, f"rate_limited on attempt {row['attempt_id']}")
        elif category == "auth_failed":
            self._limit(db, worker_id, plan["adapter"], now + AUTH_FAILED_BACKOFF,
                        f"auth_failed on attempt {row['attempt_id']}")
        accounts.failed(db, worker_id, plan["adapter"], failure, now)
        retry = (self._routed and failure["retryable"]
                 and row["attempts"] < task["limits"]["max_attempts"]
                 and (category == "rate_limited"
                      or category == "timeout" and set(task["allowed_actions"]) <= READ_ONLY))
        # Effort ladder: an agent that reports it could not finish gets one more attempt at the next
        # approved rung. Only for tasks with no effects outside the sandbox (no memory writes).
        step = db.execute("SELECT rung FROM effort_rungs WHERE task_id = ?", (row["task_id"],)).fetchone()
        rung = step[0] if step else 0
        ladder = (plan.get("routing") or {}).get("ladder") or []
        if (not retry and self._routed and category == "agent_error" and rung + 1 < len(ladder)
                and row["attempts"] < task["limits"]["max_attempts"]
                and set(task["allowed_actions"]) <= LADDER_SAFE):
            db.execute("INSERT INTO effort_rungs VALUES (?, ?) ON CONFLICT (task_id) DO UPDATE SET rung = excluded.rung",
                       (row["task_id"], rung + 1))
            self._span(row["task_id"], "escalate", effort=ladder[rung + 1])
            retry = True
        if not retry:
            db.execute("UPDATE tasks SET status = 'failed' WHERE task_id = ?", (row["task_id"],))
            return
        new = self._route(db, task, row["task_id"])
        if team.same_plan(new, plan):
            # The approved pair is still the best eligible one, so its approval stands.
            db.execute("UPDATE tasks SET status = 'queued' WHERE task_id = ?", (row["task_id"],))
        else:
            # A fallback or a wait is a new plan: new version and digest, approval needed again.
            self._assign(db, row["task_id"], task, new, row["version"] + 1)

    def upload(self, lease_id, kind, content):
        if kind not in ARTIFACT_KINDS:
            raise ValueError("Unknown artifact kind")
        body = content.encode()
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        with self._transaction() as db:
            row = self._lease(db, lease_id)
            if row["status"] != "running" or row["expires"] <= self._now():
                raise ValueError("Lease no longer active")
            existing = db.execute("SELECT kind FROM artifacts WHERE attempt_id = ? AND digest = ?",
                                  (row["attempt_id"], digest)).fetchone()
            if existing is None:
                db.execute("INSERT INTO artifacts VALUES (?, ?, ?, ?, ?)",
                           (row["task_id"], row["attempt_id"], digest, kind, content))
                self._span(row["task_id"], "artifact", worker=row["worker_id"], attempt=row["attempt_id"],
                           kind=kind, digest=digest)
            elif existing["kind"] != kind:
                raise ValueError(f"Artifact already uploaded on this attempt as {existing['kind']}")
            return {"digest": digest, "bytes": len(body)}

    def artifacts(self, task_id):
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)).fetchone() is None:
                raise KeyError(task_id)
            rows = db.execute("""
                SELECT digest, kind, length(CAST(body AS BLOB)) AS bytes, attempt_id
                FROM artifacts WHERE task_id = ? ORDER BY rowid
            """, (task_id,))
            return [dict(row) for row in rows]

    def artifact(self, task_id, digest):
        with self._transaction() as db:
            row = db.execute("""
                SELECT digest, kind, body AS content FROM artifacts
                WHERE task_id = ? AND digest = ? ORDER BY rowid LIMIT 1
            """, (task_id, digest)).fetchone()
            if row is None:
                raise KeyError(digest)
            return dict(row)

    @contextmanager
    def memory_scope(self, lease_id):
        """Serialize access with cancellation and terminal events."""
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM tasks WHERE lease_id = ? AND status = 'running'",
                (lease_id,),
            ).fetchone()
            if row is None or row["expires"] <= self._now():
                raise PermissionError
            yield {
                "task_id": row["task_id"], "attempt_id": row["attempt_id"],
                "task": json.loads(row["task"]), "plan": json.loads(row["plan"]),
            }
