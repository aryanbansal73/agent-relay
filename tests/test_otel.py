"""Sending task spans to an OpenTelemetry collector (relay.otel)."""
import json
from contextlib import closing

import httpx
import pytest

from relay.otel import Exporter, check_endpoint, encode, headers_from_env
from relay.traces import Traces

OWNER_TEXT = "secret-objective"


class Collector:
    def __init__(self):
        self.answers, self.requests = [], []

    def __call__(self, request):
        self.requests.append(request)
        answer = self.answers.pop(0) if self.answers else 200
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer)

    def spans(self):
        return [s for r in self.requests for s in json.loads(r.content)["resourceSpans"][0]["scopeSpans"][0]["spans"]]


@pytest.fixture
def world(tmp_path):
    collector = Collector()
    with closing(Traces(tmp_path / "hub.sqlite.traces.sqlite")) as traces:
        traces.record("before", "submit")
        make = lambda: Exporter(traces, "http://127.0.0.1:4318", headers={"Authorization": "t"}, transport=httpx.MockTransport(collector))
        yield traces, collector, make


def test_spans_keep_their_ids_and_carry_numbers_but_no_text(world):
    traces, collector, make = world
    exporter = make()
    traces.record("t1", "submit", key=OWNER_TEXT, objective=OWNER_TEXT)
    traces.claim("t1", "a1", "laptop-b")
    traces.record("t1", "event", worker="laptop-b", attempt="a1", start=5.0, end=7.5, type="renew", seq=1)
    traces.record("t1", "event", worker="laptop-b", attempt="a1", start=5.0, end=7.5, type="failure", seq=2,
                  category="timeout", input_tokens=12, cost_usd=0.5, detail=OWNER_TEXT)
    assert exporter.flush()
    assert str(collector.requests[0].url) == "http://127.0.0.1:4318/v1/traces" and collector.requests[0].headers["authorization"] == "t"
    submit, claim, failure = collector.spans()  # neither older spans nor renewals
    assert OWNER_TEXT not in collector.requests[0].content.decode()
    saved = traces.trace("t1")
    assert {s["traceId"] for s in (submit, claim, failure)} == {saved["trace_id"]}
    assert failure["parentSpanId"] == claim["spanId"] and claim["parentSpanId"] == submit["spanId"] and "parentSpanId" not in submit
    assert (failure["startTimeUnixNano"], failure["endTimeUnixNano"], failure["status"]) == ("5000000000", "7500000000", {"code": 2})
    values = {a["key"]: a["value"] for a in failure["attributes"]}
    assert values["gen_ai.usage.input_tokens"] == {"intValue": "12"} and values["relay.cost_usd"] == {"doubleValue": 0.5}
    assert values["relay.failure"] == {"stringValue": "timeout"} and values["relay.machine"] == {"stringValue": "laptop-b"}


def test_nothing_is_lost_or_sent_twice_when_the_collector_is_away(world):
    traces, collector, make = world
    exporter = make()
    traces.record("t1", "submit")
    collector.answers = [httpx.ConnectError("down"), 503, 401]
    assert [exporter.flush() for _ in range(3)] == [False] * 3
    exporter.close()
    again = make()  # the hub restarted
    collector.requests.clear()
    assert again.flush() and again.flush()
    assert len(collector.spans()) == 1


def test_a_batch_the_collector_calls_invalid_does_not_block_the_next(world):
    traces, collector, make = world
    exporter = make()
    traces.record("t1", "submit")
    collector.answers = [400]
    assert exporter.flush()
    traces.record("t2", "submit")
    assert exporter.flush() and len(collector.requests) == 2


@pytest.mark.parametrize("url", ["http://collector.example", "ftp://127.0.0.1", "https://me:token@collector.example",
                                 "https://collector.example?token=x", "collector"])
def test_unsafe_endpoints_are_refused(url):
    with pytest.raises(ValueError):
        check_endpoint(url)


def test_endpoints_and_headers():
    assert check_endpoint("https://collector.example/otlp/") == "https://collector.example/otlp/v1/traces"
    assert check_endpoint("http://localhost:4318/v1/traces") == "http://localhost:4318/v1/traces"
    assert headers_from_env("Authorization=Basic%20abc=, x=1") == {"Authorization": "Basic abc=", "x": "1"}
    assert encode([])["resourceSpans"][0]["scopeSpans"][0]["spans"] == []
