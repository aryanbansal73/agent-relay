"""Subscriptions as shared accounts: balancing, limits across machines, slowing down and stops."""
import pytest

from relay import accounts
from relay.routing import iso
from test_fleet_api import B09, Hub, result

AUTO = dict(B09, mode="autonomous", classification="standard", allowed_adapters=["claude-code", "codex"])


class Fleet(Hub):
    def beat(self, worker_id="desktop-a", alias=None, adapters=("claude-code",), state=None, **quota):
        """One machine. `alias` names its subscription; None leaves it on an API key."""
        body = self.beat_body(worker_id, adapters, state, **quota)
        for entry in body["adapters"]:
            entry["egress"] = "provider_only"
            if alias:
                entry.update(account_alias=alias, login="subscription")
        response = self.worker.post("/v1/workers/heartbeat", json=body)
        assert response.status_code == 200, response.text
        return response.json()

    def policy(self, **changes):
        body = {"project": "b09-demo", "allowed_adapters": ["claude-code", "codex"], "classifications": ["standard"],
                "allowed_actions": B09["allowed_actions"], "max_cost_usd": 25, "expires_at": iso(self.clock() + 86400 * 5)}
        made = self.owner.post("/v1/policies", json=body | changes).json()
        answer = self.owner.post(f"/v1/policies/{made['policy_id']}/decisions",
                                 json={"digest": made["digest"], "decision": "approve"})
        assert answer.status_code == 200, answer.text

    def accounts(self):
        return {a["account_alias"] + "/" + a["adapter"]: a for a in self.owner.get("/v1/accounts").json()}

    def take(self, worker_id):
        response = self.claim(worker_id)
        assert response.status_code == 200, response.text
        return response.json()


@pytest.fixture
def hub(tmp_path):
    return Fleet(tmp_path / "hub.sqlite")


def where(task):
    return task["plan"]["worker_id"], task["plan"]["adapter"]


def test_tasks_spread_over_subscriptions_not_over_machines(hub):
    # Two machines share plan one; the third is on plan two.
    for worker_id, alias in (("m1", "plan-one"), ("m2", "plan-one"), ("m3", "plan-two")):
        hub.beat(worker_id, alias)
    got = [where(hub.submit(B09, f"t{i}"))[0] for i in range(4)]
    assert got == ["m1", "m3", "m2", "m3"]  # and plan one's share goes to both of its machines
    assert "least busy subscription" in hub.submit(B09, "t9")["plan"]["reason"]


def test_every_provider_gets_work_unless_a_profile_prefers_one(hub):
    hub.beat("m1", "claude-plan")
    hub.beat("m2", "chatgpt-plan", adapters=("codex",))
    assert [where(hub.submit(AUTO, f"t{i}"))[1] for i in range(4)] == ["claude-code", "codex"] * 2
    profile = {"prefer": ["claude-code"], "min_effort": None, "max_effort": None, "models": {}}
    assert hub.owner.put("/v1/routing/profiles/bugfix", json=profile).status_code == 200
    assert where(hub.submit(AUTO, "t9"))[1] == "claude-code"


def test_recent_use_breaks_a_tie_and_is_forgotten_after_the_window(hub):
    hub.beat("m1", "plan-one")
    hub.beat("m2", "plan-two")
    hub.submit_approved(B09, "a")
    lease = hub.take("m1")
    done = result()
    done["usage"] = {"source": "client_estimate", "input_tokens": 1000, "output_tokens": 50, "cost_usd": 0.1}
    assert hub.send(lease, "result", **done).status_code == 200
    assert hub.accounts()["plan-one/claude-code"]["tokens_5h"] == 1050
    assert where(hub.submit(B09, "b"))[0] == "m2"
    hub.approve(hub.submit(B09, "c"))
    hub.clock.now += accounts.WINDOW + 1
    hub.beat("m1", "plan-one")
    assert hub.accounts()["plan-one/claude-code"]["tokens_5h"] == 0


