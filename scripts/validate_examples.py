"""Validate every example against its schema and check that each schema is itself valid.

Usage: python scripts/validate_examples.py
Requires: pip install "jsonschema[format]>=4.18"
"""
import json
import sys
from pathlib import Path

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parent.parent
PAIRS = {
    "examples/diagnose.json": "schemas/task.schema.json",
    "examples/reproduce.json": "schemas/task.schema.json",
    "examples/task.json": "schemas/task.schema.json",
    "examples/handoff.json": "schemas/handoff.schema.json",
    "examples/worker-capabilities.json": "schemas/worker-capabilities.schema.json",
    "examples/lease-event.json": "schemas/lease-event.schema.json",
    "examples/lease-event-steering-ack.json": "schemas/lease-event.schema.json",
    "examples/pipeline.json": "schemas/pipeline.schema.json",
}


def main() -> int:
    failures = 0
    schemas = sorted((ROOT / "schemas").glob("*.schema.json"))
    for schema_path in schemas:
        Draft202012Validator.check_schema(json.loads(schema_path.read_text()))
    covered = set(PAIRS.values())
    for schema_path in schemas:
        rel = schema_path.relative_to(ROOT).as_posix()
        if rel not in covered:
            print(f"MISSING EXAMPLE for {rel}")
            failures += 1
    for example, schema in PAIRS.items():
        validator = Draft202012Validator(
            json.loads((ROOT / schema).read_text()),
            format_checker=Draft202012Validator.FORMAT_CHECKER,
        )
        errors = sorted(validator.iter_errors(json.loads((ROOT / example).read_text())), key=str)
        for err in errors:
            print(f"FAIL {example}: {'/'.join(map(str, err.path)) or '<root>'}: {err.message}")
        failures += len(errors)
        if not errors:
            print(f"ok   {example}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
