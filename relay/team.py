"""One organization: members and roles, project access, the device pool, the board and shared context.

The tables live in hub.sqlite (created with IF NOT EXISTS, so no schema-version bump). Functions
that take `db` run inside a Store transaction, or on a read-only connection when they only read.

A hub with nobody invited behaves as before: the bootstrap member `owner` creates, claims and
approves everything, and a device with no pool row belongs to that member.

Two rules are enforced here, not in the dashboard:

- Consent: a device runs another member's task only while its owner shares it.
- Accounts: a login marked `personal` (the default) runs only its device owner's tasks.
"""
import hashlib
import json
import re
import secrets

from . import budgets, db as dbs

OWNER = "owner"
ROLES = ("viewer", "member", "maintainer", "owner")
RANK = {name: i for i, name in enumerate(ROLES)}
PROJECT_ROLES = ("viewer", "member", "maintainer")
LEVEL = {"standard": 0, "restricted": 1, "local_only": 2}
ENTRY_KINDS = ("decision", "convention", "note")
TERMINAL = ("review", "complete", "failed", "cancelled")
WAITING = ("queued", "awaiting_approval")
INVITE_SECONDS = 7 * 24 * 3600
HANDLE = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")
MENTION = re.compile(r"(?<![\w@.])@([a-z0-9][a-z0-9-]{0,30})")
MAX_CONTEXT_ENTRIES = 12
MAX_CONTEXT_CHARS = 6000
INBOX = {"worker_id": None, "adapter": None, "reason": "In the inbox: someone has to claim it first."}


class Denied(Exception):
    """The member may see the thing but not do this to it (HTTP 403)."""


