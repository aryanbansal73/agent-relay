"""Independently verify a subscription report's loop fix on the bundled B01 fixture."""
from difflib import unified_diff
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
SUPERVISOR = ROOT / "supervisor/target/release/relay-supervisor"
BASE = "fd6453a3a17820bfd45bf3b0d4c66d22a47e0f45c65c0c8b67152e6433d16a42"
CHECKS = """
from itertools import product
import json
cases = [''.join(c) for n in range(9) for c in product(',a', repeat=n)]
print(json.dumps({'cases': len(cases), 'failed': sum(parse_csv_line(s) != s.split(',') for s in cases),
                  'example': parse_csv_line('red,green,')}))
"""


def check(source):
    with TemporaryDirectory() as work:
        Path(work, "check.py").write_text(source + CHECKS)
        result = subprocess.run(
            [SUPERVISOR, work, "5", "/opt/homebrew/bin/python3.12", "-ISB", "check.py"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=10, env={},
        )
        if result.returncode:
            raise ValueError("Offline verification failed. Check supervisor/README.md.")
        return json.loads(result.stdout)


def verify(report):
    if not re.search(r"(?m)^for (?:i|index) in range\(len\(line\)\):[ \t]*$", report):
        raise ValueError("No supported B01 loop correction in this report")
    source = (ROOT / "benchmarks/B01-parser-demo/src/parser.py").read_bytes()
    if sha256(source).hexdigest() != BASE:
        raise ValueError("Unexpected B01 revision")
    # No generated code is ever executed. Apply one known edit in a disposable copy.
    before = source.decode()
    after = re.sub(r"(?m)^    for index in range.*$", "    for index in range(len(line)):", before)
    patch = "".join(unified_diff(before.splitlines(True), after.splitlines(True),
                                 "a/src/parser.py", "b/src/parser.py"))
    baseline, corrected = check(before), check(after)
    if not baseline["failed"] or corrected != {"cases": 511, "failed": 0, "example": ["red", "green", ""]}:
        raise ValueError("Unexpected B01 regression result")
    return {"before": baseline, "after": corrected, "patch": patch}
