"""Synthetic agent for the Rust worker's `kind: mock` adapter.

Run inside the sandbox as `python3 -I /opt/relay/relay/mock_agent.py` with the
repository mounted read-only at /opt/relay. Standard library only. Reads the
job from $RELAY_JOB and prints relay-jsonl (one JSON object per line) on
stdout, reproducing relay/worker.py's mock behavior:

- a `no_change` result whose handoff_id is "ho_" + sha256("<adapter>:<attempt_id>"),
- for the `parser-handoff` pipeline, the same diagnose/reproduce flow as
  relay.worker._handoff, using the memory API through $HTTP_PROXY with the
  lease-bound $RELAY_LEASE_TOKEN,
- `simulate` from job.json: `rate_limited` prints a rate-limit failure,
  `sleep_seconds` prints two progress lines and then sleeps. While it sleeps it polls
  steering.jsonl next to job.json (/job/steering.jsonl, written by the supervisor) and reflects
  each new steering message in a progress line and in the final progress text.
"""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request

# -I drops the script directory from sys.path; import relay.reproduce from the checkout.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ZERO_USAGE = {"source": "client_estimate", "input_tokens": 0, "output_tokens": 0, "cost_usd": 0}


def emit(record):
    sys.stdout.write(json.dumps(record) + "\n")
    sys.stdout.flush()


def handoff_identity(adapter, attempt_id):
    return "ho_" + sha256(f"{adapter}:{attempt_id}".encode()).hexdigest()


def opener():
    """An opener that uses only the proxy named in the environment (or none)."""
    proxy = os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
    proxies = {"http": proxy} if proxy else {}
    return urllib.request.build_opener(urllib.request.ProxyHandler(proxies))


class Memory:
    def __init__(self, hub_url, token):
        self.hub_url = hub_url.rstrip("/")
        self.token = token
        self.opener = opener()

    def call(self, tool, payload):
        request = urllib.request.Request(
            f"{self.hub_url}/v1/memory/{tool}",
            data=json.dumps(payload).encode(),
            headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self.opener.open(request, timeout=30) as response:
                return json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            raise ValueError(f"Memory {tool} returned {exc.code}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise ValueError(f"Memory {tool} unreachable: {exc}") from None


def handoff(job):
    """Mirror relay.worker._handoff: diagnose publishes, reproduce verifies."""
    from relay.reproduce import diagnose, reproduce

    token = os.environ.get("RELAY_LEASE_TOKEN")
    hub_url = job.get("hub_url")
    if not token or not hub_url:
        raise ValueError("The parser-handoff pipeline needs a memory token and hub_url")
    memory = Memory(hub_url, token)
    claim = {k: job[k] for k in ("task_id", "attempt_id", "lease_id", "task", "plan")}

    if "propose_handoff" in claim["task"]["allowed_actions"]:
        claim["created_at"] = datetime.now(timezone.utc).isoformat()
        saved = memory.call("handoffs", diagnose(claim))
        return saved["handoff_id"], "Published a provisional parser failure"

    def read(digest):
        return memory.call("artifact", {"digest": digest})["content"]

    for item in memory.call("search", {"query": "parser"}):
        if (item["base_commit"] == claim["task"]["base_commit"]
                and item["author"]["adapter"] != claim["plan"]["adapter"]):
            return item["handoff_id"], reproduce(item, read)
    raise ValueError("No parser handoff from another adapter at this revision")


class Steering:
    """Reads steering.jsonl beside job.json; each message is reported once, in arrival order."""

    def __init__(self, job_path):
        self.path = Path(job_path).parent / "steering.jsonl"
        self.seen = set()
        self.messages = []

    def poll(self):
        try:
            lines = self.path.read_text().splitlines()
        except (OSError, ValueError):
            return []
        fresh = []
        for line in lines:
            try:
                record = json.loads(line)
                key, text = record["steering_message_id"], str(record["message"])[:500]
            except (ValueError, KeyError, TypeError):
                continue  # a partly written line is read again on the next poll
            if key not in self.seen:
                self.seen.add(key)
                self.messages.append(text)
                fresh.append(text)
        return fresh

    def sleep(self, seconds):
        """Sleep, reflecting steering messages as they arrive."""
        end = time.monotonic() + seconds
        while True:
            for text in self.poll():
                emit({"type": "progress", "text": f"Mock agent received steering: {text}"})
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(0.2, left))


def main():
    job_path = os.environ.get("RELAY_JOB", "/job/job.json")
    try:
        job = json.loads(Path(job_path).read_text())
        adapter, attempt_id = job["plan"]["adapter"], job["attempt_id"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        emit({"type": "failure", "category": "adapter_error", "retryable": False,
              "detail": f"Cannot read the job: {type(exc).__name__}"})
        return 1

    steering = Steering(job_path)
    simulate = job.get("simulate") or {}
    limited = simulate.get("rate_limited")
    if limited:
        resets = datetime.now(timezone.utc) + timedelta(seconds=int(limited.get("resets_in_seconds", 300)))
        emit({"type": "failure", "category": "rate_limited", "retryable": True,
              "detail": "Simulated provider rate limit",
              "resets_at": resets.replace(microsecond=0).isoformat().replace("+00:00", "Z")})
        return 0
    if simulate.get("sleep_seconds"):
        emit({"type": "progress", "text": "Mock agent started a long run"})
        emit({"type": "progress", "text": "Mock agent is still working"})
        steering.sleep(float(simulate["sleep_seconds"]))
    steering.poll()

    received = f"; steering received: {' | '.join(steering.messages)}" if steering.messages else ""
    emit({"type": "progress", "text": f"Mock {adapter} read the job{received}"[:500]})
    result = {"type": "result", "outcome": "no_change",
              "handoff_id": handoff_identity(adapter, attempt_id), "usage": ZERO_USAGE}
    if steering.messages:
        result["evidence"] = f"Steering received: {' | '.join(steering.messages)}"[:500]
    if job.get("task", {}).get("pipeline") == "parser-handoff":
        try:
            handoff_id, evidence = handoff(job)
        except (ValueError, KeyError, TypeError) as exc:
            emit({"type": "failure", "category": "adapter_error", "retryable": False,
                  "detail": str(exc)[:500]})
            return 0
        result.update(outcome="report", handoff_id=handoff_id, evidence=evidence[:500])
    emit(result)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
