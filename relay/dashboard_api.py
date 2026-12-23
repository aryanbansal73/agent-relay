"""The dashboard: member authentication (bearer, session or phone), static UI, passkey and approval routes.

`Dashboard.owner` is the one auth dependency list the hub uses on every route that is not for
workers. It finds the member behind a credential and asks relay.access whether they may call it.
"""
from contextlib import contextmanager
import json
from pathlib import Path
import re
import secrets
import socket
import sqlite3
from threading import Lock
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from . import access, team
from .approvals import Approvals, WebhookNotifier
from .passkeys import PasskeyError, Passkeys
from .phones import PREFIX as PHONE_PREFIX, Phones, refuse_for_phone
from .push import PushNotifier
from .sessions import COOKIE, SESSION_SECONDS, Db, Sessions, dashboard_db_path

STATIC = Path(__file__).resolve().parent / "dashboard"
FILES = {"index.html": "text/html", "approve.html": "text/html", "join.html": "text/html",
         "app.js": "text/javascript", "team.js": "text/javascript", "join.js": "text/javascript",
         "approve.js": "text/javascript", "style.css": "text/css"}
SAFE = {"GET", "HEAD", "OPTIONS"}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; "
       "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
HARDEN = {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
          "Cache-Control": "no-store", "Cross-Origin-Opener-Policy": "same-origin"}
REQUEST_ID = r"^[0-9a-f]{32}$"


class RegisterFinish(BaseModel):
    model_config = ConfigDict(extra="forbid")
    credential_id: str = Field(max_length=2048)
    client_data_json: str = Field(max_length=8192)
    attestation_object: str = Field(max_length=16384)


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nonce: str = Field(min_length=1, max_length=64)
    decision: str = Field(pattern=r"^(approve|reject)$")
    credential_id: str = Field(max_length=2048)
    authenticator_data: str = Field(max_length=8192)
    client_data_json: str = Field(max_length=8192)
    signature: str = Field(max_length=2048)


class SignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    challenge: str = Field(min_length=1, max_length=64)
    credential_id: str = Field(max_length=2048)
    authenticator_data: str = Field(max_length=8192)
    client_data_json: str = Field(max_length=8192)
    signature: str = Field(max_length=2048)


class Join(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=8, max_length=64)
    name: str | None = Field(default=None, min_length=1, max_length=60, pattern=r"\S")


