"""Growth of the resources of a run: samples taken at each pass, and the trend of each series.

A sample is one line of samples.jsonl in the run directory: {"time": ISO 8601, "values": {name:
number}}. A series is judged by a least-squares line over the samples since the last restart of what
is measured. A limit names what a series must not reach; the trend then says when it would.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from pathlib import Path

SAMPLES = "samples.jsonl"
# A trend is stated only from this many samples, and only when the line fits them this well
MIN_SAMPLES = 10
MIN_R_SQUARED = 0.7


@dataclasses.dataclass(frozen=True)
class Rule:
    """What is asked of one series. `rise_percent` fails a fitted rise of at least that much over
    the samples (a leak); `limit` gives the value the series must not reach, for the projection.
    `resets_on` names a series whose change starts the samples afresh: memory starts again when the
    start count changes."""

    name: str
    rise_percent: float | None = None
    limit: float | None = None
    resets_on: str | None = None
    fail: bool = False  # a rise fails the report; by default it is stated only

    @classmethod
    def from_dict(cls, data: dict) -> Rule:
        unknown = sorted(set(data) - {field.name for field in dataclasses.fields(cls)})
        if unknown or "name" not in data:
            raise ValueError(
                f"a trend rule holds name and optionally rise_percent, limit, resets_on, fail:"
                f" {data!r}"
            )
        return cls(**data)


@dataclasses.dataclass(frozen=True)
class Trend:
    name: str
    samples: int
    first: float | None  # fitted value at the first sample
    last: float | None  # fitted value at the last sample
    per_day: float | None  # slope
    r_squared: float | None
    reaches_limit: (
        str | None
    )  # ISO 8601 time the fitted line reaches the limit, when it heads there
    # "waiting" (too few samples), "flat" (no line fits, or no rise asked about), "ok", "rising"
    state: str

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)


def append(run_dir: Path, values: dict[str, float], now: dt.datetime | None = None) -> None:
    """Add one sample. Values that are not numbers are refused: a series is numbers only."""
    wrong = sorted(
        name
        for name, value in values.items()
        if isinstance(value, bool) or not isinstance(value, (int, float))
    )
    if wrong:
        raise ValueError(f"sample values that are not numbers: {wrong}")
    now = now or dt.datetime.now(dt.timezone.utc)
    path = Path(run_dir) / SAMPLES
    path.parent.mkdir(parents=True, exist_ok=True)
    # After a line cut short by a kill, a new line: the cut one alone is lost
    cut = path.exists() and path.stat().st_size > 0 and not path.read_bytes().endswith(b"\n")
    with path.open("a", encoding="utf-8") as stream:
        stream.write(
            ("\n" if cut else "")
            + json.dumps({"time": now.isoformat(), "values": values}, sort_keys=True)
            + "\n"
        )


def read(run_dir: Path) -> list[tuple[dt.datetime, dict[str, float]]]:
    """The samples in order. A line cut short by a kill is dropped wherever it is: one sample less
    does not end the reports of a run."""
    path = Path(run_dir) / SAMPLES
    if not path.exists():
        return []
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    samples = []
    for line in lines:
        try:
            entry = json.loads(line)
            samples.append((dt.datetime.fromisoformat(entry["time"]), entry["values"]))
        except (ValueError, KeyError, TypeError):
            continue
    return samples


def series(
    samples: list[tuple[dt.datetime, dict[str, float]]], rule: Rule
) -> list[tuple[dt.datetime, float]]:
    """The points of one series since the last change of the series it resets on."""
    points: list[tuple[dt.datetime, float]] = []
    marker = None
    for time, values in samples:
        if rule.resets_on is not None and rule.resets_on in values:
            if marker is not None and values[rule.resets_on] != marker:
                points = []
            marker = values[rule.resets_on]
        if rule.name in values:
            points.append((time, float(values[rule.name])))
    return points


def fit(points: list[tuple[dt.datetime, float]], rule: Rule) -> Trend:
    """Least-squares line through the points, and what it says against the rule."""
    count = len(points)
    if count < MIN_SAMPLES:
        return Trend(rule.name, count, None, None, None, None, None, "waiting")
    origin = points[0][0]
    days = [(time - origin).total_seconds() / 86400 for time, _ in points]
    values = [value for _, value in points]
    mean_x, mean_y = sum(days) / count, sum(values) / count
    spread_x = sum((x - mean_x) ** 2 for x in days)
    spread_y = sum((y - mean_y) ** 2 for y in values)
    if spread_x == 0 or spread_y == 0:  # one instant, or a constant: no slope to speak of
        return Trend(rule.name, count, mean_y, mean_y, 0.0, None, None, "flat")
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(days, values, strict=True)) / spread_x
    intercept = mean_y - slope * mean_x
    r_squared = (slope * slope * spread_x) / spread_y
    first, last = intercept, intercept + slope * days[-1]
    fits = r_squared >= MIN_R_SQUARED
    reaches = None
    if fits and rule.limit is not None and slope != 0:
        ahead = (rule.limit - last) / slope  # days from the last sample; behind it when negative
        if 0 <= ahead < 3650:
            reaches = (points[-1][0] + dt.timedelta(days=ahead)).isoformat()
    state = "flat"
    if fits and rule.rise_percent is not None:
        rise = 100 * (last - first) / abs(first) if first != 0 else (100.0 if last > first else 0.0)
        state = "rising" if rise >= rule.rise_percent else "ok"
    return Trend(rule.name, count, first, last, slope, r_squared, reaches, state)


def load_rules(path: Path | None) -> list[Rule]:
    """The rules of a YAML or JSON list; no file given is no rule."""
    if path is None:
        return []
    import yaml

    try:
        entries = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or []
        if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
            raise ValueError("expected a list of rules")
        return [Rule.from_dict(entry) for entry in entries]
    except (OSError, yaml.YAMLError, ValueError, TypeError) as error:
        raise ValueError(f"{path}: {error}") from None


def trends(run_dir: Path, rules: list[Rule]) -> list[Trend]:
    samples = read(run_dir)
    return [fit(series(samples, rule), rule) for rule in rules]
