"""Local B03 mocks that exchange a content-addressed sample of the B01 failure."""

from collections.abc import Callable
from hashlib import sha256
from importlib import util
from pathlib import Path
import re


_FIXTURE = Path(__file__).resolve().parents[1] / "benchmarks/B01-parser-demo/src/parser.py"
_SPEC = util.spec_from_file_location("relay_b01_fixture", _FIXTURE)
_PARSER = util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_PARSER)

# Fixture revision and timestamp used as defaults for synthetic benchmark records.
_FIXTURE_COMMIT = "d9a1dca16e2e4333d780bdc7211de103f9af347e"
_FIXTURE_TIME = "2026-12-19T05:46:57Z"


def _digest(data: bytes) -> str:
    return "sha256:" + sha256(data).hexdigest()


def _failure(sample: str) -> str:
    expected = sample.split(",")
    actual = _PARSER.parse_csv_line(sample)
    if actual == expected:
        raise ValueError("The sample does not reproduce the parser failure")
    return f"Parser reproduced the failure on {sample!r}: expected {expected!r}, observed {actual!r}."


def diagnose(claim: dict) -> dict:
    """Adapter A exercises the fixture and packages the input for adapter B."""
    task, plan = claim["task"], claim["plan"]
    sample = "red,green,"
    finding = _failure(sample)
    content = sample.encode()
    digest = _digest(content)
    identity = sha256(f"{plan['adapter']}:{claim['attempt_id']}".encode()).hexdigest()
    handoff = {
        "schema_version": 1,
        "handoff_id": f"ho_{identity}",
        "project": task["project"],
        "task_id": claim["task_id"],
        "attempt_id": claim["attempt_id"],
        "author": {"worker_id": plan["worker_id"], "adapter": plan["adapter"], "account_alias": "personal"},
        "objective": task["objective"],
        "base_commit": task.get("base_commit", _FIXTURE_COMMIT),
        "created_at": claim.get("created_at", _FIXTURE_TIME),
        "sensitivity": task["classification"],
        "status": "provisional",
        "observations": [{"text": finding, "confidence": "verified", "evidence": [digest]}],
        "artifacts": [{"kind": "input_sample", "digest": digest, "bytes": len(content)}],
        "next_steps": ["Run the bundled parser on the attached input sample."],
    }
    return {"handoff": handoff, "artifacts": {digest: sample}}


def reproduce(handoff: dict, read_artifact: Callable[[str], str]) -> str:
    """Adapter B checks the referenced sample and independently executes the fixture."""
    artifacts = handoff.get("artifacts") if isinstance(handoff, dict) else None
    if not isinstance(artifacts, list) or not all(isinstance(a, dict) for a in artifacts):
        raise ValueError("Invalid handoff artifact list")
    samples = [a for a in artifacts if a.get("kind") == "input_sample"]
    if len(samples) != 1:
        raise ValueError("Expected exactly one input sample")
    reference = samples[0]
    digest = reference.get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("Invalid sample digest")
    try:
        sample = read_artifact(digest)
    except (LookupError, FileNotFoundError) as exc:
        raise ValueError("Missing input sample") from exc
    if not isinstance(sample, str) or len(sample) > 4096:
        raise ValueError("Expected a small UTF-8 input sample")
    content = sample.encode()
    if _digest(content) != digest or reference.get("bytes", len(content)) != len(content):
        raise ValueError("Input sample integrity check failed")
    return _failure(sample)