class Dashboard:
    def __init__(self, hub_path, owner_token, store, *, clock=None, rp_id=None, origin=None, webhook_url=None,
                 channels=()):
        self.owner_token, self.origin, self.store = owner_token, origin, store
        self.hub_path = str(hub_path)
        self.db = Db(dashboard_db_path(hub_path))
        self.sessions = Sessions(self.db, clock)
        self.passkeys = Passkeys(self.db, rp_id, origin, clock)
        self.phones = Phones(self.db, clock)
        self.resolve = socket.getaddrinfo  # replaced in tests
        self.push = PushNotifier(self.phones, resolve=lambda *a, **k: self.resolve(*a, **k))
        notifiers = [self.push] + ([WebhookNotifier(webhook_url)] if webhook_url else []) + list(channels)
        self.approvals = Approvals(self.db, store, self.passkeys, clock=clock, notifiers=notifiers,
                                   base_url=origin, task_ids=self._waiting_ids, review_ids=self._review_ids,
                                   recipients=self._recipients, may_approve=self._may_approve)
        self.owner = [Depends(self.owner_auth)]
        self._reader_lock = Lock()
        self._reader = sqlite3.connect(f"file:{self.hub_path}?mode=ro", uri=True, check_same_thread=False)
        self._reader.row_factory = sqlite3.Row

    # Lifecycle hooks used by create_app
    def start(self):
        self.approvals.start()

    def close(self):
        self.approvals.close()
        with self._reader_lock:
            self._reader.close()
        self.db.close()

    def sync(self):
        self.approvals.sync()

    @contextmanager
    def read(self):
        """The hub database, read-only, without taking the store's write lock."""
        with self._reader_lock:
            yield self._reader

    def _ids(self, where="", limit=200):
        with self.read() as db:
            return [r["task_id"] for r in db.execute(
                f"SELECT task_id FROM tasks {where} ORDER BY rowid DESC LIMIT ?", (limit,))]

    def visible_ids(self, me, limit=200):
        """The newest tasks this member may see."""
        out = []
        with self.read() as db:
            for row in db.execute("SELECT task_id, task FROM tasks ORDER BY rowid DESC LIMIT 5000"):
                if access.sees_task(db, me, json.loads(row["task"])):
                    out.append(row["task_id"])
                    if len(out) == limit:
                        break
        return out

    def needing(self, me, task_ids):
        """Which of these waiting tasks this member can decide on themselves."""
        out = set()
        with self.read() as db:
            for task_id in task_ids:
                task, _, status = access.find_task(db, task_id)
                if status == "review":
                    if team.entry(db, task_id)["outcome"] is None and team.may_review(db, me, task_id, task):
                        out.add(task_id)
                elif task and team.may_approve(db, me, task_id, task):
                    out.add(task_id)
        return out

    # Who hears about what (relay.approvals calls these)

    def _recipients(self, kind, read):
        with self.read() as db:
            task_id, task = read["task_id"], read["task"]
            if kind == "credentials":  # whose passkeys the approval page may offer
                return [m["member_id"] for m in team.members(db) if team.may_approve(db, m, task_id, task)]
            solo = not team.is_team(db)
            told = people = team.approvers(db, task_id, task) if kind == "approval" else []
            if kind == "approval":  # whoever claimed it is looking at the plan already
                told = [p for p in people if p != team.entry(db, task_id)["claimed_by"]]
            else:
                card = team.entry(db, task_id)
                told = people = [p for p in (card["reviewer"], card["claimed_by"]) if p]
        if not solo:
            with self.store._transaction() as db:
                team.notify(db, self.store._now(), told, kind, task_id)
        return people

    def _may_approve(self, member_id, read):
        with self.read() as db:
            return team.may_approve(db, team.member(db, member_id), read["task_id"], read["task"])

    def _waiting_ids(self):
        return self._ids("WHERE status = 'awaiting_approval'", 500)

    def _review_ids(self):
        return self._ids("WHERE status = 'review'", 500)

    # Authentication

    def _origins(self, request):
        host = request.headers.get("host", "")
        return {f"http://{host}"} | ({self.origin} if self.origin else set())

    def owner_auth(self, request: Request):
        """Who is calling, then whether relay.access lets them. Sets request.state.member."""
        member_id = self._authenticate(request)
        with self.read() as db:
            who = team.member(db, member_id)
            if who is None:
                raise HTTPException(403, "You are no longer a member of this hub")
            access.check(db, who, request.method, request.scope["route"].path, request.path_params)
        request.state.member = who

    def _authenticate(self, request: Request):
        """The member behind the owner bearer token (CLI, never with an Origin header), a paired phone,
        or a dashboard session cookie."""
        supplied = request.headers.get("authorization")
        if supplied is not None and supplied.startswith(f"Bearer {PHONE_PREFIX}"):
            # The Android app (relay.phones). It never sends Origin; a browser that does is refused.
            phone_id = None if "origin" in request.headers else self.phones.lookup(supplied[len("Bearer "):])
            if phone_id is None:
                raise HTTPException(403, "Phone not paired or revoked: pair it again from Settings")
            refuse_for_phone(request)
            request.state.auth, request.state.phone_id = "phone", phone_id
            return self.phones.member_of(phone_id)
        if supplied is not None:
            if "origin" in request.headers or not secrets.compare_digest(
                    supplied.encode(), f"Bearer {self.owner_token}".encode()):
                raise HTTPException(403, "CLI authorization required")
            request.state.auth = "bearer"
            return team.OWNER
        session = self.sessions.lookup(request.cookies.get(COOKIE))
        if session is None:
            raise HTTPException(403, "CLI authorization required")
        origin = request.headers.get("origin")
        if origin is not None and origin not in self._origins(request):
            raise HTTPException(403, "Cross-origin requests are refused")
        if request.method not in SAFE and not secrets.compare_digest(
                request.headers.get("x-csrf-token", "").encode(), session["csrf"].encode()):
            raise HTTPException(403, "CSRF token required")
        request.state.auth = "session"
        return session["member_id"]

    def same_site(self, request: Request):
        """For the routes that start a session: a page on another site must not be able to call them."""
        if request.headers.get("origin") not in self._origins(request):
            raise HTTPException(403, "Cross-origin requests are refused")

    def start_session(self, request: Request, response, token):
        secure = request.url.scheme == "https" or bool(
            self.origin and self.origin.startswith("https:")
            and request.headers.get("host", "") == urlsplit(self.origin).netloc)  # behind tailscale serve or a proxy
        response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, path="/", httponly=True, samesite="strict",
                            secure=secure)
        response.headers.update(HARDEN)
        return response

    def before_decision(self, request: Request, task_id, decision):
        """Approving a restricted task needs a passkey; a session alone cannot do it."""
        if decision == "approve" and not self._may_approve(request.state.member["member_id"], self.store.get(task_id)):
            raise HTTPException(403, "Only a maintainer of the project can approve this")
        if decision == "approve" and getattr(request.state, "auth", None) in ("session", "phone"):
            if self.store.get(task_id)["task"].get("classification") == "restricted":
                raise HTTPException(403, "Restricted approvals require a passkey: use the approval page")

    def after_decision(self, task_id, digest, decision):
        self.approvals.mark_decided(task_id, digest, decision)

    # Routes

    def install(self, app):
        owner = self.owner

        def page(name):
            return Response((STATIC / name).read_bytes(), media_type=FILES[name], headers=HARDEN)

        @app.exception_handler(PasskeyError)
        async def passkey_refused(request, exc):
            return JSONResponse({"detail": str(exc)}, status_code=403)

        @app.get("/dashboard/login")
        def login(request: Request, code: str = ""):
            result = self.sessions.redeem(code)
            if result is None:
                raise HTTPException(403, "Login code is invalid, used or expired")
            token, csrf = result
            if "text/html" in request.headers.get("accept", ""):
                response = RedirectResponse("/dashboard/", status_code=303)
            else:
                response = JSONResponse({"csrf_token": csrf, "expires_in": SESSION_SECONDS})
            return self.start_session(request, response, token)

        @app.post("/dashboard/signin/begin")
        def signin_begin(request: Request):
            self.same_site(request)
            require_passkeys()
            return JSONResponse(self.passkeys.begin_signin(), headers=HARDEN)

        @app.post("/dashboard/signin/finish")
        def signin_finish(request: Request, body: SignIn):
            self.same_site(request)
            require_passkeys()
            member_id = self.passkeys.finish_signin(**body.model_dump())
            with self.read() as db:
                if member_id is None or team.member(db, member_id) is None:
                    raise HTTPException(403, "You are no longer a member of this hub")
            token, csrf = self.sessions.open(member_id)
            return self.start_session(request, JSONResponse({"csrf_token": csrf}), token)

        @app.post("/dashboard/join")
        def join(request: Request, body: Join):
            """Spend an invite: creates the member and signs this browser in."""
            self.same_site(request)
            with self.store._transaction() as db:
                who = team.join(db, self.store._now(), body.code, body.name)
            if who is None:
                raise HTTPException(403, "This invite is invalid, used or expired: ask for a new one")
            token, csrf = self.sessions.open(who["member_id"])
            return self.start_session(request, JSONResponse({"csrf_token": csrf, "name": who["name"]}), token)

        @app.get("/dashboard/session")
        def session(request: Request):
            found = self.sessions.lookup(request.cookies.get(COOKIE))
            if found is None:
                raise HTTPException(403, "No dashboard session: run python -m relay dashboard")
            with self.read() as db:
                who = team.member(db, found["member_id"])
            if who is None:
                raise HTTPException(403, "You are no longer a member of this hub")
            return JSONResponse({"csrf_token": found["csrf"], "expires": found["expires"],
                                 "passkeys_configured": self.passkeys.configured,
                                 "member": {k: who[k] for k in ("member_id", "name", "handle", "role")}}, headers=HARDEN)

        @app.post("/dashboard/logout", dependencies=owner)
        def logout(request: Request):
            self.sessions.end(request.cookies.get(COOKIE, ""))
            response = JSONResponse({"ok": True})
            response.delete_cookie(COOKIE, path="/")
            return response

        @app.get("/dashboard")
        def bare():
            return RedirectResponse("/dashboard/", status_code=307)

        @app.get("/")
        def root():  # the hub's plain address opens the dashboard rather than a 404
            return RedirectResponse("/dashboard/", status_code=307)

        @app.get("/dashboard/")
        def index():
            return page("index.html")

        @app.get("/dashboard/approve/{request_id}")
        def approve_page(request_id: str):
            if not re.fullmatch(REQUEST_ID, request_id):
                raise HTTPException(404, "Not found")
            return page("approve.html")

        @app.get("/dashboard/join")
        def join_page():
            return page("join.html")  # the invite code is in the fragment, which browsers never send

        @app.get("/dashboard/{name}")
        def static(name: str):
            if name not in FILES:
                raise HTTPException(404, "Not found")
            return page(name)

        @app.get("/v1/dashboard/tasks", dependencies=owner)
        def tasks(request: Request):
            out = []
            for task_id in self.visible_ids(request.state.member):
                read = self.store.get(task_id)
                events = read.pop("events")
                read["event_count"] = len(events)
                read["last_event"] = events[-1] if events else None
                out.append(read)
            return out

        def require_passkeys():
            if not self.passkeys.configured:
                raise HTTPException(409, "Passkeys are not configured: start serve with --rp-id and --origin")

        @app.get("/v1/passkeys", dependencies=owner)
        def passkey_list(request: Request):
            return {"configured": self.passkeys.configured,
                    "credential_ids": self.passkeys.credential_ids([request.state.member["member_id"]])}

        @app.post("/v1/passkeys/register/begin", dependencies=owner)
        def register_begin(request: Request):
            require_passkeys()
            if request.state.auth != "session":
                raise HTTPException(403, "Register passkeys from a dashboard session")
            me = request.state.member
            if me["member_id"] == team.OWNER:
                return self.passkeys.begin_registration()
            return self.passkeys.begin_registration(me["member_id"], me["handle"], me["name"])

        @app.post("/v1/passkeys/register/finish", dependencies=owner)
        def register_finish(request: Request, body: RegisterFinish):
            require_passkeys()
            if request.state.auth != "session":
                raise HTTPException(403, "Register passkeys from a dashboard session")
            return self.passkeys.finish_registration(**body.model_dump(), member_id=request.state.member["member_id"])

        @app.get("/v1/approvals", dependencies=owner)
        def approvals(request: Request):
            self.approvals.sync()
            visible = set(self.visible_ids(request.state.member, 5000))
            return [item for item in self.approvals.listing() if item["task_id"] in visible]

        @app.post("/v1/tasks/{task_id}/approval-requests", dependencies=owner)
        def renew(task_id: str):
            return self.approvals.renew(task_id)

        # The next two are authorized by the unguessable request ID and, to decide, by the passkey
        # assertion itself: the phone has no dashboard session.
        @app.get("/v1/approvals/{request_id}")
        def approval_show(request_id: str):
            require_passkeys()
            if not re.fullmatch(REQUEST_ID, request_id):
                raise KeyError(request_id)
            return JSONResponse(self.approvals.describe(request_id), headers={"Cache-Control": "no-store"})

        @app.post("/v1/approvals/{request_id}")
        def approval_decide(request_id: str, request: Request, body: ApprovalDecision):
            require_passkeys()
            if not re.fullmatch(REQUEST_ID, request_id):
                raise KeyError(request_id)
            if request.headers.get("origin") not in (None, self.origin):
                raise HTTPException(403, "Origin not allowed")
            assertion = body.model_dump(exclude={"nonce", "decision"})
            return self.approvals.decide(request_id, body.nonce, body.decision, assertion)