def ensure(db, now):
    for statement in """
        CREATE TABLE IF NOT EXISTS members (
            member_id TEXT PRIMARY KEY, name TEXT NOT NULL, handle TEXT NOT NULL UNIQUE, role TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL, daily_usd REAL);
        CREATE TABLE IF NOT EXISTS invites (
            invite_id TEXT PRIMARY KEY, code_hash TEXT NOT NULL UNIQUE, name TEXT NOT NULL, role TEXT NOT NULL,
            projects TEXT NOT NULL, created_by TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL, used_by TEXT);
        CREATE TABLE IF NOT EXISTS project_settings (
            project TEXT PRIMARY KEY, visibility TEXT NOT NULL DEFAULT 'private',
            second_approver INTEGER NOT NULL DEFAULT 0, daily_usd REAL);
        CREATE TABLE IF NOT EXISTS project_access (
            project TEXT NOT NULL, member_id TEXT NOT NULL, role TEXT NOT NULL, PRIMARY KEY (project, member_id));
        CREATE TABLE IF NOT EXISTS pool (
            worker_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, shared INTEGER NOT NULL DEFAULT 0,
            projects TEXT, daily_tasks INTEGER);
        CREATE TABLE IF NOT EXISTS accounts (
            worker_id TEXT NOT NULL, adapter TEXT NOT NULL, account_alias TEXT NOT NULL, kind TEXT NOT NULL,
            PRIMARY KEY (worker_id, adapter));
        CREATE TABLE IF NOT EXISTS board (
            task_id TEXT PRIMARY KEY, created_by TEXT NOT NULL, claimed_by TEXT, reviewer TEXT,
            outcome TEXT, outcome_by TEXT, note TEXT, follow_up TEXT, created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS comments (
            comment_id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, member_id TEXT NOT NULL,
            kind TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT, member_id TEXT NOT NULL, kind TEXT NOT NULL, task_id TEXT,
            actor TEXT, created REAL NOT NULL, read INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS notifications_member ON notifications (member_id, read);
        CREATE TABLE IF NOT EXISTS task_approvals (
            task_id TEXT NOT NULL, digest TEXT NOT NULL, member_id TEXT NOT NULL, created REAL NOT NULL,
            PRIMARY KEY (task_id, digest, member_id));
        CREATE TABLE IF NOT EXISTS context_entries (
            entry_id TEXT PRIMARY KEY, project TEXT NOT NULL, classification TEXT NOT NULL, kind TEXT NOT NULL,
            body TEXT NOT NULL, author TEXT NOT NULL, task_id TEXT, active INTEGER NOT NULL DEFAULT 1,
            created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS usage_members (attempt_id TEXT PRIMARY KEY, member_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS audit (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, actor TEXT NOT NULL,
            action TEXT NOT NULL, target TEXT, detail TEXT)
    """.split(";"):
        db.execute(statement)
    if dbs.is_postgres(db):
        db.raw("""CREATE OR REPLACE FUNCTION audit_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
                  BEGIN RAISE EXCEPTION 'The audit log is append-only' USING ERRCODE = 'restrict_violation'; END $$""")
        db.raw("""CREATE OR REPLACE TRIGGER audit_no_change BEFORE UPDATE OR DELETE OR TRUNCATE ON audit
                  FOR EACH STATEMENT EXECUTE FUNCTION audit_append_only()""")
    for verb in () if dbs.is_postgres(db) else ("UPDATE", "DELETE"):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS audit_no_{verb.lower()} BEFORE {verb} ON audit
                       BEGIN SELECT RAISE(ABORT, 'The audit log is append-only'); END""")
    db.execute("INSERT OR IGNORE INTO members VALUES (?, 'Owner', 'owner', 'owner', 1, ?, NULL)", (OWNER, now))


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def audit(db, now, actor, action, target=None, **detail):
    """Append one line. Details hold IDs and settings only, never objectives, notes or codes."""
    db.execute("INSERT INTO audit (at, actor, action, target, detail) VALUES (?, ?, ?, ?, ?)",
               (now, actor, action, target, json.dumps(detail, sort_keys=True) if detail else None))


# Members

def member(db, member_id):
    """An active member as a dict, or None."""
    row = db.execute("SELECT * FROM members WHERE member_id = ? AND active = 1", (member_id,)).fetchone()
    return dict(row) if row else None


def members(db):
    return [dict(r) for r in db.execute("SELECT * FROM members WHERE active = 1 ORDER BY rowid")]


def is_team(db):
    return db.execute("SELECT count(*) FROM members WHERE active = 1").fetchone()[0] > 1


def _need_member(db, member_id):
    found = member(db, member_id)
    if found is None:
        raise ValueError("No such member")
    return found


def free_handle(db, wanted):
    base = re.sub(r"[^a-z0-9]+", "-", wanted.lower()).strip("-")[:24] or "member"
    taken = {r["handle"] for r in db.execute("SELECT handle FROM members")}
    handle, n = base, 2
    while handle in taken:
        handle, n = f"{base}-{n}", n + 1
    return handle


def create_invite(db, now, actor, name, role, projects):
    """Returns (view, code). The code is shown once; only its hash is stored."""
    if role not in ROLES:
        raise ValueError("Unknown role")
    if actor["role"] != "owner" and RANK[role] >= RANK[actor["role"]]:
        raise Denied("Only an owner can invite maintainers and owners")
    code, invite_id = secrets.token_urlsafe(24), secrets.token_hex(8)
    db.execute("DELETE FROM invites WHERE expires < ? AND used_by IS NULL", (now,))
    db.execute("INSERT INTO invites VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)",
               (invite_id, _hash(code), name, role, json.dumps(projects), actor["member_id"], now, now + INVITE_SECONDS))
    audit(db, now, actor["member_id"], "invite.create", invite_id, role=role, projects=projects)
    return {"invite_id": invite_id, "name": name, "role": role, "projects": projects,
            "expires": now + INVITE_SECONDS}, code


def invites(db, now):
    return [{"invite_id": r["invite_id"], "name": r["name"], "role": r["role"], "projects": json.loads(r["projects"]),
             "created_by": r["created_by"], "expires": r["expires"]} for r in db.execute(
        "SELECT * FROM invites WHERE used_by IS NULL AND expires >= ? ORDER BY created", (now,))]


def revoke_invite(db, now, actor, invite_id):
    row = db.execute("SELECT role FROM invites WHERE invite_id = ? AND used_by IS NULL", (invite_id,)).fetchone()
    if row is None:
        raise KeyError(invite_id)
    db.execute("DELETE FROM invites WHERE invite_id = ?", (invite_id,))
    audit(db, now, actor["member_id"], "invite.revoke", invite_id)


def join(db, now, code, name=None):
    """Spend an invite and create its member. Returns the member, or None for a bad code."""
    row = db.execute("SELECT * FROM invites WHERE code_hash = ? AND used_by IS NULL AND expires >= ?",
                     (_hash(code), now)).fetchone()
    if row is None:
        return None
    inviter = member(db, row["created_by"])
    # The inviter's standing is checked again: an invite dies with its maker's right to give that role.
    if inviter is None or (inviter["role"] != "owner" and RANK[row["role"]] >= RANK[inviter["role"]]):
        return None
    member_id, name = "m-" + secrets.token_hex(6), (name or row["name"]).strip()
    db.execute("INSERT INTO members VALUES (?, ?, ?, ?, 1, ?, NULL)",
               (member_id, name, free_handle(db, name), row["role"], now))
    for project in json.loads(row["projects"]):
        db.execute("INSERT INTO project_access VALUES (?, ?, 'member')", (project, member_id))
    db.execute("UPDATE invites SET used_by = ? WHERE invite_id = ?", (member_id, row["invite_id"]))
    audit(db, now, member_id, "member.join", member_id, role=row["role"], invite=row["invite_id"])
    return member(db, member_id)


def update_member(store, db, actor, member_id, role=None, daily_usd=...):
    target, now = _need_member(db, member_id), store._now()
    if role is not None and role != target["role"]:
        if actor["role"] != "owner":
            raise Denied("Only an owner can change roles")
        if member_id == OWNER:
            raise ValueError("The hub's first owner keeps that role")
        db.execute("UPDATE members SET role = ? WHERE member_id = ?", (role, member_id))
        audit(db, now, actor["member_id"], "member.role", member_id, role=role)
        revalidate(store, db)
    if daily_usd is not ...:
        db.execute("UPDATE members SET daily_usd = ? WHERE member_id = ?", (daily_usd, member_id))
        audit(db, now, actor["member_id"], "member.budget", member_id, daily_usd=daily_usd)
    return _need_member(db, member_id)


def remove_member(store, db, actor, member_id):
    """Deactivate a member: unshare their devices, stop their runs and put their open tasks in the inbox."""
    target = _need_member(db, member_id)
    if member_id == OWNER:
        raise ValueError("The hub's first owner cannot be removed")
    if actor["role"] != "owner" and RANK[target["role"]] >= RANK[actor["role"]]:
        raise Denied("Only an owner can remove this member")
    db.execute("UPDATE members SET active = 0 WHERE member_id = ?", (member_id,))
    db.execute("DELETE FROM project_access WHERE member_id = ?", (member_id,))
    db.execute("UPDATE pool SET shared = 0 WHERE owner_id = ?", (member_id,))
    db.execute("UPDATE board SET reviewer = NULL WHERE reviewer = ?", (member_id,))
    audit(db, store._now(), actor["member_id"], "member.remove", member_id)
    revalidate(store, db)


# Projects: who may see and change what

def settings(db, project):
    row = db.execute("SELECT * FROM project_settings WHERE project = ?", (project,)).fetchone()
    return dict(row) if row else {"project": project, "visibility": "private", "second_approver": 0, "daily_usd": None}


def project_role(db, who, project):
    """(role in this project or None, whether it was granted explicitly). `who` is a member dict."""
    if who is None:
        return None, False
    if RANK[who["role"]] >= RANK["maintainer"]:
        return "maintainer", True
    row = db.execute("SELECT role FROM project_access WHERE project = ? AND member_id = ?",
                     (project, who["member_id"])).fetchone()
    if row:
        role = "viewer" if who["role"] == "viewer" else row["role"]  # an org viewer only ever looks
        return role, True
    if settings(db, project)["visibility"] == "org":
        return who["role"], False
    return None, False


def can_see(db, who, project, classification="standard"):
    """Standard work: anyone in the project. Restricted and local-only: explicit access is needed."""
    role, explicit = project_role(db, who, project)
    return role is not None and (explicit or classification == "standard")


def can_work(db, who, project, classification="standard"):
    role, _ = project_role(db, who, project)
    return can_see(db, who, project, classification) and role != "viewer"


def maintains(db, who, project):
    return project_role(db, who, project)[0] == "maintainer"


def save_settings(store, db, actor, project, visibility, second_approver, daily_usd):
    db.execute("""INSERT INTO project_settings VALUES (?, ?, ?, ?) ON CONFLICT (project) DO UPDATE SET
                  visibility = excluded.visibility, second_approver = excluded.second_approver,
                  daily_usd = excluded.daily_usd""", (project, visibility, int(second_approver), daily_usd))
    audit(db, store._now(), actor["member_id"], "project.settings", project, visibility=visibility,
          second_approver=second_approver, daily_usd=daily_usd)
    revalidate(store, db)


def set_access(store, db, actor, project, member_id, role):
    _need_member(db, member_id)
    if role is None:
        db.execute("DELETE FROM project_access WHERE project = ? AND member_id = ?", (project, member_id))
    else:
        db.execute("""INSERT INTO project_access VALUES (?, ?, ?)
                      ON CONFLICT (project, member_id) DO UPDATE SET role = excluded.role""", (project, member_id, role))
    audit(db, store._now(), actor["member_id"], "project.access", project, member=member_id, role=role)
    revalidate(store, db)


def known_projects(db):
    names = {r["project"] for r in db.execute("SELECT project FROM project_settings")}
    names |= {r["project"] for r in db.execute("SELECT project FROM project_access")}
    names |= {r[0] for r in db.execute("SELECT DISTINCT json_extract(task, '$.project') FROM tasks")}
    names |= {p for r in db.execute("SELECT heartbeat FROM workers") for p in json.loads(r["heartbeat"]).get("projects", [])}
    return sorted(names)


# Devices and accounts

def device(db, worker_id):
    row = db.execute("SELECT * FROM pool WHERE worker_id = ?", (worker_id,)).fetchone()
    out = dict(row) if row else {"worker_id": worker_id, "owner_id": OWNER, "shared": 0, "projects": None,
                                 "daily_tasks": None}
    out["projects"] = json.loads(out["projects"]) if out["projects"] else None
    out["shared"] = bool(out["shared"])
    return out


def account_kind(db, worker_id, entry):
    """`org` only while the login is still the one its owner declared. Anything else is personal."""
    if entry.get("egress") == "none":
        return "local"  # a local model: no account at all
    if entry.get("login") == "subscription":
        return "personal"  # a plan belongs to one person, whatever anyone declares
    row = db.execute("SELECT * FROM accounts WHERE worker_id = ? AND adapter = ?",
                     (worker_id, entry["adapter"])).fetchone()
    return row["kind"] if row and row["account_alias"] == entry.get("account_alias") else "personal"


def reserve_device(db, now, actor, worker_id):
    """A member asked for a pairing code: the machine will be theirs. A name in use is refused."""
    row = db.execute("SELECT owner_id FROM pool WHERE worker_id = ?", (worker_id,)).fetchone()
    seen = db.execute("SELECT 1 FROM workers WHERE worker_id = ?", (worker_id,)).fetchone()
    holder = row["owner_id"] if row else OWNER if seen else None
    if holder is not None and holder != actor["member_id"]:
        raise ValueError(f"{worker_id} already belongs to another member: choose another name")
    if row is None:
        db.execute("INSERT INTO pool (worker_id, owner_id) VALUES (?, ?)", (worker_id, actor["member_id"]))
    audit(db, now, actor["member_id"], "device.pair", worker_id)


def share_device(store, db, actor, worker_id, shared, projects=None, daily_tasks=None, stop_running=False):
    """Put a device in the pool or pull it out. Only its owner can put it in; a maintainer may pull it out."""
    current = device(db, worker_id)
    mine = current["owner_id"] == actor["member_id"]
    if not mine and (shared or RANK[actor["role"]] < RANK["maintainer"]):
        raise Denied("Only the device's owner can share it")
    if mine:
        db.execute("""INSERT INTO pool VALUES (?, ?, ?, ?, ?) ON CONFLICT (worker_id) DO UPDATE SET
                      shared = excluded.shared, projects = excluded.projects, daily_tasks = excluded.daily_tasks""",
                   (worker_id, current["owner_id"], int(shared), json.dumps(projects) if projects else None, daily_tasks))
    else:
        db.execute("UPDATE pool SET shared = 0 WHERE worker_id = ?", (worker_id,))
    audit(db, store._now(), actor["member_id"], "device.share" if shared else "device.unshare", worker_id,
          projects=projects, daily_tasks=daily_tasks)
    if not shared and stop_running:
        from . import control
        for row in db.execute("""SELECT t.task_id, b.claimed_by FROM tasks t LEFT JOIN board b USING (task_id)
                                 WHERE t.status = 'running' AND t.worker_id = ?""", (worker_id,)).fetchall():
            if (row["claimed_by"] or OWNER) != current["owner_id"]:
                control.stop_in(store, db, row["task_id"])
    reroute(store, db)
    return device(db, worker_id)


def set_account(store, db, actor, worker_id, adapter, alias, kind):
    if device(db, worker_id)["owner_id"] != actor["member_id"]:
        raise Denied("Only the device's owner can say whose account this is")
    row = db.execute("SELECT heartbeat FROM workers WHERE worker_id = ?", (worker_id,)).fetchone()
    if kind == "org" and row and any(a["adapter"] == adapter and a.get("login") == "subscription"
                                     for a in json.loads(row["heartbeat"])["adapters"]):
        raise ValueError("A subscription belongs to one person and runs only their tasks. Use an API key for team work.")
    db.execute("""INSERT INTO accounts VALUES (?, ?, ?, ?) ON CONFLICT (worker_id, adapter) DO UPDATE SET
                  account_alias = excluded.account_alias, kind = excluded.kind""", (worker_id, adapter, alias, kind))
    audit(db, store._now(), actor["member_id"], "account.kind", worker_id, adapter=adapter, account=alias, kind=kind)
    reroute(store, db)


def lent_today(db, worker_id, now):
    """Attempts this device ran today for anyone but its owner."""
    return db.execute("""
        SELECT count(*) FROM usage u JOIN usage_members m USING (attempt_id)
        WHERE u.worker_id = ? AND u.day = ? AND m.member_id != ?
    """, (worker_id, budgets.day_of(now), device(db, worker_id)["owner_id"])).fetchone()[0]


def usable_fleet(db, fleet, task, claimant, now):
    """The heartbeats (with only the adapters) this member's task may use, and why others are left out."""
    who, out, notes = member(db, claimant), [], []
    if who is None:
        return [], ["The person who claimed this task is no longer a member"]
    project, classification = task.get("project"), task.get("classification", "standard")
    for heartbeat, received in fleet:
        worker_id = heartbeat["worker_id"]
        lent = device(db, worker_id)
        if lent["owner_id"] == claimant:
            out.append((heartbeat, received))
            continue
        lender = member(db, lent["owner_id"])
        why = None
        if not lent["shared"] or lender is None or worker_id.startswith("mac-cli-"):
            continue  # not in the pool: another member's private device is not even mentioned
        if heartbeat.get("sandbox", "none") == "none":
            why = "has no sandbox"
        elif lent["projects"] is not None and project not in lent["projects"]:
            why = f"is not shared with {project}"
        elif not can_see(db, lender, project, classification):
            why = f"belongs to someone without access to {classification} work in {project}"
        elif lent["daily_tasks"] is not None and lent_today(db, worker_id, now) >= lent["daily_tasks"]:
            why = "has reached its owner's daily limit for other people's tasks"
        else:
            adapters = [a for a in heartbeat["adapters"] if account_kind(db, worker_id, a) != "personal"]
            if adapters:
                out.append((dict(heartbeat, adapters=adapters), received))
                continue
            why = "has only personal accounts, which run their owner's tasks only"
        notes.append(f"{worker_id} {why}")
    return out, notes


