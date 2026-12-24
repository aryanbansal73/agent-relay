"""Phones: pair the Android app by QR code and give it a revocable bearer token (docs/android-app.md).

A pairing code is shown once in the dashboard as a QR code. The app redeems it for a phone token.
Only SHA-256 hashes of codes and tokens are stored, in the dashboard database.

A phone token can do what a dashboard session can, with the same limit: approving a restricted
task still needs a passkey on the approval page. It cannot pair more phones or machines, change
standing policies, or register passkeys.
"""
import hashlib
import re
import secrets
from time import time
from urllib.parse import quote

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

PAIR_SECONDS = 300
PREFIX = "rphone_"
PHONE_ID = r"^[0-9a-f]{16}$"
# Owner routes a phone may not call: anything that adds trust or changes standing rules.
PHONE_DENY = (
    ("POST", re.compile(r"^/v1/phones/pairing$")),
    ("DELETE", re.compile(r"^/v1/phones/")),
    ("*", re.compile(r"^/v1/devices")),
    ("POST", re.compile(r"^/v1/policies")),
    ("DELETE", re.compile(r"^/v1/policies")),
    ("PUT", re.compile(r"^/v1/routing/")),
    ("DELETE", re.compile(r"^/v1/routing/")),
    ("*", re.compile(r"^/v1/passkeys/register")),
    ("*", re.compile(r"^/v1/triggers")),
    ("POST", re.compile(r"^/v1/(team|pool)")),
    ("PUT", re.compile(r"^/v1/(team|pool)")),
    ("DELETE", re.compile(r"^/v1/(team|pool)")),
    ("PATCH", re.compile(r"^/v1/team")),
    ("PUT", re.compile(r"^/v1/projects/")),
)


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Redeem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=8, max_length=64)
    name: str = Field(default="Android phone", min_length=1, max_length=60)


class Phones:
    def __init__(self, db, clock=None):
        self.db = db
        self._now = clock or time
        db.exec_script("""
            CREATE TABLE IF NOT EXISTS phone_codes (
                code_hash TEXT PRIMARY KEY, expires REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS phones (
                phone_id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
                created REAL NOT NULL, last_seen REAL);
        """)
        with self.db.tx() as c:
            columns = {r[1] for r in c.execute("PRAGMA table_info(phones)")}
            if "push_endpoint" not in columns:
                c.execute("ALTER TABLE phones ADD COLUMN push_endpoint TEXT")
        for table in ("phone_codes", "phones"):
            db.add_member_column(table)

    def issue_code(self, member_id="owner"):
        now = self._now()
        code = secrets.token_urlsafe(18)
        with self.db.tx() as c:
            c.execute("DELETE FROM phone_codes WHERE expires < ?", (now,))
            c.execute("INSERT INTO phone_codes (code_hash, expires, member_id) VALUES (?, ?, ?)",
                      (_hash(code), now + PAIR_SECONDS, member_id))
        return code, now + PAIR_SECONDS

    def redeem(self, code, name):
        now = self._now()
        with self.db.tx() as c:
            row = c.execute("SELECT used, expires, member_id FROM phone_codes WHERE code_hash = ?", (_hash(code),)).fetchone()
            if row is None or row["used"] or row["expires"] < now:
                return None
            c.execute("UPDATE phone_codes SET used = 1 WHERE code_hash = ?", (_hash(code),))
            phone_id, token = secrets.token_hex(8), PREFIX + secrets.token_urlsafe(32)
            c.execute("INSERT INTO phones (phone_id, token_hash, name, created, last_seen, member_id) VALUES (?, ?, ?, ?, ?, ?)",
                      (phone_id, _hash(token), name, now, now, row["member_id"]))
        return phone_id, token

    def lookup(self, token):
        if not token or not token.startswith(PREFIX):
            return None
        with self.db.tx() as c:
            row = c.execute("SELECT phone_id FROM phones WHERE token_hash = ?", (_hash(token),)).fetchone()
            if row is None:
                return None
            c.execute("UPDATE phones SET last_seen = ? WHERE phone_id = ?", (self._now(), row["phone_id"]))
        return row["phone_id"]

    def member_of(self, phone_id):
        with self.db.tx() as c:
            row = c.execute("SELECT member_id FROM phones WHERE phone_id = ?", (phone_id,)).fetchone()
        return row["member_id"] if row else None

    def listing(self, member_id="owner"):
        with self.db.tx() as c:
            rows = c.execute("SELECT phone_id, name, created, last_seen, push_endpoint IS NOT NULL AS push "
                             "FROM phones WHERE member_id = ? ORDER BY created", (member_id,)).fetchall()
        return [dict(r, push=bool(r["push"])) for r in rows]

    def set_push(self, phone_id, endpoint):
        with self.db.tx() as c:
            c.execute("UPDATE phones SET push_endpoint = ? WHERE phone_id = ?", (endpoint, phone_id))

    def push_endpoints(self, members=None):
        """The endpoints of every phone, or of the phones of the given member IDs."""
        with self.db.tx() as c:
            rows = c.execute("SELECT phone_id, push_endpoint, member_id FROM phones WHERE push_endpoint IS NOT NULL").fetchall()
        return [(r["phone_id"], r["push_endpoint"]) for r in rows if members is None or r["member_id"] in members]

    def revoke(self, phone_id, member_id="owner"):
        with self.db.tx() as c:
            return c.execute("DELETE FROM phones WHERE phone_id = ? AND member_id = ?", (phone_id, member_id)).rowcount > 0


