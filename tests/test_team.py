"""Members, roles, the device pool, the board, shared context and budgets (relay.team, relay.access)."""
import asyncio
import copy
import json
import sqlite3
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from relay import access, db as dbs
from relay.api import create_app, worker_token_for
from relay.passkeys import challenge_for
from test_dashboard import HOST, ORIGIN, RP_ID, TASK, Authenticator, Clock, b64d, bearer, login, same_origin
from test_live import Connected, frames

STANDARD = dict(TASK, project="web", classification="standard", allowed_adapters=["claude-code"])
RESTRICTED = dict(STANDARD, classification="restricted")


@pytest.fixture
def hub(tmp_path):
    clock = Clock()
    app = create_app(tmp_path / "hub.sqlite", "owner", "worker", clock=clock, rp_id=RP_ID, origin=ORIGIN)
    app.state.clock, app.state.path = clock, tmp_path / "hub.sqlite"
    return app


class Person:
    """A member with a browser session."""

    def __init__(self, app, client, csrf):
        self.app, self.client = app, client
        client.headers.update(same_origin(csrf))
        self.id = client.get("/v1/team").json()["me"]["member_id"]

    def __getattr__(self, verb):
        return getattr(self.client, verb)

    def submit(self, task=STANDARD, key="k", **params):
        return self.post("/v1/tasks", json=task, params=params, headers={"Idempotency-Key": key})

    def read(self, task_id):
        return self.get(f"/v1/tasks/{task_id}/plan").json()

    def decide(self, read, decision="approve"):
        return self.post(f"/v1/tasks/{read['task_id']}/decisions", json={"digest": read["digest"], "decision": decision})

    def passkey(self, seed):
        key = Authenticator()
        key.cred_id = f"credential-{seed}-0123456789abcdef".encode()
        begun = self.post("/v1/passkeys/register/begin").json()
        assert self.post("/v1/passkeys/register/finish", json=key.attest(begun["challenge"])).status_code == 200
        return key


def boss(app):
    return Person(app, *login(app))


def add(app, name, role="member", projects=("web",)):
    made = bearer(app).post("/v1/team/invites", json={"name": name, "role": role, "projects": list(projects)}).json()
    client = TestClient(app, base_url=HOST)
    joined = client.post("/dashboard/join", json={"code": made["url"].split("#")[1]}, headers={"Origin": HOST})
    assert joined.status_code == 200, joined.text
    return Person(app, client, joined.json()["csrf_token"])


def beat(app, worker_id, alias="team", projects=("web",), sandbox="container", egress="provider_only"):
    body = {"schema_version": 1, "worker_id": worker_id, "os": "linux", "sandbox": sandbox,
            "sent_at": datetime.fromtimestamp(app.state.clock.now, timezone.utc).isoformat(),
            "slots": {"total": 4, "busy": 0}, "tools": ["git", "python"], "projects": list(projects),
            "adapters": [{"adapter": "claude-code", "version": "1", "account_alias": alias, "state": "ready", "egress": egress}]}
    response = worker(app, worker_id).post("/v1/workers/heartbeat", json=body)
    assert response.status_code == 200, response.text


def worker(app, worker_id):
    return TestClient(app, base_url=HOST, headers={"Authorization": f"Bearer {worker_token_for('worker', worker_id)}"})


def lease(app, worker_id):
    beat(app, worker_id)
    return worker(app, worker_id).post("/v1/leases/claim", json={"worker_id": worker_id}).json()


def give(app, worker_id, person):
    """Make a machine a member's, as pairing it does."""
    with app.state.hub.store._transaction() as db:
        db.execute("INSERT INTO pool (worker_id, owner_id) VALUES (?, ?)", (worker_id, person.id))


def share(person, worker_id, org=True, **extra):
    assert person.put(f"/v1/pool/{worker_id}", json={"shared": True, **extra}).status_code == 200
    if org:
        assert person.put(f"/v1/pool/{worker_id}/accounts/claude-code",
                          json={"account_alias": "team", "kind": "org"}).status_code == 200


