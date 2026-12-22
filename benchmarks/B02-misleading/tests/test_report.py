import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from report import make_report


def test_none_is_reported_as_empty():
    # Traceback points through make_report/render; root cause is normalize's strip call.
    assert make_report(None) == "<p></p>"
