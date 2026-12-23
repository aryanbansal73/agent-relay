"""Instant phone push through UnifiedPush (docs/backend-roadmap.md, step 2).

A paired phone registers one UnifiedPush endpoint (an https URL from ntfy or another distributor).
The hub POSTs a pointer to it when an approval request is created or a task reaches review. The
pointer holds a type and IDs only: no title, project or plan passes through the push provider.

Endpoints are checked so the hub can't be pointed at its own network: https only, no credentials,
a host name rather than an IP literal, and every resolved address public or on a tailnet.
The check runs again before every send, because DNS answers can change.
"""
import ipaddress
import logging
import socket
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

log = logging.getLogger("relay.push")
TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
POINTER_KEYS = ("type", "task_id", "request_id")


class Register(BaseModel):
    model_config = ConfigDict(extra="forbid")
    endpoint: str = Field(min_length=12, max_length=1024)


def _allowed(address):
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return ip.is_global or any(ip in net for net in TAILNET)


def endpoint_problem(url, resolve=socket.getaddrinfo):
    """Why this endpoint is refused, or None."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return "Endpoint is not a valid URL"
    if parts.scheme != "https" or not parts.hostname:
        return "Endpoint must be an https URL"
    if parts.username is not None or parts.password is not None:
        return "Endpoint must not carry credentials"
    try:
        ipaddress.ip_address(parts.hostname.strip("[]"))
        return "Endpoint must use a host name, not an IP address"
    except ValueError:
        pass
    try:
        answers = resolve(parts.hostname, port or 443, type=socket.SOCK_STREAM)
    except OSError:
        return "Endpoint host does not resolve"
    addresses = {a[4][0] for a in answers}
    if not addresses or not all(_allowed(a) for a in addresses):
        return "Endpoint must resolve to public or tailnet addresses only"
    return None


class PushNotifier:
    """Sends pointer-only pushes to every registered phone endpoint."""
    name = "push"

    def __init__(self, phones, resolve=socket.getaddrinfo, post=None):
        self.phones, self.resolve = phones, resolve
        self._post = post or self._http_post
        self.sent = []

    @staticmethod
    def _http_post(url, body):
        with httpx.Client(trust_env=False, timeout=5, follow_redirects=False) as client:
            client.post(url, json=body, headers={"TTL": "3600", "Urgency": "high"}).raise_for_status()

    def send(self, message, members=None):
        """Push to every phone, or only to the phones of the given members."""
        body = {k: message[k] for k in POINTER_KEYS if k in message}
        for phone_id, url in self.phones.push_endpoints(members):
            problem = endpoint_problem(url, self.resolve)
            if problem:
                log.warning("push to phone %s skipped: %s", phone_id, problem)
                continue
            try:
                self._post(url, body)
                self.sent.append((phone_id, body))
            except Exception as exc:  # best effort: the feed and dashboard still show everything
                log.warning("push to phone %s failed: %s", phone_id, type(exc).__name__)


def install_push(app, dash, owner, resolve=socket.getaddrinfo):
    phones = dash.phones

    def calling_phone(request: Request):
        phone_id = getattr(request.state, "phone_id", None)
        if phone_id is None:
            raise HTTPException(403, "Only a paired phone can register for push")
        return phone_id

    @app.put("/v1/mobile/push", dependencies=owner)
    def register(body: Register, request: Request):
        phone_id = calling_phone(request)
        problem = endpoint_problem(body.endpoint, resolve)
        if problem:
            raise HTTPException(422, problem)
        phones.set_push(phone_id, body.endpoint)
        return {"phone_id": phone_id, "push": True}

    @app.delete("/v1/mobile/push", dependencies=owner)
    def unregister(request: Request):
        phone_id = calling_phone(request)
        phones.set_push(phone_id, None)
        return {"phone_id": phone_id, "push": False}