def finish(app, held, patch="diff"):
    wid = held["plan"]["worker_id"]
    client, lid = worker(app, wid), held["lease_id"]
    digest = client.post(f"/v1/leases/{lid}/artifacts", json={"kind": "patch", "content": patch}).json()["digest"]
    event = {"schema_version": 1, "lease_id": lid, "attempt_id": held["attempt_id"], "seq": 1, "type": "result",
             "sent_at": datetime.fromtimestamp(app.state.clock.now, timezone.utc).isoformat(),
             "usage": {"source": "unknown"},
             "result": {"outcome": "patch", "handoff_id": "none", "patch_digest": digest}}
    response = client.post(f"/v1/leases/{lid}/events", json=event)
    assert response.status_code == 200, response.text


# Joining and signing in

def test_an_invite_works_once_and_shows_only_the_projects_it_names(hub):
    owner = bearer(hub)
    owner.post("/v1/tasks", json=dict(STANDARD, project="secret-plans"), headers={"Idempotency-Key": "a"})
    owner.post("/v1/tasks", json=STANDARD, headers={"Idempotency-Key": "b"})
    made = owner.post("/v1/team/invites", json={"name": "Asha", "projects": ["web"]}).json()
    code = made["url"].split("/dashboard/join#")[1]
    client = TestClient(hub, base_url=HOST)
    assert client.post("/dashboard/join", json={"code": code}).status_code == 403  # no Origin: not a page of ours
    assert client.post("/dashboard/join", json={"code": code}, headers={"Origin": "http://evil.example"}).status_code == 403
    csrf = client.post("/dashboard/join", json={"code": code}, headers={"Origin": HOST}).json()["csrf_token"]
    asha = Person(hub, client, csrf)
    assert TestClient(hub, base_url=HOST).post("/dashboard/join", json={"code": code}, headers={"Origin": HOST}).status_code == 403
    assert [t["task"]["project"] for t in asha.get("/v1/dashboard/tasks").json()] == ["web"]
    assert [p["project"] for p in asha.get("/v1/projects").json()] == ["web"]
    assert code not in dbs.connect(hub.state.path).execute("SELECT code_hash FROM invites").fetchone()[0]


def test_an_invite_expires_and_dies_with_its_makers_role(hub):
    late = bearer(hub).post("/v1/team/invites", json={"name": "Late"}).json()["url"].split("#")[1]
    hub.state.clock.now += 8 * 24 * 3600
    lead = add(hub, "Lead", "maintainer")
    assert lead.post("/v1/team/invites", json={"name": "Boss", "role": "maintainer"}).status_code == 403
    code = lead.post("/v1/team/invites", json={"name": "New", "role": "member"}).json()["url"].split("#")[1]
    bearer(hub).patch(f"/v1/team/members/{lead.id}", json={"role": "viewer"})
    for dead in (late, code):
        assert TestClient(hub, base_url=HOST).post("/dashboard/join", json={"code": dead}, headers={"Origin": HOST}).status_code == 403


def test_passkey_sign_in_names_the_member_and_is_single_use(hub):
    asha = add(hub, "Asha")
    key = asha.passkey("asha")
    client = TestClient(hub, base_url=HOST, headers={"Origin": HOST})
    begun = client.post("/dashboard/signin/begin").json()
    assert set(begun) == {"challenge", "rp_id", "timeout"}  # nobody's name or credential is revealed
    body = {"challenge": begun["challenge"], **key.assert_(b64d(begun["challenge"]))}
    assert client.post("/dashboard/signin/finish", json=body).status_code == 200
    assert client.get("/dashboard/session").json()["member"]["member_id"] == asha.id
    assert client.post("/dashboard/signin/finish", json=body).status_code == 403
    bearer(hub).delete(f"/v1/team/members/{asha.id}")
    begun = client.post("/dashboard/signin/begin").json()
    body = {"challenge": begun["challenge"], **key.assert_(b64d(begun["challenge"]))}
    assert client.post("/dashboard/signin/finish", json=body).status_code == 403
    assert client.get("/v1/dashboard/tasks").status_code == 403


