"""Task classifier, routing profiles, the effort ladder on leases and the routing routes."""
import pytest

from pairing_kit import B09, Hub
from relay import effort, profiles


def classify(objective, **task):
    return effort.classify({"objective": objective, "allowed_actions": ["edit_sandbox", "return_patch"],
                            "limits": {"max_attempts": 3}, **task}, profiles.DEFAULTS.get(
        task.get("kind") or effort.detect_kind(objective)[0]))


@pytest.mark.parametrize("objective, kind", [
    ("Fix the typo in README.md", "docs"),
    ("Review the patch for the auth module", "review"),
    ("Investigate why the cache is stale", "investigate"),
    ("Refactor the store into smaller modules", "refactor"),
    ("Add a --json flag to the status command", "feature"),
    ("Bump the fastapi dependency", "ops"),
    ("Reproduce the parser failure and propose a tested patch", "bugfix"),
])
def test_kind_detection(objective, kind):
    assert classify(objective)["kind"] == kind


def test_difficulty_orders_narrow_below_broad():
    narrow = classify("Fix the off-by-one in src/parser.py")
    broad = classify("Fix the race condition in the scheduler across all services")
    assert narrow["difficulty"] < broad["difficulty"]
    assert effort.tier_index(narrow["effort"]) < effort.tier_index(broad["effort"])
    assert any("concurrency" in cue for cue in broad["cues"])


def test_classifier_never_picks_max_and_respects_kind_caps():
    hard = classify("Redesign the distributed scheduler architecture across the entire codebase for security and performance")
    assert hard["effort"] == "xhigh" and "max" not in hard["ladder"]
    docs = classify("Rewrite the whole documentation across every module with a new architecture section")
    assert docs["kind"] == "docs" and all(effort.tier_index(t) <= effort.tier_index("medium") for t in docs["ladder"])


def test_ladder_starts_low_and_escalates_on_retries():
    result = classify("Fix the failing parser test in tests/test_parser.py", kind="bugfix")
    assert result["ladder"][0] == result["effort"] and len(result["ladder"]) >= 2
    assert effort.tier_index(result["ladder"][-1]) > effort.tier_index(result["ladder"][0])
    assert effort.effort_for_attempt(result, 0) == result["ladder"][0]
    assert effort.effort_for_attempt(result, 9) == result["ladder"][-1]
    single = effort.classify({"objective": "Fix it", "limits": {"max_attempts": 1}})
    assert len(single["ladder"]) == 1


def test_owner_effort_pins_every_attempt():
    result = classify("Fix the parser", effort="max", kind="bugfix")
    assert result["effort_source"] == "owner" and result["ladder"] == ["max"]


def test_profile_validation():
    assert profiles.validate("bugfix", {"prefer": ["codex"], "models": {"codex": "gpt-6.1-sol"}})["prefer"] == ["codex"]
    for kind, body in [("nope", {}), ("bugfix", {"prefer": ["Bad Name"]}), ("bugfix", {"min_effort": "high", "max_effort": "low"}),
                       ("bugfix", {"models": {"codex": "rm -rf /"}}), ("bugfix", {"extra": 1}), ("bugfix", {"prefer": ["a", "a"]})]:
        with pytest.raises(ValueError):
            profiles.validate(kind, body)


@pytest.fixture
def hub(tmp_path):
    hub = Hub(tmp_path)
    yield hub
    hub.close()


@pytest.fixture
def device(hub):
    device = hub.enroll("desktop-a")
    assert device.beat().status_code == 200
    return device


def test_plan_records_routing_and_lease_carries_effort_and_model(hub, device):
    put = hub.owner.put("/v1/routing/profiles/bugfix", json={"prefer": ["codex"], "models": {"codex": "gpt-test"}})
    assert put.status_code == 200, put.text
    task = dict(B09, objective="Fix the failing parser test", kind="bugfix",
                allowed_adapters=["claude-code", "codex"], limits=dict(B09["limits"], max_attempts=2))
    submitted = hub.submit(task, "effort-1")
    plan = submitted["plan"]
    assert plan["adapter"] == "codex", plan  # the profile re-orders the allowlist
    assert plan["routing"]["kind"] == "bugfix" and plan["routing"]["model"] == "gpt-test"
    assert "profile prefers codex" in plan["reason"]
    hub.approve(submitted)
    lease = device.claim().json()
    assert lease["effort"] == plan["routing"]["ladder"][0] and lease["model"] == "gpt-test"


