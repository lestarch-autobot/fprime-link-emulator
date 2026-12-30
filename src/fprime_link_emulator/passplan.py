"""Pass plan: dated passes of a mission day, generated from a seed.

The plan is one document for the emulator, which opens the com window only inside its
passes, and for the operations team, which schedules flight activity from it.
"""

from __future__ import annotations

import argparse
import datetime as dt
import random
import re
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
MAX_SHORT_PASSES = 24
# A name is written into file names, commands and generated sources by the tools that read a plan
NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
_PLAN_KEYS = ("pass_plan", "seed", "timezone", "rules", "passes")
LOOPS = ("open", "closed")
_PASS_KEYS = ("name", "kind", "start", "end", "loop", "radio_end", "disturbance")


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
    # chance that a pass is closed-loop: at its end the flight connection is dropped as well
    closed_loop_chance: float = 0.5
    # chance that the radio of a short or evening pass stops before the planned end, and when:
    # the part of the pass that has run, as a fraction of its length
    early_stop_chance: float = 0.25
    early_stop_fraction: tuple[float, float] = (0.5, 0.9)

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
            if name.endswith("_chance"):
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
        """Every pass has a length, and the rules cannot give passes closer than the gap: the
        morning and evening passes of a day, or the evening pass and the next morning pass."""
        for name in ("morning_minutes", "short_minutes", "evening_minutes"):
            if getattr(self, name)[0] <= 0:
                raise ConfigError(f"rules.{name}: a pass must last longer than 0 minutes")
        for name in ("closed_loop_chance", "early_stop_chance"):
            if getattr(self, name) > 1:
                raise ConfigError(f"rules.{name}: a chance is from 0 to 1")
        if not 0 < self.early_stop_fraction[0] <= self.early_stop_fraction[1] < 1:
            raise ConfigError("rules.early_stop_fraction: expected fractions above 0 and below 1")
        if self.short_count[1] > MAX_SHORT_PASSES:
            raise ConfigError(f"rules.short_count: at most {MAX_SHORT_PASSES} short passes a day")
        if self.evening_start_h[1] + self.evening_minutes[1] / 60 > 24:
            raise ConfigError("rules: the evening pass may end after midnight")
        morning_end = self.morning_start_h[1] + self.morning_minutes[1] / 60
        if morning_end + self.min_gap_minutes / 60 > self.evening_start_h[0]:
            raise ConfigError("rules: the morning pass may overlap the evening pass or its gap")
        # a day of 23 hours (daylight saving) brings the next morning one hour closer
        evening_end = self.evening_start_h[1] + self.evening_minutes[1] / 60
        if evening_end + self.min_gap_minutes / 60 > 23 + self.morning_start_h[0]:
            raise ConfigError(
                "rules: the evening pass may overlap the next morning pass or its gap"
            )

    def as_dict(self) -> dict[str, Any]:
        return {key: list(value) if isinstance(value, tuple) else value
                for key, value in asdict(self).items()}  # fmt: skip


@dataclass(frozen=True)
class Pass:
    name: str
    kind: str
    start: dt.datetime
    end: dt.datetime
    # "closed": the link reports its loss, the flight connection is dropped when the radio stops and
    # refused until the next pass. "open": data is discarded and the flight side is told nothing.
    loop: str = "open"
    # When the radio stops, if before the planned end. The flight plan knows the planned end only.
    radio_end: dt.datetime | None = None
    # Name of what disturbs the pass in a conducted run (conduct/). The proxy does not read it.
    disturbance: str | None = None

    @property
    def stop(self) -> dt.datetime:
        """When the link is lost: the radio stop, else the planned end."""
        return self.radio_end if self.radio_end is not None else self.end

    def as_dict(self) -> dict[str, str]:
        data = {
            "name": self.name,
            "kind": self.kind,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "loop": self.loop,
        }
        if self.radio_end is not None:
            data["radio_end"] = self.radio_end.isoformat()
        if self.disturbance is not None:
            data["disturbance"] = self.disturbance
        return data


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f"timezone: unknown time zone {name!r}") from None


