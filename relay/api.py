"""Loopback HTTP boundary for the synthetic, single-owner prototype."""
from contextlib import asynccontextmanager
import json
import secrets
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .store import Store
from .worker import plan, PROJECTS, MOCK_ADAPTERS
from .memory import Memory
from .memory_api import install_memory


def schema(name):
    path = Path(__file__).resolve().parents[1] / "schemas" / f"{name}.schema.json"
    return Draft202012Validator(json.loads(path.read_text()), format_checker=FormatChecker())


TASK = schema("task")
EVENT = schema("lease-event")


def validate(validator, payload):
    try:
        json.dumps(payload, allow_nan=False)
    except ValueError:
        raise HTTPException(422, "Non-finite numbers are not supported") from None
    error = next(validator.iter_errors(payload), None)
    if error:
        raise HTTPException(422, f"{error.json_path}: {error.validator} failed")


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: str = Field(min_length=1)
    decision: Literal["approve", "reject", "cancel"]


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid")
    worker_id: Literal["local-mock"]


def create_app(path, owner_token: str, worker_token: str):
    if not owner_token or not worker_token or owner_token == worker_token:
        raise ValueError("Expected separate nonempty owner and worker tokens")
    store = Store(path)
    memory_path = Path(str(path) + ".memory.sqlite")
    bootstrap = not memory_path.exists()
    memory = Memory(memory_path)
    if bootstrap:
        for project in PROJECTS:
            for member in (*MOCK_ADAPTERS, "owner"):
                memory.grant(member, project)

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            store.close()
            memory.close()

    app = FastAPI(openapi_url=None, lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    def require(token):
        def authenticate(request: Request):
            supplied = request.headers.get("authorization", "").encode()
            if "origin" in request.headers or not secrets.compare_digest(
                supplied, f"Bearer {token}".encode()
            ):
                raise HTTPException(403, "CLI authorization required")
        return [Depends(authenticate)]

    owner = require(owner_token)
    worker = require(worker_token)
    issue_token = install_memory(app, store, memory, owner)

    @app.exception_handler(KeyError)
    async def missing(request, exc):
        return JSONResponse({"detail": "Resource not found"}, status_code=404)

    @app.exception_handler(ValueError)
    async def conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.post("/v1/tasks", dependencies=owner)
    def submit(task: dict, idempotency_key: str = Header(pattern=r"^[\w.-]{1,128}$")):
        validate(TASK, task)
        return store.submit(idempotency_key, task, plan(task))

    @app.get("/v1/tasks/{task_id}/plan", dependencies=owner)
    def inspect(task_id: str):
        return store.get(task_id)

    @app.post("/v1/tasks/{task_id}/decisions", dependencies=owner)
    def decide(task_id: str, body: Decision):
        return store.decide(task_id, body.digest, body.decision)

    @app.post("/v1/leases/claim", dependencies=worker)
    def claim(body: Claim):
        lease = store.claim(body.worker_id)
        if lease and lease["task"].get("pipeline") == "parser-handoff":
            lease["memory_token"] = issue_token(lease["lease_id"])
        return lease

    @app.post("/v1/leases/{lease_id}/events", dependencies=worker)
    def event(lease_id: str, body: dict):
        validate(EVENT, body)
        if body["lease_id"] != lease_id:
            raise HTTPException(409, "Lease ID mismatch")
        return store.event(lease_id, body)

    return app