def test_profile_cannot_add_an_adapter(hub, device):
    hub.owner.put("/v1/routing/profiles/bugfix", json={"prefer": ["codex"]})
    task = dict(B09, objective="Fix the failing parser test", kind="bugfix", allowed_adapters=["claude-code"])
    assert hub.submit(task, "effort-2")["plan"]["adapter"] == "claude-code"


def test_classify_preview_and_reset(hub, device):
    preview = hub.owner.post("/v1/routing/classify", json={
        "project": "b09-demo", "objective": "Review the patch for the tokenizer", "classification": "restricted",
        "allowed_adapters": ["claude-code", "codex"], "allowed_actions": ["read_inputs", "review_patch"],
        "required_tools": ["git", "python"]})
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["routing"]["kind"] == "review"
    assert [p["adapter"] for p in body["pairs"]][:1] == ["claude-code"]
    assert hub.owner.put("/v1/routing/profiles/review", json={"min_effort": "max", "max_effort": "low"}).status_code == 422
    listed = hub.owner.get("/v1/routing/profiles").json()
    assert set(listed["profiles"]) == set(effort.KINDS) and listed["tiers"][-1] == "max"
    assert hub.owner.delete("/v1/routing/profiles/review").json() == profiles.DEFAULTS["review"]


def ladder_task(**changes):
    return dict(B09, objective="Fix the failing parser test", kind="bugfix", allowed_adapters=["claude-code"],
                limits=dict(B09["limits"], max_attempts=3), **changes)


def test_agent_error_climbs_the_ladder_without_new_approval(hub, device):
    submitted = hub.submit(ladder_task(), "ladder-1")
    ladder = submitted["plan"]["routing"]["ladder"]
    assert len(ladder) >= 2
    hub.approve(submitted)
    first = device.claim().json()
    assert first["effort"] == ladder[0]
    sent = device.send(first, "failure", failure={"category": "agent_error", "retryable": False, "detail": "gave up"})
    assert sent.status_code == 200, sent.text
    again = hub.plan(submitted["task_id"])
    assert again["status"] == "queued" and again["digest"] == submitted["digest"]  # the approved ladder stands
    second = device.claim().json()
    assert second["attempt_id"] != first["attempt_id"] and second["effort"] == ladder[1]


def test_rate_limit_retry_keeps_the_same_rung(hub, device):
    submitted = hub.submit(ladder_task(), "ladder-2")
    hub.approve(submitted)
    first = device.claim().json()
    device.send(first, "failure", failure={"category": "rate_limited", "retryable": True, "detail": "429"})
    hub.owner.delete("/v1/limits")
    assert device.beat().status_code == 200
    plan = hub.plan(submitted["task_id"])
    if plan["status"] == "awaiting_approval":
        hub.approve(plan)
    second = device.claim().json()
    assert second["effort"] == first["effort"]


def test_agent_error_on_a_memory_writing_task_does_not_retry(hub, device):
    task = ladder_task(allowed_actions=["read_inputs", "propose_handoff"])
    submitted = hub.submit(task, "ladder-3")
    if submitted["plan"]["worker_id"] is None:
        pytest.skip("no eligible pair for a handoff task in this fixture")
    hub.approve(submitted)
    lease = device.claim().json()
    device.send(lease, "failure", failure={"category": "agent_error", "retryable": False, "detail": "gave up"})
    assert hub.plan(submitted["task_id"])["status"] == "failed"


def test_doctor_reports_missing_agents_without_failing(tmp_path, monkeypatch, capsys):
    from relay import __main__ as cli
    monkeypatch.setattr(cli, "_version", lambda binary: None)
    assert cli.doctor(tmp_path, 1) == 0
    out = capsys.readouterr().out
    assert "not on PATH" in out and "agent CLIs" in out