def day_passes(day: dt.date, seed: int, zone: ZoneInfo, rules: Rules) -> list[Pass]:
    """Passes of one local day. They depend on the seed and the date only, so a plan that
    is regenerated for a later range holds the same passes for the days in common."""
    rng = random.Random(f"{seed}/passplan/{day.isoformat()}")
    midnight = dt.datetime.combine(day, dt.time())

    def span(start: float, end: float) -> tuple[dt.datetime, dt.datetime]:
        # The start is a local time of day, also on a day with a daylight-saving change; the
        # end is the start plus the length, so a pass keeps its length. Whole seconds.
        local = (midnight + dt.timedelta(seconds=round(start))).replace(tzinfo=zone)
        first = local.astimezone(dt.timezone.utc)
        last = first + dt.timedelta(seconds=round(end - start))
        return first.astimezone(zone), last.astimezone(zone)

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
    # a generator of its own: the loop and radio stop of a pass do not move the pass times of a seed
    link = random.Random(f"{seed}/passlink/{day.isoformat()}")

    def build(name: str, kind: str, start: float, end: float) -> Pass:
        first, last = span(start, end)
        closed, early = link.random() < rules.closed_loop_chance, link.random()
        fraction = link.uniform(*rules.early_stop_fraction)
        radio_end = None
        if kind != "morning" and early < rules.early_stop_chance:
            seconds = round((last - first).total_seconds() * fraction)
            if 0 < seconds < (last - first).total_seconds():
                radio_end = (first + dt.timedelta(seconds=seconds)).astimezone(zone)
        return Pass(f"{day.isoformat()}-{name}", kind, first, last, LOOPS[closed], radio_end)

    passes = [build("morning", "morning", *morning)]
    passes += [
        build(f"short-{index + 1}", "short", start, end)
        for index, (start, end) in enumerate(shorts)
    ]
    passes.append(build("evening", "evening", *evening))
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
    plan = {
        "pass_plan": PLAN_VERSION,
        "seed": seed,
        "timezone": timezone,
        "rules": rules.as_dict(),
        "passes": [item.as_dict() for item in passes],
    }
    parse_passes(plan)  # a plan that is written is a plan that loads
    return plan


def is_plan(data: Any) -> bool:
    return isinstance(data, dict) and "pass_plan" in data


def parse_passes(data: Any) -> list[Pass]:
    """Passes of a plan document: in order, not overlapping, each time with a UTC offset."""
    data = _mapping("pass plan", data)
    _reject_unknown("pass plan", data, _PLAN_KEYS)
    version = data.get("pass_plan")
    if type(version) is not int or version != PLAN_VERSION:
        raise ConfigError(
            f"pass_plan: expected version {PLAN_VERSION}, got {data.get('pass_plan')!r}"
        )
    if not isinstance(data.get("timezone"), str):
        raise ConfigError("timezone: expected the name of a time zone")
    _zone(data["timezone"])
    items = data.get("passes")
    if not isinstance(items, list):
        raise ConfigError("passes: expected a list of passes")
    passes: list[Pass] = []
    for index, item in enumerate(items):
        where = f"passes[{index}]"
        item = _mapping(where, item)
        _reject_unknown(where, item, _PASS_KEYS)
        times = []
        for key in ("start", "end", "radio_end"):
            value = item.get(key)
            if key == "radio_end" and value is None:
                times.append(None)
                continue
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
        name = item.get("name", f"pass-{index}")
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ConfigError(f"{where}.name: expected letters, digits, '.', '_' and '-'")
        if any(name == other.name for other in passes):
            raise ConfigError(f"{where}.name: {name!r} is the name of an earlier pass")
        if times[2] is not None and not times[0] < times[2] <= times[1]:
            raise ConfigError(f"{where}.radio_end: expected a time after start and not after end")
        loop = item.get("loop", "open")
        if loop not in LOOPS:
            raise ConfigError(f"{where}.loop: expected one of {', '.join(LOOPS)}")
        disturbance = item.get("disturbance")
        if disturbance is not None and (
            not isinstance(disturbance, str) or not NAME.fullmatch(disturbance)
        ):
            raise ConfigError(f"{where}.disturbance: expected letters, digits, '.', '_' and '-'")
        passes.append(Pass(name, kind, times[0], times[1], loop, times[2], disturbance))
    return passes


def load_plan(path: str | Path) -> list[Pass]:
    return parse_passes(load_document(path))


class PassPlanSchedule:
    """Com-window schedule of a pass plan: open inside a pass until its radio stops, closed outside.

    After a closed-loop pass the link is down as well (``is_down``) until the next pass starts.

    Passes are wall-clock times. ``now`` of each call is the caller's clock; the wall clock
    is read at each call, so the two may drift apart over a plan of several days.
    """

    def __init__(self, passes: list[Pass], wall_clock: Callable[[], float] = time.time) -> None:
        self.passes = list(passes)
        self._edges = [(item.start.timestamp(), item.stop.timestamp()) for item in passes]
        self._wall_clock = wall_clock

    @classmethod
    def from_dict(cls, data: Any, wall_clock: Callable[[], float] = time.time) -> PassPlanSchedule:
        return cls(parse_passes(data), wall_clock)

    def as_dict(self) -> dict[str, Any]:
        wall = self._wall_clock()
        current = next((item for item in self.passes if item.stop.timestamp() > wall), None)
        return {
            "pass_plan": PLAN_VERSION,
            "passes": len(self.passes),
            "current_or_next": None if current is None else current.as_dict(),
        }

    def is_open(self, now: float) -> bool:
        wall = self._wall_clock()
        return any(start <= wall < end for start, end in self._edges)

    def is_down(self, now: float) -> bool:
        """True between the radio stop of a closed-loop pass and the start of the next pass."""
        wall = self._wall_clock()
        if any(start <= wall < end for start, end in self._edges):
            return False
        ended = [
            item for item, (_, end) in zip(self.passes, self._edges, strict=True) if end <= wall
        ]
        return bool(ended) and ended[-1].loop == "closed"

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
    except OverflowError:
        print("fprime-link-emulator-plan: the days planned run past the last date", file=sys.stderr)
        return 2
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
