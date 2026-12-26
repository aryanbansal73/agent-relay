"""Loopback HTTP boundary for the synthetic, single-owner prototype."""
from contextlib import asynccontextmanager
import hmac
import json
import re
import secrets
from urllib.parse import urlsplit
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import BaseModel, ConfigDict, Field

from .routing import MOCK_WORKER
from .store import Store, WorkerRefused
from .worker import PROJECTS, MOCK_ADAPTERS
from .memory import Memory
from .memory_api import install_memory
from .ca import CA
from .device_api import HubContext, install_devices, refuse_device_ids_locally
from .devices import Devices
from . import budgets, db as dbs, modes, team
from .live import Live, install_live
from .push import install_push
from .signer import RemoteCA
from .otel import Exporter
from .phones import install_feed, install_phones
from .routing_api import install_fleet, install_routing
from .operator_api import install_operator
from .steering import install_steering
from .team_api import install_team
from .team_sessions import Signer
from .team_sessions_api import install_team_sessions
from . import pipelines
from .dashboard_api import Dashboard
from .traces import Traces, install_traces
from .triggers import HostGate, Triggers, install_triggers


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
    task_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class Upload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["patch", "test_log", "report"]
    content: str


def worker_token_for(master: str, worker_id: str) -> str:
    """The credential of one local worker, derived from the hub's worker secret.

    It names the worker, so the hub can refuse it any other worker's heartbeats, claims, leases
    and artifacts. The master secret itself only ever authenticates the built-in mock worker.
    """
    mac = hmac.new(master.encode(), f"relay-worker-token:{worker_id}".encode(), "sha256").hexdigest()
    return f"rw1:{worker_id}:{mac}"