# The board

def entry(db, task_id):
    row = db.execute("SELECT * FROM board WHERE task_id = ?", (task_id,)).fetchone()
    return dict(row) if row else {"task_id": task_id, "created_by": OWNER, "claimed_by": OWNER, "reviewer": None,
                                  "outcome": None, "outcome_by": None, "note": None, "follow_up": None, "created": None}


def add_task(db, now, task_id, created_by, claimed_by):
    db.execute("INSERT INTO board (task_id, created_by, claimed_by, created) VALUES (?, ?, ?, ?)",
               (task_id, created_by, claimed_by, now))
    audit(db, now, created_by, "task.create", task_id, claimed=claimed_by is not None)


def stage(status, plan, card):
    if card["outcome"] or status in ("complete", "failed", "cancelled"):
        return "done"
    if status == "review":
        return "review"
    if status in ("running", "uncertain"):
        return "running"
    if card["claimed_by"] is None:
        return "inbox"
    if status == "awaiting_approval":
        return "planned"
    if status == "pipeline":
        return "running"
    return "approved" if plan.get("worker_id") else "claimed"


def read_fields(db, task_id, status, plan, digest):
    card = entry(db, task_id)
    out = {k: card[k] for k in ("created_by", "claimed_by", "reviewer", "outcome", "outcome_by", "note", "follow_up")}
    out["stage"] = stage(status, plan, card)
    if status == "awaiting_approval":
        out["approvals"] = [r["member_id"] for r in db.execute(
            "SELECT member_id FROM task_approvals WHERE task_id = ? AND digest = ? ORDER BY created", (task_id, digest))]
    return {"board": out}


