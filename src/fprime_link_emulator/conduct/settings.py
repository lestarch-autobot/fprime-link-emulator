"""A run described in a file, for projects that conduct with commands alone.

    run_dir: run                      # paths are relative to this file
    plan: run/pass-plan.json
    test_cwd: test/ops
    tests:                            # by kind of pass; `default` tests the others
      morning:
        command: [pytest, test_morning.py, --pass, "{name}", "--junitxml={results}/{name}.xml"]
        lead_s: 240
      default:
        command: [pytest, test_pass.py, --pass, "{name}", "--junitxml={results}/{name}.xml"]
        lead_s: 30
    junit: "{results}/{name}.xml"     # optional: failures of the test go into the record
    observed: "{results}/{name}.json" # optional: what the test observed (JSON) goes into the record
    planning_kinds: [morning]         # optional: passes of other kinds wait for the first of these
    ground:                           # optional: started and stopped with the conductor
      command: [fprime-yamcs, -c, fprime-gds.yml]
      cwd: .
      ready_url: http://localhost:8090/api/instances/fprime-project
    control: 127.0.0.1:50100          # optional: the link emulator is given the plan
    stress: stress.yml                # optional: rules of stressplan.py keep the plan filled
    sample: [./sample.sh]             # optional: prints a JSON object of numbers after each pass
    known_issues: known-issues.yml    # optional
    trend_rules: trends.yml           # optional
    power: {on: [./power.sh, "on"], off: [./power.sh, "off"], lead_s: 90, tail_s: 30}   # optional
    disturbances:                     # optional: what the conductor does for a name of the plan
      kill: {command: [./kill.sh], at_fraction: 0.5, restarts: true}
      loss: {command: [fprime-link-emulator-ctl, set, downlink.drop, "0.1"], after: [...]}

In a command, {name} and {kind} are of the pass, {run_dir}, {results} and {plan} of the run, and
{here} is the directory of this file.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import yaml

from . import conductor, stressplan

_KEYS = {
    "run_dir", "plan", "test_cwd", "tests", "junit", "observed", "planning_kinds", "ground",
    "control", "stress", "sample", "known_issues", "trend_rules", "power", "disturbances",
    "endless", "test_timeout_s",
}  # fmt: skip


def _mapping(where: str, value, allowed: set[str], required: set[str] = frozenset()) -> dict:
    if not isinstance(value, dict):
        raise conductor.ConductError(f"{where}: expected a mapping")
    unknown, missing = sorted(set(value) - allowed), sorted(required - set(value))
    if unknown or missing:
        raise conductor.ConductError(
            f"{where}: unknown entries {unknown}, missing entries {missing}"
        )
    return value


def _command(where: str, value) -> tuple[str, ...]:
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(item, (str, int, float)) for item in value)
    ):
        raise conductor.ConductError(f"{where}: expected a command as a list of words")
    return tuple(str(item) for item in value)


def load(path: Path) -> conductor.Run:  # pylint: disable=too-many-locals
    """The run of a settings file."""
    path = Path(path).resolve()
    here = path.parent
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as error:
        raise conductor.ConductError(f"{path}: {error}") from None
    data = _mapping(str(path), data, _KEYS, {"run_dir", "plan", "tests"})

    def located(key: str) -> Path | None:
        return None if data.get(key) is None else (here / str(data[key])).resolve()

    run_dir, plan = located("run_dir"), located("plan")
    fixed = {
        "run_dir": str(run_dir),
        "results": str(run_dir / "results"),
        "plan": str(plan),
        "here": str(here),
    }

    def filled(words: tuple[str, ...], item: dict | None = None) -> list[str]:
        names = {**fixed, **({} if item is None else {"name": item["name"], "kind": item["kind"]})}
        try:
            return [word.format(**names) for word in words]
        except (KeyError, IndexError, ValueError) as error:
            raise conductor.ConductError(
                f"{path}: {' '.join(words)}: unknown placeholder {error}"
            ) from None

    tests = {}
    for kind, entry in _mapping("tests", data["tests"], set(data["tests"]), {"default"}).items():
        entry = _mapping(f"tests.{kind}", entry, {"command", "lead_s"}, {"command"})
        tests[kind] = (
            _command(f"tests.{kind}.command", entry["command"]),
            float(entry.get("lead_s", 30)),
        )
        filled(
            tests[kind][0], {"name": "", "kind": ""}
        )  # a wrong placeholder is refused now, not at the pass

    def of(item: dict) -> tuple[tuple[str, ...], float]:
        return tests.get(item["kind"], tests["default"])

    run = conductor.Run(
        run_dir=run_dir,
        plan=plan,
        test_command=lambda item: filled(of(item)[0], item),
        test_cwd=located("test_cwd") or here,
        lead_s=lambda item: of(item)[1],
        control=data.get("control"),
        endless=bool(data.get("endless", True)),
        planning_kinds=frozenset(data.get("planning_kinds") or ()),
        known_issues=located("known_issues"),
        trend_rules=located("trend_rules"),
    )
    if data.get("test_timeout_s") is not None:
        run.test_timeout_s = float(data["test_timeout_s"])
    for key in ("junit", "observed"):
        if data.get(key) is not None:
            template = (str(data[key]),)
            filled(template, {"name": "", "kind": ""})
            setattr(run, key, lambda item, template=template: Path(filled(template, item)[0]))
    if data.get("ground") is not None:
        ground = _mapping(
            "ground",
            data["ground"],
            {"command", "cwd", "ready_url", "ready_timeout_s"},
            {"command"},
        )
        run.ground = conductor.Ground(
            command=tuple(filled(_command("ground.command", ground["command"]))),
            cwd=(here / str(ground.get("cwd", "."))).resolve(),
            ready_url=ground.get("ready_url"),
            ready_timeout_s=float(ground.get("ready_timeout_s", 180)),
        )
    if data.get("stress") is not None:
        try:
            rules = stressplan.load_rules(located("stress"))
        except stressplan.RulesError as error:
            raise conductor.ConductError(str(error)) from None
        run.keep_planned = lambda now: stressplan.roll(plan, rules, now)
    if data.get("sample") is not None:
        run.sample = tuple(filled(_command("sample", data["sample"])))
    if data.get("power") is not None:
        given = data["power"]
        if isinstance(given, dict):  # YAML reads the bare keys on and off as true and false
            given = {
                {True: "on", False: "off"}.get(key, key): value for key, value in given.items()
            }
        power = _mapping("power", given, {"on", "off", "lead_s", "tail_s"}, {"on", "off"})
        lead = dt.timedelta(seconds=float(power.get("lead_s", 90)))
        tail = dt.timedelta(seconds=float(power.get("tail_s", 30)))
        run.power_on = tuple(filled(_command("power.on", power["on"])))
        run.power_off = tuple(filled(_command("power.off", power["off"])))
        run.awake = lambda: [
            (item["start"] - lead, item["end"] + tail) for item in conductor.load_passes(plan)
        ]
    for name, entry in _mapping(
        "disturbances", data.get("disturbances") or {}, set(data.get("disturbances") or {})
    ).items():
        entry = _mapping(
            f"disturbances.{name}",
            entry or {},
            {"command", "after", "at_s", "at_fraction", "restarts"},
        )
        words = {
            key: None
            if entry.get(key) is None
            else tuple(filled(_command(f"disturbances.{name}.{key}", entry[key])))
            for key in ("command", "after")
        }
        fraction = entry.get("at_fraction")
        run.disturbances[str(name)] = conductor.Disturbance(
            name=str(name),
            command=words["command"],
            after=words["after"],
            at_s=float(entry.get("at_s", 0)),
            at_fraction=None if fraction is None else float(fraction),
            restarts=bool(entry.get("restarts", False)),
        )
    return run


def main(argv: list[str] | None = None) -> int:
    """Conduct the run of a settings file until stopped."""
    import argparse

    parser = argparse.ArgumentParser(prog="fprime-link-emulator-conduct", description=main.__doc__)
    parser.add_argument("settings", type=Path, help="settings of the run (YAML)")
    parser.add_argument("--once", action="store_true", help="end when no pass is left in the plan")
    parser.add_argument(
        "--check", action="store_true", help="read the settings and the plan, and conduct nothing"
    )
    args = parser.parse_args(argv)
    try:
        run = load(args.settings)
        if args.check:
            if run.keep_planned is not None:
                run.keep_planned(conductor.utc_now())
            print(f"{args.settings}: {len(conductor.load_passes(run.plan))} passes in {run.plan}")
            return 0
        return conductor.conduct(run, once=args.once)
    except conductor.ConductError as error:
        print(f"fprime-link-emulator-conduct: {error}")
        return 2
