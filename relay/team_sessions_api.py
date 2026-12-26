"""Routes for team sessions, and the switchboard that carries a request to a machine that dialed out.

A connected machine keeps one `inbox` response open. A request for it is written there with its signed
permission, and the machine sends the answer as the body of its own request, which goes straight on to
the asker. So no machine needs an address, and nothing about a request or an answer is stored.
"""
import asyncio
import base64
import json
import secrets
from threading import Lock
from typing import Literal

from fastapi import Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from . import team, team_sessions as rules

SLUG = r"^[a-z0-9][a-z0-9._-]{0,63}$"
PREFIX = "/v1/team-sessions"
MAX_REQUEST_BYTES = 4_000_000
MAX_OPEN_PER_MACHINE = 64
FIRST_ANSWER_SECONDS = 330  # a wait for an agent may take minutes
PING_SECONDS = 15
RECHECK_SECONDS = 10
# The only things a machine is asked for through the hub.
PATHS = {("GET", ".well-known/t3/environment"), ("POST", "mcp"), ("DELETE", "mcp"), ("GET", "api/links/thread/stream"),
         ("GET", "api/links/thread/history"), ("GET", "api/links/thread/item"), ("POST", "api/links/thread/result"),
         ("POST", "api/links/thread/answer")}
TO_MACHINE = ("accept", "content-type", "mcp-session-id", "mcp-protocol-version", "t3-mode-limit", "t3-question-cursor",
              "t3-tool-exposure", "t3-sender-thread")
TO_ASKER = ("content-type", "mcp-session-id", "mcp-protocol-version", "cache-control", "x-relay-linked-result")


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class JoinHub(Body):
    code: str = Field(min_length=16, max_length=64)
    environment_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=80, pattern=r"\S")


class Name(Body):
    name: str = Field(min_length=1, max_length=60, pattern=r"\S")


class SharedAccount(Body):
    id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=120)
    driver: str = Field(min_length=1, max_length=64)
    kind: Literal["seat", "api_key"]


class SharedProject(Body):
    project: str = Field(pattern=SLUG)
    level: Literal["look", "work"]
    max_sessions: int = Field(ge=1, le=50)
    accounts: list[SharedAccount] = Field(max_length=20)


class Shares(Body):
    shares: list[SharedProject] = Field(max_length=rules.MAX_SHARES)


class Session(Body):
    thread_id: str = Field(min_length=1, max_length=300)
    project: str = Field(pattern=SLUG)
    member_id: str = Field(min_length=1, max_length=64)
    title: str = Field(max_length=300)
    state: Literal["queued", "working", "waiting", "done", "failed", "stopped"]
    started: float = Field(ge=0, allow_inf_nan=False)
    cost_usd: float | None = Field(default=None, ge=0, le=1e6, allow_inf_nan=False)


class Report(Body):
    sessions: list[Session] = Field(max_length=200)


class Inbox:
    """One connected machine: what is written to it, and the requests it has not finished."""

    def __init__(self, machine_id, loop):
        self.machine_id, self.loop = machine_id, loop
        self.lines = asyncio.Queue(maxsize=1000)
        self.open = {}

    def put(self, line):
        """From any thread. A machine that stopped reading is dropped rather than waited for."""
        def write():
            try:
                self.lines.put_nowait(line)
            except asyncio.QueueFull:
                self.finish()
        try:
            self.loop.call_soon_threadsafe(write)
        except RuntimeError:
            pass  # that loop has closed

    def finish(self):
        while not self.lines.empty():
            self.lines.get_nowait()
        self.lines.put_nowait(None)


class Answer:
    """One request on its way: the head of the answer, then its body in small pieces."""

    def __init__(self):
        self.head = asyncio.get_running_loop().create_future()
        self.chunks = asyncio.Queue(maxsize=8)
        self.gone = asyncio.Event()

    def fail(self):
        if not self.head.done():
            self.head.set_result(None)
        self.gone.set()


