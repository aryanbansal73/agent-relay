"""Tiny parser fixture for benchmark task examples/task.json."""


def parse_csv_line(line: str) -> list[str]:
    """Split a simple comma-separated line, retaining empty final fields."""
    fields = []
    start = 0
    for index in range(len(line) - 1):  # planted off-by-one: final delimiter is skipped
        if line[index] == ",":
            fields.append(line[start:index])
            start = index + 1
    fields.append(line[start:])
    return fields