def test_a_limit_holds_the_account_on_every_machine_and_its_task_waits_for_the_reset(hub):
    for worker_id, alias in (("m1", "plan-one"), ("m2", "plan-one"), ("m3", "plan-two")):
        hub.beat(worker_id, alias)
    hub.policy()
    task = hub.submit(AUTO, "a")
    assert (task["status"], where(task)[0]) == ("queued", "m1")
    lease = hub.take("m1")
    reset = iso(hub.clock() + 7200)
    assert hub.fail(lease, "rate_limited", resets_at=reset).status_code == 200
    waits = hub.plan(task["task_id"])
    # Not to m2, which is on the same plan, and not to m3: a second account would get around the limit.
    assert where(waits)[0] is None and "rate limited until" in waits["plan"]["reason"]
    seen = hub.accounts()
    assert (seen["plan-one/claude-code"]["state"], seen["plan-one/claude-code"]["until"]) == ("limited", reset)
    assert seen["plan-one/claude-code"]["machines"] == ["m1", "m2"] and seen["plan-two/claude-code"]["state"] == "ok"
    assert hub.take("m3") is None
    fresh = hub.submit(AUTO, "b")  # new work may still use the account that has room
    assert where(fresh)[0] == "m3" and hub.take("m3")["task_id"] == fresh["task_id"]
    hub.clock.now += 7201
    for worker_id, alias in (("m1", "plan-one"), ("m3", "plan-two")):
        hub.beat(worker_id, alias)
    assert where(hub.plan(task["task_id"]))[0] == "m1" and hub.take("m1")["task_id"] == task["task_id"]


def test_waiting_tasks_leave_a_limited_account_only_for_another_provider(hub):
    hub.beat("m1", "plan-one")
    hub.policy()
    auto = hub.submit(AUTO, "auto")
    byhand = hub.submit_approved(B09, "hand")
    hub.beat("m2", "plan-two")
    hub.beat("m1", "plan-one", state={"claude-code": "rate_limited"},
             **{"claude-code": {"source": "adapter_observed", "resets_at": iso(hub.clock() + 600)}})
    assert where(hub.plan(auto["task_id"]))[0] == "m1"  # m2 is a second account with the same provider
    assert hub.take("m1") is None and hub.take("m2") is None
    hub.beat("m3", "chatgpt-plan", adapters=("codex",))
    assert where(hub.plan(auto["task_id"])) == ("m3", "codex")
    assert (hub.plan(byhand["task_id"])["status"], where(hub.plan(byhand["task_id"]))[0]) == ("queued", "m1")
    assert hub.claim("m1").json() is None
    hub.clock.now += 601
    hub.beat("m1", "plan-one")
    assert hub.take("m1")["task_id"] == byhand["task_id"]


def test_when_every_account_is_limited_a_policy_task_resumes_after_the_reset(hub):
    hub.beat("m1", "plan-one")
    hub.policy()
    task = hub.submit(AUTO, "a")
    hub.fail(hub.take("m1"), "rate_limited", resets_at=iso(hub.clock() + 600))
    waiting = hub.plan(task["task_id"])
    assert waiting["plan"]["worker_id"] is None and "rate limited until" in waiting["plan"]["reason"]
    hub.clock.now += 601
    hub.beat("m1", "plan-one")
    assert hub.plan(task["task_id"])["status"] == "queued"
    assert hub.take("m1")["task_id"] == task["task_id"]


def test_the_other_provider_takes_over_when_a_plan_runs_out(hub):
    hub.beat("m1", "claude-plan")
    hub.beat("m2", "chatgpt-plan", adapters=("codex",))
    hub.policy()
    task = hub.submit(AUTO, "a")
    assert where(task) == ("m1", "claude-code")
    hub.fail(hub.take("m1"), "rate_limited", resets_at=iso(hub.clock() + 600))
    # Codex has no dollar cap of its own; a plan is not metered spend, so it may take the task.
    assert where(hub.plan(task["task_id"])) == ("m2", "codex")


