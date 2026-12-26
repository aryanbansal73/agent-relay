"""Team sessions: who may ask which machine, and the permission a request carries there (relay.team_sessions)."""
import base64
import json
import socket
import threading
import time
from contextlib import contextmanager

import httpx
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi.testclient import TestClient

from relay import team, team_sessions as rules
from relay.api import create_app
from test_dashboard import HOST, b64d
from test_team import add, boss, hub  # noqa: F401  (fixture)

P = "/v1/team-sessions"
SEAT = {"id": "claude_team", "name": "Claude team seat", "driver": "claudeAgent", "kind": "seat"}


class Machine:
    """A Relay Code server that joined as one member's machine."""

    def __init__(self, person, name="build", environment="env-1"):
        self.http = person.client
        code = person.post(P + "/codes").json()["code"]
        joined = join(person.client, code, environment, name)
        assert joined.status_code == 200, joined.text
        self.view = joined.json()
        self.id, self.auth = self.view["machine_id"], {"Authorization": f"Bearer {self.view['token']}"}

    def call(self, method, path, **kwargs):
        return bare(self.http).request(method, P + path, headers=self.auth, **kwargs)

    def me(self):
        return self.call("GET", "/me").json()

    def share(self, project="web", level="work", max_sessions=2, accounts=(SEAT,)):
        return self.call("PUT", "/shares", json={"shares": [
            {"project": project, "level": level, "max_sessions": max_sessions, "accounts": list(accounts)}]})

    def says(self, thread="t1", member="owner", state="working", project="web", **extra):
        return self.call("POST", "/report", json={"sessions": [{
            "thread_id": thread, "project": project, "member_id": member, "title": "Fix the login", "state": state,
            "started": 1.0, **extra}]})


def bare(client):
    """The same hub without the browser's cookies and Origin."""
    return TestClient(client.app, base_url=HOST)


def join(client, code, environment, name):
    return bare(client).post(P + "/join", json={"code": code, "environment_id": environment, "name": name})


def permission(app, who, machine, project="web", digest="d"):
    signer = Signer(app)
    with app.state.hub.store._transaction() as db:
        return signer.read(rules.permission(db, signer.signer, 50.0, app.state.clock.now, team.member(db, who.id),
                                            machine.id, project, digest))


class Signer:
    def __init__(self, app):
        self.signer = rules.Signer(app.state.path.parent / "session-signing.pem")

    def read(self, signed):
        if signed is None:
            return None
        payload, signature = signed.split(".")
        Ed25519PublicKey.from_public_bytes(b64d(self.signer.public)).verify(
            b64d(signature), b"relay-team-permission." + payload.encode())
        return json.loads(b64d(payload))


def test_a_code_joins_one_machine_once(hub):
    ana = add(hub, "Ana")
    code = ana.post(P + "/codes").json()["code"]
    assert join(ana.client, code, "env-1", "laptop").status_code == 200
    assert join(ana.client, code, "env-2", "other").status_code == 409  # used
    late = ana.post(P + "/codes").json()["code"]
    hub.state.clock.now += rules.CODE_SECONDS + 1
    assert join(ana.client, late, "env-2", "other").status_code == 409


def test_joining_shares_nothing(hub):
    owner = boss(hub)
    machine = Machine(owner)
    assert machine.me()["shares"] == [] and machine.me()["machines"] == []


def test_a_machine_token_opens_nothing_else_on_the_hub(hub):
    machine = Machine(boss(hub))
    for path in ("/v1/team", "/v1/dashboard/tasks", P):
        assert bare(machine.http).get(path, headers=machine.auth).status_code == 403
    assert bare(machine.http).get(P + "/me", headers={"Authorization": "Bearer rs1:nope:nope"}).status_code == 401


def test_each_role_gets_what_the_design_says(hub):
    owner = boss(hub)
    machine = Machine(owner)
    machine.share()
    viewer, member = add(hub, "Vi", role="viewer"), add(hub, "Mo")
    maintainer, outsider = add(hub, "Max", role="maintainer", projects=()), add(hub, "Out", projects=("other",))
    got = {name: permission(hub, who, machine) for name, who in
           {"viewer": viewer, "member": member, "maintainer": maintainer, "owner": owner, "outsider": outsider}.items()}
    assert (got["viewer"]["level"], got["viewer"]["answers"]) == ("look", False)
    assert (got["member"]["level"], got["member"]["answers"]) == ("work", False)
    assert (got["maintainer"]["level"], got["maintainer"]["answers"]) == ("work", True)
    assert (got["owner"]["level"], got["owner"]["answers"]) == ("work", True)  # and never "full"
    assert got["outsider"] is None
    assert got["member"]["person"]["name"] == "Mo" and got["member"]["accounts"] == ["claude_team"]


