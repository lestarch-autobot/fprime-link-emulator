"""The report of a conducted run: what a repeating job publishes, and its verdict.

Reads the record of the run only (passes.jsonl, samples.jsonl, conductor.json). A report judges a
window: the passes recorded since the last judging report, or all of them. A failure of an earlier
window is history; it fails this report only when it happened again. What holds now is judged every
time: a conductor that is silent, and a series that keeps rising. A failure that a known issue
covers is stated and does not fail.
"""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

from . import known as known_issues
from . import records as record_files
from . import trend

# Seconds after the end of a pass before its missing record fails the run: its test ends shortly
# after it
UNRECORDED_AFTER_S = 900
SAMPLE_WITHIN_S = 300  # a sample is on record this long after its pass, or the sampler fails
# The end of the last judged window, kept in the run directory
JUDGED = "judged.json"
NOT_JUDGED = ("stopped", "waiting")


def unrecorded(
    born: dict, plan: Path, records: list[dict], now: dt.datetime, since: dt.datetime | None
) -> list[str]:
    """Passes of the plan (JSON) that ended in the window and have no record: the conductor is down,
    or did not come back to them."""
    try:
        document = json.loads(Path(plan).read_text(encoding="utf-8"))
        passes = [
            (item["name"], dt.datetime.fromisoformat(item["end"]))
            for item in document.get("passes", [])
        ]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return [f"the plan cannot be read: {error}"]
    grace = dt.timedelta(seconds=UNRECORDED_AFTER_S)
    earliest = dt.datetime.fromisoformat(born["first_start"])
    if since is not None:
        earliest = max(earliest, since - grace)
    late = now - grace
    if born.get("stopped"):  # a conductor stopped on purpose owes no record of what came after
        late = min(late, dt.datetime.fromisoformat(born["stopped"]))
    named = {record["pass"] for record in records if record["verdict"] != "stopped"}
    return [
        f"{name}: ended without a record"
        for name, end in passes
        if name not in named and earliest < end <= late
    ]


def planning_to_come(plan, now: dt.datetime, kinds: set[str]) -> bool:
    try:
        passes = json.loads(Path(plan).read_text(encoding="utf-8")).get("passes", [])
        return any(
            item["kind"] in kinds and dt.datetime.fromisoformat(item["end"]) > now
            for item in passes
        )
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def _restarting(record: dict) -> bool:
    disturbance = record.get("disturbance") or {}
    return bool(disturbance.get("restarts") and disturbance.get("ran"))


def restarts_pending(records: list[dict]) -> int:
    """How many restarts the next reading of the start count may show: the disturbances that
    restart the flight software and ran since the last record that read it, less the restarts
    that record already showed. The test of a pass asks this before it judges its own reading."""
    pending = 0
    for record in records:
        pending = _after(record, pending)[1]
    return pending


def _after(record: dict, pending: int) -> tuple[str | None, int]:
    """What the record says of a restart that was not meant, and the restarts still to show after
    it. A disturbance acts after its pass opened, where the start count is read: its restart
    shows in this record or in a later one, so it is allowed in either, once."""
    observed = record.get("observed") or {}
    before, count = observed.get("boot_count_before"), observed.get("boot_count")
    allowed = pending + _restarting(record)
    if before is None or count is None:
        return None, allowed
    if observed.get("wakes"):  # a device woken for each pass starts again each time
        return None, 0
    rise = count - before
    if 0 <= rise <= allowed:
        # A reading ends what was pending before it; the disturbance of this pass may still act
        return None, min(allowed - rise, int(_restarting(record)))
    return f"the flight software restarted (start count {before} to {count})", 0


def restarted(records: list[dict]) -> list[str | None]:
    """For each record, what says the flight software started again without a cause: a rise of
    the start count beyond the disturbances that restart it and ran since the reading before."""
    found, pending, last = [], 0, None
    for record in records:
        observed = record.get("observed") or {}
        if last is not None and observed.get("boot_count_before") is not None:
            # The count the record before ended on is where this one starts, whatever it says it
            # started from: a rise between the two is not lost
            record = {**record, "observed": {**observed, "boot_count_before": last}}
        said, pending = _after(record, pending)
        found.append(said)
        if observed.get("boot_count") is not None:
            last = observed["boot_count"]
    return found


def failures_of(record: dict, restart: str | None = None) -> list[str]:
    """Every reason the record gives to fail its pass; `restart` is what `restarted` said of it."""
    return [text for text, _ in _reasons(record, restart)]


