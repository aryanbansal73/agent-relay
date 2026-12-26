"""Sessions of a team: Relay Code machines that members connect and share, reached through this hub.

Members, roles, projects, budgets and the pause switch are the hub's own (relay.team, relay.budgets,
relay.control). This module adds which machine is shared with which project, and the permission a
request carries to that machine.

The hub decides who may ask. The machine still decides what it does: it checks the signature, the
time, that the permission was not used before, and its owner's own limits. So a permission here is
never more than one half of a yes.
"""
import base64
import hashlib
import json
import os
import re
import secrets
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from . import budgets, control, team

TOKEN_PREFIX = "rs1"
CODE_SECONDS = 600
GRANT_SECONDS = 60
MAX_SHARES = 50
LEVELS = ("look", "work")
KINDS = ("seat", "api_key")  # a personal plan is never offered
WORKING = ("queued", "working", "waiting")
STATES = (*WORKING, "done", "failed", "stopped")


def ensure(db):
    for statement in """
        CREATE TABLE IF NOT EXISTS session_hub (one INTEGER PRIMARY KEY, hub_id TEXT NOT NULL, name TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS session_codes (
            code_hash TEXT PRIMARY KEY, member_id TEXT NOT NULL, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS session_machines (
            machine_id TEXT PRIMARY KEY, member_id TEXT NOT NULL, environment_id TEXT NOT NULL, name TEXT NOT NULL,
            token_hash TEXT NOT NULL, joined REAL NOT NULL, seen REAL, active INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS session_shares (
            machine_id TEXT NOT NULL, project TEXT NOT NULL, level TEXT NOT NULL, max_sessions INTEGER NOT NULL,
            accounts TEXT NOT NULL, PRIMARY KEY (machine_id, project));
        CREATE TABLE IF NOT EXISTS session_log (
            machine_id TEXT NOT NULL, thread_id TEXT NOT NULL, project TEXT NOT NULL, member_id TEXT NOT NULL,
            title TEXT NOT NULL, state TEXT NOT NULL, started REAL NOT NULL, updated REAL NOT NULL, cost_usd REAL,
            stop INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (machine_id, thread_id));
        CREATE TABLE IF NOT EXISTS session_spend (
            machine_id TEXT NOT NULL, thread_id TEXT NOT NULL, day TEXT NOT NULL, project TEXT NOT NULL,
            member_id TEXT NOT NULL, cost_usd REAL NOT NULL, PRIMARY KEY (machine_id, thread_id, day))
    """.split(";"):
        db.execute(statement)
    db.execute("INSERT OR IGNORE INTO session_hub VALUES (1, ?, 'Team')", ("hub_" + secrets.token_hex(8),))


def hub(db):
    row = db.execute("SELECT hub_id, name FROM session_hub WHERE one = 1").fetchone()
    return {"hub_id": row["hub_id"], "name": row["name"]}


def rename_hub(db, now, actor, name):
    db.execute("UPDATE session_hub SET name = ? WHERE one = 1", (name,))
    team.audit(db, now, actor["member_id"], "sessions.name")
    return hub(db)


# Permissions

def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class Signer:
    """The key that signs permissions. It stays in one file next to the hub's data, readable by its owner only."""

    def __init__(self, path):
        path = Path(path)
        try:
            handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            self._key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        else:
            self._key = Ed25519PrivateKey.generate()
            with os.fdopen(handle, "wb") as stream:
                stream.write(self._key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                     serialization.NoEncryption()))
        self.public = _b64(self._key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw))

    def sign(self, body):
        payload = _b64(json.dumps(body, separators=(",", ":"), sort_keys=True).encode())
        return f"{payload}.{_b64(self._key.sign(b'relay-team-permission.' + payload.encode()))}"


def request_digest(method, path, body):
    """What binds a permission to one request: it is worth nothing for another one."""
    return _b64(hashlib.sha256(f"{method}\n{path}\n".encode() + body).digest())


def _envelope(db, now, kind, machine_id):
    return {"v": 1, "kind": kind, "hub": hub(db)["hub_id"], "machine": machine_id, "id": secrets.token_urlsafe(18),
            "issued": round(now, 3), "expires": round(now + GRANT_SECONDS, 3)}


# Joining