def test_a_passkey_challenge_belongs_to_the_member_who_asked(hub):
    asha, ben = add(hub, "Asha"), add(hub, "Ben")
    begun = asha.post("/v1/passkeys/register/begin").json()
    assert ben.post("/v1/passkeys/register/finish", json=Authenticator().attest(begun["challenge"])).status_code == 403


# Roles

def test_every_route_is_listed_or_owner_only(hub):
    """A route added later without an entry in relay.access stays closed to everyone but owners."""
    lead = add(hub, "Lead", "maintainer")
    guarded = {(method, r.path) for r in hub.routes if getattr(r, "dependencies", None) for method in r.methods}
    assert set(access.ROUTES) <= guarded  # no entry for a route that does not exist
    for method, path in guarded - set(access.ROUTES):
        for name in ("task_id", "policy_id", "project", "handoff_id", "member_id", "message_id"):
            path = path.replace("{" + name + "}", "x")
        # 401: only a machine's own token opens it, and nobody's sign-in is one
        assert lead.request(method, path, json={}).status_code in (401, 403), (method, path)


def test_viewers_only_look(hub):
    viewer = add(hub, "Vik", "viewer")
    made = bearer(hub).post("/v1/tasks", json=STANDARD, params={"inbox": True}, headers={"Idempotency-Key": "a"}).json()
    assert viewer.read(made["task_id"])["board"]["stage"] == "inbox"
    for method, path in access.ROUTES:
        lowest, _ = access.ROUTES[method, path]
        if lowest != "viewer":
            url = path.replace("{task_id}", made["task_id"]).replace("{project}", "web")
            assert viewer.request(method, url, json={}).status_code == 403, (method, path)


def test_removing_a_member_ends_their_access_and_frees_their_tasks(hub):
    asha = add(hub, "Asha")
    beat(hub, "asha-laptop")
    give(hub, "asha-laptop", asha)
    share(asha, "asha-laptop")
    task = asha.submit().json()
    assert bearer(hub).delete(f"/v1/team/members/{asha.id}").status_code == 200
    assert asha.get("/v1/dashboard/tasks").status_code == 403
    read = bearer(hub).get(f"/v1/tasks/{task['task_id']}/plan").json()
    assert read["board"]["claimed_by"] is None and read["plan"]["worker_id"] is None
    assert not bearer(hub).get("/v1/pool").json()[0]["shared"]
    assert bearer(hub).delete("/v1/team/members/owner").status_code == 409


def test_restricted_work_needs_explicit_access(hub):
    bearer(hub).put("/v1/projects/web/settings", json={"visibility": "org"})
    asha, ben = add(hub, "Asha", projects=()), add(hub, "Ben")
    secret = bearer(hub).post("/v1/tasks", json=RESTRICTED, headers={"Idempotency-Key": "r"}).json()["task_id"]
    plain = bearer(hub).post("/v1/tasks", json=STANDARD, headers={"Idempotency-Key": "s"}).json()["task_id"]
    assert {t["task_id"] for t in asha.get("/v1/dashboard/tasks").json()} == {plain}
    assert {t["task_id"] for t in ben.get("/v1/dashboard/tasks").json()} == {plain, secret}
    assert asha.get(f"/v1/tasks/{secret}/plan").status_code == 404
    assert asha.get(f"/v1/tasks/{secret}/plan").json() == asha.get(f"/v1/tasks/{'0' * 32}/plan").json()
    assert secret not in asha.get("/v1/approvals").text and secret not in asha.get("/v1/mobile/feed").text
    assert asha.submit(RESTRICTED).status_code == 403


def test_the_stream_is_filtered_and_ends_with_membership(hub):
    asha = add(hub, "Asha")
    live = hub.state.live
    live.poll, live.min_gap = 0.05, 0

    async def run():
        stream = live.events(Connected(), lifetime=10, member_id=asha.id)
        await stream.__anext__()
        await asyncio.to_thread(bearer(hub).post, "/v1/tasks", json=dict(STANDARD, project="other"), headers={"Idempotency-Key": "x"})
        shown = await asyncio.to_thread(bearer(hub).post, "/v1/tasks", json=STANDARD, headers={"Idempotency-Key": "y"})
        frame = await asyncio.wait_for(stream.__anext__(), 3)
        await asyncio.to_thread(bearer(hub).delete, f"/v1/team/members/{asha.id}")
        rest = [f async for f in stream]
        return shown.json()["task_id"], frame, rest

    shown, frame, rest = asyncio.run(run())
    assert frames(frame)[0][1]["task_id"] == shown and "x" not in rest