def test_an_account_that_hit_a_limit_runs_one_task_at_a_time_for_a_day(hub):
    hub.beat("m1", "plan-one")
    hub.beat("m2", "plan-one")
    ids = [hub.submit_approved(B09, f"t{i}")["task_id"] for i in range(3)]
    hub.fail(hub.take("m1"), "rate_limited", resets_at=iso(hub.clock() + 60))
    hub.clock.now += 61
    hub.beat("m1", "plan-one")
    hub.beat("m2", "plan-one")
    assert hub.accounts()["plan-one/claude-code"]["state"] == "slowed"
    assert [bool(hub.claim(m).json()) for m in ("m1", "m2", "m1")].count(True) == 1
    assert any("slowed down after reaching a limit" in (hub.plan(t)["waiting"] or "") for t in ids)
    hub.clock.now += accounts.SLOW_SECONDS
    hub.beat("m1", "plan-one")
    assert hub.accounts()["plan-one/claude-code"]["state"] == "ok"


def test_running_tasks_per_subscription_are_capped_across_machines(hub):
    machines = [f"m{i}" for i in range(accounts.MAX_ACTIVE + 1)]
    for i, name in enumerate(machines):
        # One machine at a time offers the project, so each gets one of the tasks.
        hub.clock.now += 31
        hub.beat(name, "plan-one")
        assert where(hub.submit_approved(dict(B09, limits=dict(B09["limits"], max_cost_usd=1)), f"x{i}"))[0] == name
    for name in machines:
        hub.beat(name, "plan-one")
    assert [bool(hub.claim(name).json()) for name in machines] == [True] * accounts.MAX_ACTIVE + [False]


def test_a_suspension_stops_every_account_with_that_provider_until_resumed(hub):
    hub.beat("m1", "claude-one")
    hub.beat("m2", "claude-two")
    hub.beat("m3", "chatgpt-plan", adapters=("codex",))
    hub.policy()
    first = hub.submit(AUTO, "a")
    second = hub.submit(AUTO, "b")
    assert {where(first)[0], where(second)[0]} == {"m1", "m2"}
    hub.fail(hub.take("m1"), "auth_failed", retryable=False, detail="API Error: 403 This organization has been disabled.")
    # The second Claude account does not carry on for the first; the other provider does.
    assert where(hub.plan(second["task_id"])) == ("m3", "codex")
    only_claude = hub.submit(dict(B09, allowed_adapters=["claude-code"]), "c")
    assert only_claude["plan"]["worker_id"] is None and "suspended" in only_claude["plan"]["reason"]
    seen = hub.accounts()
    assert [seen[k]["state"] for k in ("claude-one/claude-code", "claude-two/claude-code", "chatgpt-plan/codex")] == ["stopped", "stopped", "ok"]
    assert any(n["kind"] == "account_stopped" for n in hub.owner.get("/v1/notifications").json())
    hub.owner.delete("/v1/limits")  # clearing limits does not lift a stop
    hub.beat("m2", "claude-two")
    assert hub.accounts()["claude-two/claude-code"]["state"] == "stopped"
    assert hub.owner.post("/v1/accounts/claude-code/resume").status_code == 200
    assert hub.accounts()["claude-two/claude-code"]["state"] == "ok"
    assert hub.owner.post("/v1/accounts/claude-code/resume").status_code == 404


def test_an_ordinary_sign_in_failure_does_not_stop_other_accounts(hub):
    hub.beat("m1", "claude-one")
    hub.beat("m2", "claude-two")
    hub.submit_approved(B09, "a")
    hub.fail(hub.take("m1"), "auth_failed", retryable=False, detail="401 Invalid bearer token")
    assert hub.accounts()["claude-two/claude-code"]["state"] == "ok"
    assert where(hub.submit(B09, "b"))[0] == "m2"


def test_api_keys_keep_their_own_limits_and_are_not_listed(hub):
    hub.beat("m1")
    hub.beat("m2")
    hub.submit_approved(B09, "a")
    hub.fail(hub.take("m1"), "rate_limited")
    assert where(hub.submit(B09, "b"))[0] == "m2"
    assert hub.accounts() == {}


def test_a_subscription_cannot_be_declared_an_org_account(hub):
    hub.beat("m1", "plan-one")
    answer = hub.owner.put("/v1/pool/m1/accounts/claude-code", json={"account_alias": "plan-one", "kind": "org"})
    assert answer.status_code == 409 and "one person" in answer.text
    workers = {w["worker_id"]: w for w in hub.owner.get("/v1/fleet").json()["workers"]}
    assert workers["m1"]["adapters"][0]["account"] == "personal"