def create_app(path, owner_token: str, worker_token: str, *, clock=None, ca_dir=None, worker_url=None,
               max_task_usd=budgets.DEFAULT_MAX_TASK_USD,
               max_project_usd_per_day=budgets.DEFAULT_MAX_PROJECT_USD_PER_DAY,
               rp_id=None, origin=None, webhook_url=None, webhook_secret=None, github_owner=None, signer=None,
               channels=(), otlp_endpoint=None):
    """The owner listener app. app.state.hub holds what relay.device_api.create_worker_app needs."""
    if not owner_token or not worker_token or owner_token == worker_token:
        raise ValueError("Expected separate nonempty owner and worker tokens")
    max_task_usd = budgets.check_amount(max_task_usd, "max_task_usd")
    store = Store(path, clock=clock, routed=True,
                  max_project_usd_per_day=budgets.check_amount(max_project_usd_per_day, "max_project_usd_per_day"))
    if signer:  # the CA key stays in the signer process (relay.signer)
        authority = RemoteCA(signer, Path(path).parent / "tls", clock=clock)
    else:
        authority = CA(ca_dir or Path(path).parent / "ca")
    devices = Devices(str(path) + ".devices.sqlite", authority, clock=clock)
    dash = Dashboard(path, owner_token, store, clock=clock, rp_id=rp_id, origin=origin, webhook_url=webhook_url,
                     channels=channels)
    traces = Traces(str(path) + ".traces.sqlite", clock=clock)
    exporter = Exporter(traces, otlp_endpoint) if otlp_endpoint else None
    live = Live(path)
    store.on_commit.append(live.changed)

    def trigger_submit(key, task):
        # Trigger-created tasks obey the same per-task budget cap as owner submissions.
        problem = budgets.task_cap_problem(task, max_task_usd)
        if problem:
            raise ValueError(problem)
        return store.submit(key, task)

    triggers = Triggers(str(path) + ".triggers.sqlite", trigger_submit, lambda t: validate(TASK, t), clock=clock)
    memory_path = Path(str(path) + ".memory.sqlite")
    bootstrap = not dbs.exists(memory_path)
    memory = Memory(memory_path)
    if bootstrap:
        for project in PROJECTS:
            for member in (*MOCK_ADAPTERS, "owner"):
                memory.grant(member, project)

    @asynccontextmanager
    async def lifespan(app):
        dash.start()
        triggers.start()
        if exporter:
            exporter.start()
        try:
            yield
        finally:
            live.close()
            app.state.switchboard.close()
            triggers.close()
            if exporter:
                exporter.close()
            traces.close()
            dash.close()
            store.close()
            memory.close()
            devices.close()

    app = FastAPI(openapi_url=None, lifespan=lifespan)
    app.add_middleware(HostGate, allowed_hosts=[
        "127.0.0.1", "localhost", *filter(None, [urlsplit(origin or "").hostname])])  # teammates use the origin

    def worker_identity(request: Request) -> str:
        """The worker id the bearer credential speaks for."""
        supplied = request.headers.get("authorization", "")
        if "origin" in request.headers or not supplied.startswith("Bearer "):
            raise HTTPException(403, "CLI authorization required")
        bearer = supplied[len("Bearer "):]
        if secrets.compare_digest(bearer.encode(), worker_token.encode()):
            return MOCK_WORKER["worker_id"]
        parts = bearer.split(":")
        if len(parts) == 3 and parts[0] == "rw1" and re.fullmatch(SLUG, parts[1]) and secrets.compare_digest(
                bearer.encode(), worker_token_for(worker_token, parts[1]).encode()):
            return parts[1]
        raise HTTPException(403, "CLI authorization required")

    def same_worker(who: str, claimed: str):
        if who != claimed:
            raise HTTPException(403, f"This credential speaks for worker {who}, not {claimed}")

    def lease_belongs_to(who: str, lease_id: str):
        try:
            same_worker(who, store.lease_worker(lease_id))
        except KeyError:
            pass  # an unknown lease is reported by the store itself

    owner = dash.owner  # bearer token or dashboard session, see relay.dashboard_api
    worker = []
    hub = HubContext(store, memory, devices, secrets.token_bytes(32), worker_url)
    app.state.hub = hub
    issue_token = install_memory(app, store, memory, owner, key=hub.memory_key)
    install_devices(app, hub, owner)
    forget_sessions = install_team_sessions(app, dash, store, owner, Signer(Path(path).parent / "session-signing.pem"),
                                            store.max_project_usd_per_day)
    install_team(app, dash, store, hub, owner, forget_sessions)
    install_operator(app, store, owner)
    install_routing(app, store, owner)
    install_fleet(app, store, owner)
    install_phones(app, dash, owner)
    install_feed(app, dash, store, owner)
    install_live(app, live, owner)
    install_push(app, dash, owner, resolve=lambda *a, **k: dash.resolve(*a, **k))
    install_steering(app, store, owner)
    pipelines.install_pipelines(app, store, owner)
    dash.install(app)
    app.state.dashboard = dash
    app.state.live = live
    install_traces(app, store, traces, owner)
    install_triggers(app, triggers, owner, secret=webhook_secret, github_owner=github_owner)
    app.state.triggers = triggers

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
    def submit(task: dict, request: Request, inbox: bool = False,
               idempotency_key: str = Header(pattern=r"^[\w.-]{1,128}$")):
        validate(TASK, task)
        me = request.state.member
        with dash.read() as db:
            if not team.can_work(db, me, task["project"], task["classification"]):
                raise HTTPException(403, f"You cannot create {task['classification']} tasks in {task['project']}: "
                                         "ask a maintainer for access")
        problem = budgets.task_cap_problem(task, max_task_usd)
        if problem:
            raise HTTPException(422, problem)
        if task.get("pipeline") not in (None, pipelines.RESERVED) and not pipelines.exists(store, task["pipeline"]):
            raise HTTPException(422, f"Unknown pipeline {task['pipeline']}: register it with POST /v1/pipelines")
        try:
            result = store.submit(idempotency_key, task, member=me["member_id"], inbox=inbox)
        except pipelines.Widening as exc:
            raise HTTPException(422, str(exc)) from None
        dash.sync()
        return result

    @app.get("/v1/limits", dependencies=owner)
    def limits():
        return store.limits()

    @app.delete("/v1/limits", dependencies=owner)
    def clear_limits(worker_id: str | None = None, adapter: str | None = None):
        return {"cleared": store.clear_limits(worker_id, adapter)}

    @app.get("/v1/tasks/{task_id}/plan", dependencies=owner)
    def inspect(task_id: str):
        return modes.with_eligible(store, store.get(task_id))

    @app.post("/v1/tasks/{task_id}/decisions", dependencies=owner)
    def decide(task_id: str, body: Decision, request: Request):
        dash.before_decision(request, task_id, body.decision)
        result = store.decide(task_id, body.digest, body.decision, request.state.member["member_id"])
        if result["status"] != "awaiting_approval":  # otherwise a second person still has to approve
            dash.after_decision(task_id, body.digest, body.decision)
        return result

    @app.get("/v1/tasks/{task_id}/artifacts", dependencies=owner)
    def artifacts(task_id: str):
        return store.artifacts(task_id)

    @app.get("/v1/tasks/{task_id}/artifacts/{digest}", dependencies=owner)
    def artifact(task_id: str, digest: str):
        return store.artifact(task_id, digest)

    @app.post("/v1/workers/heartbeat")
    def heartbeat(body: dict, who: str = Depends(worker_identity)):
        validate(HEARTBEAT, body)
        if not re.fullmatch(SLUG, body["worker_id"]):
            raise HTTPException(422, "worker_id must be a slug")
        same_worker(who, body["worker_id"])
        if body["worker_id"] == MOCK_WORKER["worker_id"]:
            raise HTTPException(422, "local-mock is reserved for the built-in mock worker")
        refuse_device_ids_locally(hub, body["worker_id"])
        return {"accepted": True, "limits": store.heartbeat(body)}

    @app.post("/v1/leases/claim")
    def claim(body: Claim, who: str = Depends(worker_identity)):
        same_worker(who, body.worker_id)
        refuse_device_ids_locally(hub, body.worker_id)
        if bool(body.task_id) != who.startswith("mac-cli-"):
            raise HTTPException(422, "Only native CLI workers must claim one specific task")
        lease = store.claim(body.worker_id, task_id=body.task_id)
        if lease and lease["task"].get("pipeline") == "parser-handoff":
            lease["memory_token"] = issue_token(lease["lease_id"])
        return lease

    @app.post("/v1/leases/{lease_id}/events")
    def event(lease_id: str, body: dict, who: str = Depends(worker_identity)):
        validate(EVENT, body)
        lease_belongs_to(who, lease_id)
        if body["lease_id"] != lease_id:
            raise HTTPException(409, "Lease ID mismatch")
        return store.event(lease_id, body)

    @app.post("/v1/leases/{lease_id}/artifacts")
    def upload(lease_id: str, body: Upload, who: str = Depends(worker_identity)):
        lease_belongs_to(who, lease_id)
        try:
            size = len(body.content.encode())
        except UnicodeEncodeError:
            raise HTTPException(422, "Artifact content must be valid UTF-8 text") from None
        if size > MAX_ARTIFACT_BYTES:
            raise HTTPException(413, f"Artifacts are limited to {MAX_ARTIFACT_BYTES} bytes")
        return store.upload(lease_id, body.kind, body.content)

    return app