def _reasons(record: dict, restart: str | None) -> list[tuple[str, bool]]:
    """The reasons, each with whether a known issue may cover it: only a failure a test stated.
    A restart, a missed pass, a test that gave no failure and a disturbance that did not run are
    never known."""
    found = []
    if restart:
        found.append((restart, False))
    if record["verdict"] == "fail":
        cases = record.get("failures") or []
        found += [(f"{case['test']}: {case['message']}", True) for case in cases]
        if not cases:
            found.append((f"test: failed with exit code {record.get('exit_code')}", False))
    elif record["verdict"] not in ("pass", *NOT_JUDGED):
        found.append((record["verdict"], False))
    disturbance = record.get("disturbance") or {}
    if disturbance.get("exit_code") not in (None, 0) or disturbance.get("after_exit_code") not in (
        None,
        0,
    ):
        found.append((f"the command of disturbance {disturbance.get('name')} failed", False))
    return found


def _inside(number: int, record: dict, since, judged_records: int | None) -> bool:
    """Whether the record is of the window: by its place in the file when the window before says
    how many it judged, else by its time. The place loses no record written late with an early
    time, and judges none twice."""
    if judged_records is not None:
        return number >= judged_records
    return since is None or dt.datetime.fromisoformat(record["finished"]) > since


def build(  # pylint: disable=too-many-locals,too-many-branches
    run_dir: Path,
    now: dt.datetime | None = None,
    stale_after_s: float | None = None,
    plan: Path | None = None,
    since: dt.datetime | None = None,
    known: list[known_issues.Known] | None = None,
    rules: list[trend.Rule] | None = None,
    judged_records: int | None = None,
) -> dict:
    """Summary of the run, judged over the records finished after `since` (all of them without it).

    Fails: a failure in the window that no known issue covers; with `stale_after_s`, a newest
    record older than that (the conductor has stopped, or the flight software no longer gives it
    a pass to finish); a pass of the plan that ended in the window without a record; a series
    that rises against a rule that fails.
    A conductor stopped on purpose is stated, and its silence is not a failure."""
    now = now or dt.datetime.now(dt.timezone.utc)
    known, rules = known or [], rules or []
    records = record_files.read_records(run_dir)
    born = record_files.load_json(Path(run_dir) / "conductor.json", None) or {}
    stopped = born.get("stopped")
    plan = plan or born.get("plan")
    usage = {item.key: {"issue": item.issue, "seen": 0, "seen_in_window": 0} for item in known}
    failures, covered, events, disturbed = [], [], {}, {}
    files = invalid = restarts = in_window = 0
    for number, (record, restart) in enumerate(zip(records, restarted(records), strict=True)):
        inside = _inside(number, record, since, judged_records)
        in_window += inside
        observed = record.get("observed") or {}
        files += observed.get("files", 0)
        invalid += len(observed.get("invalid", []))
        restarts += restart is not None
        for text, count in (observed.get("events") or {}).items():
            events[text] = events.get(text, 0) + count
            for item in known:
                if item.kind == "event" and item.match in text.split():
                    usage[item.key]["seen"] += count
                    usage[item.key]["seen_in_window"] += count if inside else 0
        name = (record.get("disturbance") or {}).get("name")
        if name is not None:
            tally = disturbed.setdefault(name, {"passes": 0, "failed": 0})
            tally["passes"] += 1
            tally["failed"] += record["verdict"] not in ("pass", *NOT_JUDGED)
        for text, may in _reasons(record, restart):
            item = known_issues.find(known, "failure", text) if may else None
            if item is not None:
                usage[item.key]["seen"] += 1
                usage[item.key]["seen_in_window"] += inside
            if inside:
                (failures if item is None else covered).append(f"{record['pass']}: {text}")
    newest = max((record["finished"] for record in records), default=None)
    if stale_after_s is not None and not stopped:
        # Before the first record, the start of the conductor is the last sign of it
        latest = newest or born.get("first_start")
        age = None if latest is None else (now - dt.datetime.fromisoformat(latest)).total_seconds()
        if age is None:
            failures.append("no conductor and no pass on record")
        elif age > stale_after_s:
            failures.append(f"nothing on record for {age / 3600:.1f} h: conductor silent")
    if stale_after_s is not None and stopped and since is not None:
        # A report of windows is the watch on a run meant to go on: stopped on purpose is not
        # failed at once, and is not passed for ever
        age = (now - dt.datetime.fromisoformat(stopped)).total_seconds()
        if age > stale_after_s:
            failures.append(f"conductor stopped {age / 3600:.1f} h ago: nothing is running")
    if plan is not None and born.get("first_start"):
        failures += unrecorded(born, Path(plan), records, now, since)
    judged = [
        record
        for number, record in enumerate(records)
        if record["verdict"] in ("pass", "fail")
        and _inside(number, record, since, judged_records)
        # the sample of a pass just recorded may still be on its way
        and (now - dt.datetime.fromisoformat(record["finished"])).total_seconds() > SAMPLE_WITHIN_S
    ]
    if born.get("sampled") and judged:
        # A sample follows each judged pass: none since the first of them is a sampler that fails
        first = dt.datetime.fromisoformat(min(record["start"] for record in judged))
        if not any(time > first for time, _ in trend.read(run_dir)):
            failures.append(f"no sample since {first.isoformat()}: the sampler fails")
    if records and all(record["verdict"] in NOT_JUDGED for record in records):
        # Not while the first planning pass is still to come: a run set up after it waits for the
        # next
        if not planning_to_come(plan, now, set(born.get("planning_kinds") or [])):
            failures.append("no pass has been judged")
    trends = trend.trends(run_dir, rules)
    failing = {rule.name for rule in rules if rule.fail}
    failures += [
        f"{item.name}: rising {item.per_day:+.3g} per day over {item.samples} samples"
        for item in trends
        if item.state == "rising" and item.name in failing
    ]
    days = sorted({record["start"][:10] for record in records})
    return {
        "generated": now.isoformat(),
        "verdict": "fail" if failures else "pass",
        "failures": failures,
        "known_failures": covered,
        "window": {
            "since": None if since is None else since.isoformat(),
            "until": now.isoformat(),
            "passes": in_window,
            "records": len(records),
        },
        "days": len(days),
        "passes": len(records),
        "passed": sum(record["verdict"] == "pass" for record in records),
        "failed": sum(record["verdict"] == "fail" for record in records),
        "missed": sum(record["verdict"] == "missed" for record in records),
        # Not judged: a test ended by a stop of the conductor, a pass before the first planning pass
        "stopped": sum(record["verdict"] == "stopped" for record in records),
        "waiting": sum(record["verdict"] == "waiting" for record in records),
        "passes_without_recorded_events": sum(
            (record.get("observed") or {}).get("event_containers") == 0 for record in records
        ),
        "conductor_stopped": stopped,
        "files": files,
        "invalid_files": invalid,
        "restarts": restarts,
        "events": dict(sorted(events.items())),
        "known_issues": usage,
        "disturbances": dict(sorted(disturbed.items())),
        "trends": [item.as_dict() for item in trends],
        "newest_record": newest,
    }