def test_the_owner_of_the_machine_can_hold_everyone_to_look(hub):
    machine = Machine(boss(hub))
    machine.share(level="look")
    assert permission(hub, add(hub, "Mo"), machine)["level"] == "look"


def test_nobody_shares_with_a_project_they_cannot_work_in(hub):
    viewer = Machine(add(hub, "Vi", role="viewer"))
    assert viewer.share().status_code == 403
    member = Machine(add(hub, "Mo"), environment="env-2")
    assert member.share(project="secret").status_code == 403
    assert member.share().status_code == 200


def test_a_personal_plan_cannot_be_shared(hub):
    machine = Machine(boss(hub))
    assert machine.share(accounts=[dict(SEAT, kind="personal")]).status_code == 422


def test_unsharing_and_losing_access_end_the_permission_at_once(hub):
    owner = boss(hub)
    machine, mo = Machine(owner), add(hub, "Mo")
    machine.share()
    assert permission(hub, mo, machine)
    owner.put(f"/v1/projects/web/access/{mo.id}", json={"role": None})
    assert permission(hub, mo, machine) is None
    owner.put(f"/v1/projects/web/access/{mo.id}", json={"role": "member"})
    assert machine.call("PUT", "/shares", json={"shares": []}).status_code == 200
    assert permission(hub, mo, machine) is None


def test_removing_a_person_disconnects_their_machine_and_can_stop_their_sessions(hub):
    owner = boss(hub)
    build, mo = Machine(owner), add(hub, "Mo")
    laptop = Machine(mo, "laptop", "env-2")
    build.share()
    laptop.share()
    assert build.says(member=mo.id).status_code == 200
    assert owner.delete(f"/v1/team/members/{mo.id}", params={"stop_sessions": True}).status_code == 200
    assert laptop.call("GET", "/me").status_code == 401
    assert all(m["machine_id"] != laptop.id for m in build.me()["machines"])
    with hub.state.dashboard.read() as db:
        order = Signer(hub).read(rules.stop_order(db, Signer(hub).signer, 5.0, build.id))
    assert order["sessions"] == ["t1"] and order["kind"] == "stop" and order["machine"] == build.id
    build.says(member=mo.id, state="stopped")
    with hub.state.dashboard.read() as db:
        assert rules.stop_order(db, Signer(hub).signer, 5.0, build.id) is None


def test_the_session_list_follows_project_access(hub):
    owner = boss(hub)
    machine = Machine(owner)
    machine.share()
    viewer, outsider = add(hub, "Vi", role="viewer"), add(hub, "Out", projects=("other",))
    machine.says()
    assert [s["title"] for s in viewer.get(P).json()["sessions"]] == ["Fix the login"]
    assert outsider.get(P).json()["sessions"] == [] and outsider.get(P).json()["machines"] == []
    assert viewer.post(f"{P}/machines/{machine.id}/sessions/t1/stop").status_code == 403
    assert outsider.post(f"{P}/machines/{machine.id}/sessions/t1/stop").status_code == 404
    assert owner.post(f"{P}/machines/{machine.id}/sessions/t1/stop").status_code == 200


def test_budgets_and_pause_hold_new_work_but_not_watching(hub):
    owner = boss(hub)
    machine, mo = Machine(owner), add(hub, "Mo")
    machine.share()
    assert permission(hub, mo, machine)["hold"] is None
    owner.patch(f"/v1/team/members/{mo.id}", json={"daily_usd": 2})
    machine.says(member=mo.id, cost_usd=1.5)
    assert permission(hub, mo, machine)["hold"] is None
    machine.says(member=mo.id, cost_usd=2.5)  # the total so far, not another 2.5
    assert "daily budget" in permission(hub, mo, machine)["hold"]
    assert [m["spent_today"] for m in owner.get("/v1/team").json()["members"] if m["member_id"] == mo.id] == [2.5]
    assert permission(hub, owner, machine)["hold"] is None
    owner.post("/v1/control/pause", json={"paused": True})
    assert "paused" in permission(hub, owner, machine)["hold"]


def test_a_machine_speaks_only_for_its_own_sessions(hub):
    owner = boss(hub)
    machine, mo = Machine(owner), add(hub, "Mo")
    machine.share()
    machine.says(member=mo.id)
    assert machine.says(member="owner").status_code == 409  # a session keeps its person
    assert machine.says("t2", member="nobody").status_code == 409


# The way through, over real connections

@contextmanager
def running(app):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="error", timeout_graceful_shutdown=1))
    thread = threading.Thread(target=server.run)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(10)