def create_code(db, now, actor):
    code = secrets.token_urlsafe(24)
    db.execute("DELETE FROM session_codes WHERE expires <= ?", (now,))
    db.execute("INSERT INTO session_codes VALUES (?, ?, ?)", (team._hash(code), actor["member_id"], now + CODE_SECONDS))
    return {"code": code, "expires_in": CODE_SECONDS}


def join(db, now, code, environment_id, name):
    """A Relay Code server becomes one member's machine. Nothing is shared by joining."""
    row = db.execute("SELECT member_id FROM session_codes WHERE code_hash = ? AND expires > ?",
                     (team._hash(code), now)).fetchone()
    who = team.member(db, row["member_id"]) if row else None
    if who is None:
        raise ValueError("This code was used, has expired, or is not one of this hub's. Make a new one on the hub.")
    db.execute("DELETE FROM session_codes WHERE code_hash = ?", (team._hash(code),))
    for old in db.execute("SELECT machine_id FROM session_machines WHERE member_id = ? AND environment_id = ? AND active = 1",
                          (who["member_id"], environment_id)).fetchall():
        _end(db, old["machine_id"])  # joining again replaces the old sign-in
    machine_id, secret = "m_" + secrets.token_hex(12), secrets.token_urlsafe(32)
    db.execute("INSERT INTO session_machines VALUES (?, ?, ?, ?, ?, ?, NULL, 1)",
               (machine_id, who["member_id"], environment_id, name, team._hash(secret), now))
    team.audit(db, now, who["member_id"], "sessions.join", machine_id)
    return {"machine_id": machine_id, "token": f"{TOKEN_PREFIX}:{machine_id}:{secret}"}


def _end(db, machine_id):
    db.execute("UPDATE session_machines SET active = 0 WHERE machine_id = ?", (machine_id,))
    db.execute("DELETE FROM session_shares WHERE machine_id = ?", (machine_id,))


def machine(db, machine_id):
    row = db.execute("SELECT * FROM session_machines WHERE machine_id = ? AND active = 1", (machine_id,)).fetchone()
    return dict(row) if row else None


def authenticate(db, token):
    """(machine, its member) for a machine's token, or None. A removed member's machine is nobody's."""
    parts = token.split(":")
    if len(parts) != 3 or parts[0] != TOKEN_PREFIX:
        return None
    found = machine(db, parts[1])
    if found is None or not secrets.compare_digest(found["token_hash"], team._hash(parts[2])):
        return None
    who = team.member(db, found["member_id"])
    return (found, who) if who else None


def leave(db, now, actor, machine_id, stop=False):
    """Disconnect a machine: its owner, or a maintainer. Returns the sessions asked to stop."""
    found = machine(db, machine_id)
    if found is None:
        raise KeyError(machine_id)
    if found["member_id"] != actor["member_id"] and team.RANK[actor["role"]] < team.RANK["maintainer"]:
        raise KeyError(machine_id)
    if stop:
        want_stop(db, "machine_id = ?", (machine_id,))
    _end(db, machine_id)
    team.audit(db, now, actor["member_id"], "sessions.leave", machine_id)


def forget_member(db, now, actor, member_id, stop=False):
    """After team.remove_member: their machines are out, and their sessions elsewhere stop if asked."""
    gone = [r["machine_id"] for r in db.execute(
        "SELECT machine_id FROM session_machines WHERE member_id = ? AND active = 1", (member_id,)).fetchall()]
    for machine_id in gone:
        _end(db, machine_id)
        team.audit(db, now, actor["member_id"], "sessions.leave", machine_id)
    db.execute("DELETE FROM session_codes WHERE member_id = ?", (member_id,))
    if stop:
        want_stop(db, "member_id = ?", (member_id,))
    return gone


# Sharing. The machine sends its whole list, since it is the one that holds to it.

def share(db, now, found, who, shares):
    if len({s["project"] for s in shares}) != len(shares):
        raise ValueError("Name each project once")
    for item in shares:
        if not team.can_work(db, who, item["project"]):
            raise team.Denied(f"You cannot share a machine with {item['project']}: ask one of its maintainers for access")
    before = {r["project"]: _share(r) for r in db.execute(
        "SELECT * FROM session_shares WHERE machine_id = ?", (found["machine_id"],))}
    db.execute("DELETE FROM session_shares WHERE machine_id = ?", (found["machine_id"],))
    for item in shares:
        db.execute("INSERT INTO session_shares VALUES (?, ?, ?, ?, ?)",
                   (found["machine_id"], item["project"], item["level"], item["max_sessions"], json.dumps(item["accounts"])))
    after = {item["project"]: item for item in shares}
    for project in sorted(set(before) | set(after)):
        if before.get(project) != after.get(project):
            item = after.get(project)
            detail = {"level": item["level"], "max_sessions": item["max_sessions"]} if item else {}
            team.audit(db, now, who["member_id"], "sessions.share" if item else "sessions.unshare", found["machine_id"],
                       project=project, **detail)