def _number(value) -> str:
    return "" if value is None else f"{value:.4g}"


def markdown(summary: dict, records: list[dict], last: int = 20, title: str = "Soak") -> str:
    window = summary["window"]
    scope = "all passes on record" if window["since"] is None else f"passes since {window['since']}"
    lines = [
        f"## {title}: {summary['verdict'].upper()}",
        "",
        f"Judged: {window['passes']} {scope}. The counts below are of the whole run.",
        "",
        "| Days | Records | Passed | Failed | Missed | Not judged | Files down | Invalid files "
        "| Restarts |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        f"| {summary['days']} | {summary['passes']} | {summary['passed']} | {summary['failed']} | "
        f"{summary['missed']} | {summary['stopped'] + summary['waiting']} | {summary['files']} | "
        f"{summary['invalid_files']} | {summary['restarts']} |",
        "",
    ]
    if summary["conductor_stopped"]:
        lines += [
            f"**The conductor was stopped at {summary['conductor_stopped']}: "
            "nothing is conducted.**",
            "",
        ]
    if summary["stopped"] or summary["waiting"]:
        lines += [
            f"Not judged: {summary['stopped']} tests ended by a stop of the conductor, "
            f"{summary['waiting']} passes before the first planning pass of the run.",
            "",
        ]
    if summary["failures"]:
        lines += ["### Failures", ""] + [f"- {item}" for item in summary["failures"]] + [""]
    if summary["known_failures"]:
        lines += ["### Failures covered by a known issue", ""]
        lines += [f"- {item}" for item in summary["known_failures"]] + [""]
    if summary["known_issues"]:
        lines += [
            "### Known issues",
            "",
            "An entry never seen may be fixed: take it out with the fix.",
            "",
        ]
        lines += [
            "| Entry | Issue | Seen in the run | Seen in this window |",
            "| --- | --- | --- | --- |",
        ]
        lines += [
            f"| {key} | {item['issue']} | {item['seen']} | {item['seen_in_window']} |"
            for key, item in summary["known_issues"].items()
        ] + [""]
    if summary["trends"]:
        lines += [
            "### Growth",
            "",
            "| Series | Samples | First | Last | Per day | Fit | Reaches its limit | State |",
        ]
        lines += ["| --- | --- | --- | --- | --- | --- | --- | --- |"]
        lines += [
            f"| {item['name']} | {item['samples']} | {_number(item['first'])} "
            f"| {_number(item['last'])} | {_number(item['per_day'])} "
            f"| {_number(item['r_squared'])} | {item['reaches_limit'] or ''} | {item['state']} |"
            for item in summary["trends"]
        ] + [""]
    if summary["disturbances"]:
        lines += [
            "### Disturbed passes",
            "",
            "| Disturbance | Passes | Failed or missed |",
            "| --- | --- | --- |",
        ]
        lines += [
            f"| {name} | {item['passes']} | {item['failed']} |"
            for name, item in summary["disturbances"].items()
        ] + [""]
    if summary["events"]:
        lines += ["### FATAL and WARNING_HI events seen", "", "| Event | Count |", "| --- | --- |"]
        lines += [f"| {name} | {count} |" for name, count in summary["events"].items()] + [""]
    lines += [
        f"### Last {min(last, len(records))} passes",
        "",
        "| Pass | Kind | Loop | Disturbance | Verdict | Files |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for record in records[-last:]:
        observed = record.get("observed") or {}
        lines.append(
            f"| {record['pass']} | {record['kind']} | {record['loop']} | "
            f"{(record.get('disturbance') or {}).get('name', '')} | {record['verdict']} | "
            f"{observed.get('files', '')} |"
        )
    return "\n".join(lines) + "\n"


def write(
    run_dir: Path,
    stale_after_s: float | None = None,
    plan: Path | None = None,
    window: bool = False,
    known: Path | None = None,
    rules: Path | None = None,
    title: str = "Soak",
) -> dict:
    """Build the report and store it as summary.json and summary.md. With `window`, judge the passes
    since the last report written with it, and move the window on: the next such report starts where
    this ended. The files of known issues and trend rules are by default the ones the conductor
    named."""
    run_dir = Path(run_dir)
    born = record_files.load_json(run_dir / "conductor.json", None) or {}
    known = known or born.get("known_issues")
    rules = rules or born.get("trend_rules")
    now = dt.datetime.now(dt.timezone.utc)
    since = judged_records = None
    if window:
        judged = record_files.load_json(run_dir / JUDGED, None)
        try:
            # A window that ends after now (a clock set back) is taken to end now
            since = min(now, dt.datetime.fromisoformat(judged["until"]))
            judged_records = judged.get("records")
        except (TypeError, KeyError, ValueError, AttributeError):
            since = judged_records = None  # no window on record: the run so far is judged once
    summary = build(
        run_dir,
        now=now,
        stale_after_s=stale_after_s,
        plan=plan,
        since=since,
        judged_records=judged_records if isinstance(judged_records, int) else None,
        known=known_issues.load(None if known is None else Path(known)),
        rules=trend.load_rules(None if rules is None else Path(rules)),
    )
    if window:
        # Its own files: the report the conductor writes after each pass is of the whole run
        record_files.store_json(run_dir / "window-summary.json", summary)
    name = "window-summary.md" if window else "summary.md"
    if not window:
        record_files.store_json(run_dir / "summary.json", summary)
    temporary = run_dir / f"{name}.{os.getpid()}.tmp"
    temporary.write_text(
        markdown(summary, record_files.read_records(run_dir), title=title), encoding="utf-8"
    )
    temporary.replace(run_dir / name)
    if window:
        # Last, when the report is whole: a report ended before this judges its window again
        record_files.store_json(
            run_dir / JUDGED, {"until": now.isoformat(), "records": summary["window"]["records"]}
        )
    return summary


def main(argv: list[str] | None = None) -> int:
    """Write and print the report of a run directory; exit 1 when it fails."""
    import argparse

    parser = argparse.ArgumentParser(prog="fprime-link-emulator-report", description=main.__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument(
        "--window", action="store_true", help="judge the passes since the last --window report only"
    )
    parser.add_argument(
        "--stale-hours", type=float, help="fail when the newest pass record is older"
    )
    parser.add_argument(
        "--plan", type=Path, help="pass plan (JSON), by default the one the conductor named"
    )
    parser.add_argument(
        "--known", type=Path, help="known issues (YAML), by default the conductor's"
    )
    parser.add_argument(
        "--trends", type=Path, help="trend rules (YAML), by default the conductor's"
    )
    parser.add_argument("--title", default="Soak")
    args = parser.parse_args(argv)
    try:
        summary = write(
            args.run_dir,
            None if args.stale_hours is None else args.stale_hours * 3600,
            args.plan,
            window=args.window,
            known=args.known,
            rules=args.trends,
            title=args.title,
        )
    except (known_issues.KnownError, ValueError, OSError) as error:
        print(f"fprime-link-emulator-report: {error}")
        return 2
    print(
        (args.run_dir / ("window-summary.md" if args.window else "summary.md")).read_text(
            encoding="utf-8"
        )
    )
    return 0 if summary["verdict"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
