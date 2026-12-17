"""Com-window schedule with seeded variation, and the operator override."""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .config import ConfigError, _mapping, _number, _reject_unknown

if TYPE_CHECKING:
    from .passplan import PassPlanSchedule

_ENTRY_KEYS = ("start_s", "duration_s", "start_jitter_s", "duration_jitter_s")


@dataclass(frozen=True)
class WindowEntry:
    """An open interval, in seconds from the schedule epoch (or from each repetition)."""

    start_s: float
    duration_s: float
    start_jitter_s: float = 0.0
    duration_jitter_s: float = 0.0


class WindowSchedule:
    """Open intervals measured from ``epoch``; the window is closed outside them.

    With ``repeat_period_s`` the entries repeat every period. Each entry's start and
    duration vary uniformly within +/- its jitter, drawn from a generator derived from the
    seed, the entry index and the repetition number, so a schedule is reproducible.
    """

    def __init__(
        self,
        entries: list[WindowEntry],
        repeat_period_s: float | None = None,
        seed: int = 0,
        epoch: float = 0.0,
    ) -> None:
        if repeat_period_s is not None:
            for index, entry in enumerate(entries):
                latest_end = (
                    entry.start_s
                    + entry.start_jitter_s
                    + entry.duration_s
                    + entry.duration_jitter_s
                )
                if latest_end > repeat_period_s:
                    raise ConfigError(
                        f"windows[{index}]: latest end {latest_end:g} s exceeds "
                        f"repeat_period_s {repeat_period_s:g}"
                    )
        self.entries = list(entries)
        self.repeat_period_s = repeat_period_s
        self.seed = seed
        self.epoch = epoch
        self._cycle_cache: tuple[int, list[tuple[float, float]]] | None = None

    @classmethod
    def from_dict(cls, data: Any, seed: int = 0, epoch: float = 0.0) -> WindowSchedule:
        data = _mapping("schedule", data)
        _reject_unknown("schedule", data, ("windows", "repeat_period_s"))
        windows = data.get("windows")
        if not isinstance(windows, list):
            raise ConfigError("schedule.windows: expected a list of windows")
        entries = []
        for index, item in enumerate(windows):
            where = f"schedule.windows[{index}]"
            item = _mapping(where, item)
            _reject_unknown(where, item, _ENTRY_KEYS)
            for key in ("start_s", "duration_s"):
                if key not in item:
                    raise ConfigError(f"{where}: missing {key}")
            entries.append(
                WindowEntry(**{key: _number(f"{where}.{key}", item[key], 0) for key in item})
            )
        period = data.get("repeat_period_s")
        if period is not None:
            period = _number("schedule.repeat_period_s", period, 0.001)
        return cls(entries, period, seed, epoch)

    def as_dict(self) -> dict[str, Any]:
        return {
            "repeat_period_s": self.repeat_period_s,
            "windows": [
                {key: getattr(entry, key) for key in _ENTRY_KEYS} for entry in self.entries
            ],
        }

    def intervals(self, cycle: int) -> list[tuple[float, float]]:
        """Resolved (open, close) times of one repetition, on the caller's clock."""
        if self._cycle_cache is not None and self._cycle_cache[0] == cycle:
            return self._cycle_cache[1]
        base = self.epoch + cycle * (self.repeat_period_s or 0.0)
        resolved = []
        for index, entry in enumerate(self.entries):
            rng = random.Random(f"{self.seed}/schedule/{cycle}/{index}")
            start = entry.start_s + rng.uniform(-entry.start_jitter_s, entry.start_jitter_s)
            duration = entry.duration_s + rng.uniform(
                -entry.duration_jitter_s, entry.duration_jitter_s
            )
            start = max(0.0, start)
            resolved.append((base + start, base + start + max(0.0, duration)))
        self._cycle_cache = (cycle, resolved)
        return resolved

    def _cycle(self, now: float) -> int:
        if self.repeat_period_s is None or now < self.epoch:
            return 0
        return int((now - self.epoch) // self.repeat_period_s)

    def is_open(self, now: float) -> bool:
        return any(start <= now < end for start, end in self.intervals(self._cycle(now)))

    def next_change(self, now: float) -> float | None:
        """Time of the next interval edge after ``now``; None when the schedule is over."""
        cycle = self._cycle(now)
        cycles = [cycle] if self.repeat_period_s is None else [cycle, cycle + 1]
        edges = [edge for c in cycles for interval in self.intervals(c) for edge in interval]
        later = [edge for edge in edges if edge > now]
        if later:
            return min(later)
        if self.repeat_period_s is not None and self.entries:
            return self.epoch + (cycle + 1) * self.repeat_period_s
        return None


class WindowController:
    """Com-window state: operator override, else the schedule, else open."""

    def __init__(self) -> None:
        self.schedule: WindowSchedule | PassPlanSchedule | None = None
        self._override: bool | None = None
        self._override_until: float | None = None
        self._last_state: bool | None = None

    def set_schedule(self, schedule: WindowSchedule | PassPlanSchedule | None) -> None:
        self.schedule = schedule

    def set_override(self, is_open: bool, now: float, duration_s: float | None = None) -> None:
        self._override = is_open
        self._override_until = None if duration_s is None else now + duration_s

    def clear_override(self) -> None:
        self._override = None
        self._override_until = None

    def _expire(self, now: float) -> None:
        if self._override_until is not None and now >= self._override_until:
            self.clear_override()

    def source(self, now: float) -> str:
        self._expire(now)
        if self._override is not None:
            return "override"
        return "schedule" if self.schedule is not None else "default"

    def is_open(self, now: float) -> bool:
        self._expire(now)
        if self._override is not None:
            return self._override
        if self.schedule is not None:
            return self.schedule.is_open(now)
        return True

    def is_down(self, now: float) -> bool:
        """True when the closed window is a lost link the flight side can detect: a pass plan,
        after a closed-loop pass. An operator override only discards."""
        self._expire(now)
        is_down = getattr(self.schedule, "is_down", None)  # a pass plan only
        return self._override is None and is_down is not None and is_down(now)

    def next_change(self, now: float) -> float | None:
        """Time at which the state may next change without a command."""
        self._expire(now)
        if self._override is not None:
            return self._override_until
        if self.schedule is not None:
            return self.schedule.next_change(now)
        return None

    def transition(self, now: float) -> bool | None:
        """Return the new state when it differs from the last reported one, else None."""
        state = self.is_open(now)
        if state == self._last_state:
            return None
        self._last_state = state
        return state

    def status(self, now: float) -> dict[str, Any]:
        state = self.is_open(now)
        change = self.next_change(now)
        return {
            "open": state,
            "flight_link": "down" if self.is_down(now) else "up",
            "source": self.source(now),
            "next_change_in_s": None if change is None else round(max(0.0, change - now), 3),
            "schedule": None if self.schedule is None else self.schedule.as_dict(),
        }
