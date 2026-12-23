"""Phase 4 HTTP surface: owner device routes, and the app behind the mutual TLS worker listener."""

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import reconcile, team
from .devices import SLUG, Refused
from .gateway import SEAL
from .memory_api import install_memory
from .routing import MOCK_WORKER, iso
from .store import WorkerRefused


@dataclass
class HubContext:
    """What the owner app and the worker listener app share in one hub process."""
    store: object
    memory: object
    devices: object
    memory_key: bytes
    worker_url: str | None = None


class PairingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    worker_id: str = Field(pattern=SLUG)


class EnrollmentDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "reject"]
    device_fingerprint: str | None = Field(default=None, max_length=80)


class Enroll(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=1, max_length=64)
    csr_pem: str = Field(min_length=1, max_length=16384)


class Renew(BaseModel):
    model_config = ConfigDict(extra="forbid")
    csr_pem: str = Field(min_length=1, max_length=16384)


def _refused_handler(app):
    @app.exception_handler(Refused)
    async def refused(request, exc):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status)


def install_devices(app, hub: HubContext, owner):
    """Owner listener routes: pairing codes, the device list, enrollment decisions and revocation."""
    _refused_handler(app)
    devices, store = hub.devices, hub.store

    @app.post("/v1/devices/pairing-codes", dependencies=owner)
    def pairing_code(body: PairingRequest, request: Request):
        if not hub.worker_url:
            raise HTTPException(409, "The worker listener is off: start serve with --worker-listen HOST:PORT")
        me = request.state.member
        with store._transaction() as db:
            if devices.known(body.worker_id) and team.device(db, body.worker_id)["owner_id"] != me["member_id"]:
                raise HTTPException(409, f"{body.worker_id} already belongs to another member: choose another name")
            team.reserve_device(db, store._now(), me, body.worker_id)
        return {**devices.pairing_code(body.worker_id), "worker_url": hub.worker_url}

    def owns(request, worker_id):
        with store._transaction() as db:
            return team.device(db, worker_id)["owner_id"] == request.state.member["member_id"]

    @app.get("/v1/devices", dependencies=owner)
    def listing(request: Request):
        me, found = request.state.member, devices.listing()
        if me["role"] in ("owner", "maintainer"):
            return found
        with store._transaction() as db:
            return {key: [d for d in rows if team.device(db, d["worker_id"])["owner_id"] == me["member_id"]]
                    for key, rows in found.items()}

    @app.post("/v1/devices/enrollments/{enrollment_id}/decision", dependencies=owner)
    def decide(enrollment_id: str, body: EnrollmentDecision, request: Request):
        if request.state.member["role"] != "owner" and not any(
                e["enrollment_id"] == enrollment_id for e in listing(request)["enrollments"]
                if owns(request, e["worker_id"])):
            raise HTTPException(404, "Unknown enrollment")
        return devices.decide(enrollment_id, body.decision, body.device_fingerprint)

    @app.post("/v1/devices/{worker_id}/revoke", dependencies=owner)
    def revoke(worker_id: str):
        # The registry first: from here on every request with this device's certificates gets 403.
        result = devices.revoke(worker_id)
        return {**result, **reconcile.expire_worker(store, worker_id)}

    reconcile.install_reconcile(app, store, hub.memory, owner)


def refuse_device_ids_locally(hub: HubContext, worker_id):
    """On the owner listener the shared worker token must not speak for an enrolled device."""
    if hub.devices.known(worker_id):
        raise HTTPException(403, f"{worker_id} is an enrolled device: it must use the worker listener")


# Worker listener

# (method, path pattern, needs a device certificate). Everything else answers 404.
WORKER_ROUTES = [
    ("POST", re.compile(r"/v1/enroll"), False),
    ("GET", re.compile(r"/v1/enroll/[0-9a-f]{32}"), False),
    ("POST", re.compile(r"/v1/devices/renew"), True),
    ("POST", re.compile(r"/v1/workers/heartbeat"), True),
    ("POST", re.compile(r"/v1/leases/claim"), True),
    ("POST", re.compile(r"/v1/leases/[^/]+/events"), True),
    ("POST", re.compile(r"/v1/leases/[^/]+/artifacts"), True),
    ("POST", re.compile(r"/v1/memory/(search|artifact|handoffs)"), True),
]


async def _json_reply(send, status, detail):
    body = json.dumps({"detail": detail}).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": body})


def _device(request: Request):
    identity = request.scope.get("relay.device")
    if identity is None:  # Only reachable if a route lost its certificate requirement.
        raise HTTPException(403, "A device certificate is required on this route")
    return identity


