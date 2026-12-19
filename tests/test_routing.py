import json
import random
from pathlib import Path

import pytest

from relay import worker
from relay.routing import HEARTBEAT_TTL, eligible_pair, iso, plan

NOW = 1_800_000_000.0
TASK = json.loads((Path(__file__).resolve().parents[1] / "examples" / "task.json").read_text())


def beat(worker_id="desktop-a", adapters=(("claude-code", "provider_only", "ready"),), *,
         sandbox="os_native", projects=("b09-demo",), tools=("git", "python"), slots=(1, 0), **extra):
    body = {
        "schema_version": 1, "worker_id": worker_id, "sent_at": iso(NOW), "os": "linux",
        "slots": {"total": slots[0], "busy": slots[1]}, "tools": list(tools), "projects": list(projects),
        "adapters": [{"adapter": a, "version": "0.0.0-synthetic", "account_alias": "test",
                      "egress": e, "state": s, **extra.get(a, {})} for a, e, s in adapters],
    }
    if sandbox is not None:
        body["sandbox"] = sandbox
    return body


def live(*beats, age=1.0):
    return [(b, NOW - age) for b in beats]


def b09(**changes):
    return TASK | {"project": "b09-demo"} | changes


def test_no_heartbeats_matches_mock_worker_policy():
    for task in (TASK, TASK | {"allowed_adapters": ["codex"]}, b09(), TASK | {"mode": "manual"}):
        assert plan(task, [], [], NOW) == worker.plan(task)
    assert plan(TASK)["worker_id"] == "local-mock"


def test_project_and_tools_filters():
    assert plan(b09(), [], [], NOW)["worker_id"] is None
    assert plan(b09(), live(beat()), [], NOW)["worker_id"] == "desktop-a"
    other = plan(b09(), live(beat(projects=["parser-alt"])), [], NOW)
    assert other["worker_id"] is None and "b09-demo" in other["reason"]
    missing = plan(b09(required_tools=["git", "node"]), live(beat()), [], NOW)
    assert missing["worker_id"] is None and "desktop-a: node" in missing["reason"]
    assert plan(b09(required_tools=["node"]), live(beat(tools=["node"])), [], NOW)["worker_id"] == "desktop-a"


@pytest.mark.parametrize("sandbox", [None, "none"])
def test_unsandboxed_heartbeat_is_never_eligible(sandbox):
    proposal = plan(b09(), live(beat(sandbox=sandbox)), [], NOW)
    assert proposal["worker_id"] is None
    assert "desktop-a reports no sandbox" in proposal["reason"]


def test_local_only_needs_egress_none_on_a_sandboxed_worker():
    task = b09(classification="local_only", allowed_adapters=["ollama", "claude-code"])
    local = ("ollama", "none", "ready")
    assert plan(task | {"project": "parser-demo"}, [], [], NOW)["worker_id"] is None
    assert plan(task, live(beat(adapters=[("claude-code", "provider_only", "ready")])), [], NOW)["worker_id"] is None
    assert plan(task, live(beat(adapters=[local], sandbox="none")), [], NOW)["worker_id"] is None
    chosen = plan(task, live(beat(adapters=[("claude-code", "provider_only", "ready"), local])), [], NOW)
    assert (chosen["worker_id"], chosen["adapter"]) == ("desktop-a", "ollama")
    assert "local-only" in plan(task, live(beat()), [], NOW)["reason"]


def test_standard_tasks_need_a_known_egress():
    unknown = beat()
    del unknown["adapters"][0]["egress"]
    proposal = plan(b09(), live(unknown), [], NOW)
    assert proposal["worker_id"] is None and "egress None" in proposal["reason"]
    assert plan(b09(), live(beat(adapters=[("claude-code", "none", "ready")])), [], NOW)["worker_id"] == "desktop-a"


@pytest.mark.parametrize("state", ["rate_limited", "auth_failed", "disabled"])
def test_non_ready_adapters_are_ineligible(state):
    proposal = plan(b09(), live(beat(adapters=[("claude-code", "provider_only", state)])), [], NOW)
    assert proposal["worker_id"] is None and f"desktop-a/claude-code reports {state}" in proposal["reason"]


