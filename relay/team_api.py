"""Routes for the team: members, invites, projects, the device pool, the board and shared context.

Who may call each route is in relay.access; the rules themselves are in relay.team.
"""
import json
import re
from typing import Literal

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import access, budgets, modes, routing, team
from .devices import Refused, SLUG
from .sessions import CODE_SECONDS, issue_login_code

Role = Literal["viewer", "member", "maintainer", "owner"]
ProjectRole = Literal["viewer", "member", "maintainer"]
Data = Literal["standard", "restricted", "local_only"]
TEXT = Field(min_length=1, max_length=4000, pattern=r"\S")
MONEY = Field(default=None, ge=0, le=100000, allow_inf_nan=False)


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Invite(Body):
    name: str = Field(min_length=1, max_length=60, pattern=r"\S")
    role: Role = "member"
    projects: list[str] = Field(default_factory=list, max_length=50)


class Profile(Body):
    name: str = Field(min_length=1, max_length=60, pattern=r"\S")


class MemberChange(Body):
    role: Role | None = None
    daily_usd: float | None = MONEY


class Settings(Body):
    visibility: Literal["private", "org"]
    second_approver: bool = False
    daily_usd: float | None = MONEY


class Access(Body):
    role: ProjectRole | None


class Share(Body):
    shared: bool
    projects: list[str] | None = Field(default=None, max_length=50)
    daily_tasks: int | None = Field(default=None, ge=0, le=1000)
    stop_running: bool = False


class Account(Body):
    account_alias: str = Field(min_length=1, max_length=200)
    kind: Literal["personal", "org"]


class Entry(Body):
    kind: Literal["decision", "convention", "note"]
    body: str = Field(min_length=1, max_length=2000, pattern=r"\S")
    classification: Data = "standard"


class Handoff(Body):
    to: str = Field(min_length=1, max_length=64)
    note: str = Field(min_length=1, max_length=2000, pattern=r"\S")


class Reviewer(Body):
    member_id: str | None = Field(max_length=64)


class Verdict(Body):
    outcome: Literal["accepted", "changes"]
    note: str = Field(default="", max_length=1200)


class Comment(Body):
    body: str = TEXT


class Choice(Body):
    worker_id: str = Field(min_length=1)
    adapter: str = Field(min_length=1)
    digest: str = Field(min_length=1)


class Read(Body):
    up_to: int = Field(ge=0, le=2**62)


