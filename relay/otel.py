"""Send the hub's task spans to an OpenTelemetry collector the owner runs (docs/telemetry.md).

Off unless `serve --otlp-endpoint` is given. Speaks OTLP over HTTP with JSON, so Grafana, Jaeger,
an OpenTelemetry Collector or any other OTLP receiver can take it. Only the attributes in ALLOWED
leave the hub: no objective, project, plan, output, submission key or person. Spans are read from
the traces database after they are saved, so a slow or missing collector never holds up a task.
"""
import json
import logging
import os
import threading
from ipaddress import ip_address
from urllib.parse import unquote, urlsplit

import httpx

log = logging.getLogger("relay.otel")
HEADERS_ENV = "OTEL_EXPORTER_OTLP_HEADERS"  # the standard name; may hold a collector's token
BATCH = 200
ALLOWED = {"adapter": "relay.agent", "version": "relay.plan.version", "decision": "relay.decision", "status": "relay.status",
           "type": "relay.event.type", "effort": "relay.effort", "kind": "relay.artifact.kind", "bytes": "relay.artifact.bytes",
           "outcome": "relay.outcome", "category": "relay.failure", "input_tokens": "gen_ai.usage.input_tokens",
           "output_tokens": "gen_ai.usage.output_tokens", "cost_usd": "relay.cost_usd"}
FAILED = {"failed", "failure"}


def check_endpoint(url):
    """The traces URL for a collector, or ValueError."""
    parts = urlsplit(url)
    try:
        local = ip_address(parts.hostname or "").is_loopback
    except ValueError:
        local = parts.hostname == "localhost"
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("The OTLP endpoint must be an http(s) URL")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError(f"Put the collector's token in {HEADERS_ENV}, not in the URL")
    if parts.scheme == "http" and not local:
        raise ValueError("Use https for a collector on another machine")
    base = url.rstrip("/")
    return base if base.endswith("/v1/traces") else base + "/v1/traces"


def headers_from_env(text=None):
    text = os.environ.get(HEADERS_ENV, "") if text is None else text
    pairs = (item.split("=", 1) for item in text.split(",") if "=" in item)
    return {name.strip(): unquote(value.strip()) for name, value in pairs}


def _value(value):
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    return {"stringValue": str(value)[:200]}


def _attribute(name, value):
    return {"key": name, "value": _value(value)}


def _nanos(seconds):
    return str(int(seconds * 1_000_000) * 1000)


def encode(rows):
    """Saved spans as one OTLP ExportTraceServiceRequest."""
    spans = []
    for row in rows:
        known = json.loads(row["attributes"])
        if known.get("type") == "renew":  # a running machine says so every few seconds
            continue
        attributes = [_attribute(ALLOWED[k], v) for k, v in known.items() if k in ALLOWED and v is not None]
        attributes.append(_attribute("relay.task_id", row["task_id"]))
        attributes += [_attribute(name, row[column]) for name, column in
                       (("relay.machine", "worker_id"), ("relay.attempt_id", "attempt_id")) if row[column]]
        failed = known.get("status") in FAILED or known.get("type") in FAILED
        span = {"traceId": row["trace_id"], "spanId": row["span_id"], "name": f"relay.{row['name']}", "kind": 1,
                "startTimeUnixNano": _nanos(row["start"]), "endTimeUnixNano": _nanos(row["end"]),
                "attributes": attributes, "status": {"code": 2} if failed else {}}
        if row["parent_span_id"]:
            span["parentSpanId"] = row["parent_span_id"]
        spans.append(span)
    return {"resourceSpans": [{"resource": {"attributes": [_attribute("service.name", "agent-relay-hub")]},
                               "scopeSpans": [{"scope": {"name": "relay"}, "spans": spans}]}]}


class Exporter:
    """Sends new spans every few seconds and remembers how far it got, across restarts."""

    def __init__(self, traces, endpoint, *, headers=None, interval=5.0, transport=None):
        self.traces, self.url, self.interval = traces, check_endpoint(endpoint), interval
        self._client = httpx.Client(timeout=10, trust_env=False, follow_redirects=False, transport=transport,
                                    headers=headers_from_env() if headers is None else headers)
        self._stop = threading.Event()
        self._thread = None
        self._failing = False
        traces.start_export()

    def flush(self):
        """Send everything that waits. False when the collector could not take it and it waits on."""
        while rows := self.traces.unexported(BATCH):
            body = encode(rows)
            if not body["resourceSpans"][0]["scopeSpans"][0]["spans"]:
                self.traces.exported(rows[-1]["id"])
                continue
            try:
                response = self._client.post(self.url, json=body)
            except httpx.HTTPError as error:
                return self._trouble(type(error).__name__)
            if response.status_code in (408, 429) or response.status_code >= 500 or response.status_code in (401, 403, 404):
                return self._trouble(f"HTTP {response.status_code}")
            if not response.is_success:  # the collector will never take this batch: skip it, as OTLP says
                log.warning("the collector refused %d spans: HTTP %s", len(rows), response.status_code)
            self.traces.exported(rows[-1]["id"])
            self._failing = False
        return True

    def _trouble(self, why):
        if not self._failing:  # once, not every few seconds
            log.warning("cannot send spans to the collector (%s); they wait", why)
        self._failing = True
        return False

    def start(self):
        self._thread = threading.Thread(target=self._run, name="otel-export", daemon=True)
        self._thread.start()

    def _run(self):
        wait = self.interval
        while not self._stop.wait(wait):
            try:
                sent = self.flush()
            except Exception:
                log.exception("span export failed")
                sent = False
            wait = self.interval if sent else min(wait * 2, 300)

    def close(self):
        self._stop.set()
        if self._thread:
            self._thread.join(12)
        self._client.close()
