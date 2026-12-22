"""Local demo routing policy and deterministic local adapter simulations."""

from datetime import datetime, timezone
from hashlib import sha256

import httpx

from . import routing


WORKER_ID = routing.MOCK_WORKER["worker_id"]
PROJECTS = tuple(routing.MOCK_WORKER["projects"])
MOCK_ADAPTERS = tuple(entry["adapter"] for entry in routing.MOCK_WORKER["adapters"])


def plan(task: dict) -> dict:
    """Route with no heartbeats: the local mock worker's own policy decision."""
    return routing.plan(task)


def acceptable(task: dict, claimed: dict) -> bool:
    """Whether the leased plan passes local policy. A manual task runs the owner's pick if still eligible."""
    if task.get("mode") == "manual":
        return claimed["worker_id"] == WORKER_ID and routing.eligible_pair(
            task, (WORKER_ID, claimed["adapter"]), [], [], 0.0)
    return claimed == plan(task)


def _mock_result(adapter: str, attempt_id: str) -> dict:
    # Each adapter produces its own synthetic handoff reference for this attempt.
    identity = sha256(f"{adapter}:{attempt_id}".encode()).hexdigest()
    return {
        "type": "result",
        "result": {"outcome": "no_change", "handoff_id": f"ho_{identity}"},
        "usage": {"source": "client_estimate", "input_tokens": 0, "output_tokens": 0, "cost_usd": 0},
    }


def run_once(client: httpx.Client) -> dict | None:
    """Claim at most one approved task and report its terminal event."""
    response = client.post("/v1/leases/claim", json={"worker_id": WORKER_ID})
    claim = response.raise_for_status().json()
    if claim is None:
        return None

    lease_id = claim["lease_id"]
    attempt_id = claim["attempt_id"]
    proposed_plan = plan(claim["task"])
    event = {
        "schema_version": 1,
        "lease_id": lease_id,
        "attempt_id": attempt_id,
        "seq": 1,
        "sent_at": datetime.now(timezone.utc).isoformat(),
    }
    if not acceptable(claim["task"], claim["plan"]):
        detail = proposed_plan["reason"]
        if proposed_plan["worker_id"] is not None:
            detail = "The lease plan differs from the worker's current local policy decision."
        event.update(
            type="failure",
            failure={"category": "sandbox_violation", "retryable": False, "detail": detail},
        )
    else:
        event.update(_mock_result(claim["plan"]["adapter"], attempt_id))
        if claim["task"].get("pipeline") == "parser-handoff":
            try:
                handoff_id, evidence = _handoff(client, claim)
            except (ValueError, httpx.HTTPError) as exc:
                event.pop("result")
                event.update(type="failure", failure={
                    "category": "adapter_error", "retryable": False, "detail": str(exc)[:500],
                })
            else:
                event["result"] = {"outcome": "report", "handoff_id": handoff_id}
                event["progress"] = evidence[:500]

    response = client.post(f"/v1/leases/{lease_id}/events", json=event)
    return response.raise_for_status().json()


def _handoff(client, claim):
    from .reproduce import diagnose, reproduce

    def call(tool, payload):
        response = client.post(
            f"/v1/memory/{tool}", json=payload,
            headers={"Authorization": "Bearer " + claim["memory_token"]},
        )
        return response.raise_for_status().json()

    if "propose_handoff" in claim["task"]["allowed_actions"]:
        claim["created_at"] = datetime.now(timezone.utc).isoformat()
        saved = call("handoffs", diagnose(claim))
        return saved["handoff_id"], "Published a provisional parser failure"

    def read(digest):
        return call("artifact", {"digest": digest})["content"]

    for item in call("search", {"query": "parser"}):
        if (item["base_commit"] == claim["task"]["base_commit"]
                and item["author"]["adapter"] != claim["plan"]["adapter"]):
            return item["handoff_id"], reproduce(item, read)
    raise ValueError("No parser handoff from another adapter at this revision")