# Consent and accounts

def test_a_device_runs_other_peoples_work_only_while_it_is_shared(hub):
    asha, ben = add(hub, "Asha"), add(hub, "Ben")
    beat(hub, "asha-laptop")
    give(hub, "asha-laptop", asha)
    mine = asha.submit(key="mine").json()
    assert mine["plan"]["worker_id"] == "asha-laptop"  # her own machine always takes her own work
    theirs = ben.submit(key="theirs").json()
    assert theirs["plan"]["worker_id"] is None and "asha-laptop" not in json.dumps(ben.get("/v1/pool").json())
    share(asha, "asha-laptop")
    theirs = ben.read(theirs["task_id"])
    assert theirs["plan"]["worker_id"] == "asha-laptop"
    ben.decide(theirs)
    asha.put("/v1/pool/asha-laptop", json={"shared": False})
    assert lease(hub, "asha-laptop") is None
    assert ben.read(theirs["task_id"])["plan"]["worker_id"] is None


def test_nobody_else_can_share_a_device_but_a_maintainer_can_pull_it_out(hub):
    asha, lead = add(hub, "Asha"), add(hub, "Lead", "maintainer")
    beat(hub, "asha-laptop")
    give(hub, "asha-laptop", asha)
    for other in (lead, boss(hub)):
        assert other.put("/v1/pool/asha-laptop", json={"shared": True}).status_code == 403
        assert other.put("/v1/pool/asha-laptop/accounts/claude-code", json={"account_alias": "team", "kind": "org"}).status_code == 403
    share(asha, "asha-laptop")
    assert lead.put("/v1/pool/asha-laptop", json={"shared": False}).json()["shared"] is False


def test_a_personal_account_runs_only_its_owners_tasks(hub):
    asha, ben = add(hub, "Asha"), add(hub, "Ben")
    beat(hub, "asha-laptop")
    give(hub, "asha-laptop", asha)
    share(asha, "asha-laptop", org=False)
    task = ben.submit().json()
    assert task["plan"]["worker_id"] is None and "personal accounts" in task["plan"]["reason"]
    share(asha, "asha-laptop")
    task = ben.read(task["task_id"])
    assert task["plan"]["worker_id"] == "asha-laptop"
    ben.decide(task)
    # She signs that CLI in to another account: the earlier declaration no longer covers it.
    beat(hub, "asha-laptop", alias="asha-personal")
    assert worker(hub, "asha-laptop").post("/v1/leases/claim", json={"worker_id": "asha-laptop"}).json() is None


@pytest.mark.parametrize("beat_with, share_with, why", [
    ({"sandbox": "none"}, {}, "no sandbox"),
    ({}, {"projects": ["other"]}, "not shared with web"),
    ({}, {"daily_tasks": 0}, "daily limit"),
])
def test_what_a_shared_device_refuses(hub, beat_with, share_with, why):
    asha, ben = add(hub, "Asha"), add(hub, "Ben")
    beat(hub, "asha-laptop", **beat_with)
    give(hub, "asha-laptop", asha)
    share(asha, "asha-laptop", **share_with)
    assert why in ben.submit().json()["plan"]["reason"]


def test_work_never_reaches_a_device_whose_owner_may_not_see_it(hub):
    asha, ben = add(hub, "Asha", projects=()), add(hub, "Ben")
    beat(hub, "asha-laptop")
    give(hub, "asha-laptop", asha)
    share(asha, "asha-laptop")
    assert "without access" in ben.submit().json()["plan"]["reason"]


def test_a_member_cannot_take_over_a_machine_name(hub):
    hub.state.hub.worker_url = "https://hub:8766"
    asha, ben = add(hub, "Asha"), add(hub, "Ben")
    beat(hub, "the-owners-box")
    assert asha.post("/v1/devices/pairing-codes", json={"worker_id": "the-owners-box"}).status_code == 409
    assert asha.post("/v1/devices/pairing-codes", json={"worker_id": "asha-laptop"}).status_code == 200
    assert ben.post("/v1/devices/pairing-codes", json={"worker_id": "asha-laptop"}).status_code == 409


