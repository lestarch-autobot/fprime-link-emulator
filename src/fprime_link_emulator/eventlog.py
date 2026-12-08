"""Timestamped JSON-lines event log."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import IO, Any

FORWARD = "forward"


class EventLog:
    """Writes one JSON object per event: UTC time, seconds since start, event, fields."""

    def __init__(
        self,
        stream: IO[str] | None = None,
        log_forwards: bool = True,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._stream = stream
        self.log_forwards = log_forwards
        self._monotonic = monotonic
        self._wall = wall
        self._start = monotonic()

    @classmethod
    def open(cls, path: str | None, log_forwards: bool = True) -> EventLog:
        stream = open(path, "a", encoding="utf-8") if path else None  # noqa: SIM115
        return cls(stream, log_forwards)

    def event(self, name: str, direction: str | None = None, **fields: Any) -> None:
        if self._stream is None or (name == FORWARD and not self.log_forwards):
            return
        record: dict[str, Any] = {
            "time": self._wall().isoformat(timespec="microseconds"),
            "t": round(self._monotonic() - self._start, 6),
            "event": name,
        }
        if direction is not None:
            record["dir"] = direction
        record.update(fields)
        self._stream.write(json.dumps(record, separators=(",", ":")) + "\n")
        if name != FORWARD:
            self._stream.flush()

    def flush(self) -> None:
        if self._stream is not None:
            self._stream.flush()

    def close(self) -> None:
        if self._stream is not None:
            self._stream.close()
            self._stream = None
