from hashlib import sha256
import json
from pathlib import Path

import jsonschema
import pytest

from relay.reproduce import diagnose, reproduce

ROOT = Path(__file__).resolve().parents[1]


def test_mock_adapter_exchange():
    claim = {"task": json.loads((ROOT / "examples/task.json").read_text()), "task_id": "task1",
             "attempt_id": "attempt1", "plan": {"worker_id": "mock-a", "adapter": "claude-code"}}
    packet = diagnose(claim)
    assert diagnose(claim) == packet
    handoff = packet["handoff"]
    jsonschema.validate(handoff, json.loads((ROOT / "schemas/handoff.schema.json").read_text()))
    # A cannot supply the result to B through prose or a test command.
    evidence = reproduce({"artifacts": handoff["artifacts"]}, packet["artifacts"].__getitem__)
    assert "expected ['red', 'green', '']" in evidence
    assert "observed ['red', 'green,']" in evidence
    with pytest.raises(ValueError, match="integrity"):
        reproduce(handoff, lambda _: "tampered")
    with pytest.raises(ValueError, match="Missing"):
        reproduce(handoff, {}.__getitem__)


def test_passing_input_does_not_confirm_failure():
    sample = "x,y"
    digest = "sha256:" + sha256(sample.encode()).hexdigest()
    with pytest.raises(ValueError, match="does not reproduce"):
        reproduce({"artifacts": [{"kind": "input_sample", "digest": digest}]}, lambda _: sample)