def may_act(db, who, task_id, task):
    """The claimant, or a maintainer of the project. Losing access to the project ends both."""
    project, classification = task["project"], task.get("classification", "standard")
    if not can_work(db, who, project, classification):
        return False
    return entry(db, task_id)["claimed_by"] == who["member_id"] or maintains(db, who, project)


def may_approve(db, who, task_id, task):
    if task.get("classification") == "restricted":
        return maintains(db, who, task["project"])
    return may_act(db, who, task_id, task)


def approvers(db, task_id, task):
    """The members to tell about a waiting plan."""
    if task.get("classification") == "restricted":
        return [m["member_id"] for m in members(db) if maintains(db, m, task["project"])]
    claimed = entry(db, task_id)["claimed_by"]
    return [claimed] if claimed else []


def approvals_needed(db, task):
    """Two people for a restricted task in a project that asks for it."""
    return 2 if task.get("classification") == "restricted" and settings(db, task["project"])["second_approver"] else 1


def record_approval(db, now, task_id, digest, task, member_id):
    """Record one approval of this exact plan. Returns the approvers once there are enough, else None."""
    if db.execute("SELECT 1 FROM task_approvals WHERE task_id = ? AND digest = ? AND member_id = ?",
                  (task_id, digest, member_id)).fetchone():
        raise ValueError("You already approved this plan: a different person has to approve it too")
    db.execute("INSERT INTO task_approvals VALUES (?, ?, ?, ?)", (task_id, digest, member_id, now))
    # Only people who may still approve count, so removing or demoting someone withdraws their approval.
    names = [r["member_id"] for r in db.execute(
        "SELECT member_id FROM task_approvals WHERE task_id = ? AND digest = ? ORDER BY created, rowid", (task_id, digest))
        if may_approve(db, member(db, r["member_id"]), task_id, task)]
    return names if len(names) >= approvals_needed(db, task) else None


