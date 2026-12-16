"""Pass plan: dated passes of a mission day, generated from a seed.

The plan is one document for the emulator, which opens the com window only inside its
passes, and for the operations team, which schedules flight activity from it.
"""

from __future__ import annotations

import argparse
import datetime as dt
import random
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from .config import ConfigError, _integer, _mapping, _number, _reject_unknown, load_document

PLAN_VERSION = 1
KINDS = ("morning", "short", "evening")
_PLAN_KEYS = ("pass_plan", "seed", "timezone", "rules", "passes")
_PASS_KEYS = ("name", "kind", "start", "end")


@dataclass(frozen=True)
class Rules:
    """Ranges the passes of a day are drawn from; times of day are local, in hours."""

    morning_start_h: tuple[float, float] = (7.5, 8.5)
    morning_minutes: tuple[float, float] = (8.0, 12.0)
    short_count: tuple[int, int] = (0, 3)
    short_minutes: tuple[float, float] = (15.0, 30.0)
    evening_start_h: tuple[float, float] = (18.0, 19.0)
    evening_minutes: tuple[float, float] = (60.0, 90.0)
    min_gap_minutes: float = 30.0

    @classmethod
    def from_dict(cls, data: Any) -> Rules:
        data = _mapping("rules", data)
        names = [field.name for field in fields(cls)]
        _reject_unknown("rules", data, names)
        values: dict[str, Any] = {}
        for name, value in data.items():
            where = f"rules.{name}"
            if name == "min_gap_minutes":
                values[name] = _number(where, value, 0)
                continue
            if not isinstance(value, (list, tuple)) or len(value) != 2:
                raise ConfigError(f"{where}: expected [lowest, highest]")
            convert = _integer if name == "short_count" else _number
            low, high = (convert(where, item, 0) for item in value)
            if high < low:
                raise ConfigError(f"{where}: highest {high:g} is below lowest {low:g}")
            values[name] = (low, high)
        rules = cls(**values)
        rules.check()
        return rules

    def check(self) -> None:
        """The latest morning pass must end a gap before the earliest evening pass starts."""
        if self.evening_start_h[1] + self.evening_minutes[1] / 60 > 24:
            raise ConfigError("rules: the evening pass may end after midnight")
        morning_end = self.morning_start_h[1] + self.morning_minutes[1] / 60
        if morning_end + self.min_gap_minutes / 60 > self.evening_start_h[0]:
            raise ConfigError("rules: the morning pass may overlap the evening pass or its gap")

    def as_dict(self) -> dict[str, Any]:
        return {key: list(value) if isinstance(value, tuple) else value
                for key, value in asdict(self).items()}  # fmt: skip


@dataclass(frozen=True)
class Pass:
    name: str
    kind: str
    start: dt.datetime
    end: dt.datetime

    def as_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "kind": self.kind,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
        }


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"timezone: unknown time zone {name!r}") from None


def day_passes(day: dt.date, seed: int, zone: ZoneInfo, rules: Rules) -> list[Pass]:
    """Passes of one local day. They depend on the seed and the date only, so a plan that
    is regenerated for a later range holds the same passes for the days in common."""
    rng = random.Random(f"{seed}/passplan/{day.isoformat()}")
    midnight = dt.datetime.combine(day, dt.time(), zone)

    def at(seconds: float) -> dt.datetime:
        # whole seconds; arithmetic in UTC so that a daylight-saving change cannot reorder passes
        moment = midnight.astimezone(dt.timezone.utc) + dt.timedelta(seconds=round(seconds))
        return moment.astimezone(zone)

    def draw(start_h: tuple[float, float], minutes: tuple[float, float]) -> tuple[float, float]:
        start = rng.uniform(*start_h) * 3600
        return start, start + rng.uniform(*minutes) * 60

    morning = draw(rules.morning_start_h, rules.morning_minutes)
    evening = draw(rules.evening_start_h, rules.evening_minutes)
    gap = rules.min_gap_minutes * 60
    durations = [
        rng.uniform(*rules.short_minutes) * 60 for _ in range(rng.randint(*rules.short_count))
    ]
    span_start, span_end = morning[1] + gap, evening[0] - gap
    # drop short passes until those left fit between the morning and evening passes
    while durations and sum(durations) + gap * (len(durations) - 1) > span_end - span_start:
        durations.pop()
    free = span_end - span_start - sum(durations) - gap * max(0, len(durations) - 1)
    offsets = sorted(rng.uniform(0, free) for _ in durations)
    shorts, used = [], 0.0
    for offset, duration in zip(offsets, durations, strict=False):
        start = span_start + offset + used
        shorts.append((start, start + duration))
        used += duration + gap
    passes = [Pass(f"{day.isoformat()}-morning", "morning", at(morning[0]), at(morning[1]))]
    passes += [
        Pass(f"{day.isoformat()}-short-{index + 1}", "short", at(start), at(end))
        for index, (start, end) in enumerate(shorts)
    ]
    passes.append(Pass(f"{day.isoformat()}-evening", "evening", at(evening[0]), at(evening[1])))
    return passes


def generate(
    first_day: dt.date, days: int, seed: int, timezone: str, rules: Rules | None = None
) -> dict[str, Any]:
    """The plan document for ``days`` local days from ``first_day``."""
    rules = rules or Rules()
    rules.check()
    zone = _zone(timezone)
    passes = [
        item
        for offset in range(days)
        for item in day_passes(first_day + dt.timedelta(days=offset), seed, zone, rules)
    ]
    return {
        "pass_plan": PLAN_VERSION,
        "seed": seed,
        "timezone": timezone,
        "rules": rules.as_dict(),
        "passes": [item.as_dict() for item in passes],
    }


