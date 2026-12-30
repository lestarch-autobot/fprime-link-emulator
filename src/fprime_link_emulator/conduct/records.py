"""The files of the record of a conducted run. Standard library only: a job that only reports needs
nothing else."""

from __future__ import annotations

import json
import os
from pathlib import Path


def load_json(path: Path, default):
    """The file, or `default` when there is none or it cannot be read as JSON: a file cut short is
    as good as none, and does not end the run or its reports."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return default


def store_json(path: Path, data) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Its own name: the conductor and the soak job may store the same file at the same time
    temporary = Path(f"{path}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def read_records(run_dir: Path) -> list[dict]:
    path = Path(run_dir) / "passes.jsonl"
    if not path.exists():
        return []
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            # A line cut short by a kill during the append is dropped, wherever it is: its pass is
            # then one that ended without a record, which fails the window it ended in and no other
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def append_record(run_dir: Path, record: dict) -> None:
    path = Path(run_dir) / "passes.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    with path.open("a", encoding="utf-8") as stream:
        if text and not text.endswith("\n"):  # after a line cut short
            stream.write("\n")
        stream.write(json.dumps(record, sort_keys=True) + "\n")