def _share(row):
    return {"project": row["project"], "level": row["level"], "max_sessions": row["max_sessions"],
            "accounts": json.loads(row["accounts"])}


def offers(db, who, online):
    """Every machine and project this member may ask, or watch, and what they may do there."""
    out = []
    for row in db.execute("""SELECT s.*, m.name, m.member_id, m.environment_id FROM session_shares s
                             JOIN session_machines m USING (machine_id) WHERE m.active = 1 ORDER BY m.name, s.project"""):
        may = allowed(db, who, row, row)
        if may is None:
            continue
        lender = team.member(db, row["member_id"])
        out.append({"machine_id": row["machine_id"], "name": row["name"], "environment_id": row["environment_id"],
                    "owner": lender["name"], "mine": row["member_id"] == who["member_id"], "online": row["machine_id"] in online,
                    **_share(row), "level": may["level"], "answers": may["answers"],
                    "working": working(db, row["machine_id"], row["project"])})
    return out


def working(db, machine_id, project):
    return db.execute(f"""SELECT count(*) FROM session_log WHERE machine_id = ? AND project = ?
                          AND state IN ({', '.join('?' * len(WORKING))})""", (machine_id, project, *WORKING)).fetchone()[0]


def allowed(db, who, found, shared):
    """What this member may do on a shared machine in a project, or None when it is not theirs to see.

    The narrowest of the person's role and what the owner shared. The owner of the machine must still
    have the project too, as for tasks."""
    lender = team.member(db, found["member_id"])
    project = shared["project"]
    if lender is None or not team.can_see(db, lender, project) or not team.can_see(db, who, project):
        return None
    works = shared["level"] == "work" and team.can_work(db, who, project)
    return {"level": "work" if works else "look", "answers": team.maintains(db, who, project)}


def hold(db, hub_cap, who, project, now):
    """Why no new work may start for this person in this project now, or None. Watching goes on."""
    if control.paused(db):
        return control.PAUSED_REASON
    cap = team.project_cap(db, hub_cap, project)
    if budgets.project_spend(db, project, now) >= cap:
        return f"Project {project} reached its daily budget of ${cap:.2f}."
    if who["daily_usd"] is not None and team.member_spend(db, who["member_id"], now) >= who["daily_usd"]:
        return f"@{who['handle']} reached their daily budget of ${who['daily_usd']:.2f}."
    return None


def permission(db, signer, hub_cap, now, who, machine_id, project, digest):
    """The signed permission for one request, or None when the person may not know the machine is there."""
    found = machine(db, machine_id)
    row = found and db.execute("SELECT * FROM session_shares WHERE machine_id = ? AND project = ?",
                               (machine_id, project)).fetchone()
    may = row and allowed(db, who, found, row)
    if not may:
        return None
    return signer.sign({**_envelope(db, now, "request", machine_id), "project": project, "request": digest,
                        "person": {"id": who["member_id"], "name": who["name"], "handle": who["handle"]},
                        "accounts": [a["id"] for a in _share(row)["accounts"]], "level": may["level"],
                        "answers": may["answers"], "hold": hold(db, hub_cap, who, project, now)})


def still_allowed(db, member_id, machine_id, project):
    """Whether a stream that is already open may go on."""
    who, found = team.member(db, member_id), machine(db, machine_id)
    row = found and db.execute("SELECT * FROM session_shares WHERE machine_id = ? AND project = ?",
                               (machine_id, project)).fetchone()
    return bool(who and row and allowed(db, who, found, row))


# What runs, as the machines report it