def refuse_for_phone(request: Request):
    for method, pattern in PHONE_DENY:
        if method in ("*", request.method) and pattern.match(request.url.path):
            raise HTTPException(403, "Not allowed from a phone: use the dashboard on a computer")


def qr_modules(payload):
    """The QR code as rows of '0'/'1', drawn by the dashboard on a canvas (no images, no third-party JS)."""
    try:
        import segno
    except ImportError:
        return None
    return ["".join("1" if cell else "0" for cell in row)
            for row in segno.make(payload, error="m").matrix_iter(border=0)]


def pairing_payload(hub_url, code):
    return f"relay://pair?hub={quote(hub_url, safe='')}&code={quote(code, safe='')}"


def install_phones(app, dash, owner):
    phones = dash.phones

    @app.post("/v1/phones/pairing", dependencies=owner)
    def pairing(request: Request):
        code, expires = phones.issue_code(request.state.member["member_id"])
        hub_url = dash.origin or f"{request.url.scheme}://{request.headers.get('host', '127.0.0.1')}"
        payload = pairing_payload(hub_url, code)
        return {"code": code, "hub": hub_url, "payload": payload, "expires": expires, "qr": qr_modules(payload)}

    # Authorized by the one-time code itself: the phone has nothing else yet.
    @app.post("/v1/phones/redeem")
    def redeem(body: Redeem):
        result = phones.redeem(body.code, body.name)
        if result is None:
            raise HTTPException(403, "Pairing code is invalid, used or expired: show a new QR code")
        phone_id, token = result
        return {"phone_id": phone_id, "token": token}

    @app.get("/v1/phones", dependencies=owner)
    def listing(request: Request):
        return phones.listing(request.state.member["member_id"])

    @app.delete("/v1/phones/{phone_id}", dependencies=owner)
    def revoke(phone_id: str, request: Request):
        if not re.fullmatch(PHONE_ID, phone_id) or not phones.revoke(phone_id, request.state.member["member_id"]):
            raise HTTPException(404, "No such phone")
        return {"revoked": phone_id}


NEEDS_YOU = {"awaiting_approval", "review"}


def feed_item(read):
    task, plan = read["task"], read.get("plan") or {}
    routing = plan.get("routing") or {}
    events = read.get("events") or []
    last = events[-1] if events else None
    line = ""
    if last:
        line = last.get("progress") or (f"{last['failure']['category']}: {last['failure'].get('detail') or ''}"
                                        if last.get("failure") else (last.get("result") or {}).get("outcome", ""))
    return {
        "task_id": read["task_id"], "objective": task.get("objective"), "project": task.get("project"),
        "status": read["status"], "digest": read.get("digest"), "mode": task.get("mode"),
        "classification": task.get("classification"),
        "needs_passkey": task.get("classification") == "restricted",
        "kind": routing.get("kind"), "effort": (routing.get("ladder") or [None])[0], "difficulty": routing.get("difficulty"),
        "agent": plan.get("adapter"), "machine": plan.get("worker_id"), "reason": plan.get("reason"),
        "max_cost_usd": (task.get("limits") or {}).get("max_cost_usd"),
        "stage": read["board"]["stage"], "claimed_by": read["board"]["claimed_by"],
        "updated": last.get("sent_at") if last else None, "line": str(line)[:200],
    }


def install_feed(app, dash, store, owner):
    @app.get("/v1/mobile/feed", dependencies=owner)
    def feed(request: Request):
        """Everything the phone's home screen needs in one small call."""
        from . import control, routing, team
        me = request.state.member
        items = [feed_item(store.get(task_id)) for task_id in dash.visible_ids(me, limit=60)]
        mine = dash.needing(me, [i["task_id"] for i in items if i["status"] in NEEDS_YOU])
        with store._transaction() as db:
            paused = control.paused(db)
            now = store._now()
            live = [hb for hb, received in store._fleet(db) if now - received < routing.HEARTBEAT_TTL]
            # Only the machine's owner can sign it in again.
            signed_out = [{"worker_id": hb["worker_id"], "adapter": a["adapter"]} for hb in live
                          if team.device(db, hb["worker_id"])["owner_id"] == me["member_id"]
                          for a in hb["adapters"] if a["state"] == "auth_failed"]
        return {
            "needs_you": [i for i in items if i["task_id"] in mine],
            "active": [i for i in items if i["task_id"] not in mine and i["stage"] != "done"],
            "recent": [i for i in items if i["stage"] == "done"][:30],
            "paused": paused, "machines_live": len(live) + 1, "signed_out": signed_out, "server_time": routing.iso(now),
        }
