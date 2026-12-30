"""A pass plan for a long run: blocks of frequent passes from a seed, most of them left alone, some
disturbed.

The run is cut into blocks of `block_s` seconds from an epoch. A block opens with its planning pass
(the one uplink of the block: the test of that kind schedules what the block needs on board), then
data passes with short gaps. Each data pass draws at most one disturbance by weight; most draw none.
The plan file holds the blocks up to the current one and the planning pass of the next, so one
planning pass never has more to schedule than `budget` allows. A block depends on the seed, its
index and the rules only.

Rules (YAML or JSON):

    epoch: 2026-12-30T00:00:00+00:00   # start of block 0
    timezone: America/Los_Angeles
    seed: 20261221
    block_s: 14400
    budget: 58                         # what one planning pass may schedule, in the units of `cost`
    planning: {kind: morning, length_s: [420, 480], cost: 5, gap_s: 330}
    data: {kind: short, length_s: [150, 360], gap_s: [240, 420], cost: 2}
    long: {kind: evening, every: 8, min_length_s: 300, cost: 3}    # every 8th data pass
    drain: {every_blocks: 6, length_s: 1200}   # one long data pass in every 6th block
    silent_every_blocks: 6             # such a block holds its planning pass only (offset by half)
    closed_loop_chance: 0.5
    disturbances:
      none: {weight: 80}
      radio-cut: {weight: 8, fraction: [0.3, 0.8]}   # built in: the radio stops early (radio_end)
      loss: {weight: 6}                              # any other name is for the conductor to act on
      kill: {every_blocks: 2}                        # not drawn: once in every 2nd block
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import random
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from .. import passplan

RADIO_CUT = "radio-cut"
NONE = "none"
PREFIX = "sp-"
# A block enters the plan this long before it starts
AHEAD_S = 20 * 60


class RulesError(Exception):
    """The rules cannot give a plan."""


def _span(where: str, value, least: float = 0) -> tuple[float, float]:
    if (
        not isinstance(value, (list, tuple))
        or len(value) != 2
        or not all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in value)
        or not least <= value[0] <= value[1]
    ):
        raise RulesError(f"{where}: expected [low, high] with {least} <= low <= high")
    return float(value[0]), float(value[1])


def _take(where: str, data, keys: dict) -> dict:
    """The entries of a mapping, each checked by its type or defaulted; an unknown entry is
    refused."""
    if not isinstance(data, dict):
        raise RulesError(f"{where}: expected a mapping")
    unknown = sorted(set(data) - set(keys))
    if unknown:
        raise RulesError(f"{where}: unknown entries {unknown}")
    values = {}
    for key, (kind, default) in keys.items():
        value = data.get(key, default)
        if value is None and default is None and key not in data:
            raise RulesError(f"{where}.{key}: is required")
        if kind == "span":
            value = _span(f"{where}.{key}", value)
        elif kind == "kind":
            if value not in passplan.KINDS:
                raise RulesError(f"{where}.{key}: expected one of {', '.join(passplan.KINDS)}")
        elif isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise RulesError(f"{where}.{key}: expected a number, 0 or more")
        values[key] = value
    return values


@dataclasses.dataclass(frozen=True)
class Choice:
    """One disturbance of the rules: drawn by `weight`, or placed once in every `every_blocks`-th
    block."""

    name: str
    weight: float = 0
    every_blocks: int = 0
    fraction: tuple[float, float] = (0.3, 0.8)  # of radio-cut: where in the pass the radio stops


@dataclasses.dataclass(frozen=True)
class Rules:  # pylint: disable=too-many-instance-attributes
    epoch: dt.datetime
    timezone: str
    seed: int = 0
    block_s: int = 4 * 3600
    budget: float = 58
    planning: dict = dataclasses.field(default_factory=dict)
    data: dict = dataclasses.field(default_factory=dict)
    long: dict | None = None
    drain: dict | None = None
    silent_every_blocks: int = 0
    closed_loop_chance: float = 0.5
    disturbances: tuple[Choice, ...] = ()

    @classmethod
    def from_dict(cls, data) -> Rules:
        if not isinstance(data, dict):
            raise RulesError("rules: expected a mapping")
        names = {field.name for field in dataclasses.fields(cls)}
        unknown = sorted(set(data) - names)
        if unknown:
            raise RulesError(f"rules: unknown entries {unknown}")
        try:
            epoch = data["epoch"]
            epoch = (
                epoch if isinstance(epoch, dt.datetime) else dt.datetime.fromisoformat(str(epoch))
            )
            ZoneInfo(data["timezone"])
        except (KeyError, ValueError, TypeError, ZoneInfoNotFoundError) as error:
            raise RulesError(f"rules: epoch and timezone: {error!r}") from None
        if epoch.tzinfo is None:
            raise RulesError("rules.epoch: expected a time with a UTC offset")
        numbers = _take(
            "rules",
            {
                key: data[key]
                for key in (
                    "seed",
                    "block_s",
                    "budget",
                    "silent_every_blocks",
                    "closed_loop_chance",
                )
                if key in data
            },
            {
                "seed": (int, 0),
                "block_s": (int, 4 * 3600),
                "budget": (float, 58),
                "silent_every_blocks": (int, 0),
                "closed_loop_chance": (float, 0.5),
            },
        )
        planning = _take(
            "planning",
            data.get("planning", {}),
            {
                "kind": ("kind", "morning"),
                "length_s": ("span", (420, 480)),
                "cost": (float, 5),
                "gap_s": (float, 330),
            },
        )
        passes = _take(
            "data",
            data.get("data", {}),
            {
                "kind": ("kind", "short"),
                "length_s": ("span", (150, 360)),
                "gap_s": ("span", (240, 420)),
                "cost": (float, 2),
            },
        )
        long = data.get("long")
        if long is not None:
            long = _take(
                "long",
                long,
                {
                    "kind": ("kind", "evening"),
                    "every": (int, None),
                    "min_length_s": (float, 300),
                    "cost": (float, 3),
                },
            )
        drain = data.get("drain")
        if drain is not None:
            drain = _take("drain", drain, {"every_blocks": (int, None), "length_s": (float, None)})
        choices = []
        for name, entry in (data.get("disturbances") or {}).items():
            entry = _take(
                f"disturbances.{name}",
                entry or {},
                {"weight": (float, 0), "every_blocks": (int, 0), "fraction": ("span", (0.3, 0.8))},
            )
            if not passplan.NAME.fullmatch(str(name)):
                raise RulesError(f"disturbances.{name}: expected letters, digits, '.', '_' and '-'")
            if bool(entry["weight"]) == bool(entry["every_blocks"]) and name != NONE:
                raise RulesError(f"disturbances.{name}: give weight or every_blocks, one of them")
            if entry["fraction"][1] > 1 or entry["fraction"][0] <= 0:
                raise RulesError(f"disturbances.{name}.fraction: expected within (0, 1]")
            choices.append(
                Choice(str(name), entry["weight"], int(entry["every_blocks"]), entry["fraction"])
            )
        rules = cls(
            epoch=epoch,
            timezone=data["timezone"],
            planning=planning,
            data=passes,
            long=long,
            drain=drain,
            disturbances=tuple(choices),
            **numbers,
        )
        rules.check()
        return rules

    def check(self) -> None:
        if self.block_s <= 0 or not 0 <= self.closed_loop_chance <= 1:
            raise RulesError("rules: block_s must be above 0 and closed_loop_chance within [0, 1]")
        if self.data["length_s"][0] <= 0 or self.planning["length_s"][0] <= 0:
            raise RulesError("rules: a pass is longer than 0 s")
        if self.long is not None and self.long["every"] < 1:
            raise RulesError("long.every: must be at least 1")
        if self.drain is not None and (
            self.drain["every_blocks"] < 1 or self.drain["length_s"] <= 0
        ):
            raise RulesError("drain: every_blocks must be at least 1 and length_s above 0")
        if self.planning["length_s"][1] + self.planning["gap_s"] >= self.block_s:
            raise RulesError(
                "rules: a block is too short for its planning pass and the gap before the next"
            )
        if self.planning["cost"] > self.budget:
            raise RulesError("rules: the budget does not cover the planning pass")


def load_rules(path: Path) -> Rules:
    try:
        return Rules.from_dict(yaml.safe_load(Path(path).read_text(encoding="utf-8")))
    except (OSError, yaml.YAMLError) as error:
        raise RulesError(f"{path}: {error}") from None


def block(index: int, rules: Rules) -> list[dict]:  # pylint: disable=too-many-locals
    """The passes of one block, as entries of a plan document."""
    rng = random.Random(f"{rules.seed}/{index}")
    zone = ZoneInfo(rules.timezone)
    start = rules.epoch + dt.timedelta(seconds=index * rules.block_s)
    limit = start + dt.timedelta(seconds=rules.block_s - rules.planning["gap_s"])
    drawn = [choice for choice in rules.disturbances if choice.weight > 0]
    placed = [
        choice
        for choice in rules.disturbances
        if choice.every_blocks and index % choice.every_blocks == 0
    ]

    def entry(name: str, kind: str, first: dt.datetime, seconds: float) -> dict:
        return {
            "name": name,
            "kind": kind,
            "start": first.astimezone(zone).isoformat(),
            "end": (first + dt.timedelta(seconds=seconds)).astimezone(zone).isoformat(),
            "loop": "closed" if rng.random() < rules.closed_loop_chance else "open",
        }

    seconds = rng.randint(*map(round, rules.planning["length_s"]))
    passes = [entry(f"{PREFIX}{index:04d}-plan", rules.planning["kind"], start, seconds)]
    at = start + dt.timedelta(seconds=seconds)
    silent = (
        rules.silent_every_blocks
        and index % rules.silent_every_blocks == rules.silent_every_blocks // 2
    )
    drain = rules.drain is not None and index % rules.drain["every_blocks"] == 0 and not silent
    spent, number = rules.planning["cost"], 0
    while not silent:
        number += 1
        first = at + dt.timedelta(seconds=rng.randint(*map(round, rules.data["gap_s"])))
        seconds = rng.randint(*map(round, rules.data["length_s"]))
        kind, cost = rules.data["kind"], rules.data["cost"]
        if rules.long is not None and number % rules.long["every"] == 0:
            kind, cost = rules.long["kind"], rules.long["cost"]
            seconds = max(seconds, round(rules.long["min_length_s"]))
        if drain and number == 1:
            seconds = round(rules.drain["length_s"])
        # Drawn for every pass, used or not: a pass does not change with what comes before it
        choice = rng.choices(drawn, [item.weight for item in drawn])[0] if drawn else None
        fraction = rng.random()
        if first + dt.timedelta(seconds=seconds) > limit or spent + cost > rules.budget:
            break
        item = entry(f"{PREFIX}{index:04d}-{number:02d}", kind, first, seconds)
        if choice is not None and choice.name != NONE and not (drain and number == 1):
            _disturb(item, choice, fraction, first, seconds, zone)
        passes.append(item)
        spent += cost
        at = first + dt.timedelta(seconds=seconds)
    # Once in the block, on a pass that drew nothing; when every pass drew something, not in this
    # block
    for choice in placed:
        free = [
            item
            for item in passes[1:]
            if "disturbance" not in item and not (drain and item is passes[1])
        ]
        if free:
            item = rng.choice(free)
            first, last = (dt.datetime.fromisoformat(item[key]) for key in ("start", "end"))
            _disturb(item, choice, rng.random(), first, (last - first).total_seconds(), zone)
    return passes


def _disturb(
    item: dict, choice: Choice, fraction: float, first: dt.datetime, seconds: float, zone
) -> None:
    item["disturbance"] = choice.name
    if choice.name == RADIO_CUT:
        low, high = choice.fraction
        cut = max(1, round(seconds * (low + fraction * (high - low))))
        item["radio_end"] = (first + dt.timedelta(seconds=cut)).astimezone(zone).isoformat()


def visible(now: dt.datetime, rules: Rules) -> list[dict]:
    """The passes the plan holds at `now`: every block so far, and the planning pass of the next."""
    current = max(0, int(((now - rules.epoch).total_seconds() + AHEAD_S) // rules.block_s))
    passes = [item for index in range(current + 1) for item in block(index, rules)]
    return passes + block(current + 1, rules)[:1]


def roll(plan: Path, rules: Rules, now: dt.datetime) -> bool:
    """Bring the plan file up to `now`; True when it changed. Passes of another planner that ended
    before the epoch stay: they are on record."""
    plan = Path(plan)
    try:
        document = json.loads(plan.read_text(encoding="utf-8"))
    except FileNotFoundError:
        document = {
            "pass_plan": passplan.PLAN_VERSION,
            "seed": rules.seed,
            "timezone": rules.timezone,
            "passes": [],
        }
    kept = [
        item
        for item in document.get("passes", [])
        if not item["name"].startswith(PREFIX)
        and dt.datetime.fromisoformat(item["end"]) < rules.epoch
    ]
    # A pass that has started is on record as it was planned: rules that change later change
    # what is still to come, after the last pass that started
    started = [
        item
        for item in document.get("passes", [])
        if item["name"].startswith(PREFIX) and dt.datetime.fromisoformat(item["start"]) <= now
    ]
    held = max((dt.datetime.fromisoformat(item["end"]) for item in started), default=None)
    names = {item["name"] for item in started}
    to_come = [
        item
        for item in visible(now, rules)
        if item["name"] not in names
        and dt.datetime.fromisoformat(item["start"]) > max(now, held or now)
    ]
    # A plan that holds none of them yet is new: it takes the blocks so far as the rules give them
    passes = kept + (started + to_come if started else visible(now, rules))
    if passes == document.get("passes") and plan.exists():
        return False
    document["passes"] = passes
    passplan.parse_passes(
        document
    )  # a plan the emulator and the conductor would refuse is not written
    plan.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(f"{plan}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    temporary.replace(plan)
    return True


def main(argv: list[str] | None = None) -> int:
    """Write the plan of a long run as it stands now, from its rules."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="fprime-link-emulator-stressplan", description=main.__doc__
    )
    parser.add_argument("rules", type=Path, help="rules of the plan (YAML)")
    parser.add_argument("plan", type=Path, help="pass plan to write (JSON)")
    parser.add_argument("--at", help="write the plan as of this time (ISO 8601) and not of now")
    parser.add_argument(
        "--blocks", type=int, help="print the passes of this many blocks and write nothing"
    )
    args = parser.parse_args(argv)
    try:
        rules = load_rules(args.rules)
        if args.blocks is not None:
            for index in range(args.blocks):
                for item in block(index, rules):
                    print(
                        f"{item['start']}  {item['name']:16} {item['kind']:8} {item['loop']:6} "
                        f"{item.get('disturbance', '')}"
                    )
            return 0
        now = dt.datetime.fromisoformat(args.at) if args.at else dt.datetime.now(dt.timezone.utc)
        changed = roll(args.plan, rules, now)
    except (RulesError, passplan.ConfigError, ValueError, OSError) as error:
        print(f"fprime-link-emulator-stressplan: {error}")
        return 2
    print(f"{args.plan}: {'written' if changed else 'unchanged'}")
    return 0