# The board

def test_inbox_claim_and_handoff(hub):
    asha, ben = add(hub, "Asha"), add(hub, "Ben")
    beat(hub, "org-box")
    share(boss(hub), "org-box")
    task_id = bearer(hub).post("/v1/tasks", json=STANDARD, params={"inbox": True}, headers={"Idempotency-Key": "a"}).json()["task_id"]
    assert asha.decide(asha.read(task_id)).status_code == 403
    claimed = asha.post(f"/v1/tasks/{task_id}/claim").json()
    assert claimed["board"]["stage"] == "planned" and claimed["board"]["claimed_by"] == asha.id
    taken = ben.post(f"/v1/tasks/{task_id}/claim")
    assert taken.status_code == 409 and "@asha" in taken.json()["detail"]
    assert ben.decide(claimed).status_code == 403
    assert asha.decide(claimed).json()["approved_by"] == asha.id
    assert ben.post(f"/v1/tasks/{task_id}/handoff", json={"to": ben.id, "note": "mine now"}).status_code == 403
    given = asha.post(f"/v1/tasks/{task_id}/handoff", json={"to": ben.id, "note": "The bug is in the tokenizer"}).json()
    assert given["board"]["claimed_by"] == ben.id
    assert given["status"] == "awaiting_approval" and given["digest"] != claimed["digest"]  # Asha's approval is gone
    assert given["plan"]["context"][0]["text"] == "The bug is in the tokenizer"
    assert [n["kind"] for n in ben.get("/v1/notifications").json()] == ["handoff"]
    assert asha.decide(given).status_code == 403


def test_a_running_task_cannot_change_hands(hub):
    asha, ben = add(hub, "Asha"), add(hub, "Ben")
    beat(hub, "asha-laptop")
    give(hub, "asha-laptop", asha)
    task = asha.submit().json()
    asha.decide(task)
    assert lease(hub, "asha-laptop")["task_id"] == task["task_id"]
    refused = asha.post(f"/v1/tasks/{task['task_id']}/handoff", json={"to": ben.id, "note": "yours"})
    assert refused.status_code == 409 and "working on this" in refused.json()["detail"]


def test_changing_the_suggested_worker_needs_a_new_approval(hub):
    beat(hub, "box-a"), beat(hub, "box-b")
    me = boss(hub)
    task = me.submit().json()
    assert task["plan"]["worker_id"] == "box-a"
    me.decide(task)
    task = me.read(task["task_id"])
    pairs = me.get(f"/v1/tasks/{task['task_id']}/workers").json()["pairs"]
    assert {p["worker_id"] for p in pairs} == {"box-a", "box-b"}
    body = {"worker_id": "box-b", "adapter": "claude-code", "digest": task["digest"]}
    moved = me.post(f"/v1/tasks/{task['task_id']}/worker", json=body).json()
    assert moved["plan"]["worker_id"] == "box-b" and moved["status"] == "awaiting_approval" and moved["approved_by"] is None
    assert me.post(f"/v1/tasks/{task['task_id']}/worker", json=dict(body, worker_id="nowhere", digest=moved["digest"])).status_code == 409


