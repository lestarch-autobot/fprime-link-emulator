"""The files of the record of a conducted run. Standard library only: a job that only reports needs
nothing else."""

from __future__ import annotations

import json
import os
from pathlib import Path


def load_json(path: Path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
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
    for number, line in enumerate(lines):
        try:
            records.append(json.loads(line))
        except ValueError:
            # A last line cut short by a kill during the append is dropped; anywhere else the record
            # is damaged
            if number != len(lines) - 1:
                raise
    return records


def append_record(run_dir: Path, record: dict) -> None:
    path = Path(run_dir) / "passes.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    with path.open("a", encoding="utf-8") as stream:
        if text and not text.endswith("\n"):  # after a line cut short
            stream.write("\n")
        stream.write(json.dumps(record, sort_keys=True) + "\n")
