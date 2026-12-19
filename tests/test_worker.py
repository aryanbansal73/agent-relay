import json
from pathlib import Path

import httpx
import pytest
from jsonschema import Draft202012Validator, FormatChecker

from relay.worker import WORKER_ID, plan, run_once


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def task():
    return json.loads((ROOT / "examples" / "task.json").read_text())


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"project": "different-project"}, "parser-demo"),
        ({"account_scope": "work"}, "personal"),
        ({"mode": "manual"}, "assisted"),
        ({"mode": "autonomous"}, "assisted"),
        ({"classification": "local_only"}, "local-only"),
        ({"required_tools": ["python", "node"]}, "node"),
        ({"allowed_adapters": ["ollama"]}, "claude-code or codex"),
    ],
)
def test_plan_explains_no_eligible_worker(task, changes, reason):
    proposal = plan(task | changes)
    assert proposal["worker_id"] is None
    assert proposal["adapter"] is None
    assert reason in proposal["reason"]


@pytest.mark.parametrize("adapter", ["claude-code", "codex"])
def test_mock_worker_reports_schema_valid_result(task, adapter):
    task["allowed_adapters"] = ["unavailable", adapter]
    approved_plan = plan(task)
    assert approved_plan["worker_id"] == WORKER_ID
    assert approved_plan["adapter"] == adapter
    events = []
    claim = make_claim(task, approved_plan)

    with make_client(claim, events) as client:
        assert run_once(client) == {"accepted": True}
        assert run_once(client) == {"accepted": True}

    assert len(events) == 2
    assert events[0]["type"] == "result"
    assert events[0]["result"] == events[1]["result"]
    assert events[0]["result"]["outcome"] == "no_change"
    assert events[0]["usage"]["cost_usd"] == 0


def test_worker_rejects_wrong_approved_assignment(task):
    approved_plan = plan(task) | {"adapter": "codex"}
    events = []
    with make_client(make_claim(task, approved_plan), events) as client:
        assert run_once(client) == {"accepted": True}

    assert events[0]["type"] == "failure"
    assert events[0]["failure"]["category"] == "sandbox_violation"
    assert not events[0]["failure"]["retryable"]


def test_worker_rejects_task_outside_local_policy(task):
    approved_plan = plan(task)
    task["required_tools"].append("node")
    events = []
    with make_client(make_claim(task, approved_plan), events) as client:
        assert run_once(client) == {"accepted": True}

    assert events[0]["type"] == "failure"
    assert "node" in events[0]["failure"]["detail"]


def test_worker_returns_none_when_no_lease_is_available():
    events = []
    with make_client(None, events) as client:
        assert run_once(client) is None
    assert events == []


def make_claim(task, approved_plan):
    return {
        "lease_id": "lease_worker_test",
        "attempt_id": "attempt_worker_test",
        "task_id": "task_worker_test",
        "task": task,
        "plan": approved_plan,
    }


def make_client(claim, events):
    schema = json.loads((ROOT / "schemas" / "lease-event.schema.json").read_text())
    validate_event = Draft202012Validator(schema, format_checker=FormatChecker()).validate

    def handle(request):
        assert request.method == "POST"
        assert request.headers["Authorization"] == "Bearer mock-token"
        body = json.loads(request.content)
        if request.url.path == "/v1/leases/claim":
            assert body == {"worker_id": WORKER_ID}
            return httpx.Response(200, content=json.dumps(claim))
        assert claim is not None
        assert request.url.path == f"/v1/leases/{claim['lease_id']}/events"
        assert body["lease_id"] == claim["lease_id"]
        assert body["attempt_id"] == claim["attempt_id"]
        validate_event(body)
        events.append(body)
        return httpx.Response(200, json={"accepted": True})

    return httpx.Client(
        base_url="http://127.0.0.1",
        headers={"Authorization": "Bearer mock-token"},
        transport=httpx.MockTransport(handle),
    )