def is_plan(data: Any) -> bool:
    return isinstance(data, dict) and "pass_plan" in data


def parse_passes(data: Any) -> list[Pass]:
    """Passes of a plan document: in order, not overlapping, each time with a UTC offset."""
    data = _mapping("pass plan", data)
    _reject_unknown("pass plan", data, _PLAN_KEYS)
    if data.get("pass_plan") != PLAN_VERSION:
        raise ConfigError(
            f"pass_plan: expected version {PLAN_VERSION}, got {data.get('pass_plan')!r}"
        )
    items = data.get("passes")
    if not isinstance(items, list):
        raise ConfigError("passes: expected a list of passes")
    passes: list[Pass] = []
    for index, item in enumerate(items):
        where = f"passes[{index}]"
        item = _mapping(where, item)
        _reject_unknown(where, item, _PASS_KEYS)
        times = []
        for key in ("start", "end"):
            value = item.get(key)
            if isinstance(value, str):
                try:
                    value = dt.datetime.fromisoformat(value)
                except ValueError:
                    value = None
            if not isinstance(value, dt.datetime) or value.tzinfo is None:
                raise ConfigError(f"{where}.{key}: expected a time with a UTC offset, "
                                  "such as 2026-12-16T07:45:00-08:00")  # fmt: skip
            times.append(value)
        if times[1] <= times[0]:
            raise ConfigError(f"{where}: end is not after start")
        if passes and times[0] < passes[-1].end:
            raise ConfigError(f"{where}: starts before the previous pass ends")
        kind = item.get("kind", "short")
        if kind not in KINDS:
            raise ConfigError(f"{where}.kind: expected one of {', '.join(KINDS)}")
        passes.append(Pass(str(item.get("name", f"pass-{index}")), kind, times[0], times[1]))
    return passes


def load_plan(path: str | Path) -> list[Pass]:
    return parse_passes(load_document(path))


class PassPlanSchedule:
    """Com-window schedule of a pass plan: open inside a pass, closed outside.

    Passes are wall-clock times. ``now`` of each call is the caller's clock; the wall clock
    is read at each call, so the two may drift apart over a plan of several days.
    """

    def __init__(self, passes: list[Pass], wall_clock: Callable[[], float] = time.time) -> None:
        self.passes = list(passes)
        self._edges = [(item.start.timestamp(), item.end.timestamp()) for item in passes]
        self._wall_clock = wall_clock

    @classmethod
    def from_dict(cls, data: Any, wall_clock: Callable[[], float] = time.time) -> PassPlanSchedule:
        return cls(parse_passes(data), wall_clock)

    def as_dict(self) -> dict[str, Any]:
        wall = self._wall_clock()
        current = next((item for item in self.passes if item.end.timestamp() > wall), None)
        return {
            "pass_plan": PLAN_VERSION,
            "passes": len(self.passes),
            "current_or_next": None if current is None else current.as_dict(),
        }

    def is_open(self, now: float) -> bool:
        wall = self._wall_clock()
        return any(start <= wall < end for start, end in self._edges)

    def next_change(self, now: float) -> float | None:
        wall = self._wall_clock()
        later = [edge for interval in self._edges for edge in interval if edge > wall]
        return now + (min(later) - wall) if later else None


def _plan_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fprime-link-emulator-plan",
        description="Generate a pass plan: for each day a short morning pass, a few short passes "
        "and a long evening pass, at times drawn from a seed. The emulator reads the plan "
        "(--schedule, or 'schedule load'); the operations team schedules from it.",
    )
    parser.add_argument("--start", help="first local day, YYYY-MM-DD (today)")
    parser.add_argument("--days", default="3", help="number of days (3)")
    parser.add_argument("--seed", default="0", help="random seed (0)")
    parser.add_argument(
        "--timezone", default="UTC", help="time zone of the days, e.g. America/Los_Angeles (UTC)"
    )
    parser.add_argument(
        "--rules", metavar="FILE", help="YAML or JSON mapping that replaces rule defaults"
    )
    parser.add_argument(
        "-o",
        "--output",
        metavar="FILE",
        help="plan file; '.json' selects JSON (standard output, YAML)",
    )
    return parser


def plan_main(argv: list[str] | None = None) -> int:
    args = _plan_parser().parse_args(argv)
    try:
        zone = _zone(args.timezone)
        try:
            first = (
                dt.date.fromisoformat(args.start) if args.start else dt.datetime.now(zone).date()
            )
        except ValueError:
            raise ConfigError(f"--start: expected YYYY-MM-DD, got {args.start!r}") from None
        rules = Rules.from_dict(load_document(args.rules)) if args.rules else Rules()
        plan = generate(first, _integer("--days", args.days, 1), _integer("--seed", args.seed, 0),
                        args.timezone, rules)  # fmt: skip
    except ConfigError as error:
        print(f"fprime-link-emulator-plan: {error}", file=sys.stderr)
        return 2
    if args.output and Path(args.output).suffix.lower() == ".json":
        import json

        text = json.dumps(plan, indent=2) + "\n"
    else:
        text = yaml.safe_dump(plan, sort_keys=False, default_flow_style=None, width=120)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0
