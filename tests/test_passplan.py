import datetime as dt

import pytest

from fprime_link_emulator.config import ConfigError, EmulatorConfig
from fprime_link_emulator.core import EmulatorCore
from fprime_link_emulator.passplan import (
    PassPlanSchedule,
    Rules,
    generate,
    parse_passes,
    plan_main,
)

DAY = dt.date(2026, 12, 16)
ZONE = "America/Los_Angeles"


def _minutes(item):
    return (item.end - item.start).total_seconds() / 60


def test_each_day_has_a_morning_pass_short_passes_and_an_evening_pass():
    counts = set()
    for seed in range(200):
        passes = parse_passes(generate(DAY, 1, seed, ZONE))  # also checks order and overlap
        kinds = [item.kind for item in passes]
        assert kinds[0] == "morning" and kinds[-1] == "evening"
        shorts = passes[1:-1]
        assert all(item.kind == "short" for item in shorts)
        counts.add(len(shorts))
        assert 8 <= _minutes(passes[0]) <= 12
        assert 60 <= _minutes(passes[-1]) <= 90
        assert all(15 <= _minutes(item) <= 30 for item in shorts)
        assert 7.5 <= passes[0].start.hour + passes[0].start.minute / 60 <= 8.5
        assert 18 <= passes[-1].start.hour + passes[-1].start.minute / 60 <= 19
        for before, after in zip(passes, passes[1:], strict=False):
            assert (after.start - before.end).total_seconds() >= 30 * 60 - 1
        assert all(item.start.date() == DAY and item.end.date() == DAY for item in passes)
    assert counts == {0, 1, 2, 3}


def test_a_day_depends_on_the_seed_and_the_date_only():
    three = generate(DAY, 3, 7, ZONE)["passes"]
    later = generate(DAY + dt.timedelta(days=1), 3, 7, ZONE)["passes"]
    common = [item for item in three if not item["name"].startswith("2026-12-16")]
    assert common and common == later[: len(common)]
    assert generate(DAY, 3, 8, ZONE)["passes"] != three


def test_short_passes_that_do_not_fit_are_dropped():
    rules = Rules(short_count=(3, 3), short_minutes=(200.0, 200.0))
    for seed in range(20):
        passes = parse_passes(generate(DAY, 1, seed, ZONE, rules))
        assert len(passes) - 2 in (1, 2)


def test_days_across_a_daylight_saving_change_stay_ordered():
    passes = parse_passes(generate(dt.date(2026, 3, 7), 3, 1, ZONE))
    assert {item.start.utcoffset() for item in passes} == {
        dt.timedelta(hours=-8),
        dt.timedelta(hours=-7),
    }


@pytest.mark.parametrize(
    "rules",
    [
        {"morning_start_h": [9, 8]},
        {"evening_start_h": [23, 23.5]},
        {"morning_start_h": [17.5, 18]},
        {"short_count": [0, 1.5]},
        {"other": 1},
    ],
)
def test_rules_are_checked(rules):
    with pytest.raises(ConfigError):
        Rules.from_dict(rules)


def _plan(*times):
    return {
        "pass_plan": 1,
        "passes": [{"start": start, "end": end} for start, end in times],
    }


@pytest.mark.parametrize(
    "plan",
    [
        {"pass_plan": 2, "passes": []},
        {"pass_plan": 1},
        _plan(("2026-12-16T08:00:00", "2026-12-16T08:10:00+00:00")),  # no UTC offset
        _plan(("2026-12-16T08:10:00+00:00", "2026-12-16T08:10:00+00:00")),
        _plan(
            ("2026-12-16T08:00:00+00:00", "2026-12-16T08:10:00+00:00"),
            ("2026-12-16T08:05:00+00:00", "2026-12-16T08:20:00+00:00"),
        ),
        _plan(("yesterday", "2026-12-16T08:10:00+00:00")),
    ],
)
def test_plan_documents_are_checked(plan):
    with pytest.raises(ConfigError):
        parse_passes(plan)


def test_schedule_is_open_inside_a_pass_on_the_wall_clock():
    wall = [0.0]
    base = dt.datetime(2026, 12, 16, 8, tzinfo=dt.timezone.utc).timestamp()
    schedule = PassPlanSchedule.from_dict(
        _plan(
            ("2026-12-16T08:00:10+00:00", "2026-12-16T08:00:20+00:00"),
            ("2026-12-16T00:01:00-08:00", "2026-12-16T00:02:00-08:00"),
        ),
        wall_clock=lambda: wall[0],
    )
    states = {}
    for offset in (0, 9.9, 10, 19.9, 20, 59, 60, 119.9, 120):
        wall[0] = base + offset
        states[offset] = schedule.is_open(1000.0)
    assert states == {0: False, 9.9: False, 10: True, 19.9: True, 20: False,
                      59: False, 60: True, 119.9: True, 120: False}  # fmt: skip
    # the next change is given on the caller's clock
    wall[0] = base + 4
    assert schedule.next_change(1000.0) == pytest.approx(1006.0)
    wall[0] = base + 30
    assert schedule.next_change(50.0) == pytest.approx(80.0)
    wall[0] = base + 500
    assert schedule.next_change(50.0) is None
    assert schedule.as_dict()["current_or_next"] is None


def test_core_loads_a_plan_as_the_schedule_and_keeps_it_on_a_new_seed():
    core = EmulatorCore(EmulatorConfig())
    base = dt.datetime(2026, 12, 16, 8, tzinfo=dt.timezone.utc).timestamp()
    core.wall_clock = lambda: base
    core.load_schedule(_plan(("2026-12-16T08:00:10+00:00", "2026-12-16T08:00:20+00:00")), 5.0)
    assert not core.window.is_open(5.0)
    core.wall_clock = lambda: base + 12
    core.set_seed(9, 6.0)
    assert core.window.is_open(6.0) and core.window.source(6.0) == "schedule"
    assert core.status(6.0)["window"]["schedule"]["passes"] == 1


def test_command_writes_a_plan_the_emulator_reads(tmp_path, capsys):
    path = tmp_path / "plan.yaml"
    arguments = ["--start", "2026-12-16", "--days", "2", "--seed", "3", "--timezone", ZONE]
    assert plan_main([*arguments, "-o", str(path)]) == 0
    core = EmulatorCore(EmulatorConfig())
    core.load_schedule_file(str(path), 0.0)
    assert len(core.window.schedule.passes) >= 4
    json_path = tmp_path / "plan.json"
    assert plan_main([*arguments, "-o", str(json_path)]) == 0
    core.load_schedule_file(str(json_path), 0.0)
    assert plan_main(["--timezone", "Nowhere/None"]) == 2
    assert plan_main(["--start", "tomorrow"]) == 2
    assert "Nowhere" in capsys.readouterr().err
