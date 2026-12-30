"""The conductor of a run: start the ground, then run the test of each pass at its time until
stopped.

    ground command -> for each pass of the plan: test command -> record (passes.jsonl) -> report

The work of a pass is a test; the conductor only keeps time and keeps the record. It never talks to
the flight software. What a project supplies is a `Run`: where the plan and the record are, the
command that tests a pass, and optionally a ground to start, a planner that keeps the plan filled, a
power switch, a sampler of resources and the disturbances a plan may name. Stop it with SIGINT or
SIGTERM: it ends after the test in progress and stops the ground it started.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable
from pathlib import Path

from .. import passplan
from ..config import ConfigError
from . import records, report, trend

POWER_LOG = "power.jsonl"
POWER_RETRY_S = 20
# File in the run directory by which a stop script says that the stop to come is on purpose
STOP_REQUEST = "stop-requested"
# A test started late, after its pass ended, still gets this long
GIVE_UP_MIN = dt.timedelta(seconds=60)
# The plan is read again, and the planner asked, this often while waiting for a pass
TICK_S = 30
IDLE_S = 600
COMMAND_TIMEOUT_S = 120


class ConductError(Exception):
    """The run cannot be conducted as described."""


class Stop(Exception):
    """The operator asked the run to end."""


@dataclasses.dataclass(frozen=True)
class Ground:
    """The ground system the conductor starts and stops. `ready_url` answers when it can be used; an
    address that answers before the start belongs to someone else, and nothing is started."""

    command: tuple[str, ...]
    cwd: Path
    ready_url: str | None = None
    ready_timeout_s: float = 180
    log: str = "ground.log"


@dataclasses.dataclass(frozen=True)
class Disturbance:
    """What a pass named in the plan is disturbed by: a command run `at_s` seconds after the pass
    starts (`at_fraction` of its length when given), and one run after its test. `restarts` says the
    flight software starts again because of it, so the report does not take the new start for a
    failure."""

    name: str
    command: tuple[str, ...] | None = None
    after: tuple[str, ...] | None = None
    at_s: float = 0
    at_fraction: float | None = None
    restarts: bool = False


@dataclasses.dataclass
class Run:
    run_dir: Path
    plan: Path
    # The command that tests one pass (a dict of the plan: name, kind, start, end, loop, radio_end,
    # disturbance), and where it runs. Exit 0 is a pass.
    test_command: Callable[[dict], list[str]]
    test_cwd: Path
    lead_s: Callable[[dict], float] = lambda item: 30.0
    # JUnit report of the test of a pass, when the command writes one: its failures go into the
    # record
    junit: Callable[[dict], Path] | None = None
    # File the test of a pass leaves with what it observed (JSON), copied into the record
    observed: Callable[[dict], Path] | None = None
    ground: Ground | None = None
    control: str | None = None  # control endpoint of the link emulator: it is given the plan
    keep_planned: Callable[[dt.datetime], None] | None = None  # writes further passes into the plan
    # Asked between passes, when none is open or nearer than restart_gap_s: True stops the ground
    # and starts it again
    restart_ground: Callable[[dt.datetime], bool] | None = None
    restart_gap_s: float = 900
    endless: bool = True  # wait for the planner when no pass is left; false ends the run there
    # Kinds of pass that plan the others (an uplink of the schedule). A pass of another kind is not
    # judged until one of these has run in this run. Empty: every pass is judged from the start.
    planning_kinds: frozenset[str] = frozenset()
    awake: Callable[[], list[tuple[dt.datetime, dt.datetime]]] | None = (
        None  # with power_on and power_off
    )
    power_on: tuple[str, ...] | None = None
    power_off: tuple[str, ...] | None = None
    sample: tuple[str, ...] | None = None  # prints a JSON object of numbers; run after each pass
    disturbances: dict[str, Disturbance] = dataclasses.field(default_factory=dict)
    known_issues: Path | None = None  # outcomes that do not fail a pass (known.py)
    trend_rules: Path | None = None  # what is asked of the sampled series (trend.py)
    # A test still running this long after its pass ended hangs: it is ended, and the pass fails
    test_timeout_s: float = 1800

    @property
    def results(self) -> Path:
        return self.run_dir / "results"


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def stamp(now: dt.datetime | None = None) -> str:
    return f"{now or utc_now():%Y-%m-%dT%H:%M:%SZ}"


def load_passes(path: Path) -> list[dict]:
    """The passes of the plan in order, as dicts with `start`, `end` and `radio_end` as aware
    datetimes."""
    try:
        passes = passplan.load_plan(path)
    except (ConfigError, OSError) as error:
        raise ConductError(f"{path}: {error}") from None
    return [dataclasses.asdict(item) for item in passes]


def next_pass(passes: list[dict], done: set[str], now: dt.datetime) -> dict | None:
    """The first pass that has not been run and has not ended."""
    return next((item for item in passes if item["name"] not in done and item["end"] > now), None)


def record_of(item: dict, verdict: str, **more) -> dict:
    return {
        "pass": item["name"],
        "kind": item["kind"],
        "start": item["start"].isoformat(),
        "end": item["end"].isoformat(),
        "loop": item["loop"],
        "ran": None,
        "finished": utc_now().isoformat(),
        "verdict": verdict,
        "exit_code": None,
        "observed": None,
        **more,
    }


def junit_failures(path: Path) -> list[dict] | None:
    """The failed and errored cases of a JUnit report as {test, message}; None when it cannot be
    read."""
    try:
        root = ElementTree.parse(path).getroot()
    except (OSError, ElementTree.ParseError):
        return None
    found = []
    for case in root.iter("testcase"):
        for outcome in case:
            if outcome.tag in ("failure", "error"):
                message = (
                    outcome.get("message") or (outcome.text or "").strip().splitlines()[-1:] or ""
                )
                if isinstance(message, list):
                    message = message[0]
                found.append({"test": case.get("name", ""), "message": str(message)[:500]})
    return found


def run_command(command: tuple[str, ...], cwd: Path | None = None) -> tuple[int, str]:
    """Run a short command of the run; (exit code, the end of what it said). -1 when it could not
    run."""
    try:
        result = subprocess.run(
            list(command),
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT_S,
            check=False,
        )
        return result.returncode, (result.stdout + result.stderr).strip()[-300:]
    except (OSError, subprocess.TimeoutExpired) as error:
        return -1, str(error)


class _Disturber(threading.Thread):
    """Runs the command of a disturbance at its time in the pass, unless the test ends first."""

    def __init__(self, disturbance: Disturbance, item: dict, cwd: Path):
        super().__init__(daemon=True)
        length = (item["end"] - item["start"]).total_seconds()
        offset = (
            disturbance.at_s
            if disturbance.at_fraction is None
            else disturbance.at_fraction * length
        )
        self.when = item["start"] + dt.timedelta(seconds=offset)
        self.disturbance, self.cwd = disturbance, cwd
        self.cancel = threading.Event()
        self.outcome: dict = {
            "name": disturbance.name,
            "restarts": disturbance.restarts,
            "ran": None,
        }

    def run(self) -> None:
        if self.disturbance.command is None:
            return
        if self.cancel.wait(max(0.0, (self.when - utc_now()).total_seconds())):
            return
        code, said = run_command(self.disturbance.command, self.cwd)
        self.outcome.update(ran=utc_now().isoformat(), exit_code=code, output=said)

    def finish(self) -> dict:
        self.cancel.set()
        self.join()
        if self.disturbance.after is not None:
            code, said = run_command(self.disturbance.after, self.cwd)
            self.outcome.update(after_exit_code=code, after_output=said)
        return self.outcome


def run_test(run: Run, item: dict, stop: list) -> dict:
    """Run the test of one pass and return its record. A stop of the conductor ends the test: its
    record says `stopped`, which is not a failure of the flight software."""
    run.results.mkdir(parents=True, exist_ok=True)
    started = utc_now()
    leftovers = [maker(item) for maker in (run.observed, run.junit) if maker is not None]
    for path in leftovers:  # of an earlier attempt at this pass
        path.unlink(missing_ok=True)
    disturber = None
    if item.get("disturbance") is not None:
        known = run.disturbances.get(item["disturbance"], Disturbance(item["disturbance"]))
        disturber = _Disturber(known, item, run.test_cwd)
        disturber.start()
    stopped = hung = False
    give_up = item["end"] + dt.timedelta(seconds=run.test_timeout_s)
    with (run.results / f"{item['name']}.log").open("w", encoding="utf-8") as log:
        with subprocess.Popen(
            run.test_command(item),
            cwd=run.test_cwd,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        ) as process:
            while process.poll() is None:
                if stop and not stopped:
                    stopped = True
                    os.killpg(process.pid, signal.SIGINT)
                if not stopped and not hung and utc_now() > max(give_up, started + GIVE_UP_MIN):
                    hung = True
                    os.killpg(process.pid, signal.SIGKILL)
                try:
                    process.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
            code = process.returncode
    record = record_of(
        item,
        "stopped" if stopped else "pass" if code == 0 else "fail",
        ran=started.isoformat(),
        exit_code=code,
        observed=None if run.observed is None else records.load_json(run.observed(item), None),
    )
    if disturber is not None:
        record["disturbance"] = disturber.finish()
    if hung:
        said = f"still running {run.test_timeout_s:.0f} s after the pass ended; it was ended"
        record["failures"] = [{"test": "test", "message": said}]
    elif run.junit is not None and code != 0 and not stopped:
        record["failures"] = junit_failures(run.junit(item))
    return record


def answers(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=5):
            return True
    except urllib.error.HTTPError:
        return True  # an answer, if not a welcome
    except OSError:
        return False


def start_ground(ground: Ground, run_dir: Path) -> subprocess.Popen:
    """Start the ground and wait for it to answer."""
    run_dir.mkdir(parents=True, exist_ok=True)
    if ground.ready_url is not None and answers(ground.ready_url):
        raise ConductError(
            f"a ground already answers at {ground.ready_url}; it is not this conductor's"
        )
    log = (run_dir / ground.log).open("a", encoding="utf-8")
    try:
        process = subprocess.Popen(  # pylint: disable=consider-using-with
            list(ground.command),
            cwd=ground.cwd,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as error:
        raise ConductError(f"ground: {error}") from None
    finally:
        log.close()  # the child keeps its own copy
    if ground.ready_url is None:
        return process
    deadline = time.monotonic() + ground.ready_timeout_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise ConductError(f"the ground ended with {process.returncode}; see {log.name}")
        if not answers(ground.ready_url):
            time.sleep(2)
            continue
        time.sleep(2)
        if process.poll() is None:  # the one that answers is the one started here
            return process
    stop_ground(process)
    raise ConductError(
        f"the ground did not answer at {ground.ready_url} in {ground.ready_timeout_s:.0f} s"
    )


def stop_ground(process: subprocess.Popen, ready_url: str | None = None) -> None:
    """Stop the process group this conductor started, and nothing else. The group is gone when this
    returns, and nothing answers at `ready_url`: a launcher may end before its server does."""
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            pass
    deadline = time.monotonic() + 30
    while _group_lives(process.pid) or (ready_url is not None and answers(ready_url)):
        if time.monotonic() >= deadline:
            if _group_lives(process.pid):
                os.killpg(process.pid, signal.SIGKILL)
            break
        time.sleep(0.2)
    process.wait()


def _group_lives(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


class _PlanLoader:
    """Gives the plan to the link emulator whenever its content has changed."""

    def __init__(self, run: Run):
        self.run, self.loaded = run, None

    def load(self, wait_s: float = 0) -> None:
        if self.run.control is None:
            return
        from ..cli import send_command

        try:
            content = self.run.plan.read_bytes()
        except OSError as error:
            raise ConductError(f"{self.run.plan}: {error}") from None
        if content == self.loaded:
            return
        deadline = time.monotonic() + wait_s
        while True:
            try:
                reply = send_command(self.run.control, f"schedule load {self.run.plan}")
                if not reply.get("ok"):
                    raise ConductError(f"link emulator: schedule load: {reply.get('error')}")
                self.loaded = content
                return
            except OSError as error:
                if time.monotonic() >= deadline:
                    raise ConductError(f"link emulator at {self.run.control}: {error}") from None
                time.sleep(2)


def switch(run: Run, on: bool, now: dt.datetime) -> bool:
    """Run the power command and record it; True when it succeeded."""
    code, said = run_command(run.power_on if on else run.power_off)
    line = {
        "time": now.isoformat(),
        "power": "on" if on else "off",
        "exit_code": code,
        "output": said,
    }
    with (run.run_dir / POWER_LOG).open("a", encoding="utf-8") as log:
        log.write(json.dumps(line) + "\n")
    print(
        f"{stamp(now)} power {line['power']}: {'done' if code == 0 else f'failed ({said})'}",
        flush=True,
    )
    return code == 0


def keep_power(run: Run, stop: list) -> None:
    """Until stopped: the flight software is on inside the wake windows and off outside them. The
    windows are asked for again each time, so a plan that grows is followed. A command that fails is
    tried again."""
    state = None  # not known at the start: the first command sets it
    retry_at = 0.0
    while not stop:
        try:
            now = utc_now()
            on = any(start <= now < end for start, end in run.awake())
        except Exception as error:  # pylint: disable=broad-except  # a plan half written: asked again
            print(f"power: {error}", flush=True)
            on = state
        if on is not None and on != state and time.monotonic() >= retry_at:
            if switch(run, on, utc_now()):
                state = on
            else:
                retry_at = time.monotonic() + POWER_RETRY_S
        time.sleep(1.0)


def take_sample(run: Run) -> None:
    """Run the sampler and add what it printed to the samples. A sampler that fails costs one
    sample, and says so: it does not stop the run."""
    try:
        result = subprocess.run(
            list(run.sample),
            cwd=run.test_cwd,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT_S,
            check=False,
        )
        if result.returncode != 0:
            raise ValueError(f"exit {result.returncode}: {result.stderr.strip()[-300:]}")
        values = json.loads(result.stdout)
        if not isinstance(values, dict):
            raise ValueError("did not print a JSON object")
        trend.append(run.run_dir, values)
    except (OSError, subprocess.TimeoutExpired, ValueError) as error:
        print(f"{stamp()} sample: {error}", flush=True)


def conduct(run: Run, once: bool = False) -> int:
    """Conduct until stopped. `once` ends when no pass is left in the plan."""
    if (run.power_on is None) != (run.power_off is None) or (run.power_on is None) != (
        run.awake is None
    ):
        raise ConductError("power_on, power_off and awake are given together")
    stop: list = []
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, lambda *_: stop.append(True))
    run.run_dir.mkdir(parents=True, exist_ok=True)
    # No pass from before the conductor first started is its to run or to miss
    born = records.load_json(run.run_dir / "conductor.json", None) or {
        "first_start": utc_now().isoformat()
    }
    born.pop("stopped", None)
    (run.run_dir / STOP_REQUEST).unlink(missing_ok=True)
    # The report job is given the run directory only: the rest it reads here
    born["plan"] = str(run.plan)
    born["sampled"] = run.sample is not None
    born["planning_kinds"] = sorted(run.planning_kinds)
    born["known_issues"] = None if run.known_issues is None else str(run.known_issues)
    born["trend_rules"] = None if run.trend_rules is None else str(run.trend_rules)
    records.store_json(run.run_dir / "conductor.json", born)
    first_start = dt.datetime.fromisoformat(born["first_start"])

    def write_report() -> None:
        try:
            report.write(run.run_dir)
        except (
            ValueError,
            OSError,
        ) as error:  # a file of the report is wrong: the run goes on, and says so
            print(f"{stamp()} report: {error}", flush=True)

    loader = _PlanLoader(run)

    def tick() -> None:
        if run.keep_planned is not None:
            run.keep_planned(utc_now())
        loader.load()

    def sleep_until(when: dt.datetime) -> None:
        ticked = time.monotonic()
        while not stop:
            remaining = (when - utc_now()).total_seconds()
            if remaining <= 0:
                return
            if time.monotonic() - ticked >= TICK_S:
                ticked = time.monotonic()
                try:
                    tick()
                except (
                    ConductError
                ) as error:  # the ground may be starting again: asked again at the next tick
                    print(f"{stamp()} {error}", flush=True)
            time.sleep(min(remaining, 1.0))
        raise Stop()

    if run.keep_planned is not None:
        run.keep_planned(utc_now())
    ground = start_ground(run.ground, run.run_dir) if run.ground is not None else None
    if run.awake is not None:
        # A daemon: it ends with the conductor, and leaves the flight software as it is
        threading.Thread(target=keep_power, args=(run, stop), daemon=True).start()
    try:
        loader.load(wait_s=60)  # the emulator may start after the ground answers
        while not stop:
            now = utc_now()
            tick()
            passes = load_passes(run.plan)
            written = records.read_records(run.run_dir)
            # A test ended by a stop of the conductor has not run its pass: it is run again while
            # the pass lasts, and the pass is missed after that
            done = {record["pass"] for record in written if record["verdict"] != "stopped"}
            planned = not run.planning_kinds or any(
                record["kind"] in run.planning_kinds and record["verdict"] in ("pass", "fail")
                for record in written
            )
            for item in (
                passes
            ):  # a pass that ended while the conductor was down or busy is on record as missed
                if item["name"] in done or item["end"] > now:
                    continue
                if item["end"] > first_start:
                    records.append_record(run.run_dir, record_of(item, "missed"))
                done.add(item["name"])
            item = next_pass(passes, done, now)
            if run.ground is not None and run.restart_ground is not None:
                # No pass is open or near, tested or not: no test and no pass loses the ground
                quiet = not any(
                    other["end"] >= now
                    and (other["start"] - now).total_seconds() - run.lead_s(other)
                    < run.restart_gap_s
                    for other in passes
                )
                if ground is None or (quiet and run.restart_ground(now)):
                    # A ground that does not come back is started at each turn until it does: the
                    # passes meanwhile are tested without it and fail, and the run goes on
                    print(f"{stamp()} the ground is started again", flush=True)
                    try:
                        if ground is not None:
                            stop_ground(ground, run.ground.ready_url)
                        ground = None
                        ground = start_ground(run.ground, run.run_dir)
                        loader.loaded = None  # the emulator started with the ground has no plan
                        loader.load(wait_s=60)
                    except ConductError as error:
                        print(f"{stamp()} {error}", flush=True)
            if item is None:
                if once or not run.endless:
                    break
                sleep_until(now + dt.timedelta(seconds=IDLE_S))
                continue
            print(f"{stamp(now)} next: {item['name']} at {item['start'].isoformat()}", flush=True)
            sleep_until(item["start"] - dt.timedelta(seconds=run.lead_s(item)))
            if item["kind"] not in run.planning_kinds and not planned:
                # No planning pass has run in this run: nothing on board opens this pass, and
                # nothing is judged
                record = record_of(item, "waiting")
            else:
                try:
                    record = run_test(run, item, stop)
                except (OSError, ValueError) as error:
                    # The test could not be run: the pass fails and says why; the run goes on
                    said = f"the test could not be run: {error}"
                    print(f"{stamp()} {item['name']}: {said}", flush=True)
                    record = record_of(item, "fail", ran=utc_now().isoformat())
                    record["failures"] = [{"test": "conductor", "message": said}]
            records.append_record(run.run_dir, record)
            print(f"{stamp()} {item['name']}: {record['verdict']}", flush=True)
            if run.sample is not None and record["verdict"] in ("pass", "fail"):
                take_sample(run)
            write_report()
    except Stop:
        pass
    finally:
        # Stopped on purpose (the stop script leaves the request): the report says so, and does not
        # take the silence for a failure. A bare signal, such as the end of a login session, is not
        # a purpose.
        if stop and (run.run_dir / STOP_REQUEST).exists():
            records.store_json(
                run.run_dir / "conductor.json", {**born, "stopped": utc_now().isoformat()}
            )
        write_report()
        if ground is not None:
            stop_ground(ground)
    return 0
