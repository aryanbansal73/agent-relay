"""Task-bound memory tools. Only the owner can delete a handoff."""
from contextlib import contextmanager
import hmac
import secrets

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field


class Query(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=256)


class Artifact(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    handoff: dict
    artifacts: dict[str, str]


def install_memory(app, store, memory, owner, key=None):
    """Install the memory tools. Pass the same key to serve them on several listeners.

    With owner None the owner-only delete route is left out.
    """
    # Restart invalidates outstanding tool credentials. Never expose the worker token to MCP.
    key = key or secrets.token_bytes(32)

    def token(lease_id):
        signature = hmac.digest(key, lease_id.encode(), "sha256").hex()
        return f"{lease_id}.{signature}"

    @contextmanager
    def scope(request, action):
        auth = request.headers.get("authorization", "")
        lease_id = auth.removeprefix("Bearer ").partition(".")[0]
        if "origin" in request.headers or not secrets.compare_digest(
            auth.encode(), f"Bearer {token(lease_id)}".encode()
        ):
            raise PermissionError
        with store.memory_scope(lease_id) as claim:
            task = claim["task"]
            if (task.get("pipeline") != "parser-handoff" or
                    task["classification"] != "restricted" or
                    action not in task["allowed_actions"]):
                raise PermissionError
            yield claim["plan"]["adapter"], task["project"], claim

    @app.exception_handler(PermissionError)
    async def denied(request, exc):
        return JSONResponse({"detail": "Memory access denied"}, status_code=403)

    @app.post("/v1/memory/search")
    def search(request: Request, body: Query):
        with scope(request, "read_inputs") as (principal, project, _):
            return memory.search(principal, project, body.query)

    @app.post("/v1/memory/artifact")
    def artifact(request: Request, body: Artifact):
        with scope(request, "read_inputs") as (principal, project, _):
            return {"content": memory.artifact(principal, project, body.digest)}

    @app.post("/v1/memory/handoffs")
    def propose(request: Request, body: Proposal):
        with scope(request, "propose_handoff") as (principal, project, claim):
            task = claim["task"]
            handoff = body.handoff
            expected = {
                "task_id": claim["task_id"], "attempt_id": claim["attempt_id"],
                "project": project, "base_commit": task["base_commit"],
                "objective": task["objective"],
            }
            if any(handoff.get(k) != v for k, v in expected.items()):
                raise HTTPException(422, "Handoff does not match approved assignment")
            handoff["author"] = {
                "worker_id": claim["plan"]["worker_id"], "adapter": principal,
                "account_alias": task.get("account_scope", "personal"),
            }
            handoff["sensitivity"] = task["classification"]
            return memory.propose(principal, project, handoff, body.artifacts)

    if owner is None:
        return token

    @app.delete("/v1/memory/{project}/{handoff_id}", dependencies=owner)
    def delete(project: str, handoff_id: str):
        memory.delete("owner", project, handoff_id)
        return {"deleted": handoff_id}

    return token
