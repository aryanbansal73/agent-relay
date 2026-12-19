"""Local demo routing policy and deterministic local adapter simulations."""

from datetime import datetime, timezone
from hashlib import sha256

import httpx


WORKER_ID = "local-mock"
PROJECTS = ("parser-demo", "parser-alt")
ACCOUNT_SCOPE = "personal"
SUPPORTED_TOOLS = frozenset({"git", "python"})
MOCK_ADAPTERS = ("claude-code", "codex")


def _excluded(reason: str) -> dict:
    return {"worker_id": None, "adapter": None, "reason": reason}


def plan(task: dict) -> dict:
    """Return the first permitted mock assignment or an actionable exclusion."""
    if task.get("project") not in PROJECTS:
        return _excluded(f"The local worker is enabled for {PROJECTS}.")
    if task.get("account_scope", ACCOUNT_SCOPE) != ACCOUNT_SCOPE:
        return _excluded(f"This project permits only the {ACCOUNT_SCOPE} account scope.")
    if task.get("mode") != "assisted":
        return _excluded("Prototype supports only assisted routing.")
    if task.get("classification") not in ("standard", "restricted"):
        return _excluded("Prototype has no adapter for local-only tasks or unknown classifications.")

    if task.get("pipeline") == "parser-handoff":
        if task["classification"] != "restricted" or task.get("base_commit") != (
            "d9a1dca16e2e4333d780bdc7211de103f9af347e"
        ):
            return _excluded("Handoffs require the restricted demo scope and the bundled B01 revision.")
        if not {"read_inputs", "run_scoped_tests"} <= set(task["allowed_actions"]):
            return _excluded("The demo needs read_inputs and run_scoped_tests.")

    unavailable_tools = sorted(set(task.get("required_tools", [])) - SUPPORTED_TOOLS)
    if unavailable_tools:
        return _excluded(f"Tools unavailable on {WORKER_ID}: {', '.join(unavailable_tools)}.")

    for adapter in task.get("allowed_adapters", []):
        if adapter in MOCK_ADAPTERS:
            return {
                "worker_id": WORKER_ID,
                "adapter": adapter,
                "reason": f"{adapter} is the first eligible adapter in the task's allowlist for {WORKER_ID}.",
            }
    return _excluded("Allow claude-code or codex to use a Prototype mock adapter.")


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
    if proposed_plan["worker_id"] is None or claim["plan"] != proposed_plan:
        detail = proposed_plan["reason"]
        if proposed_plan["worker_id"] is not None:
            detail = "The lease plan differs from the worker's current local policy decision."
        event.update(
            type="failure",
            failure={"category": "sandbox_violation", "retryable": False, "detail": detail},
        )
    else:
        event.update(_mock_result(proposed_plan["adapter"], attempt_id))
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
