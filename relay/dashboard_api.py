"""The dashboard: owner authentication (bearer or session), static UI, passkey and approval routes.

`Dashboard.owner` is the one owner-auth dependency list the hub uses on every owner route.
"""
from pathlib import Path
import re
import secrets
import socket
import sqlite3

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from .approvals import Approvals, SlackNotifier, TelegramNotifier, WebhookNotifier
from .passkeys import PasskeyError, Passkeys
from .phones import PREFIX as PHONE_PREFIX, Phones, refuse_for_phone
from .push import PushNotifier
from .sessions import COOKIE, SESSION_SECONDS, Db, Sessions, dashboard_db_path

STATIC = Path(__file__).resolve().parent / "dashboard"
FILES = {"index.html": "text/html", "approve.html": "text/html", "app.js": "text/javascript",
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


class Dashboard:
    def __init__(self, hub_path, owner_token, store, *, clock=None, rp_id=None, origin=None, webhook_url=None):
        self.owner_token, self.origin, self.store = owner_token, origin, store
        self.hub_path = str(hub_path)
        self.db = Db(dashboard_db_path(hub_path))
        self.sessions = Sessions(self.db, clock)
        self.passkeys = Passkeys(self.db, rp_id, origin, clock)
        self.phones = Phones(self.db, clock)
        self.resolve = socket.getaddrinfo  # replaced in tests
        self.push = PushNotifier(self.phones, resolve=lambda *a, **k: self.resolve(*a, **k))
        notifiers = [self.push] + ([WebhookNotifier(webhook_url)] if webhook_url else [])
        self.approvals = Approvals(self.db, store, self.passkeys, clock=clock, notifiers=notifiers,
                                   base_url=origin, task_ids=self._waiting_ids, review_ids=self._review_ids)
        self.telegram, self.slack = TelegramNotifier(), SlackNotifier()  # delivery-only stubs, not wired in
        self.owner = [Depends(self.owner_auth)]
        self._reader = sqlite3.connect(f"file:{self.hub_path}?mode=ro", uri=True, check_same_thread=False)
        self._reader.row_factory = sqlite3.Row

    # Lifecycle hooks used by create_app
    def start(self):
        self.approvals.start()

    def close(self):
        self.approvals.close()
        self._reader.close()
        self.db.close()

    def sync(self):
        self.approvals.sync()

    def _ids(self, where="", limit=200):
        return [r["task_id"] for r in self._reader.execute(
            f"SELECT task_id FROM tasks {where} ORDER BY rowid DESC LIMIT ?", (limit,))]

    def _waiting_ids(self):
        return self._ids("WHERE status = 'awaiting_approval'", 500)

    def _review_ids(self):
        return self._ids("WHERE status = 'review'", 500)

    # Authentication

    def _origins(self, request):
        host = request.headers.get("host", "")
        return {f"http://{host}"} | ({self.origin} if self.origin else set())

    def owner_auth(self, request: Request):
        """The owner bearer token (CLI, never with an Origin header), or a dashboard session cookie."""
        supplied = request.headers.get("authorization")
        if supplied is not None and supplied.startswith(f"Bearer {PHONE_PREFIX}"):
            # The Android app (relay.phones). It never sends Origin; a browser that does is refused.
            phone_id = None if "origin" in request.headers else self.phones.lookup(supplied[len("Bearer "):])
            if phone_id is None:
                raise HTTPException(403, "Phone not paired or revoked: pair it again from Settings")
            refuse_for_phone(request)
            request.state.auth, request.state.phone_id = "phone", phone_id
            return
        if supplied is not None:
            if "origin" in request.headers or not secrets.compare_digest(
                    supplied.encode(), f"Bearer {self.owner_token}".encode()):
                raise HTTPException(403, "CLI authorization required")
            request.state.auth = "bearer"
            return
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

    def before_decision(self, request: Request, task_id, decision):
        """Approving a restricted task needs a passkey; a session alone cannot do it."""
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
            response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, path="/", httponly=True,
                                samesite="strict", secure=request.url.scheme == "https")
            response.headers.update(HARDEN)
            return response

        @app.get("/dashboard/session")
        def session(request: Request):
            found = self.sessions.lookup(request.cookies.get(COOKIE))
            if found is None:
                raise HTTPException(403, "No dashboard session: run python -m relay dashboard")
            return JSONResponse({"csrf_token": found["csrf"], "expires": found["expires"],
                                 "passkeys_configured": self.passkeys.configured}, headers=HARDEN)

        @app.post("/dashboard/logout", dependencies=owner)
        def logout(request: Request):
            self.sessions.end(request.cookies.get(COOKIE, ""))
            response = JSONResponse({"ok": True})
            response.delete_cookie(COOKIE, path="/")
            return response

        @app.get("/dashboard")
        def bare():
            return RedirectResponse("/dashboard/", status_code=307)

        @app.get("/dashboard/")
        def index():
            return page("index.html")

        @app.get("/dashboard/approve/{request_id}")
        def approve_page(request_id: str):
            if not re.fullmatch(REQUEST_ID, request_id):
                raise HTTPException(404, "Not found")
            return page("approve.html")

        @app.get("/dashboard/{name}")
        def static(name: str):
            if name not in FILES:
                raise HTTPException(404, "Not found")
            return page(name)

        @app.get("/v1/dashboard/tasks", dependencies=owner)
        def tasks():
            out = []
            for task_id in self._ids():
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
        def passkey_list():
            return {"configured": self.passkeys.configured, "credential_ids": self.passkeys.credential_ids()}

        @app.post("/v1/passkeys/register/begin", dependencies=owner)
        def register_begin(request: Request):
            require_passkeys()
            if request.state.auth != "session":
                raise HTTPException(403, "Register passkeys from a dashboard session")
            return self.passkeys.begin_registration()

        @app.post("/v1/passkeys/register/finish", dependencies=owner)
        def register_finish(request: Request, body: RegisterFinish):
            require_passkeys()
            if request.state.auth != "session":
                raise HTTPException(403, "Register passkeys from a dashboard session")
            return self.passkeys.finish_registration(**body.model_dump())

        @app.get("/v1/approvals", dependencies=owner)
        def approvals():
            self.approvals.sync()
            return self.approvals.listing()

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