def test_review_accept_shares_the_note_and_changes_open_a_follow_up(hub):
    asha, ben, lead = add(hub, "Asha"), add(hub, "Ben"), add(hub, "Lead", "maintainer")
    beat(hub, "asha-laptop")
    give(hub, "asha-laptop", asha)
    ids = []
    for key in ("one", "two"):
        task = asha.submit(key=key).json()
        asha.decide(task)
        finish(hub, lease(hub, "asha-laptop"))
        ids.append(task["task_id"])
    assert asha.put(f"/v1/tasks/{ids[0]}/reviewer", json={"member_id": ben.id}).status_code == 200
    assert asha.post(f"/v1/tasks/{ids[0]}/review", json={"outcome": "accepted"}).status_code == 403  # Ben reviews it
    note = "Tokenizer now keeps trailing commas"
    done = ben.post(f"/v1/tasks/{ids[0]}/review", json={"outcome": "accepted", "note": note}).json()
    assert done["board"]["stage"] == "done"
    assert [e["body"] for e in asha.get("/v1/projects/web/context").json()] == [note]
    assert ben.post(f"/v1/tasks/{ids[0]}/review", json={"outcome": "accepted"}).status_code == 409
    assert lead.post(f"/v1/tasks/{ids[1]}/review", json={"outcome": "changes"}).status_code == 422
    back = lead.post(f"/v1/tasks/{ids[1]}/review", json={"outcome": "changes", "note": "Add a test"}).json()
    follow = asha.read(back["board"]["follow_up"])
    assert follow["board"]["claimed_by"] == asha.id and "Add a test" in follow["task"]["objective"]
    assert follow["plan"]["context"][0]["text"] == note  # the next agent starts from what was accepted
    assert {"accepted", "changes"} <= {n["kind"] for n in asha.get("/v1/notifications").json()}
    history = asha.get("/v1/projects/web/history").json()
    assert {h["task_id"] for h in history} == set(ids) and history[0]["artifacts"][0]["kind"] == "patch"


def test_mentions_reach_only_people_who_may_see_the_task(hub):
    asha, outsider = add(hub, "Asha"), add(hub, "Ola", projects=())
    task = bearer(hub).post("/v1/tasks", json=STANDARD, headers={"Idempotency-Key": "a"}).json()["task_id"]
    boss(hub).post(f"/v1/tasks/{task}/comments", json={"body": "@asha @ola please look, mail me@asha.example"})
    assert [n["kind"] for n in asha.get("/v1/notifications").json()] == ["mention"]
    assert outsider.get("/v1/team").json()["unread"] == 0
    assert outsider.get(f"/v1/tasks/{task}/comments").status_code == 404
    seen = asha.get("/v1/notifications").json()[0]["id"]
    asha.post("/v1/notifications/read", json={"up_to": seen})
    assert asha.get("/v1/team").json()["unread"] == 0


# Approvals

def approve_with(app, key, request_id, decision="approve"):
    phone = TestClient(app, base_url=HOST)
    info = phone.get(f"/v1/approvals/{request_id}").json()
    signed = key.assert_(challenge_for(request_id, info["digest"], info["nonce"], decision))
    return info, phone.post(f"/v1/approvals/{request_id}", json={"nonce": info["nonce"], "decision": decision, **signed})


def test_restricted_tasks_need_a_project_maintainers_passkey(hub):
    asha, lead = add(hub, "Asha"), add(hub, "Lead", "maintainer")
    keys = asha.passkey("asha"), lead.passkey("lead")
    beat(hub, "asha-laptop")
    give(hub, "asha-laptop", asha)
    task = asha.submit(RESTRICTED).json()
    assert asha.decide(task).status_code == 403 and lead.decide(task).status_code == 403  # a session is not enough
    request_id = asha.post(f"/v1/tasks/{task['task_id']}/approval-requests").json()["request_id"]
    info, refused = approve_with(hub, keys[0], request_id)
    assert refused.status_code == 403 and len(info["credential_ids"]) == 1
    _, done = approve_with(hub, keys[1], request_id)
    assert done.status_code == 200 and asha.read(task["task_id"])["approved_by"] == lead.id


def test_a_second_approver_must_be_someone_else(hub):
    first, second = add(hub, "One", "maintainer"), add(hub, "Two", "maintainer")
    keys = first.passkey("one"), second.passkey("two")
    bearer(hub).put("/v1/projects/web/settings", json={"visibility": "private", "second_approver": True})
    beat(hub, "one-box")
    give(hub, "one-box", first)
    share(first, "one-box")
    task = first.submit(RESTRICTED).json()["task_id"]
    request_id = first.post(f"/v1/tasks/{task}/approval-requests").json()["request_id"]
    assert approve_with(hub, keys[0], request_id)[1].json()["status"] == "awaiting_approval"
    assert lease(hub, "one-box") is None
    assert approve_with(hub, keys[0], request_id)[1].status_code == 409
    assert approve_with(hub, keys[1], request_id)[1].json()["status"] == "queued"
    assert first.read(task)["approved_by"] == f"{first.id},{second.id}"