def create_worker_app(hub: HubContext):
    """The ASGI app served only through relay.gateway. Device identity comes from the TLS layer."""
    from .api import EVENT, HEARTBEAT, MAX_ARTIFACT_BYTES, Claim, Upload, validate

    store, devices = hub.store, hub.devices
    inner = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    _refused_handler(inner)
    token = install_memory(inner, store, hub.memory, None, key=hub.memory_key)

    @inner.exception_handler(KeyError)
    async def missing(request, exc):
        return JSONResponse({"detail": "Resource not found"}, status_code=404)

    @inner.exception_handler(WorkerRefused)
    async def worker_refused(request, exc):
        return JSONResponse({"detail": exc.detail}, status_code=exc.status)

    @inner.exception_handler(ValueError)
    async def conflict(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    def same_device(request, worker_id):
        identity = _device(request)
        if worker_id != identity["worker_id"]:
            raise HTTPException(403, "worker_id does not match the device certificate")
        return identity

    def own_lease(request, lease_id):
        identity = _device(request)
        if devices.lease_owner(lease_id) != identity["worker_id"]:
            raise HTTPException(403, "This lease was not issued to this device")

    @inner.post("/v1/enroll")
    def enroll(body: Enroll):
        return devices.enroll(body.code, body.csr_pem)

    @inner.get("/v1/enroll/{enrollment_id}")
    def pickup(enrollment_id: str):
        return devices.pickup(enrollment_id)

    @inner.post("/v1/devices/renew")
    def renew(request: Request, body: Renew):
        return devices.renew(_device(request)["worker_id"], body.csr_pem)

    @inner.post("/v1/workers/heartbeat")
    def heartbeat(request: Request, body: dict):
        validate(HEARTBEAT, body)
        identity = same_device(request, body["worker_id"])
        if body["worker_id"].startswith("mac-cli-"):
            raise HTTPException(403, "Reserved for native subscription runs")
        if body["worker_id"] == MOCK_WORKER["worker_id"]:
            raise HTTPException(422, "local-mock is reserved for the built-in mock worker")
        # Record the expiry of the certificate this request used, not what the body claims.
        body["health"] = {**body.get("health", {}), "cert_expires_at": iso(identity["not_after"])}
        devices.record_heartbeat(identity["worker_id"], identity["not_after"])
        return {"accepted": True, "limits": store.heartbeat(body)}

    @inner.post("/v1/leases/claim")
    def claim(request: Request, body: Claim):
        same_device(request, body.worker_id)
        if body.worker_id.startswith("mac-cli-") or body.task_id is not None:
            raise HTTPException(403, "Native claims are local only")
        lease = store.claim(body.worker_id)
        if lease:
            devices.record_lease(lease["lease_id"], body.worker_id)
            if lease["task"].get("pipeline") == "parser-handoff":
                lease["memory_token"] = token(lease["lease_id"])
        return lease

    @inner.post("/v1/leases/{lease_id}/events")
    def event(request: Request, lease_id: str, body: dict):
        own_lease(request, lease_id)
        validate(EVENT, body)
        if body["lease_id"] != lease_id:
            raise HTTPException(409, "Lease ID mismatch")
        return store.event(lease_id, body)

    @inner.post("/v1/leases/{lease_id}/artifacts")
    def upload(request: Request, lease_id: str, body: Upload):
        own_lease(request, lease_id)
        try:
            size = len(body.content.encode())
        except UnicodeEncodeError:
            raise HTTPException(422, "Artifact content must be valid UTF-8 text") from None
        if size > MAX_ARTIFACT_BYTES:
            raise HTTPException(413, f"Artifacts are limited to {MAX_ARTIFACT_BYTES} bytes")
        return store.upload(lease_id, body.kind, body.content)

    async def app(scope, receive, send):
        if scope["type"] != "http":
            return
        tls = scope.get("extensions", {}).get("relay.tls")
        if not tls or tls.get("seal") is not SEAL:
            await _json_reply(send, 403, "The worker listener is served only over mutual TLS")
            return
        method, path = scope["method"], scope["path"]
        route = next((r for r in WORKER_ROUTES if r[1].fullmatch(path)), None)
        if route is None:
            await _json_reply(send, 404, "Not found")
            return
        headers = dict(scope["headers"])
        if b"origin" in headers:
            await _json_reply(send, 403, "Browser requests are not accepted")
            return
        scope = {**scope, "relay.device": None}
        if route[2] and method == route[0]:
            try:
                identity = await asyncio.to_thread(devices.authenticate, tls.get("client_cert_der"))
                if path.startswith("/v1/memory/"):
                    auth = headers.get(b"authorization", b"").decode("latin-1")
                    lease_id = auth.removeprefix("Bearer ").partition(".")[0]
                    owner = await asyncio.to_thread(devices.lease_owner, lease_id)
                    if owner != identity["worker_id"]:
                        raise Refused(403, "Memory access denied")
            except Refused as exc:
                await _json_reply(send, exc.status, exc.detail)
                return
            scope["relay.device"] = identity
        await inner(scope, receive, send)

    return app