def report(db, now, found, sessions):
    """Keep what a machine says about its team sessions. It can only speak for its own, in projects it was shared with."""
    day = budgets.day_of(now)
    for item in sessions:
        if db.execute("SELECT 1 FROM members WHERE member_id = ?", (item["member_id"],)).fetchone() is None:
            raise ValueError("No such member")
        old = db.execute("SELECT project, member_id, cost_usd FROM session_log WHERE machine_id = ? AND thread_id = ?",
                         (found["machine_id"], item["thread_id"])).fetchone()
        if old and (old["project"], old["member_id"]) != (item["project"], item["member_id"]):
            raise ValueError("A session keeps its project and person")
        cost = item.get("cost_usd")
        db.execute("""INSERT INTO session_log (machine_id, thread_id, project, member_id, title, state, started, updated, cost_usd)
                      VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (machine_id, thread_id) DO UPDATE SET
                      title = excluded.title, state = excluded.state, updated = excluded.updated, cost_usd = excluded.cost_usd""",
                   (found["machine_id"], item["thread_id"], item["project"], item["member_id"], item["title"], item["state"],
                    item["started"], now, cost))
        if item["state"] not in WORKING:
            db.execute("UPDATE session_log SET stop = 0 WHERE machine_id = ? AND thread_id = ?",
                       (found["machine_id"], item["thread_id"]))
        more = (cost or 0) - ((old["cost_usd"] if old else 0) or 0)
        if more > 0:
            db.execute("""INSERT INTO session_spend VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (machine_id, thread_id, day)
                          DO UPDATE SET cost_usd = session_spend.cost_usd + excluded.cost_usd""",
                       (found["machine_id"], item["thread_id"], day, item["project"], item["member_id"], more))


def spent(db, column, value, day):
    """Session spend of a member or a project on one UTC day. Counted with tasks by relay.budgets and relay.team."""
    assert column in ("member_id", "project")
    return db.execute(f"SELECT COALESCE(SUM(cost_usd), 0) FROM session_spend WHERE {column} = ? AND day = ?",
                      (value, day)).fetchone()[0]


def sessions(db, who, limit=200):
    """The team's sessions this member may see, newest first."""
    seen, out = {}, []
    for row in db.execute("""SELECT l.*, m.name AS machine, m.active, p.name AS person, p.handle FROM session_log l
                             JOIN session_machines m USING (machine_id) JOIN members p ON p.member_id = l.member_id
                             ORDER BY l.started DESC, l.thread_id LIMIT 2000"""):
        project = row["project"]
        if project not in seen:
            seen[project] = team.can_see(db, who, project)
        if not seen[project]:
            continue
        out.append({"machine_id": row["machine_id"], "thread_id": row["thread_id"], "project": project, "title": row["title"],
                    "state": row["state"], "started": row["started"], "updated": row["updated"], "machine": row["machine"],
                    "person": row["person"], "handle": row["handle"], "mine": row["member_id"] == who["member_id"],
                    "cost_usd": row["cost_usd"], "connected": bool(row["active"])})
        if len(out) == limit:
            break
    return out


def want_stop(db, where, args):
    """Ask for running sessions to stop. It is kept until the machine reports they did, so one that is off hears it later."""
    db.execute(f"UPDATE session_log SET stop = 1 WHERE {where} AND state IN ({', '.join('?' * len(WORKING))})",
               (*args, *WORKING))


def stop_sessions(db, now, who, machine_id, thread_id):
    """The person who started it, a maintainer of the project, or the machine's owner."""
    row = db.execute("SELECT * FROM session_log WHERE machine_id = ? AND thread_id = ?", (machine_id, thread_id)).fetchone()
    if row is None or not team.can_see(db, who, row["project"]):
        raise KeyError(thread_id)
    found = machine(db, machine_id)
    if not (row["member_id"] == who["member_id"] and team.can_work(db, who, row["project"])
            or team.maintains(db, who, row["project"]) or found and found["member_id"] == who["member_id"]):
        raise team.Denied("Only the person who started this session, or a maintainer of the project, can stop it")
    want_stop(db, "machine_id = ? AND thread_id = ?", (machine_id, thread_id))
    team.audit(db, now, who["member_id"], "sessions.stop", machine_id, session=thread_id)


def stop_order(db, signer, now, machine_id):
    """A signed list of sessions the machine is asked to stop, or None. It can end team sessions and nothing else."""
    threads = [r["thread_id"] for r in db.execute(
        "SELECT thread_id FROM session_log WHERE machine_id = ? AND stop = 1", (machine_id,))]
    return signer.sign({**_envelope(db, now, "stop", machine_id), "sessions": threads}) if threads else None


def clean_name(value):
    return re.sub(r"\s+", " ", value).strip()
