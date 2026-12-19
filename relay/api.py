"""Loopback HTTP boundary for the synthetic, single-owner prototype."""
from contextlib import asynccontextmanager
import json
import re
import secrets
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .routing import MOCK_WORKER
from .store import Store, WorkerRefused
from .worker import PROJECTS, MOCK_ADAPTERS
from .memory import Memory
from .memory_api import install_memory
from .ca import CA
from .device_api import HubContext, install_devices, refuse_device_ids_locally
from .devices import Devices


def schema(name):
    path = Path(__file__).resolve().parents[1] / "schemas" / f"{name}.schema.json"
    return Draft202012Validator(json.loads(path.read_text()), format_checker=FormatChecker())


TASK = schema("task")
EVENT = schema("lease-event")
HEARTBEAT = schema("worker-capabilities")
SLUG = r"^[a-z0-9][a-z0-9._-]{0,63}$"
MAX_ARTIFACT_BYTES = 1_000_000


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
    worker_id: str = Field(pattern=SLUG)


class Upload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["patch", "test_log", "report"]
    content: str


def create_app(path, owner_token: str, worker_token: str, *, clock=None, ca_dir=None, worker_url=None):
    """The owner listener app. app.state.hub holds what relay.device_api.create_worker_app needs."""
    if not owner_token or not worker_token or owner_token == worker_token:
        raise ValueError("Expected separate nonempty owner and worker tokens")
    store = Store(path, clock=clock, routed=True)
    devices = Devices(str(path) + ".devices.sqlite", CA(ca_dir or Path(path).parent / "ca"), clock=clock)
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
            devices.close()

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
    hub = HubContext(store, memory, devices, secrets.token_bytes(32), worker_url)
    app.state.hub = hub
    issue_token = install_memory(app, store, memory, owner, key=hub.memory_key)
    install_devices(app, hub, owner)

    @app.exception_handler(KeyError)
    async def missing(request, exc):
        return JSONResponse({"detail": "Resource not found"}, status_code=404)

    @app.exception_handler(WorkerRefused)
    async def refused(request, exc):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status)

    @app.exception_handler(ValueError)
    async def conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.post("/v1/tasks", dependencies=owner)
    def submit(task: dict, idempotency_key: str = Header(pattern=r"^[\w.-]{1,128}$")):
        validate(TASK, task)
        return store.submit(idempotency_key, task)

    @app.get("/v1/limits", dependencies=owner)
    def limits():
        return store.limits()

    @app.delete("/v1/limits", dependencies=owner)
    def clear_limits(worker_id: str | None = None, adapter: str | None = None):
        return {"cleared": store.clear_limits(worker_id, adapter)}

    @app.get("/v1/tasks/{task_id}/plan", dependencies=owner)
    def inspect(task_id: str):
        return store.get(task_id)

    @app.post("/v1/tasks/{task_id}/decisions", dependencies=owner)
    def decide(task_id: str, body: Decision):
        return store.decide(task_id, body.digest, body.decision)

    @app.get("/v1/tasks/{task_id}/artifacts", dependencies=owner)
    def artifacts(task_id: str):
        return store.artifacts(task_id)

    @app.get("/v1/tasks/{task_id}/artifacts/{digest}", dependencies=owner)
    def artifact(task_id: str, digest: str):
        return store.artifact(task_id, digest)

    @app.post("/v1/workers/heartbeat", dependencies=worker)
    def heartbeat(body: dict):
        validate(HEARTBEAT, body)
        if not re.fullmatch(SLUG, body["worker_id"]):
            raise HTTPException(422, "worker_id must be a slug")
        if body["worker_id"] == MOCK_WORKER["worker_id"]:
            raise HTTPException(422, "local-mock is reserved for the built-in mock worker")
        refuse_device_ids_locally(hub, body["worker_id"])
        return {"accepted": True, "limits": store.heartbeat(body)}

    @app.post("/v1/leases/claim", dependencies=worker)
    def claim(body: Claim):
        refuse_device_ids_locally(hub, body.worker_id)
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

    @app.post("/v1/leases/{lease_id}/artifacts", dependencies=worker)
    def upload(lease_id: str, body: Upload):
        try:
            size = len(body.content.encode())
        except UnicodeEncodeError:
            raise HTTPException(422, "Artifact content must be valid UTF-8 text") from None
        if size > MAX_ARTIFACT_BYTES:
            raise HTTPException(413, f"Artifacts are limited to {MAX_ARTIFACT_BYTES} bytes")
        return store.upload(lease_id, body.kind, body.content)

    return app