class Connected:
    """Reads the machine's inbox and answers each request with `reply(line)`: (status, chunks)."""

    def __init__(self, base, machine, reply):
        self.base, self.machine, self.reply, self.lines = base, machine, reply, []
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
        assert self.ready.wait(5)

    def run(self):
        with httpx.Client(base_url=self.base, headers=self.machine.auth, timeout=20) as http:
            with http.stream("GET", P + "/inbox") as inbox:
                for text in inbox.iter_lines():
                    line = json.loads(text)
                    self.lines.append(line)
                    if line["t"] == "hello":
                        self.ready.set()
                    if line["t"] == "request":
                        threading.Thread(target=self.answer, args=(line,), daemon=True).start()

    def answer(self, line):
        status, chunks = self.reply(line)
        head = {"status": status, "headers": {"content-type": "text/plain", "set-cookie": "no"}}
        try:
            httpx.post(f"{self.base}{P}/answers/{line['id']}", content=iter(chunks), timeout=20,
                       headers={**self.machine.auth, "X-Answer": json.dumps(head)})
        except httpx.HTTPError:
            pass


@pytest.fixture
def live(tmp_path):
    app = create_app(tmp_path / "hub.sqlite", "owner", "worker")
    app.state.clock, app.state.path = time.time, tmp_path / "hub.sqlite"
    return app


def test_a_request_reaches_the_machine_with_a_permission_for_exactly_it(live):
    owner = boss(live)
    build, mo = Machine(owner), add(live, "Mo")
    laptop = Machine(mo, "laptop", "env-2")
    build.share()
    with running(live) as base:
        ask = lambda path, method="POST", **kw: httpx.request(  # noqa: E731
            method, f"{base}{P}/machines/{build.id}/web/{path}", headers={**laptop.auth, "Cookie": "a=b", "X-Other": "1"},
            timeout=20, **kw)
        assert ask("mcp", content=b"{}").status_code == 503  # not connected
        there = Connected(base, build, lambda line: (200, [b"one ", b"two"]))
        answer = ask("mcp?x=1", content=b'{"a":1}')
        assert (answer.status_code, answer.text) == (200, "one two") and "set-cookie" not in answer.headers
        [line] = [x for x in there.lines if x["t"] == "request"]
        assert base64.b64decode(line["body"]) == b'{"a":1}' and set(line["headers"]) <= {"accept"}
        read = Signer(live).read(line["permission"])
        assert read["request"] == rules.request_digest("POST", "/mcp?x=1", b'{"a":1}') and read["project"] == "web"
        assert ask("api/anything", content=b"").status_code == 404
        assert ask("mcp", content=b"x" * 4_000_001).status_code == 413
        assert httpx.post(f"{base}{P}/machines/{build.id}/other/mcp", headers=laptop.auth).status_code == 404


def test_an_open_stream_ends_when_access_ends(live, monkeypatch):
    monkeypatch.setattr("relay.team_sessions_api.RECHECK_SECONDS", 0.2)
    owner = boss(live)
    build, mo = Machine(owner), add(live, "Mo")
    laptop = Machine(mo, "laptop", "env-2")
    build.share()

    def forever(line):
        def chunks():
            while True:
                yield b"."
                time.sleep(0.05)
        return 200, chunks()
    with running(live) as base:
        there = Connected(base, build, forever)
        with httpx.stream("GET", f"{base}{P}/machines/{build.id}/web/api/links/thread/stream?thread=t",
                          headers=laptop.auth, timeout=20) as stream:
            pieces = stream.iter_bytes()
            assert next(pieces)
            httpx.put(f"{base}/v1/projects/web/access/{mo.id}", json={"role": None}, headers={"Authorization": "Bearer owner"})
            deadline = time.monotonic() + 5
            for _ in pieces:
                assert time.monotonic() < deadline, "the stream went on"
        time.sleep(0.3)
        assert any(x["t"] == "cancel" for x in there.lines)


def test_an_answer_cut_short_does_not_look_complete(live):
    owner = boss(live)
    build = Machine(owner)
    build.share()

    def broken(line):
        def chunks():
            yield b"half"
            raise httpx.ReadError("gone")
        return 200, chunks()
    with running(live) as base:
        Connected(base, build, broken)
        with pytest.raises(httpx.HTTPError):
            httpx.post(f"{base}{P}/machines/{build.id}/web/mcp", headers=build.auth, timeout=10)


def test_disconnecting_a_machine_delivers_the_stop_first(live):
    owner = boss(live)
    build = Machine(owner)
    build.share()
    build.says()
    with running(live) as base:
        there = Connected(base, build, lambda line: (200, []))
        gone = httpx.delete(f"{base}{P}/machines/{build.id}", params={"stop": True}, headers={"Authorization": "Bearer owner"})
        assert gone.status_code == 200
        there.thread.join(5)
        kinds = [x["t"] for x in there.lines]
        assert kinds.index("stop") < kinds.index("bye")
        stop = next(x for x in there.lines if x["t"] == "stop")
        assert Signer(live).read(stop["permission"])["sessions"] == ["t1"]