def test_neither_manual_mode_nor_a_policy_skips_the_second_approver(hub):
    owner = bearer(hub)
    owner.put("/v1/projects/web/settings", json={"visibility": "private", "second_approver": True})
    beat(hub, "box")
    manual = owner.post("/v1/tasks", json=dict(RESTRICTED, mode="manual"), headers={"Idempotency-Key": "m"}).json()
    assigned = owner.post(f"/v1/tasks/{manual['task_id']}/assign",
                          json={"worker_id": "box", "adapter": "claude-code", "digest": manual["digest"]}).json()
    assert assigned["status"] == "awaiting_approval" and assigned["board"]["approvals"] == ["owner"]
    policy = owner.post("/v1/policies", json={
        "project": "web", "allowed_adapters": ["claude-code"], "classifications": ["restricted"], "max_cost_usd": 10,
        "allowed_actions": STANDARD["allowed_actions"], "expires_at": "2099-01-01T00:00:00Z"}).json()
    owner.post(f"/v1/policies/{policy['policy_id']}/decisions", json={"digest": policy["digest"], "decision": "approve"})
    auto = owner.post("/v1/tasks", json=dict(RESTRICTED, mode="autonomous"), headers={"Idempotency-Key": "p"}).json()
    assert auto["status"] == "awaiting_approval"


# Shared context

def test_context_is_scoped_by_data_class_and_covered_by_the_digest(hub):
    asha, lead = add(hub, "Asha"), add(hub, "Lead", "maintainer")
    beat(hub, "box")
    me = boss(hub)
    share(me, "box")
    assert asha.post("/v1/projects/web/context", json={"kind": "decision", "body": "Use tabs"}).status_code == 403
    lead.post("/v1/projects/web/context", json={"kind": "decision", "body": "Use spaces"})
    hidden = lead.post("/v1/projects/web/context", json={"kind": "note", "body": "Key rotation is Friday", "classification": "restricted"}).json()
    lead.post("/v1/projects/other/context", json={"kind": "decision", "body": "Elsewhere"})
    plain, secret = me.submit(key="p").json(), me.submit(RESTRICTED, key="s").json()
    assert [e["text"] for e in plain["plan"]["context"]] == ["Use spaces"]
    assert [e["text"] for e in secret["plan"]["context"]] == ["Use spaces", "Key rotation is Friday"]
    me.decide(plain)
    lead.post("/v1/projects/web/context", json={"kind": "note", "body": "Later"})
    assert me.read(plain["task_id"])["status"] == "queued"  # a new note does not undo an approval
    lead.delete(f"/v1/projects/web/context/{hidden['entry_id']}")
    again = me.read(secret["task_id"])
    assert "Friday" not in json.dumps(again["plan"]) and again["digest"] != secret["digest"]
    held = lease(hub, "box")
    assert held["plan"]["context"] == plain["plan"]["context"]


# Budgets and audit

def test_a_members_daily_budget_holds_their_next_task(hub):
    asha = add(hub, "Asha")
    beat(hub, "box")
    share(boss(hub), "box")
    bearer(hub).patch(f"/v1/team/members/{asha.id}", json={"daily_usd": 4})
    for key in ("a", "b"):
        asha.decide(asha.submit(key=key).json())
    first = lease(hub, "box")
    assert first and lease(hub, "box") is None  # each reserves its 3 USD cap
    waiting = [t["waiting"] for t in asha.get("/v1/dashboard/tasks").json() if t["status"] == "queued"]
    assert "@asha would exceed their daily budget of $4.00" in waiting[0]
    assert asha.get("/v1/team").json()["members"][1]["spent_today"] == 3
    assert asha.patch(f"/v1/team/members/{asha.id}", json={"daily_usd": 400}).status_code == 403


