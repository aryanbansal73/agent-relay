import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from parser import parse_csv_line


def test_multiple_fields():
    assert parse_csv_line("red,green,blue") == ["red", "green", "blue"]


def test_trailing_empty_field():
    assert parse_csv_line("red,green,") == ["red", "green", ""]
