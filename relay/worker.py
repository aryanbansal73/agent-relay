"""Phase 1 routing policy and deterministic local adapter simulations."""

from datetime import datetime, timezone
from hashlib import sha256

import httpx


WORKER_ID = "local-mock"
PROJECT = "parser-demo"
ACCOUNT_SCOPE = "personal"
SUPPORTED_TOOLS = frozenset({"git", "python"})
MOCK_ADAPTERS = ("claude-code", "codex")


def _excluded(reason: str) -> dict:
    return {"worker_id": None, "adapter": None, "reason": reason}


def plan(task: dict) -> dict:
    """Return the first permitted mock assignment or an actionable exclusion."""
    if task.get("project") != PROJECT:
        return _excluded(f"The local worker is enabled only for project {PROJECT}.")
    if task.get("account_scope", ACCOUNT_SCOPE) != ACCOUNT_SCOPE:
        return _excluded(f"Project {PROJECT} permits only the {ACCOUNT_SCOPE} account scope.")
    if task.get("mode") != "assisted":
        return _excluded("Phase 1 supports only assisted routing.")
    if task.get("classification") not in ("standard", "restricted"):
        return _excluded("Phase 1 has no adapter for local-only tasks or unknown classifications.")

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
    return _excluded("Allow claude-code or codex to use a Phase 1 mock adapter.")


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

    response = client.post(f"/v1/leases/{lease_id}/events", json=event)
    return response.raise_for_status().json()