def test_reported_and_hub_limits_name_the_reset_time():
    reset = iso(NOW + 600)
    quota = {"claude-code": {"quota": {"source": "provider_reported", "resets_at": reset}}}
    reported = plan(b09(), live(beat(adapters=[("claude-code", "provider_only", "rate_limited")], **quota)), [], NOW)
    assert reported["worker_id"] is None and reset in reported["reason"]
    limit = {"worker_id": "desktop-a", "adapter": "claude-code", "until": NOW + 600, "reason": "rate_limited"}
    limited = plan(b09(), live(beat()), [limit], NOW)
    assert limited["worker_id"] is None and f"rate limited until {reset}" in limited["reason"]
    assert plan(b09(), live(beat()), [limit | {"until": NOW}], NOW)["worker_id"] == "desktop-a"
    other = dict(limit, worker_id="desktop-b")
    assert plan(b09(), live(beat()), [other], NOW)["worker_id"] == "desktop-a"
    # A limit stays in the reason even when a later check is the one that empties the set.
    egress = beat(adapters=[("claude-code", "provider_only", "ready"), ("codex", None, "ready")])
    both = plan(b09(), live(egress), [limit], NOW)
    assert both["worker_id"] is None and reset in both["reason"]


def test_full_worker_has_no_free_slot():
    proposal = plan(b09(), live(beat(slots=(1, 1))), [], NOW)
    assert proposal["worker_id"] is None and "no free slot" in proposal["reason"]
    assert plan(b09(), live(beat(slots=(2, 1))), [], NOW)["worker_id"] == "desktop-a"


def test_heartbeat_freshness():
    assert plan(b09(), live(beat(), age=HEARTBEAT_TTL - 0.1), [], NOW)["worker_id"] == "desktop-a"
    assert plan(b09(), live(beat(), age=HEARTBEAT_TTL), [], NOW)["worker_id"] is None
    reserved = beat("local-mock", projects=["b09-demo"])
    assert plan(b09(), live(reserved), [], NOW)["worker_id"] is None


def test_ranking_and_stable_tie_break():
    # codex reports egress none here: only claude-code and local adapters can hold the task's hard cost cap.
    both = [("claude-code", "provider_only", "ready"), ("codex", "none", "ready")]
    fleet = live(beat("desktop-c", both, projects=["parser-demo"]),
                 beat("desktop-b", both, projects=["parser-demo"]),
                 beat("desktop-a", [both[1]], projects=["parser-demo"]))
    for _ in range(5):
        random.shuffle(fleet)
        # Allowlist position first, then sandboxed over the mock worker, then worker ID.
        assert plan(TASK, fleet, [], NOW)["worker_id"] == "desktop-b"
        first = plan(TASK | {"allowed_adapters": ["codex", "claude-code"]}, fleet, [], NOW)
        assert (first["worker_id"], first["adapter"]) == ("desktop-a", "codex")
    codex_mock = plan(TASK | {"allowed_adapters": ["codex", "claude-code"]},
                      live(beat(projects=["parser-demo"])), [], NOW)
    assert (codex_mock["worker_id"], codex_mock["adapter"]) == ("local-mock", "codex")
    chosen = plan(TASK, fleet, [], NOW)
    assert chosen == plan(TASK, list(reversed(fleet)), [], NOW)
    assert "claude-code on desktop-b" in chosen["reason"] and "os_native" in chosen["reason"]


def test_eligible_pair_rechecks_an_approved_assignment():
    limit = {"worker_id": "desktop-a", "adapter": "claude-code", "until": NOW + 5, "reason": "x"}
    assert eligible_pair(b09(), ("desktop-a", "claude-code"), live(beat()), [], NOW)
    assert not eligible_pair(b09(), ("desktop-a", "claude-code"), live(beat()), [limit], NOW)
    assert not eligible_pair(b09(), ("desktop-a", "codex"), live(beat()), [], NOW)