def test_a_projects_budget_can_only_lower_the_hubs(hub):
    owner = bearer(hub)
    beat(hub, "box")
    owner.put("/v1/projects/web/settings", json={"visibility": "private", "daily_usd": 2})
    task = owner.post("/v1/tasks", json=STANDARD, headers={"Idempotency-Key": "a"}).json()
    owner.post(f"/v1/tasks/{task['task_id']}/decisions", json={"digest": task["digest"], "decision": "approve"})
    assert lease(hub, "box") is None
    assert "daily budget of $2.00" in owner.get(f"/v1/tasks/{task['task_id']}/plan").json()["waiting"]


def test_the_audit_log_cannot_be_rewritten_and_holds_no_text(hub):
    asha = add(hub, "Asha")
    asha.submit(dict(STANDARD, objective="A very private objective"))
    assert asha.get("/v1/team/audit").status_code == 403
    log = bearer(hub).get("/v1/team/audit").json()
    assert {"invite.create", "member.join", "task.create"} <= {line["action"] for line in log}
    assert "private objective" not in json.dumps(log)
    db = dbs.connect(hub.state.path)
    for statement in ("DELETE FROM audit", "UPDATE audit SET actor = 'x'"):
        with pytest.raises(Exception, match="append-only"):
            db.execute(statement)
        db.rollback()


def test_people_can_rename_themselves_but_keep_their_handle(hub):
    asha = add(hub, "Asha")
    renamed = asha.patch("/v1/team/me", json={"name": "Asha Rao"}).json()
    assert (renamed["name"], renamed["handle"], renamed["role"]) == ("Asha Rao", "asha", "member")
    assert asha.patch("/v1/team/me", json={"name": "x", "role": "owner"}).status_code == 422


def test_a_phone_cannot_change_the_team(hub):
    from test_phones import pair, phone
    handset = phone(hub, pair(hub)["token"])
    asha = add(hub, "Asha")
    assert handset.get("/v1/team").status_code == 200
    for method, path in (("POST", "/v1/team/invites"), ("PATCH", f"/v1/team/members/{asha.id}"), ("PUT", "/v1/pool/x"),
                         ("DELETE", f"/v1/team/members/{asha.id}"), ("PUT", "/v1/projects/web/settings")):
        assert handset.request(method, path, json={}).status_code == 403, path


# Someone working alone sees what they saw before

@pytest.mark.skipif(dbs.url() is not None, reason="old hubs are SQLite files")
def test_an_old_hub_upgrades_to_one_owner(tmp_path):
    from relay.sessions import dashboard_db_path
    path = tmp_path / "hub.sqlite"
    old = sqlite3.connect(dashboard_db_path(path))
    old.execute("CREATE TABLE sessions (token_hash TEXT PRIMARY KEY, csrf TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL)")
    old.execute("INSERT INTO sessions VALUES ('h', 'c', 1, 9e9)")
    old.commit(), old.close()
    app = create_app(path, "owner", "worker")
    task = bearer(app).post("/v1/tasks", json=copy.deepcopy(TASK), headers={"Idempotency-Key": "a"}).json()
    assert task["board"]["claimed_by"] == "owner" and task["plan"]["worker_id"] == "local-mock" and "context" not in task["plan"]
    assert app.state.dashboard.db._db.execute("SELECT member_id FROM sessions").fetchone()[0] == "owner"
    assert bearer(app).get("/v1/team").json()["unread"] == 0


def test_the_hub_answers_on_its_configured_origin_only(tmp_path):
    app = create_app(tmp_path / "hub.sqlite", "owner", "worker", rp_id="hub.example.ts.net", origin="https://hub.example.ts.net")
    assert TestClient(app, base_url="http://hub.example.ts.net").get("/dashboard/").status_code == 200
    assert TestClient(app, base_url="http://evil.example").get("/dashboard/").status_code == 400
    code = bearer(app).post("/v1/team/invites", json={"name": "Asha"}).json()["url"]
    assert code.startswith("https://hub.example.ts.net/dashboard/join#")
    client = TestClient(app, base_url="http://hub.example.ts.net")  # TLS ends at the proxy
    joined = client.post("/dashboard/join", json={"code": code.split("#")[1]}, headers={"Origin": "https://hub.example.ts.net"})
    assert joined.status_code == 200 and "secure" in joined.headers["set-cookie"].lower()