def install_team(app, dash, store, hub, owner, forget_sessions):
    me = lambda request: request.state.member  # noqa: E731
    push_kinds = {"handoff", "mention", "review_requested", "accepted", "changes"}

    @app.exception_handler(team.Denied)
    async def denied(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=403)

    def change(fn, *args, **kwargs):
        """Run one change in a transaction, then push the notifications it made to the right phones."""
        with store._transaction() as db:
            last = db.execute("SELECT coalesce(max(id), 0) FROM notifications").fetchone()[0]
            result = fn(db, *args, **kwargs)
            fresh = db.execute("SELECT member_id, kind, task_id FROM notifications WHERE id > ?", (last,)).fetchall()
        for row in fresh:
            if row["kind"] in push_kinds:
                dash.approvals.push({"type": row["kind"], "task_id": row["task_id"]}, [row["member_id"]])
        dash.sync()
        return result

    def slugs(projects):
        for project in projects or []:
            if not re.fullmatch(SLUG, project):
                raise HTTPException(422, "Projects are lowercase letters, digits, dots and dashes")

    def person(m):
        return {k: m[k] for k in ("member_id", "name", "handle", "role")}

    # Members

    @app.get("/v1/team", dependencies=owner)
    def show_team(request: Request):
        manages = me(request)["role"] in ("owner", "maintainer")
        with dash.read() as db:
            now, people = store._now(), []
            for m in team.members(db):
                out = person(m)
                if manages or m["member_id"] == me(request)["member_id"]:
                    out |= {"daily_usd": m["daily_usd"], "spent_today": round(team.member_spend(db, m["member_id"], now), 6)}
                people.append(out)
            return {"me": person(me(request)), "members": people, "unread": team.unread(db, me(request)["member_id"]),
                    "invites": team.invites(db, now) if manages else []}

    @app.patch("/v1/team/me", dependencies=owner)
    def rename(body: Profile, request: Request):
        """Your display name. The handle stays, so old mentions keep pointing at you."""
        with store._transaction() as db:
            db.execute("UPDATE members SET name = ? WHERE member_id = ?", (body.name.strip(), me(request)["member_id"]))
            return person(team.member(db, me(request)["member_id"]))

    @app.post("/v1/team/invites", dependencies=owner)
    def invite(body: Invite, request: Request):
        slugs(body.projects)
        view, code = change(lambda db: team.create_invite(db, store._now(), me(request), body.name.strip(), body.role,
                                                          body.projects))
        base = dash.origin or f"{request.url.scheme}://{request.headers.get('host', '127.0.0.1')}"
        return dict(view, url=f"{base}/dashboard/join#{code}")  # a fragment never reaches a server log

    @app.delete("/v1/team/invites/{invite_id}", dependencies=owner)
    def revoke_invite(invite_id: str, request: Request):
        change(lambda db: team.revoke_invite(db, store._now(), me(request), invite_id))
        return {"revoked": invite_id}

    @app.patch("/v1/team/members/{member_id}", dependencies=owner)
    def update_member(member_id: str, body: MemberChange, request: Request):
        given = body.model_dump(exclude_unset=True)
        return person(change(lambda db: team.update_member(store, db, me(request), member_id, **given)))

    @app.delete("/v1/team/members/{member_id}", dependencies=owner)
    def remove_member(member_id: str, request: Request, stop_sessions: bool = False):
        with dash.read() as db:
            devices = [r["worker_id"] for r in db.execute("SELECT worker_id FROM pool WHERE owner_id = ?", (member_id,))]
        change(lambda db: team.remove_member(store, db, me(request), member_id))
        dash.sessions.forget_member(member_id)
        for worker_id in devices:
            revoke_device(worker_id)
        forget_sessions(me(request), member_id, stop_sessions)
        return {"removed": member_id}

    def revoke_device(worker_id):
        from . import reconcile
        try:
            hub.devices.revoke(worker_id)
        except Refused:
            return  # it never finished pairing
        reconcile.expire_worker(store, worker_id)

    @app.post("/v1/team/members/{member_id}/signin-link", dependencies=owner)
    def signin_link(member_id: str, request: Request):
        """For a member who lost their passkey. Owners only, and it is in the audit log."""
        def record(db):
            team._need_member(db, member_id)
            team.audit(db, store._now(), me(request)["member_id"], "member.signin_link", member_id)
        change(record)
        base = dash.origin or f"{request.url.scheme}://{request.headers.get('host', '127.0.0.1')}"
        code = issue_login_code(dash.db, store._now(), member_id)
        return {"url": f"{base}/dashboard/login?code={code}", "expires_in": CODE_SECONDS}

    @app.get("/v1/team/audit", dependencies=owner)
    def audit(limit: int = 200):
        with dash.read() as db:
            return team.audit_log(db, max(1, min(limit, 1000)))

    # Notifications

    @app.get("/v1/notifications", dependencies=owner)
    def notifications(request: Request):
        with dash.read() as db:
            out = []
            for r in db.execute("SELECT * FROM notifications WHERE member_id = ? ORDER BY id DESC LIMIT 100",
                                (me(request)["member_id"],)):
                if r["task_id"] is None:  # about the member's own account, not a task
                    out.append({"id": r["id"], "kind": r["kind"], "task_id": None, "actor": None,
                                "created": r["created"], "read": bool(r["read"]), "title": ""})
                    continue
                task, _, _ = access.find_task(db, r["task_id"])
                if task and access.sees_task(db, me(request), task):  # access may have ended since
                    out.append({"id": r["id"], "kind": r["kind"], "task_id": r["task_id"], "actor": r["actor"],
                                "created": r["created"], "read": bool(r["read"]), "title": task["objective"][:120]})
            return out

    @app.post("/v1/notifications/read", dependencies=owner)
    def mark_read(body: Read, request: Request):
        with store._transaction() as db:
            db.execute("UPDATE notifications SET read = 1 WHERE member_id = ? AND id <= ?",
                       (me(request)["member_id"], body.up_to))
        return {"ok": True}

    # Projects and shared context

    @app.get("/v1/projects", dependencies=owner)
    def projects(request: Request):
        with dash.read() as db:
            out = []
            for project in team.known_projects(db):
                role, explicit = team.project_role(db, me(request), project)
                if role is None:
                    continue
                now = store._now()
                view = dict(team.settings(db, project), my_role=role, restricted=explicit,
                            spent_today=round(budgets.project_spend(db, project, now), 6))
                view["second_approver"] = bool(view["second_approver"])
                if role == "maintainer":
                    view["access"] = {r["member_id"]: r["role"] for r in db.execute(
                        "SELECT member_id, role FROM project_access WHERE project = ?", (project,))}
                out.append(view)
            return out

    @app.put("/v1/projects/{project}/settings", dependencies=owner)
    def save_settings(project: str, body: Settings, request: Request):
        slugs([project])
        change(lambda db: team.save_settings(store, db, me(request), project, body.visibility, body.second_approver,
                                             body.daily_usd))
        return {"ok": True}

    @app.put("/v1/projects/{project}/access/{member_id}", dependencies=owner)
    def set_access(project: str, member_id: str, body: Access, request: Request):
        slugs([project])
        change(lambda db: team.set_access(store, db, me(request), project, member_id, body.role))
        return {"ok": True}

    @app.get("/v1/projects/{project}/context", dependencies=owner)
    def context(project: str, request: Request):
        with dash.read() as db:
            return team.entries(db, me(request), project)

    @app.post("/v1/projects/{project}/context", dependencies=owner)
    def add_context(project: str, body: Entry, request: Request):
        slugs([project])
        who = me(request)

        def add(db):
            if not team.can_see(db, who, project, body.classification):
                raise team.Denied(f"You cannot add {body.classification} notes to this project")
            if body.kind != "note" and not team.maintains(db, who, project):
                raise team.Denied("Decisions and conventions steer every agent: a maintainer of the project adds them")
            return team.add_entry(db, store._now(), who["member_id"], project, body.classification, body.kind,
                                  body.body.strip())
        return {"entry_id": change(add)}

    @app.delete("/v1/projects/{project}/context/{entry_id}", dependencies=owner)
    def remove_context(project: str, entry_id: str, request: Request):
        who = me(request)

        def remove(db):
            row = db.execute("SELECT * FROM context_entries WHERE entry_id = ? AND project = ? AND active = 1",
                             (entry_id, project)).fetchone()
            if row is None or not team.can_see(db, who, project, row["classification"]):
                raise KeyError(entry_id)
            if row["author"] != who["member_id"] and not team.maintains(db, who, project):
                raise team.Denied("Only its author or a maintainer of the project can remove this")
            team.remove_entry(store, db, who, entry_id)
        change(remove)
        return {"removed": entry_id}

    @app.get("/v1/projects/{project}/history", dependencies=owner)
    def history(project: str, request: Request):
        """What was done here: each finished or reviewed task with its plan, note and result files."""
        out = []
        with dash.read() as db:
            for r in db.execute("""SELECT task_id, task, plan, status, attempts, digest FROM tasks
                                   WHERE json_extract(task, '$.project') = ? AND status IN
                                   ('review', 'complete', 'failed', 'cancelled') ORDER BY rowid DESC LIMIT 100""", (project,)):
                task, plan = json.loads(r["task"]), json.loads(r["plan"])
                if not access.sees_task(db, me(request), task):
                    continue
                files = db.execute("""SELECT digest, kind, length(CAST(body AS BLOB)) AS bytes FROM artifacts
                                      WHERE task_id = ? ORDER BY rowid""", (r["task_id"],)).fetchall()
                board = team.read_fields(db, r["task_id"], r["status"], plan, r["digest"])["board"]
                out.append({"task_id": r["task_id"], "objective": task["objective"], "status": r["status"],
                            "classification": task["classification"], "adapter": plan.get("adapter"),
                            "worker_id": plan.get("worker_id"), "attempts": r["attempts"], "board": board,
                            "artifacts": [dict(f) for f in files]})
        return out

    # The device pool

    @app.get("/v1/pool", dependencies=owner)
    def pool(request: Request):
        """Your devices, and the shared ones. Maintainers see every device."""
        who = me(request)
        with dash.read() as db:
            now, beats = store._now(), {hb["worker_id"]: (hb, at) for hb, at in store._fleet(db)}
            names = set(beats) | {r["worker_id"] for r in db.execute("SELECT worker_id FROM pool")}
            out = []
            for worker_id in sorted(names):
                item = team.device(db, worker_id)
                mine = item["owner_id"] == who["member_id"]
                if not (mine or item["shared"] or who["role"] in ("owner", "maintainer")):
                    continue
                heartbeat, received = beats.get(worker_id, ({}, 0))
                out.append(dict(item, mine=mine, live=now - received < routing.HEARTBEAT_TTL,
                                sandbox=heartbeat.get("sandbox"), serves=heartbeat.get("projects", []),
                                lent_today=team.lent_today(db, worker_id, now),
                                adapters=[{"adapter": a["adapter"], "account_alias": a.get("account_alias"), "login": a.get("login"),
                                           "state": a.get("state"), "account": team.account_kind(db, worker_id, a)}
                                          for a in heartbeat.get("adapters", [])]))
            return out

    def visible_device(db, who, worker_id):
        known = db.execute("SELECT 1 FROM workers WHERE worker_id = ? UNION SELECT 1 FROM pool WHERE worker_id = ?",
                           (worker_id, worker_id)).fetchone()
        item = team.device(db, worker_id)
        if not known or not (item["owner_id"] == who["member_id"] or item["shared"] or who["role"] in ("owner", "maintainer")):
            raise KeyError(worker_id)

    @app.put("/v1/pool/{worker_id}", dependencies=owner)
    def share(worker_id: str, body: Share, request: Request):
        slugs(body.projects)

        def go(db):
            visible_device(db, me(request), worker_id)
            return team.share_device(store, db, me(request), worker_id, body.shared, body.projects, body.daily_tasks,
                                     body.stop_running)
        return change(go)

    @app.put("/v1/pool/{worker_id}/accounts/{adapter}", dependencies=owner)
    def account(worker_id: str, adapter: str, body: Account, request: Request):
        def go(db):
            visible_device(db, me(request), worker_id)
            team.set_account(store, db, me(request), worker_id, adapter, body.account_alias, body.kind)
        change(go)
        return {"ok": True}

    # The board

    @app.post("/v1/tasks/{task_id}/claim", dependencies=owner)
    def claim(task_id: str, request: Request):
        change(lambda db: team.claim(store, db, me(request), task_id))
        return store.get(task_id)

    @app.post("/v1/tasks/{task_id}/release", dependencies=owner)
    def release(task_id: str, request: Request):
        change(lambda db: team.release(store, db, me(request), task_id))
        return store.get(task_id)

    @app.post("/v1/tasks/{task_id}/handoff", dependencies=owner)
    def handoff(task_id: str, body: Handoff, request: Request):
        change(lambda db: team.handoff(store, db, me(request), task_id, body.to, body.note.strip()))
        return store.get(task_id)

    @app.put("/v1/tasks/{task_id}/reviewer", dependencies=owner)
    def reviewer(task_id: str, body: Reviewer, request: Request):
        change(lambda db: team.set_reviewer(store, db, me(request), task_id, body.member_id))
        return store.get(task_id)

    @app.post("/v1/tasks/{task_id}/review", dependencies=owner)
    def review(task_id: str, body: Verdict, request: Request):
        """Accept a result, or ask for changes, which opens a follow-up task for the same person."""
        note, who = body.note.strip(), me(request)
        if body.outcome == "changes" and not note:
            raise HTTPException(422, "Say what should change")
        change(lambda db: team.verdict(store, db, who, task_id, body.outcome, note))
        if body.outcome == "changes":
            read = store.get(task_id)
            holder = read["board"]["claimed_by"]
            task = team.follow_up_task(read["task"], note)
            follow = store.submit("followup-" + task_id, task, member=holder or who["member_id"], inbox=holder is None)
            change(lambda db: db.execute("UPDATE board SET follow_up = ? WHERE task_id = ?", (follow["task_id"], task_id)))
        return store.get(task_id)

    @app.get("/v1/tasks/{task_id}/workers", dependencies=owner)
    def workers(task_id: str):
        """The pairs that could take this task now, for changing the router's suggestion."""
        read = store.get(task_id)
        with store._transaction() as db:
            pairs, why = modes.eligible(store, db, read["task"], task_id)
        return {"pairs": pairs, "reason": why}

    @app.post("/v1/tasks/{task_id}/worker", dependencies=owner)
    def choose(task_id: str, body: Choice, request: Request):
        result = modes.choose(store, task_id, body.digest, body.worker_id, body.adapter, me(request)["member_id"])
        dash.sync()
        return result

    @app.get("/v1/tasks/{task_id}/comments", dependencies=owner)
    def comments(task_id: str):
        with dash.read() as db:
            return team.comments(db, task_id)

    @app.post("/v1/tasks/{task_id}/comments", dependencies=owner)
    def comment(task_id: str, body: Comment, request: Request):
        return {"comment_id": change(lambda db: team.add_comment(db, store._now(), me(request)["member_id"], task_id,
                                                                 body.body.strip()))}