def _task(db, task_id):
    row = db.execute("SELECT task, status FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        raise KeyError(task_id)
    return json.loads(row["task"]), row["status"]


def _family(db, task_id):
    """The task and, for a pipeline, its steps."""
    return [task_id, *(r["task_id"] for r in db.execute(
        "SELECT task_id FROM pipeline_steps WHERE parent_task_id = ? ORDER BY position", (task_id,)))]


def _set_claimant(store, db, task_id, claimant):
    for item in _family(db, task_id):
        db.execute("UPDATE board SET claimed_by = ? WHERE task_id = ?", (claimant, item))
    reroute(store, db, only=set(_family(db, task_id)), force=True)  # someone else's approval does not carry over


def _own_row(db, now, task_id):
    """Tasks from before the board existed get their row the first time someone changes it."""
    for item in _family(db, task_id):
        db.execute("INSERT OR IGNORE INTO board (task_id, created_by, claimed_by, created) VALUES (?, ?, ?, ?)",
                   (item, OWNER, OWNER, now))


def claim(store, db, actor, task_id):
    task, status = _task(db, task_id)
    if not can_work(db, actor, task["project"], task["classification"]):
        raise Denied("You can look at this project but not take its tasks")
    _own_row(db, store._now(), task_id)
    holder = entry(db, task_id)["claimed_by"]
    if holder == actor["member_id"]:
        return
    if holder is not None:
        raise ValueError(f"@{_handle(db, holder)} already has this task: ask them to hand it over")
    if status in TERMINAL:
        raise ValueError(f"Task is {status}")
    _set_claimant(store, db, task_id, actor["member_id"])
    audit(db, store._now(), actor["member_id"], "task.claim", task_id)


def _not_running(db, task_id):
    marks = ",".join("?" * len(_family(db, task_id)))
    if db.execute(f"SELECT 1 FROM tasks WHERE status IN ('running', 'uncertain') AND task_id IN ({marks})",
                  _family(db, task_id)).fetchone():
        # The run may be on its claimant's own subscription, which must not work for someone else.
        raise ValueError("An agent is working on this right now: wait for it to finish, or stop it first")


def release(store, db, actor, task_id):
    """Put a task back in the inbox."""
    _, status = _task(db, task_id)
    if status in TERMINAL:
        raise ValueError(f"Task is {status}")
    _not_running(db, task_id)
    _own_row(db, store._now(), task_id)
    _set_claimant(store, db, task_id, None)
    audit(db, store._now(), actor["member_id"], "task.release", task_id)


def handoff(store, db, actor, task_id, to, note):
    task, status = _task(db, task_id)
    target, now = _need_member(db, to), store._now()
    if not can_work(db, target, task["project"], task["classification"]):
        raise ValueError(f"@{target['handle']} cannot work on {task['classification']} tasks in {task['project']}")
    if status in ("complete", "failed", "cancelled") or entry(db, task_id)["outcome"]:
        raise ValueError("This task is finished")
    _not_running(db, task_id)
    _own_row(db, now, task_id)
    add_comment(db, now, actor["member_id"], task_id, note, "handoff")
    _set_claimant(store, db, task_id, to)
    audit(db, now, actor["member_id"], "task.handoff", task_id, to=to)
    notify(db, now, [to], "handoff", task_id, actor["member_id"])


def set_reviewer(store, db, actor, task_id, reviewer):
    task, _ = _task(db, task_id)
    now = store._now()
    if reviewer is not None:
        target = _need_member(db, reviewer)
        if not can_work(db, target, task["project"], task["classification"]):
            raise ValueError(f"@{target['handle']} cannot work on {task['classification']} tasks in {task['project']}")
    _own_row(db, now, task_id)
    db.execute("UPDATE board SET reviewer = ? WHERE task_id = ?", (reviewer, task_id))
    audit(db, now, actor["member_id"], "task.reviewer", task_id, reviewer=reviewer)
    notify(db, now, [reviewer], "review_requested", task_id, actor["member_id"])


def may_review(db, who, task_id, task):
    if not can_work(db, who, task["project"], task["classification"]):
        return False
    reviewer = entry(db, task_id)["reviewer"]
    return maintains(db, who, task["project"]) or who["member_id"] == (reviewer or entry(db, task_id)["claimed_by"])


def verdict(store, db, actor, task_id, outcome, note):
    """Accept a result, or send it back. A note on an accepted result joins the project's context."""
    task, status = _task(db, task_id)
    card, now = entry(db, task_id), store._now()
    if status != "review":
        raise ValueError(f"Task is {status}, not in review")
    if card["outcome"]:
        raise ValueError("This result was already reviewed")
    if not may_review(db, actor, task_id, task):
        raise Denied("The reviewer, or a maintainer of the project, decides this")
    _own_row(db, now, task_id)
    db.execute("UPDATE board SET outcome = ?, outcome_by = ?, note = ? WHERE task_id = ?",
               (outcome, actor["member_id"], note or None, task_id))
    if outcome == "accepted" and note:
        add_entry(db, now, actor["member_id"], task["project"], task["classification"], "handoff", note, task_id)
    audit(db, now, actor["member_id"], "task." + outcome, task_id)
    if card["claimed_by"]:
        notify(db, now, [card["claimed_by"]], outcome, task_id, actor["member_id"])


def follow_up_task(task, note):
    """The next round after changes were asked for: the same envelope, with the reviewer's words added."""
    tail = "\n\nThe reviewer asked for changes to the previous attempt: " + note
    return dict(task, objective=task["objective"][:2000 - len(tail)] + tail)


def add_comment(db, now, member_id, task_id, body, kind="comment"):
    cursor = db.execute("INSERT INTO comments (task_id, member_id, kind, body, created) VALUES (?, ?, ?, ?, ?)",
                        (task_id, member_id, kind, body, now))
    task, _ = _task(db, task_id)
    handles = set(MENTION.findall(body))
    # Mentioning someone who may not see the task tells them nothing.
    notify(db, now, [m["member_id"] for m in members(db) if m["handle"] in handles
                     and can_see(db, m, task["project"], task["classification"])], "mention", task_id, member_id)
    return cursor.lastrowid


def comments(db, task_id):
    return [dict(r) for r in db.execute(
        "SELECT comment_id, member_id, kind, body, created FROM comments WHERE task_id = ? ORDER BY comment_id", (task_id,))]


def notify(db, now, recipients, kind, task_id, actor=None):
    for member_id in dict.fromkeys(recipients):
        if member_id and member_id != actor and member(db, member_id):
            db.execute("INSERT INTO notifications (member_id, kind, task_id, actor, created) VALUES (?, ?, ?, ?, ?)",
                       (member_id, kind, task_id, actor, now))


def unread(db, member_id):
    return db.execute("SELECT count(*) FROM notifications WHERE member_id = ? AND read = 0", (member_id,)).fetchone()[0]


def _handle(db, member_id):
    row = db.execute("SELECT handle FROM members WHERE member_id = ?", (member_id,)).fetchone()
    return row["handle"] if row else member_id


# Shared context

def add_entry(db, now, author, project, classification, kind, body, task_id=None):
    entry_id = secrets.token_hex(8)
    db.execute("INSERT INTO context_entries VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)",
               (entry_id, project, classification, kind, body, author, task_id, now))
    audit(db, now, author, "context.add", entry_id, project=project, kind=kind, classification=classification)
    return entry_id


def remove_entry(store, db, actor, entry_id):
    row = db.execute("SELECT * FROM context_entries WHERE entry_id = ? AND active = 1", (entry_id,)).fetchone()
    if row is None:
        raise KeyError(entry_id)
    db.execute("UPDATE context_entries SET active = 0 WHERE entry_id = ?", (entry_id,))
    audit(db, store._now(), actor["member_id"], "context.remove", entry_id, project=row["project"])
    # A plan that already carries it, and has not started, is made again without it.
    carrying = {r["task_id"] for r in db.execute(
        "SELECT task_id, plan FROM tasks WHERE status IN ('queued', 'awaiting_approval')")
        if any(e.get("id") == entry_id for e in json.loads(r["plan"]).get("context", []))}
    reroute(store, db, only=carrying, force=True)


def entries(db, who, project):
    return [dict(r) for r in db.execute(
        "SELECT * FROM context_entries WHERE project = ? AND active = 1 ORDER BY created DESC, rowid DESC", (project,))
        if can_see(db, who, project, r["classification"])]


def plan_context(db, task, task_id):
    """What the agent is told: notes handed over on this task, then the project's rules and newest notes.

    An entry only goes to tasks of its own data class or stricter, so it never leaves the machines
    and people that class allows. The whole thing is bounded and becomes part of the approved plan.
    """
    out, size = [], 0
    level = LEVEL.get(task.get("classification"), 0)
    rows = [{"id": f"comment-{r['comment_id']}", "kind": "handoff", "text": r["body"]} for r in db.execute(
        "SELECT comment_id, body FROM comments WHERE task_id = ? AND kind = 'handoff' ORDER BY comment_id DESC LIMIT 3",
        (task_id or "",))]
    rows += [{"id": r["entry_id"], "kind": r["kind"], "text": r["body"]} for r in db.execute("""
        SELECT * FROM context_entries WHERE project = ? AND active = 1
        ORDER BY CASE kind WHEN 'decision' THEN 0 WHEN 'convention' THEN 0 ELSE 1 END, created DESC, rowid DESC
    """, (task.get("project"),)) if LEVEL[r["classification"]] <= level]
    for row in rows:
        if len(out) == MAX_CONTEXT_ENTRIES:
            break
        if size + len(row["text"]) <= MAX_CONTEXT_CHARS:
            size += len(row["text"])
            out.append(row)
    return out


def same_plan(new, old):
    """Whether two plans make the same assignment. New shared notes alone do not undo an approval."""
    strip = lambda plan: {k: v for k, v in plan.items() if k != "context"}  # noqa: E731
    return strip(new) == strip(old)


# Keeping assignments true when people, devices or access change

def reroute(store, db, only=None, force=False):
    """Plan again the tasks that have not started and whose assignment no longer holds.

    With `force` the plan is always new, so whatever approval it had is gone."""
    if not store._routed:
        return
    rows = db.execute("""SELECT task_id, task, plan, version FROM tasks
                         WHERE status IN ('queued', 'awaiting_approval') ORDER BY rowid""").fetchall()
    for row in rows:
        if only is not None and row["task_id"] not in only:
            continue
        if db.execute("SELECT 1 FROM pipeline_steps WHERE task_id = ? AND phase = 'gated'", (row["task_id"],)).fetchone():
            continue  # this step already ran and waits for a decision on its result
        task, old = json.loads(row["task"]), json.loads(row["plan"])
        if not force and only is None and old.get("worker_id") and store.still_eligible(db, row["task_id"], task, old):
            continue  # a chosen or approved pair that still works is left alone
        new = store._route(db, task, row["task_id"])
        if force or not same_plan(new, old):
            store._assign(db, row["task_id"], task, new, row["version"] + 1)


def revalidate(store, db):
    """After a role, access or membership change: free tasks whose holder may no longer work on them."""
    from . import control
    for row in db.execute("""SELECT b.task_id, b.claimed_by, b.reviewer, t.task, t.status FROM board b
                             JOIN tasks t USING (task_id) WHERE b.outcome IS NULL
                             AND t.status NOT IN ('complete', 'failed', 'cancelled')""").fetchall():
        task = json.loads(row["task"])
        for column in ("claimed_by", "reviewer"):
            holder = row[column]
            if holder and not can_work(db, member(db, holder), task["project"], task["classification"]):
                db.execute(f"UPDATE board SET {column} = NULL WHERE task_id = ?", (row["task_id"],))
                if column == "claimed_by" and row["status"] in ("running", "uncertain"):
                    control.stop_in(store, db, row["task_id"])
    reroute(store, db)


# Budgets per member and per project

def start_attempt(db, attempt_id, task_id):
    db.execute("INSERT INTO usage_members VALUES (?, ?)", (attempt_id, entry(db, task_id)["claimed_by"] or OWNER))


def member_spend(db, member_id, now):
    """Reserved plus reported spend for the UTC day, counted like budgets.project_spend."""
    from .team_sessions import spent
    return spent(db, "member_id", member_id, budgets.day_of(now)) + db.execute("""
        SELECT COALESCE(SUM(CASE WHEN source IN ('provider_reported', 'client_estimate') AND cost_usd IS NOT NULL
                                 THEN cost_usd ELSE reserved_usd END), 0)
        FROM usage JOIN usage_members USING (attempt_id) WHERE member_id = ? AND day = ?
    """, (member_id, budgets.day_of(now))).fetchone()[0]


def project_cap(db, hub_cap, project):
    own = settings(db, project)["daily_usd"]
    return hub_cap if own is None else min(own, hub_cap)


def budget_refusal(db, task, task_id, fleet, worker_id, adapter, now):
    who = member(db, entry(db, task_id)["claimed_by"])
    if who is None:
        return "The person who claimed this task is no longer a member."
    if who["daily_usd"] is None:
        return None
    _, spends = budgets._profile(fleet, worker_id, adapter)
    need = task["limits"].get("max_cost_usd", 0) if spends else 0
    spent = member_spend(db, who["member_id"], now)
    if need and spent + need > who["daily_usd"] + 1e-9:
        return (f"@{who['handle']} would exceed their daily budget of ${who['daily_usd']:.2f}: "
                f"${spent:.2f} is reserved or spent today and this task needs ${need:.2f}.")
    return None


def audit_log(db, limit=200):
    return [{"seq": r["seq"], "at": r["at"], "actor": r["actor"], "action": r["action"], "target": r["target"],
             "detail": json.loads(r["detail"]) if r["detail"] else {}} for r in db.execute(
        "SELECT * FROM audit ORDER BY seq DESC LIMIT ?", (limit,))]
