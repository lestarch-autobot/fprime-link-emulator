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
        "timezone": "UTC",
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


@pytest.mark.parametrize("day", ["2026-03-08", "2026-11-01"])
def test_a_daylight_saving_day_keeps_local_hours_and_lengths(day):
    rules = Rules()
    for seed in range(20):
        passes = parse_passes(generate(dt.date.fromisoformat(day), 2, seed, ZONE))
        for item in passes:
            minutes = (item.end - item.start).total_seconds() / 60
            low, high = getattr(rules, f"{item.kind}_minutes")
            assert low - 0.02 <= minutes <= high + 0.02
            if item.kind != "short":
                hour = item.start.hour + item.start.minute / 60 + item.start.second / 3600
                low, high = getattr(rules, f"{item.kind}_start_h")
                assert low - 0.001 <= hour <= high + 0.001


@pytest.mark.parametrize(
    "rules",
    [
        {"morning_minutes": [0, 0]},
        {"short_minutes": [0, 10]},
        {"short_count": [0, 1000]},
        # the evening pass of one day would reach the morning pass of the next
        {"morning_start_h": [0, 0.5], "evening_start_h": [22, 22.5], "evening_minutes": [60, 80]},
    ],
)
def test_rules_that_can_give_a_plan_that_does_not_load_are_refused(rules):
    with pytest.raises(ConfigError):
        Rules.from_dict(rules)


@pytest.mark.parametrize(
    "change",
    [
        {"pass_plan": True},
        {"pass_plan": 1.0},
        {"timezone": "Nowhere"},
        {"timezone": 8},
        {"timezone": None},
    ],
)
def test_a_plan_with_a_wrong_version_or_time_zone_is_refused(change):
    plan = generate(dt.date(2026, 12, 16), 1, 1, ZONE)
    with pytest.raises(ConfigError):
        parse_passes({**plan, **change})


@pytest.mark.parametrize("name", [None, "a b", "two\nlines", "", "2026-12-16-evening"])
def test_a_pass_name_is_a_plain_unique_word(name):
    plan = generate(dt.date(2026, 12, 16), 1, 1, ZONE)
    plan["passes"][0]["name"] = name
    with pytest.raises(ConfigError):
        parse_passes(plan)


def test_days_past_the_last_date_are_refused(capsys):
    assert plan_main(["--start", "9999-12-31", "--days", "2", "--timezone", ZONE]) == 2
    assert "last date" in capsys.readouterr().err


def test_loop_and_radio_stop_are_seeded_and_do_not_move_the_passes():
    def passes(**rules):
        return parse_passes(generate(DAY, 40, 7, ZONE, Rules(**rules)))

    plan = passes()
    assert plan == passes()
    assert {item.loop for item in plan} == {"open", "closed"}
    early = [item for item in plan if item.radio_end is not None]
    assert early and len(early) < len(plan)
    for item in early:
        assert item.kind != "morning" and item.start < item.radio_end < item.end
        assert item.stop == item.radio_end
    never = passes(closed_loop_chance=0, early_stop_chance=0)
    assert {item.loop for item in never} == {"open"}
    assert all(item.radio_end is None and item.stop == item.end for item in never)
    assert [(a.start, a.end) for a in plan] == [(b.start, b.end) for b in never]
    always = passes(closed_loop_chance=1, early_stop_chance=1)
    assert {item.loop for item in always} == {"closed"}
    assert all((item.radio_end is None) == (item.kind == "morning") for item in always)


@pytest.mark.parametrize(
    "extra",
    [
        {"loop": "half"},
        {"radio_end": "2026-12-16T08:00:10+00:00"},  # not after the start
        {"radio_end": "2026-12-16T08:00:21+00:00"},  # after the end
        {"radio_end": "2026-12-16T08:00:15"},
    ],
)
def test_a_bad_loop_or_radio_stop_is_refused(extra):
    plan = _plan(("2026-12-16T08:00:10+00:00", "2026-12-16T08:00:20+00:00"))
    plan["passes"][0].update(extra)
    with pytest.raises(ConfigError):
        parse_passes(plan)


@pytest.mark.parametrize("rules", [{"closed_loop_chance": 1.5}, {"early_stop_chance": -1},
                                   {"early_stop_fraction": [0.5, 1]},
                                   {"early_stop_fraction": [0, 0.5]}])  # fmt: skip
def test_loop_rules_are_checked(rules):
    with pytest.raises(ConfigError):
        Rules.from_dict(rules)


def test_radio_stop_closes_early_and_a_closed_loop_pass_takes_the_link_down():
    wall = [0.0]
    base = dt.datetime(2026, 12, 16, 8, tzinfo=dt.timezone.utc).timestamp()
    plan = _plan(
        ("2026-12-16T08:00:10+00:00", "2026-12-16T08:00:20+00:00"),
        ("2026-12-16T08:01:00+00:00", "2026-12-16T08:02:00+00:00"),
        ("2026-12-16T08:03:00+00:00", "2026-12-16T08:04:00+00:00"),
    )
    plan["passes"][0].update(loop="closed", radio_end="2026-12-16T08:00:15+00:00")
    plan["passes"][1].update(loop="open")
    plan["passes"][2].update(loop="closed")
    schedule = PassPlanSchedule.from_dict(plan, wall_clock=lambda: wall[0])
    states = {}
    for offset in (0, 10, 14.9, 15, 20, 59, 60, 119, 120, 179, 180, 240, 1000):
        wall[0] = base + offset
        states[offset] = (schedule.is_open(0.0), schedule.is_down(0.0))
    assert states == {
        0: (False, False), 10: (True, False), 14.9: (True, False), 15: (False, True),
        20: (False, True), 59: (False, True), 60: (True, False), 119: (True, False),
        120: (False, False), 179: (False, False), 180: (True, False), 240: (False, True),
        1000: (False, True),
    }  # fmt: skip
    wall[0] = base + 12
    assert schedule.next_change(100.0) == pytest.approx(103.0)