class Switchboard:
    """The machines connected to this process."""

    def __init__(self):
        self._inboxes, self._lock = {}, Lock()

    def online(self):
        with self._lock:
            return set(self._inboxes)

    def get(self, machine_id):
        with self._lock:
            return self._inboxes.get(machine_id)

    def connect(self, inbox):
        with self._lock:
            old, self._inboxes[inbox.machine_id] = self._inboxes.get(inbox.machine_id), inbox
        if old:
            old.put({"t": "bye", "reason": "replaced"})
            old.put(None)

    def disconnect(self, inbox):
        with self._lock:
            if self._inboxes.get(inbox.machine_id) is inbox:
                del self._inboxes[inbox.machine_id]
        for answer in list(inbox.open.values()):
            answer.fail()

    def send(self, machine_id, line):
        inbox = self.get(machine_id)
        if inbox:
            inbox.put(line)

    def drop(self, machine_id, reason):
        self.send(machine_id, {"t": "bye", "reason": reason})
        self.send(machine_id, None)

    def changed(self):
        """Tell every machine to read its team again: who shares what, and what runs."""
        for machine_id in self.online():
            self.send(machine_id, {"t": "changed"})

    def close(self):
        for machine_id in self.online():
            self.send(machine_id, None)


def install_team_sessions(app, dash, store, owner, signer, hub_cap):
    board = Switchboard()
    app.state.switchboard = board
    me = lambda request: request.state.member  # noqa: E731

    def change(fn, *args):
        with store._transaction() as db:
            result = fn(db, store._now(), *args)
        board.changed()
        return result

    def deliver_stops(machine_ids=None):
        with dash.read() as db:
            orders = [(m, rules.stop_order(db, signer, store._now(), m)) for m in (machine_ids or board.online())]
        for machine_id, order in orders:
            if order:
                board.send(machine_id, {"t": "stop", "permission": order})

    def from_machine(request: Request):
        """The machine behind a bearer token. A browser never holds one."""
        supplied = request.headers.get("authorization", "")
        found = None
        if "origin" not in request.headers and supplied.startswith("Bearer "):
            with dash.read() as db:
                found = rules.authenticate(db, supplied[len("Bearer "):])
        if not found:
            raise HTTPException(401, "This machine is not connected to the team any more")
        request.state.machine, request.state.member = found

    machine = [Depends(from_machine)]

    # People, on the dashboard

    @app.post(PREFIX + "/codes", dependencies=owner)
    def code(request: Request):
        """A code that makes one Relay Code server this member's machine. It works once, for 10 minutes."""
        with store._transaction() as db:
            return rules.create_code(db, store._now(), me(request))

    @app.put(PREFIX + "/name", dependencies=owner)
    def name(body: Name, request: Request):
        return change(rules.rename_hub, me(request), rules.clean_name(body.name))

    @app.get(PREFIX, dependencies=owner)
    def overview(request: Request):
        who = me(request)
        with dash.read() as db:
            manages = team.RANK[who["role"]] >= team.RANK["maintainer"]
            machines = []
            for r in db.execute("""SELECT m.*, p.name AS owner FROM session_machines m JOIN members p USING (member_id)
                                   WHERE m.active = 1 ORDER BY m.name"""):
                shares = [rules._share(s) for s in db.execute(
                    "SELECT * FROM session_shares WHERE machine_id = ? ORDER BY project", (r["machine_id"],))
                    if manages or r["member_id"] == who["member_id"] or team.can_see(db, who, s["project"])]
                if manages or r["member_id"] == who["member_id"] or shares:
                    machines.append({"machine_id": r["machine_id"], "name": r["name"], "owner": r["owner"],
                                     "mine": r["member_id"] == who["member_id"], "online": r["machine_id"] in board.online(),
                                     "shares": shares})
            return {"hub": rules.hub(db), "machines": machines, "sessions": rules.sessions(db, who)}

    @app.delete(PREFIX + "/machines/{machine_id}", dependencies=owner)
    def disconnect(machine_id: str, request: Request, stop: bool = False):
        end(me(request), machine_id, stop)
        return {"disconnected": machine_id}

    @app.post(PREFIX + "/machines/{machine_id}/sessions/{thread_id:path}/stop", dependencies=owner)
    def stop_from_dashboard(machine_id: str, thread_id: str, request: Request):
        change(rules.stop_sessions, me(request), machine_id, thread_id)
        deliver_stops([machine_id])
        return {"stopping": thread_id}

    def end(who, machine_id, stop):
        with store._transaction() as db:
            rules.leave(db, store._now(), who, machine_id, stop)
        # Its sign-in ended with that, so the order goes over the connection that is still open.
        deliver_stops([machine_id])
        board.drop(machine_id, "disconnected")
        board.changed()

    def forget_member(actor, member_id, stop):
        """Called after a member was removed."""
        with store._transaction() as db:
            gone = rules.forget_member(db, store._now(), actor, member_id, stop)
        deliver_stops()
        for machine_id in gone:
            board.drop(machine_id, "removed")
        board.changed()

    # Machines

    @app.post(PREFIX + "/join")
    def join(body: JoinHub, request: Request):
        if "origin" in request.headers:
            raise HTTPException(403, "Only a Relay Code server can join")
        with store._transaction() as db:
            joined = rules.join(db, store._now(), body.code, body.environment_id, rules.clean_name(body.name))
            found, who = rules.authenticate(db, joined["token"])
            view = {**joined, "hub": rules.hub(db), "key": signer.public, "person": person(who)}
        board.changed()
        return view

    def person(who):
        return {"id": who["member_id"], "name": who["name"], "handle": who["handle"], "role": who["role"]}

    @app.get(PREFIX + "/me", dependencies=machine)
    def my_team(request: Request):
        """All a machine's app needs to show this team: where work can run, what runs, and what may be shared."""
        who, found = request.state.member, request.state.machine
        with dash.read() as db:
            projects = [{"project": p, "role": role} for p in team.known_projects(db)
                        if (role := team.project_role(db, who, p)[0]) is not None]
            shares = [rules._share(r) for r in db.execute(
                "SELECT * FROM session_shares WHERE machine_id = ? ORDER BY project", (found["machine_id"],))]
            return {"hub": rules.hub(db), "person": person(who), "projects": projects, "shares": shares,
                    "machines": rules.offers(db, who, board.online()), "sessions": rules.sessions(db, who, 100),
                    "now": store._now()}

    @app.put(PREFIX + "/shares", dependencies=machine)
    def shares(body: Shares, request: Request):
        change(rules.share, request.state.machine, request.state.member, [s.model_dump() for s in body.shares])
        return {"ok": True}

    @app.post(PREFIX + "/report", dependencies=machine)
    def report(body: Report, request: Request):
        change(rules.report, request.state.machine, [s.model_dump() for s in body.sessions])
        return {"ok": True}

    @app.post(PREFIX + "/leave", dependencies=machine)
    def leave(request: Request):
        end(request.state.member, request.state.machine["machine_id"], False)
        return {"ok": True}

    @app.post(PREFIX + "/stop", dependencies=machine)
    def stop(body: dict, request: Request):
        machine_id, thread_id = str(body.get("machine_id", "")), str(body.get("thread_id", ""))
        change(rules.stop_sessions, request.state.member, machine_id, thread_id)
        deliver_stops([machine_id])
        return {"stopping": thread_id}

    @app.get(PREFIX + "/inbox", dependencies=machine)
    async def inbox(request: Request):
        box = Inbox(request.state.machine["machine_id"], asyncio.get_running_loop())

        async def lines():
            await run_in_threadpool(store_seen, box.machine_id)
            board.connect(box)
            board.changed()
            try:
                yield json.dumps({"t": "hello", "now": store._now()}) + "\n"
                await run_in_threadpool(deliver_stops, [box.machine_id])
                while True:
                    try:
                        line = await asyncio.wait_for(box.lines.get(), PING_SECONDS)
                    except asyncio.TimeoutError:
                        if await request.is_disconnected():
                            return
                        line = {"t": "ping", "now": store._now()}
                    if line is None:
                        return
                    yield json.dumps(line, separators=(",", ":")) + "\n"
            finally:
                board.disconnect(box)
                board.changed()
        return StreamingResponse(lines(), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    def store_seen(machine_id):
        with store._transaction() as db:
            db.execute("UPDATE session_machines SET seen = ? WHERE machine_id = ?", (store._now(), machine_id))

    @app.post(PREFIX + "/answers/{request_id}", dependencies=machine)
    async def answer(request_id: str, request: Request):
        """A machine's answer to one request it was given: status and headers in front, then the body as it comes."""
        box = board.get(request.state.machine["machine_id"])
        waiting = box and box.open.get(request_id)
        if waiting is None or waiting.head.done():
            raise HTTPException(410, "Nobody waits for this answer")
        try:
            head = json.loads(request.headers.get("x-answer", ""))
            status = int(head["status"])
            headers = {k: str(head["headers"][k]) for k in TO_ASKER if k in head["headers"]}
        except (ValueError, KeyError, TypeError):
            raise HTTPException(422, "Bad X-Answer header") from None
        if not 200 <= status <= 599 or any("\n" in v or "\r" in v for v in headers.values()):
            raise HTTPException(422, "Bad X-Answer header")
        waiting.head.set_result((status, headers))
        try:
            async for chunk in request.stream():
                if chunk and not await hand_over(waiting, chunk):
                    raise HTTPException(410, "Nobody waits for this answer")
        except ClientDisconnect:
            waiting.gone.set()  # an answer cut short must not look complete
            return Response(status_code=204)
        await hand_over(waiting, None)
        return Response(status_code=204)

    async def hand_over(waiting, chunk):
        put, gone = asyncio.ensure_future(waiting.chunks.put(chunk)), asyncio.ensure_future(waiting.gone.wait())
        done, _ = await asyncio.wait({put, gone}, return_when=asyncio.FIRST_COMPLETED)
        for task in (put, gone):
            if task not in done:
                task.cancel()
        return put in done

    @app.api_route(PREFIX + "/machines/{machine_id}/{project}/{path:path}", methods=["GET", "POST", "DELETE"],
                   dependencies=machine)
    async def ask(machine_id: str, project: str, path: str, request: Request):
        """Pass one request on to a shared machine, with a permission for exactly this request."""
        if (request.method, path) not in PATHS:
            raise HTTPException(404, "Resource not found")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_REQUEST_BYTES:
                raise HTTPException(413, "This request is too large to pass on")
        target = "/" + path + (f"?{request.url.query}" if request.url.query else "")
        who = request.state.member

        def permit():
            with dash.read() as db:
                return rules.permission(db, signer, hub_cap, store._now(), who, machine_id, project,
                                        rules.request_digest(request.method, target, bytes(body)))
        permission = await run_in_threadpool(permit)
        if permission is None:
            raise HTTPException(404, "Resource not found")
        box = board.get(machine_id)
        if box is None:
            raise HTTPException(503, "This machine is not connected right now", {"X-Relay-Offline": "1"})
        if len(box.open) >= MAX_OPEN_PER_MACHINE:
            raise HTTPException(503, "This machine has too many open requests")
        request_id, waiting = secrets.token_hex(12), Answer()
        box.open[request_id] = waiting

        def finished():
            if box.open.pop(request_id, None):
                waiting.gone.set()
                box.put({"t": "cancel", "id": request_id})
        try:
            box.put({"t": "request", "id": request_id, "method": request.method, "path": target,
                     "headers": {k: v for k in TO_MACHINE if (v := request.headers.get(k)) is not None},
                     "body": base64.b64encode(bytes(body)).decode(), "permission": permission})
            head = await first_answer(request, waiting)
            if head is None:
                raise HTTPException(503, "This machine did not answer", {"X-Relay-Offline": "1"})
        except BaseException:
            finished()
            raise

        async def pieces():
            loop = asyncio.get_running_loop()
            checked, ended = loop.time(), False
            try:
                while not ended:
                    try:
                        piece = await asyncio.wait_for(waiting.chunks.get(), 1)
                    except asyncio.TimeoutError:
                        if waiting.gone.is_set() and waiting.chunks.empty():
                            raise ConnectionError("The machine went away in the middle of its answer") from None
                        piece = b""
                    if loop.time() - checked >= RECHECK_SECONDS:  # access can end while a stream is open
                        checked = loop.time()
                        if not await run_in_threadpool(go_on):
                            return
                    if piece is None:
                        ended = True
                    elif piece:
                        yield piece
            finally:
                finished()

        def go_on():
            with dash.read() as db:
                return rules.still_allowed(db, who["member_id"], machine_id, project)
        status, headers = head
        return StreamingResponse(pieces(), status_code=status,
                                 headers={**headers, "Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    async def first_answer(request, waiting):
        for _ in range(FIRST_ANSWER_SECONDS):
            try:
                return await asyncio.wait_for(asyncio.shield(waiting.head), 1)
            except asyncio.TimeoutError:
                if await request.is_disconnected():
                    return None
        return None

    return forget_member
